"""Anwendungs-Kern: verbindet Konfiguration, Datenbank, Scheduler und Worker."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from queue import Queue

from .cli import CLIError, ProtonDriveCLI, friendly_cli_error
from .config import Config, default_config_path, default_db_path, local_log_dir
from .db import Database
from .drive import TargetStatus, cleanup_staging, inspect_target
from .logging_setup import (
    attach_target_log,
    configure,
    detach_target_log,
    get_logger,
    get_ring,
)
from .scheduler import Scheduler
from .trash import TrashedPhoto, move_to_trash
from .util import from_iso, human_bytes, utcnow
from .workers import LoginWorker, SyncWorker, VerifyWorker

logger = get_logger("app")

TARGET_REFRESH_SECONDS = 5.0


class Application:
    """Kopf der App – ohne Tk-Abhängigkeit, damit testbar und headless nutzbar."""

    def __init__(
        self,
        config_path: Path | str | None = None,
        db_path: Path | str | None = None,
        events: Queue | None = None,
    ) -> None:
        self.config_path = Path(config_path) if config_path else default_config_path()
        self.db_path = Path(db_path) if db_path else default_db_path()
        self.events: Queue = events if events is not None else Queue()
        self.config = Config.load(self.config_path)
        self.db = Database(self.db_path)

        self._cli: ProtonDriveCLI | None = None
        self._cli_path = ""
        self._worker: SyncWorker | None = None
        self._login_worker: LoginWorker | None = None
        self._verify_worker: VerifyWorker | None = None
        self._stop_event: threading.Event | None = None
        self._scheduler: Scheduler | None = None
        self._run_lock = threading.Lock()
        self._started = False

        self._auth_ok: bool | None = None
        self._cli_version = ""
        self._cli_error = ""
        self._target_status = TargetStatus(path=Path("."))
        self._target_checked = 0.0

    # ------------------------------------------------------------- Lebenszyklus
    def startup(
        self,
        *,
        start_scheduler: bool = True,
        preflight: bool = True,
        recover: bool = True,
    ) -> None:
        if self._started:
            return
        self._started = True
        configure(local_log_dir(), self.config.log_level, sink=self._log_sink)
        self.db.initialize()
        self._prune_history()
        if recover:
            interrupted = self.db.mark_interrupted_runs()
            if interrupted:
                logger.warning(
                    "%d unterbrochene(r) Lauf/Läufe gefunden – offene Fotos werden neu geladen.",
                    interrupted,
                )
            self._refresh_target(force=True)
            if self.config.target_dir:
                attach_target_log(self.config.target_dir)
                removed = cleanup_staging(Path(self.config.target_dir))
                if removed:
                    logger.info("Staging-Reste eines früheren Laufs entfernt: %d", removed)
        if start_scheduler:
            self._scheduler = Scheduler(self.get_config, self._last_success, self._on_due)
            self._scheduler.start()
            self._maybe_monthly_integrity()
        if preflight:
            self.preflight_async()
        self.emit("stats")

    def _prune_history(self) -> None:
        """Kürzt die Lauf-Historie und gibt bei Bedarf Speicher wieder frei."""
        try:
            removed = self.db.prune_runs()
            if removed:
                logger.info("%d alte Lauf-Einträge entfernt", removed)
            # VACUUM schreibt die ganze Datei neu – nur lohnen, wenn viel wegfiel.
            if removed >= 50:
                self.db.compact()
                logger.info("Datenbank komprimiert")
        except Exception:  # pragma: no cover – darf den Start nicht verhindern
            logger.warning("Aufräumen der Lauf-Historie fehlgeschlagen", exc_info=True)

    def shutdown(self) -> None:
        if self._scheduler is not None:
            self._scheduler.stop()
        self.stop_sync()
        if self._cli is not None:
            self._cli.terminate()
        detach_target_log()

    # ------------------------------------------------------------------ Events
    def emit(self, kind: str, **payload) -> None:
        try:
            self.events.put({"type": kind, **payload})
        except Exception:  # pragma: no cover
            logger.debug("Event konnte nicht zugestellt werden", exc_info=True)

    def _log_sink(self, message: str) -> None:
        try:
            self.events.put({"type": "log", "message": message})
        except Exception:
            pass

    def log_snapshot(self) -> list[str]:
        try:
            return get_ring().snapshot()
        except RuntimeError:
            return []

    # ------------------------------------------------------------- Konfiguration
    def get_config(self) -> Config:
        return self.config

    def update_config(self, **changes) -> Config:
        config = self.config.copy()
        for key, value in changes.items():
            if hasattr(config, key):
                setattr(config, key, value)
        config.save(self.config_path)
        previous_cli = self.config.cli_path
        reenabled = config.auto_enabled and not self.config.auto_enabled
        self.config = config
        if config.cli_path != previous_cli:
            self._cli = None
            self._cli_path = ""
            self._auth_ok = None
        if reenabled and self._scheduler is not None:
            # Der Benutzer schaltet die Automatik bewusst wieder ein.
            self._scheduler.reset_backoff()
        if config.target_dir:
            attach_target_log(config.target_dir)
        self.emit("config_saved", config=config)
        self.emit("stats")
        return config

    def pause(self, hours: float) -> None:
        self.config.pause_for(hours)
        self.config.save(self.config_path)
        logger.info("Automatik für %.0f Stunde(n) pausiert", hours)
        self.emit("stats")

    def pause_until_tomorrow(self) -> None:
        self.config.pause_until_tomorrow()
        self.config.save(self.config_path)
        logger.info("Automatik bis morgen früh pausiert")
        self.emit("stats")

    def resume(self) -> None:
        self.config.clear_pause()
        self.config.save(self.config_path)
        logger.info("Automatik fortgesetzt")
        self.emit("stats")

    # ------------------------------------------------------------------ CLI
    def make_cli(self) -> ProtonDriveCLI:
        path = self.config.cli_path
        if self._cli is not None and self._cli_path == path:
            return self._cli
        self._cli = ProtonDriveCLI(path) if path else ProtonDriveCLI("")
        self._cli_path = path
        return self._cli

    def preflight_async(self) -> None:
        threading.Thread(target=self._preflight, name="ppm-preflight", daemon=True).start()

    def _preflight(self) -> None:
        info = {"cli_ok": False, "cli_version": "", "logged_in": None, "cli_error": ""}
        try:
            if not self.config.cli_path:
                raise CLIError("missing", "Kein CLI-Pfad konfiguriert.")
            cli = self.make_cli()
            if not cli.exists():
                raise CLIError("missing", f"Datei nicht gefunden: {self.config.cli_path}")
            version = cli.check_version()
            info["cli_ok"] = True
            info["cli_version"] = ".".join(map(str, version))
            try:
                info["logged_in"] = cli.check_login()
            except CLIError as exc:
                info["cli_error"] = friendly_cli_error(exc)
        except CLIError as exc:
            info["cli_error"] = friendly_cli_error(exc)
        except Exception as exc:
            info["cli_error"] = f"CLI-Prüfung fehlgeschlagen: {exc}"

        status = self._refresh_target(force=True)
        self._auth_ok = info["logged_in"]
        self._cli_version = info["cli_version"]
        self._cli_error = str(info["cli_error"] or "")
        self.emit(
            "preflight",
            **info,
            target_ready=status.ready,
            target_error=status.error,
            free_bytes=status.free_bytes,
        )

    def login_async(self) -> bool:
        if self._login_worker is not None and self._login_worker.is_alive():
            return False
        if not self.config.cli_path:
            self.emit("error", message="Bitte zuerst den Pfad zur proton-drive CLI wählen.")
            return False
        worker = LoginWorker(self.make_cli(), self.events, on_success=self._on_login_success)
        self._login_worker = worker
        worker.start()
        return True

    def _on_login_success(self) -> None:
        # Eine neue Anmeldung macht eine frühere Login-Sperre gegenstandslos.
        if self._scheduler is not None:
            self._scheduler.reset_backoff()
        self._refresh_target(force=True)

    # ------------------------------------------------------------------ Sync
    def is_running(self) -> bool:
        return self._worker is not None and self._worker.is_alive()

    def start_sync(self, trigger: str = "manual") -> bool:
        with self._run_lock:
            if self.is_running():
                return False
            if not self.config.configured:
                self.emit("error", message="Bitte zuerst CLI und Zielordner in den Einstellungen wählen.")
                return False
            status = self._refresh_target(force=True)
            if not status.ready:
                self.emit("error", message=status.error or "Ziellaufwerk ist nicht verbunden.")
                return False
            self._stop_event = threading.Event()
            worker = SyncWorker(
                db=self.db,
                cli=self.make_cli(),
                config=self.config.copy(),
                target=Path(self.config.target_dir),
                events=self.events,
                stop_event=self._stop_event,
                trigger=trigger,
                on_finished=self._on_worker_finished,
            )
            self._worker = worker
            if self._scheduler is not None:
                self._scheduler.set_busy(True)
        worker.start()
        self.emit("run_queued", trigger=trigger)
        return True

    def stop_sync(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._cli is not None:
            self._cli.terminate()
        self.emit("status", text="Stoppe …")

    def _on_worker_finished(self, run_id: int) -> None:
        worker = self._worker
        success = False
        error_kind: str | None = None
        try:
            row = self.db.run(run_id)
            success = row is not None and row["status"] == "completed"
        except Exception:  # pragma: no cover – Status darf den Abschluss nicht blockieren
            logger.debug("Lauf-Status nicht lesbar", exc_info=True)
        if not success and worker is not None:
            error_kind = getattr(worker, "error_kind", None)
        if self._scheduler is not None:
            self._scheduler.set_busy(False)
            self._scheduler.note_run_finished(success, error_kind)
        self.emit("stats")

    def _on_due(self, trigger: str) -> None:
        if self.is_running():
            return
        logger.info("Scheduler startet Lauf (%s)", trigger)
        self.start_sync(trigger)

    def _maybe_monthly_integrity(self) -> None:
        if not self.config.integrity_monthly or not self.config.target_dir:
            return
        if self.is_running():
            return
        last = from_iso(self.db.get_meta("last_integrity_check"))
        if last is not None and (utcnow() - last).days < 30:
            return
        if self._refresh_target().ready:
            logger.info("Monatliche Integritätsprüfung ist fällig")
            self.verify_async(with_hashes=True)

    # ------------------------------------------------------------- Wartung
    def verify_async(self, with_hashes: bool = True) -> bool:
        if self._verify_worker is not None and self._verify_worker.is_alive():
            return False
        if not self.config.target_dir:
            self.emit("error", message="Kein Zielordner konfiguriert.")
            return False
        worker = VerifyWorker(self.db, Path(self.config.target_dir), self.events, with_hashes=with_hashes)
        self._verify_worker = worker
        worker.start()
        return True

    def move_trash(self, photos: list[dict]) -> None:
        items = [
            TrashedPhoto(uid=str(item["uid"]), name=str(item.get("name") or ""), relpath=str(item["relpath"]))
            for item in photos
            if item.get("uid") and item.get("relpath")
        ]
        if not items:
            return
        target = Path(self.config.target_dir)

        def _move() -> None:
            result = move_to_trash(items, target, self.db)
            self.emit("trash_done", moved=result.moved, missing=result.missing, failed=result.failed)
            self.emit("stats")

        threading.Thread(target=_move, name="ppm-trash", daemon=True).start()

    # ------------------------------------------------------------------ Status
    def _refresh_target(self, force: bool = False) -> TargetStatus:
        now = time.monotonic()
        if not force and now - self._target_checked < TARGET_REFRESH_SECONDS:
            return self._target_status
        self._target_status = inspect_target(self.config.target_dir)
        self._target_checked = now
        return self._target_status

    @property
    def target_status(self) -> TargetStatus:
        return self._refresh_target()

    def _last_success(self) -> datetime | None:
        row = self.db.last_success()
        return from_iso(row["finished_at"]) if row else None

    def stats(self) -> dict:
        counts = self.db.counts()
        local_now = datetime.now().astimezone()
        midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        today_count, today_bytes = self.db.downloaded_since(midnight)
        last = self.db.last_success()
        last_finished = from_iso(last["finished_at"]) if last else None
        last_started = from_iso(last["started_at"]) if last else None
        duration = None
        if last_started and last_finished:
            duration = max(0.0, (last_finished - last_started).total_seconds())
        status = self._refresh_target()
        scheduler_state = self._scheduler.state() if self._scheduler is not None else None
        return {
            "counts": counts,
            "present_bytes": self.db.present_bytes(),
            "today_count": today_count,
            "today_bytes": today_bytes,
            "last_success": last_finished,
            "last_duration": duration,
            "next_run": scheduler_state.next_run_at if scheduler_state else None,
            "paused_until": self.config.pause_until,
            "auto_enabled": self.config.auto_enabled,
            "free_bytes": status.free_bytes,
            "target_ready": status.ready,
            "target_error": status.error,
            "running": self.is_running(),
            "failed": counts.get("failed", 0),
            "trashed": counts.get("trashed", 0),
            "total": counts.get("total", 0),
            "albums": self.db.album_count(),
            "cli_ok": bool(self._cli_version),
            "cli_version": self._cli_version,
            "cli_error": self._cli_error,
            "logged_in": self._auth_ok,
        }

    def status_line(self) -> str:
        status = self._refresh_target()
        if not self.config.target_dir:
            return "Kein Zielordner gewählt"
        if not status.ready:
            return status.error or "Ziellaufwerk nicht bereit"
        return f"Bereit · {human_bytes(status.free_bytes)} frei"

    # ------------------------------------------------------------------ Log
    def log_path(self) -> Path:
        if self.config.target_dir:
            candidate = Path(self.config.target_dir) / "proton_mirror.log"
            if candidate.exists():
                return candidate
        return local_log_dir() / "proton-mirror.log"
