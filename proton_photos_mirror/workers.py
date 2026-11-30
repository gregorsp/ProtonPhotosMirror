"""Hintergrund-Arbeiter: Sync, Login und Integritätsprüfung.

Alle Arbeiten laufen in eigenen Threads und kommunizieren ausschließlich über
eine ``queue.Queue`` mit der Oberfläche. Die GUI bleibt dadurch immer bedienbar.
"""

from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from queue import Queue

from .cli import CLIError, ProtonDriveCLI, friendly_cli_error
from .config import Config
from .db import Database
from .downloader import Downloader, RunStats, SyncInterrupted
from .drive import TargetStatus, inspect_target, space_check
from .logging_setup import get_logger
from .planner import Plan, build_plan
from .timeline import album_links, parse_timeline
from .trash import confirmation_needed, move_to_trash
from .util import human_bytes

logger = get_logger("worker")

MAX_STATUS_LINES = 200


class SyncWorker(threading.Thread):
    """Führt einen kompletten Spiegel-Lauf aus."""

    def __init__(
        self,
        *,
        db: Database,
        cli: ProtonDriveCLI,
        config: Config,
        target: Path,
        events: Queue,
        stop_event: threading.Event,
        trigger: str,
        on_finished=None,  # Callable[[int], None] | None
    ) -> None:
        super().__init__(name="ppm-sync", daemon=True)
        self.db = db
        self.cli = cli
        self.config = config
        self.target = target
        self.events = events
        self.stop_event = stop_event
        self.trigger = trigger
        self.on_finished = on_finished
        self.run_id = 0
        #: Fehlerklasse des letzten Laufs (``None`` = erfolgreich oder noch offen).
        #: Wird vom Scheduler für die Wiederholungs-Pause ausgewertet.
        self.error_kind: str | None = None
        self._timeline_started = time.monotonic()

    # ------------------------------------------------------------------ Events
    def emit(self, kind: str, **payload) -> None:
        try:
            self.events.put({"type": kind, **payload})
        except Exception:  # pragma: no cover
            logger.debug("Event konnte nicht zugestellt werden", exc_info=True)

    def status(self, text: str) -> None:
        self.emit("status", text=text)

    # -------------------------------------------------------------------- Lauf
    def run(self) -> None:
        started = time.monotonic()
        run_id = self.db.start_run(self.trigger)
        self.run_id = run_id
        self.emit("run_started", run_id=run_id, trigger=self.trigger)
        try:
            stats, plan, trashed = self._execute(run_id)
            self.db.finish_run(
                run_id,
                "completed",
                planned_count=plan.pending_count,
                planned_bytes=plan.pending_bytes,
                downloaded_count=stats.downloaded,
                downloaded_bytes=stats.downloaded_bytes,
                skipped_count=plan.present_ok,
                failed_count=stats.failed,
                trashed_count=trashed,
            )
            duration = time.monotonic() - started
            self.emit(
                "run_done",
                run_id=run_id,
                downloaded=stats.downloaded,
                downloaded_bytes=stats.downloaded_bytes,
                failed=stats.failed,
                duration=duration,
                summary=plan.summary(),
            )
            logger.info(
                "Lauf abgeschlossen: %d neu (%s), %d übersprungen, %d fehlgeschlagen",
                stats.downloaded,
                human_bytes(stats.downloaded_bytes),
                plan.present_ok,
                stats.failed,
            )
            try:
                self.db.backup()
            except Exception:
                logger.warning("Datenbank-Backup fehlgeschlagen", exc_info=True)
        except SyncInterrupted:
            self.error_kind = "aborted"
            self.db.finish_run(run_id, "interrupted")
            self.emit("run_interrupted", run_id=run_id)
            logger.info("Lauf wurde abgebrochen; offene Fotos werden beim nächsten Start erneut geladen.")
        except CLIError as exc:
            self.error_kind = exc.kind
            message = friendly_cli_error(exc)
            self.db.finish_run(run_id, "error", error=str(exc)[:2000])
            self.emit("error", message=message, error_kind=exc.kind, run_id=run_id)
            logger.error(message)
        except Exception as exc:  # pragma: no cover – letzte Verteidigung
            self.error_kind = "unexpected"
            logger.exception("Unerwarteter Fehler im Sync-Lauf")
            self.db.finish_run(run_id, "error", error=str(exc)[:2000])
            self.emit("error", message=f"Unerwarteter Fehler: {exc}", error_kind="unexpected", run_id=run_id)
        finally:
            self.emit("status", text="Bereit")
            self.emit("stats")
            if self.on_finished is not None:
                try:
                    self.on_finished(run_id)
                except Exception:
                    logger.debug("Finish-Callback fehlgeschlagen", exc_info=True)

    def _execute(self, run_id: int) -> tuple[RunStats, Plan, int]:
        if self.stop_event.is_set():
            raise SyncInterrupted()

        self.status("Prüfe CLI und Version …")
        version = self._guard(lambda: self.cli.check_version(stop_event=self.stop_event))
        self.emit("cli_version", version=".".join(map(str, version)))

        self.status("Prüfe Anmeldung …")
        if not self._guard(lambda: self.cli.check_login(stop_event=self.stop_event)):
            raise CLIError("auth", "Die Anmeldung bei Proton ist abgelaufen.")

        target_status = inspect_target(self.target)
        if not target_status.ready:
            raise CLIError("disk", target_status.error or "Ziellaufwerk ist nicht bereit.")

        if self.stop_event.is_set():
            raise SyncInterrupted()

        self._timeline_started = time.monotonic()
        self.status("Lade Foto-Timeline …")
        raw = self._guard(
            lambda: self.cli.fetch_timeline(
                on_line=self._on_cli_line,
                on_progress=self._on_timeline_progress,
                stop_event=self.stop_event,
            )
        )
        records = parse_timeline(raw)
        del raw
        logger.info("Timeline geladen: %d Fotos", len(records))
        try:
            self.db.sync_albums(album_links(records))
        except Exception:
            logger.warning("Album-Verknüpfungen konnten nicht gespeichert werden", exc_info=True)

        self.status("Vergleiche mit der Festplatte …")
        counts = self.db.counts()
        if counts.get("total", 0) == 0:
            from .recovery import rebuild_index

            matched = rebuild_index(self.db, self.target, records)
            if matched:
                self.emit("stats")
        plan = build_plan(records, self.db, self.target, self.config)
        self.emit(
            "plan",
            summary=plan.summary(),
            pending=len(plan.pending),
            companions=len(plan.companions),
            changed=len(plan.changed),
            trashed=len(plan.trashed),
            present=plan.present_ok,
            excluded=plan.excluded,
        )
        logger.info("Plan: %s", plan.summary())

        if plan.changed:
            message = (
                f"{len(plan.changed)} Fotos wurden in der Cloud geändert; die lokalen Kopien bleiben "
                "unverändert (kein Überschreiben)."
            )
            logger.warning(message)
            self.emit("warning", message=message)

        space_ok, space_message = space_check(
            target_status.free_bytes, plan.pending_bytes, self.config.free_space_reserve_gb
        )
        if not space_ok:
            raise CLIError("disk", space_message)

        if self.stop_event.is_set():
            raise SyncInterrupted()

        trashed_count = 0
        if plan.trashed:
            total_present = max(plan.present_ok, 1)
            if confirmation_needed(len(plan.trashed), total_present, self.config):
                self.emit(
                    "trash_prompt",
                    count=len(plan.trashed),
                    total=total_present,
                    photos=[
                        {"uid": item.uid, "name": item.name, "relpath": item.relpath}
                        for item in plan.trashed
                    ],
                )
                logger.warning(
                    "%d Fotos sind in der Cloud verschwunden – Verschieben in den Papierkorb "
                    "wartet auf eine Bestätigung.",
                    len(plan.trashed),
                )
            else:
                self.status("Verschiebe verschwundene Fotos …")
                result = move_to_trash(plan.trashed, self.target, self.db)
                trashed_count = result.moved
                self.emit("trash_done", moved=result.moved, missing=result.missing)

        stats = RunStats()
        if plan.pending_count:
            self.status("Lade neue Fotos …")
            downloader = Downloader(
                self.db,
                self.cli,
                self.target,
                self.config,
                stop_event=self.stop_event,
                progress=self._on_progress,
            )
            stats = downloader.run(plan, run_id)
            if downloader.warnings:
                self.emit("warning", message=" · ".join(downloader.warnings[:3]))
        else:
            self.status("Alles aktuell – nichts zu laden.")
            logger.info("Keine neuen Fotos gefunden.")

        return stats, plan, trashed_count

    # -------------------------------------------------------------- Callbacks
    def _guard(self, operation):
        """Führt einen CLI-Aufruf aus und macht einen Abbruch zum Lauf-Abbruch."""
        try:
            return operation()
        except CLIError as exc:
            if exc.kind == "aborted" or (exc.kind == "stall" and self.stop_event.is_set()):
                raise SyncInterrupted() from exc
            raise

    def _on_timeline_progress(self, received: int) -> None:
        """Zeigt, dass die (minutenlange) Timeline-Abfrage noch arbeitet."""
        elapsed = time.monotonic() - self._timeline_started
        minutes, seconds = divmod(int(elapsed), 60)
        clock = f"{minutes}:{seconds:02d} min"
        if received > 0:
            self.status(f"Lade Foto-Timeline … {clock} · {human_bytes(received)} empfangen")
        else:
            # Die CLI bereitet die Antwort vor und schreibt erst danach – die
            # laufende Uhr zeigt, dass nichts hängt.
            self.status(f"Lade Foto-Timeline … {clock} · die CLI sammelt die Foto-Liste")

    def _on_progress(self, done: int, total: int, done_bytes: int, phase: str) -> None:
        self.emit("progress", done=done, total=total, bytes=done_bytes, phase=phase)

    def _on_cli_line(self, line: str, is_stderr: bool) -> None:
        text = line.strip()
        if not text:
            return
        if is_stderr:
            logger.info("CLI: %s", text)
        else:
            logger.debug("CLI: %s", text)


