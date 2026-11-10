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
        if seconds is None:
            return None
        last = self._last_success_provider()
        if last is None:
            return self._started_at
        return last + timedelta(seconds=seconds)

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
        )
