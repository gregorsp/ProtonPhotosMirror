"""Interner Scheduler: Intervalle, Pause, Catch-up und Laufwerkserkennung."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from .config import Config
from .drive import TargetStatus, inspect_target
from .logging_setup import get_logger
from .util import utcnow

logger = get_logger("scheduler")

#: Wartezeiten nach fehlgeschlagenen Läufen (Sekunden), in dieser Reihenfolge.
#: Ohne diese Pause würde ein sofort scheiternder Lauf im Sekundentakt neu
#: gestartet – genau das hat die Cloud mit tausenden Anfragen pro Tag belastet.
FAILURE_BACKOFF_SECONDS: tuple[int, ...] = (5 * 60, 10 * 60, 20 * 60, 40 * 60, 60 * 60, 2 * 60 * 60)

#: Ein abgelaufener Login wird nicht durch Wiederholen besser; die App wartet
#: deshalb lange und der Benutzer meldet sich neu an.
AUTH_BACKOFF_SECONDS = 6 * 60 * 60


@dataclass
class SchedulerState:
    auto_enabled: bool
    paused_until: datetime | None
    next_run_at: datetime | None
    drive_ready: bool
    drive_error: str | None
    free_bytes: int | None
    busy: bool
    interval: str
    consecutive_failures: int = 0
    retry_not_before: datetime | None = None


class Scheduler:
    """Läuft in einem eigenen Thread und meldet fällige Läufe per Callback."""

    def __init__(
        self,
        config_provider: Callable[[], Config],
        last_success_provider: Callable[[], datetime | None],
        on_due: Callable[[str], None],
        *,
        now_fn: Callable[[], datetime] = utcnow,
        drive_provider: Callable[[str], TargetStatus] = inspect_target,
        tick_seconds: float = 1.0,
        drive_poll_seconds: float = 30.0,
    ) -> None:
        self._config_provider = config_provider
        self._last_success_provider = last_success_provider
        self._on_due = on_due
        self._now = now_fn
        self._drive_provider = drive_provider
        self._tick_seconds = tick_seconds
        self._drive_poll_seconds = drive_poll_seconds

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._busy = False
        self._drive_ready = False
        self._drive_error: str | None = None
        self._drive_status: TargetStatus | None = None
        self._last_drive_check = 0.0
        self._drive_path = ""
        self._just_connected = False
        self._previous_connected = False
        self._started_at = self._now()
        self._lock = threading.Lock()
        self._consecutive_failures = 0
        self._retry_not_before: datetime | None = None

    # ------------------------------------------------------------------ Lauf
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="ppm-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=3)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # pragma: no cover – Scheduler darf nie sterben
                logger.exception("Scheduler-Tick fehlgeschlagen")
            self._stop.wait(self._tick_seconds)

    # ------------------------------------------------------------- Entscheiden
    def set_busy(self, busy: bool) -> None:
        with self._lock:
            self._busy = busy

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._busy

    # ---------------------------------------------------------- Wiederholungen
    @property
    def consecutive_failures(self) -> int:
        with self._lock:
            return self._consecutive_failures

    @property
    def retry_not_before(self) -> datetime | None:
        with self._lock:
            return self._retry_not_before

    def note_run_finished(self, success: bool, error_kind: str | None = None) -> None:
        """Meldet dem Scheduler das Ergebnis eines Laufs.

        Nach einem Fehler wird der nächste automatische Lauf hinausgeschoben.
        Ohne diese Sperre würde ein sofort scheiternder Lauf (abgelaufener
        Login, nicht erreichbare Cloud) jede Sekunde neu gestartet.
        """
        with self._lock:
            if success:
                self._consecutive_failures = 0
                self._retry_not_before = None
                return
            self._consecutive_failures += 1
            if error_kind == "auth":
                delay = AUTH_BACKOFF_SECONDS
            elif error_kind in ("aborted",):
                # Vom Benutzer abgebrochen: nicht sofort wieder anspringen.
                delay = FAILURE_BACKOFF_SECONDS[0]
            else:
                index = min(self._consecutive_failures - 1, len(FAILURE_BACKOFF_SECONDS) - 1)
                delay = FAILURE_BACKOFF_SECONDS[index]
            self._retry_not_before = self._now() + timedelta(seconds=delay)
            attempt = self._consecutive_failures
            not_before = self._retry_not_before
        logger.warning(
            "Automatik pausiert nach %d fehlgeschlagenen Lauf/Läufen – nächster Versuch frühestens %s",
            attempt,
            not_before.astimezone().strftime("%d.%m. %H:%M"),
        )

    def reset_backoff(self) -> None:
        """Aufheben der Wiederholungs-Sperre (z. B. nach einer neuen Anmeldung)."""
        with self._lock:
            self._consecutive_failures = 0
            self._retry_not_before = None

    def _waiting_for_retry(self, now: datetime) -> bool:
        with self._lock:
            return self._retry_not_before is not None and now < self._retry_not_before

    def tick(self) -> None:
        now = self._now()
        config = self._config_provider()
        self._refresh_drive(config, now)

        connected = self._drive_ready
        if connected and not self._previous_connected:
            self._just_connected = True
        if not connected:
            self._just_connected = False
        self._previous_connected = connected

        if self.busy:
            return
        if not config.auto_enabled:
            return
        if config.is_paused(now):
            return
        if not connected:
            return
        if self._waiting_for_retry(now):
            return

        if config.interval == "on_connect":
            if self._just_connected:
                self._just_connected = False
                logger.info("Laufwerk verbunden – starte Lauf")
                self._on_due("drive_connect")
            return

        next_at = self.next_run_at()
        if next_at is not None and now >= next_at:
            logger.info("Geplanter Lauf ist fällig (%s)", next_at.isoformat())
            self._on_due("schedule")

    def _refresh_drive(self, config: Config, now: datetime) -> None:
        path = config.target_dir or ""
        if path != self._drive_path:
            self._drive_path = path
            self._last_drive_check = 0.0
        if now.timestamp() - self._last_drive_check < self._drive_poll_seconds:
            return
        self._last_drive_check = now.timestamp()
        status = self._drive_provider(path)
        self._drive_status = status
        self._drive_ready = status.ready
        self._drive_error = status.error

    # ------------------------------------------------------------------ Status
    def next_run_at(self) -> datetime | None:
        config = self._config_provider()
        seconds = config.next_interval_seconds()
        retry_at = self.retry_not_before
        if seconds is None:
            return retry_at
        last = self._last_success_provider()
        planned = self._started_at if last is None else last + timedelta(seconds=seconds)
        if retry_at is not None and retry_at > planned:
            return retry_at
        return planned

    def state(self) -> SchedulerState:
        config = self._config_provider()
        return SchedulerState(
            auto_enabled=config.auto_enabled,
            paused_until=config.pause_until,
            next_run_at=self.next_run_at(),
            drive_ready=self._drive_ready,
            drive_error=self._drive_error,
            free_bytes=self._drive_status.free_bytes if self._drive_status else None,
            busy=self.busy,
            interval=config.interval,
            consecutive_failures=self.consecutive_failures,
            retry_not_before=self.retry_not_before,
        )