class LoginWorker(threading.Thread):
    """Startet den Browser-Login im Hintergrund.

    Die CLI gibt die Anmelde-URL auf stderr aus. Sie wird zusätzlich als Event
    ``login_url`` gemeldet – öffnet der Browser nicht von selbst, kann sie in der
    Oberfläche angeklickt werden.
    """

    URL_PATTERN = re.compile(r"https?://[^\s\"'<>]+")

    def __init__(self, cli: ProtonDriveCLI, events: Queue, *, on_success=None) -> None:
        super().__init__(name="ppm-login", daemon=True)
        self.cli = cli
        self.events = events
        self.on_success = on_success

    def emit(self, kind: str, **payload) -> None:
        self.events.put({"type": kind, **payload})

    def _on_line(self, line: str, _is_stderr: bool) -> None:
        text = line.strip()
        if not text:
            return
        logger.info("Login: %s", text)
        for url in self.URL_PATTERN.findall(text):
            self.emit("login_url", url=url)

    def run(self) -> None:
        self.emit("status", text="Warte auf Anmeldung im Browser …")
        ok = False
        try:
            self.cli.login(on_line=self._on_line)
            ok = True
            self.emit("status", text="Anmeldung erfolgreich")
            if self.on_success is not None:
                try:
                    self.on_success()
                except Exception:
                    logger.debug("Login-Callback fehlgeschlagen", exc_info=True)
        except CLIError as exc:
            self.emit("error", message=friendly_cli_error(exc), error_kind=exc.kind)
        except Exception as exc:  # pragma: no cover
            logger.exception("Login fehlgeschlagen")
            self.emit("error", message=f"Login fehlgeschlagen: {exc}", error_kind="unexpected")
        finally:
            self.emit("login_done", ok=ok)
            self.emit("stats")


class VerifyWorker(threading.Thread):
    """Prüft die lokale Sammlung auf fehlende/beschädigte Dateien."""

    def __init__(self, db: Database, target: Path, events: Queue, *, with_hashes: bool = True) -> None:
        super().__init__(name="ppm-verify", daemon=True)
        self.db = db
        self.target = target
        self.events = events
        self.with_hashes = with_hashes

    def emit(self, kind: str, **payload) -> None:
        self.events.put({"type": kind, **payload})

    def run(self) -> None:
        from .verify import verify_hashes, verify_sizes

        self.emit("status", text="Prüfe lokale Dateien …")
        try:
            if self.with_hashes:
                report = verify_hashes(
                    self.db,
                    self.target,
                    progress=lambda done, total: self.emit(
                        "progress", done=done, total=total, bytes=0, phase="verify"
                    ),
                )
            else:
                report = verify_sizes(self.db, self.target)
            from .util import to_iso, utcnow

            self.db.set_meta("last_integrity_check", to_iso(utcnow()))
            self.emit(
                "verify_done",
                checked=report.checked,
                problems=report.problems,
                summary=report.summary(),
            )
        except Exception as exc:  # pragma: no cover
            logger.exception("Integritätsprüfung fehlgeschlagen")
            self.emit("error", message=f"Prüfung fehlgeschlagen: {exc}")
        finally:
            self.emit("status", text="Bereit")
            self.emit("stats")
