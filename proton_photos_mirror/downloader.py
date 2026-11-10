"""Download-Engine: Batches, Staging, Verifikation und atomare Übernahme."""

from __future__ import annotations

import os
import shutil
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .cli import DownloadResult, ProtonDriveCLI
from .config import Config
from .db import Database
from .drive import cleanup_staging, ensure_staging, staging_root
from .logging_setup import get_logger
from .planner import Plan
from .timeline import CompanionRef, PhotoRecord, month_path_parts, sanitize_name

logger = get_logger("download")

ProgressCallback = Callable[[int, int, int, str], None]

STALL_TIMEOUT = 10 * 60
PROGRESS_INTERVAL = 0.5


class SyncInterrupted(Exception):
    """Der Benutzer (oder das System) hat den Lauf abgebrochen."""


class DownloadFailure(RuntimeError):
    """Ein Batch konnte nicht geladen werden (Netz, Login, unbekannter Fehler)."""


@dataclass
class RunStats:
    downloaded: int = 0
    downloaded_bytes: int = 0
    failed: int = 0
    batches: int = 0
    failed_uids: list[str] = field(default_factory=list)


def plan_batches(records: Sequence[PhotoRecord], max_items: int = 100) -> list[list[PhotoRecord]]:
    """Gruppiert nach Monat und splittet Namensdubletten in Einzel-Batches."""
    groups: dict[tuple[str, str], list[PhotoRecord]] = {}
    for record in records:
        groups.setdefault((record.month, record.kind), []).append(record)

    batches: list[list[PhotoRecord]] = []
    for key in sorted(groups):
        ordered = sorted(
            groups[key],
            key=lambda item: (
                item.capture_time is None,
                item.capture_time or datetime.min.replace(tzinfo=timezone.utc),
                item.name.casefold(),
                item.uid,
            ),
        )
        seen: set[str] = set()
        unique: list[PhotoRecord] = []
        duplicates: list[PhotoRecord] = []
        for record in ordered:
            fingerprint = sanitize_name(record.name).casefold()
            if fingerprint in seen:
                duplicates.append(record)
            else:
                seen.add(fingerprint)
                unique.append(record)
        size = max(1, int(max_items))
        for index in range(0, len(unique), size):
            batches.append(unique[index : index + size])
        for record in duplicates:
            batches.append([record])
    return batches


def _directory_size(directory: Path) -> int:
    total = 0
    try:
        for entry in directory.iterdir():
            try:
                if entry.is_file():
                    total += entry.stat().st_size
            except OSError:
                continue
    except OSError:
        return 0
    return total


def _unique_path(path: Path) -> Path:
    stem = path.stem
    suffix = path.suffix
    counter = 2
    while True:
        candidate = path.with_name(f"{stem} ({counter}){suffix}")
        if not candidate.exists():
            return candidate
        counter += 1


class Downloader:
    """Führt den Downloadplan aus und schreibt nur verifizierte Dateien ins Ziel."""

    def __init__(
        self,
        db: Database,
        cli: ProtonDriveCLI,
        target: Path,
        config: Config,
        *,
        stop_event,  # threading.Event
        progress: ProgressCallback | None = None,
    ) -> None:
        self.db = db
        self.cli = cli
        self.target = target
        self.config = config
        self.stop_event = stop_event
        self.progress = progress

        self._done_items = 0
        self._done_bytes = 0
        self._total_items = 0
        self._last_emit = 0.0
        self._run_id = 0
        self._last_failed: dict[str, str] = {}
        self.warnings: list[str] = []

    # ------------------------------------------------------------------ Lauf
    def run(self, plan: Plan, run_id: int) -> RunStats:
        self._run_id = run_id
        self._total_items = plan.pending_count
        self._done_items = 0
        self._done_bytes = 0

        cleanup_staging(self.target)
        run_staging = staging_root(self.target) / f"run-{run_id}"
        run_staging.mkdir(parents=True, exist_ok=True)
        stats = RunStats()

        try:
            for batch in plan_batches(plan.pending, self.config.batch_size):
                self._check_stop()
                self._download_batch(batch, run_id, run_staging, stats)
                stats.batches += 1
            for companion in plan.companions:
                self._check_stop()
                self._download_companion(companion, run_id, run_staging, stats)
        finally:
            shutil.rmtree(run_staging, ignore_errors=True)

        self._emit_progress("fertig")
        return stats

    def _check_stop(self) -> None:
        if self.stop_event is not None and self.stop_event.is_set():
            raise SyncInterrupted()

    # --------------------------------------------------------------- Batches
    def _download_batch(
        self,
        records: list[PhotoRecord],
        run_id: int,
        run_staging: Path,
        stats: RunStats,
    ) -> int:
        month = records[0].month
        expected_bytes = sum(max(0, record.size) for record in records)
        for record in records:
            self.db.upsert_pending(
                record.uid,
                record.name,
                record.size,
                record.capture_time,
                kind="photo",
                sha1=record.sha1,
            )
        batch_id = self.db.create_batch(run_id, month, "photo", [r.uid for r in records], expected_bytes)
        staging = run_staging / f"batch-{batch_id}"
        staging.mkdir(parents=True, exist_ok=True)
        logger.info("Lade %d Fotos aus %s", len(records), month)

        last_size = [0]
        last_change = [time.monotonic()]

        def on_tick() -> bool:
            if self.stop_event is not None and self.stop_event.is_set():
                return True
            now = time.monotonic()
            current = _directory_size(staging)
            if current > last_size[0]:
                last_size[0] = current
                last_change[0] = now
                self._emit_progress("download")
            if now - last_change[0] > STALL_TIMEOUT:
                logger.warning("Download reagiert seit %d Sekunden nicht mehr – Batch wird abgebrochen", STALL_TIMEOUT)
                return True
            return False

        result = self.cli.download(
            [record.uid for record in records],
            staging,
            on_line=self._on_cli_line,
            on_tick=on_tick,
            stop_event=self.stop_event,
        )
        self._handle_process_result(result, staging, batch_id, records, run_id, stats)
        return batch_id

    def _handle_process_result(
        self,
        result: DownloadResult,
        staging: Path,
        batch_id: int,
        records: list[PhotoRecord],
        run_id: int,
        stats: RunStats,
    ) -> None:
        if result.interrupted:
            if self.stop_event is not None and self.stop_event.is_set():
                raise SyncInterrupted()
            shutil.rmtree(staging, ignore_errors=True)
            self.db.set_batch_status(batch_id, "failed")
            raise DownloadFailure("Der Download hängt und wurde abgebrochen.")

        if result.summary is None:
            self.db.set_batch_status(batch_id, "failed")
            message = (result.stderr or result.stdout or "Unbekannter CLI-Fehler").strip()
            raise DownloadFailure(f"CLI-Fehler (Code {result.exit_code}): {message[:500]}")

        if result.exit_code != 0 and result.summary.failed_items == 0:
            self.db.set_batch_status(batch_id, "failed")
            message = (result.stderr or result.stdout or "Unbekannter CLI-Fehler").strip()
            raise DownloadFailure(f"CLI-Fehler (Code {result.exit_code}): {message[:500]}")

        promoted, failed_uids = self._verify_and_promote(records, staging)
        failed_set = set(failed_uids)
        stats.downloaded += promoted
        stats.downloaded_bytes += sum(
            max(0, record.size) for record in records if record.uid not in failed_set
        )
        stats.failed += len(failed_uids)
        stats.failed_uids.extend(failed_uids)
        for uid in failed_uids:
            self.db.record_failure(run_id, uid, "download", self._last_failed.get(uid, "Unbekannter Fehler"))
        self.db.set_batch_status(batch_id, "done" if not failed_uids else "failed")
        shutil.rmtree(staging, ignore_errors=True)

        expected = len(records)
        if result.summary.transferred_items + result.summary.failed_items < expected:
            self.warnings.append(
                f"{expected - result.summary.transferred_items - result.summary.failed_items} Fotos "
                "wurden von der CLI stillschweigend übersprungen."
            )

        if result.summary.skipped_items:
            self.warnings.append(
                f"Die CLI hat {result.summary.skipped_items} Dateien übersprungen – bitte Log prüfen."
            )

    # ------------------------------------------------------- Mapping/Ablage
    def _verify_and_promote(self, records: Sequence[PhotoRecord], staging: Path) -> tuple[int, list[str]]:
        self._last_failed = {}
        files = [entry for entry in staging.iterdir() if entry.is_file()]
        remaining = list(files)
        mapping: dict[str, Path] = {}

        for record in records:
            candidates = {sanitize_name(record.name).casefold(), record.name.casefold()}
            match = next((path for path in remaining if path.name.casefold() in candidates), None)
            if match is not None:
                mapping[record.uid] = match
                remaining.remove(match)

        unmatched = [record for record in records if record.uid not in mapping]
        for candidate_record in list(unmatched):
            if candidate_record.size <= 0:
                continue
            same_size = [item for item in unmatched if item.size == candidate_record.size]
            candidates = [path for path in remaining if self._safe_size(path) == candidate_record.size]
            if len(candidates) == 1 and len(same_size) == 1:
                mapping[candidate_record.uid] = candidates[0]
                remaining.remove(candidates[0])
                unmatched.remove(candidate_record)

        promoted = 0
        failed_uids: list[str] = []
        for record in records:
            staged = mapping.get(record.uid)
            if staged is None:
                self._fail(record.uid, "Datei fehlt nach dem Download")
                failed_uids.append(record.uid)
                continue
            if self._promote(record, staged):
                promoted += 1
                self._done_items += 1
                self._done_bytes += max(0, record.size)
                self._emit_progress("download", force=True)
            else:
                failed_uids.append(record.uid)

        for path in remaining:
            logger.warning("Nicht zuzuordnende Datei im Staging entfernt: %s", path.name)
            try:
                path.unlink()
            except OSError:
                pass
        return promoted, failed_uids

    @staticmethod
    def _safe_size(path: Path) -> int:
        try:
            return path.stat().st_size
        except OSError:
            return -1

    def _destination(self, month: str, filename: str, staged: Path, uid: str) -> Path:
        directory = self.target.joinpath(*month_path_parts(month))
        directory.mkdir(parents=True, exist_ok=True)
        candidate = directory / filename
        if candidate.exists():
            relpath = candidate.relative_to(self.target).as_posix()
            existing = self.db.photo_at_relpath(relpath)
            if existing is None:
                # Datei ohne DB-Eintrag: vermutlich eine Übernahme, die vor dem
                # DB-Commit abgebrochen wurde. Nur bei identischer Größe übernehmen,
                # sonst als fremde Datei behandeln und einen neuen Namen wählen.
                try:
                    if candidate.stat().st_size == staged.stat().st_size:
                        logger.info("Übernehme vorhandene Datei ohne DB-Eintrag: %s", relpath)
                        return candidate
                except OSError:
                    pass
                candidate = _unique_path(candidate)
            elif existing["uid"] == uid:
                return candidate
            else:
                candidate = _unique_path(candidate)
        return candidate

    def _promote(self, record: PhotoRecord, staged: Path) -> bool:
        try:
            actual = staged.stat().st_size
        except OSError as exc:
            self._fail(record.uid, f"Datei nicht lesbar: {exc}")
            return False
        if record.size > 0 and actual != record.size:
            self._fail(record.uid, f"Größe weicht ab ({actual} statt {record.size} Bytes)")
            try:
                staged.unlink()
            except OSError:
                pass
            return False
        destination = self._destination(record.month, staged.name, staged, record.uid)
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staged, destination)
        except OSError as exc:
            self._fail(record.uid, f"Datei konnte nicht abgelegt werden: {exc}")
            return False
        relpath = destination.relative_to(self.target).as_posix()
        self.db.mark_present(record.uid, relpath, size=actual, sha1=record.sha1)
        logger.debug("Abgelegt: %s", relpath)
        return True

    # ---------------------------------------------------------- Live-Videos
    def _download_companion(
        self, companion: CompanionRef, run_id: int, run_staging: Path, stats: RunStats
    ) -> None:
        self.db.upsert_pending(
            companion.uid,
            "",
            0,
            None,
            kind="live_video",
            parent_uid=companion.parent_uid,
        )
        batch_id = self.db.create_batch(run_id, companion.month, "live_video", [companion.uid], 0)
        staging = run_staging / f"live-{batch_id}"
        staging.mkdir(parents=True, exist_ok=True)
        logger.info("Lade Live-Photo-Video %s", companion.uid[:12])

        last_size = [0]
        last_change = [time.monotonic()]

        def on_tick() -> bool:
            if self.stop_event is not None and self.stop_event.is_set():
                return True
            now = time.monotonic()
            current = _directory_size(staging)
            if current > last_size[0]:
                last_size[0] = current
                last_change[0] = now
            if now - last_change[0] > STALL_TIMEOUT:
                logger.warning("Live-Photo-Video reagiert nicht mehr – breche ab")
                return True
            return False

        result = self.cli.download(
            [companion.uid],
            staging,
            on_line=self._on_cli_line,
            on_tick=on_tick,
            stop_event=self.stop_event,
        )
        if result.interrupted:
            if self.stop_event is not None and self.stop_event.is_set():
                raise SyncInterrupted()
            self.db.set_batch_status(batch_id, "failed")
            raise DownloadFailure("Download des Live-Photo-Videos wurde abgebrochen.")

        files = [entry for entry in staging.iterdir() if entry.is_file()]
        if result.exit_code != 0 or len(files) != 1:
            message = (result.stderr or "Live-Photo-Video konnte nicht geladen werden").strip()
            self._fail(companion.uid, message[:500])
            stats.failed += 1
            self.db.set_batch_status(batch_id, "failed")
            shutil.rmtree(staging, ignore_errors=True)
            return

        staged = files[0]
        try:
            size = staged.stat().st_size
        except OSError:
            size = 0
        destination = self._destination(companion.month, staged.name, staged, companion.uid)
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staged, destination)
        except OSError as exc:
            self._fail(companion.uid, f"Live-Video konnte nicht abgelegt werden: {exc}")
            stats.failed += 1
            self.db.set_batch_status(batch_id, "failed")
            shutil.rmtree(staging, ignore_errors=True)
            return

        relpath = destination.relative_to(self.target).as_posix()
        self.db.mark_present(companion.uid, relpath, size=size, sha1=None, name=staged.name)
        self.db.set_batch_status(batch_id, "done")
        stats.downloaded += 1
        stats.downloaded_bytes += size
        self._done_items += 1
        self._done_bytes += size
        self._emit_progress("live_video", force=True)
        shutil.rmtree(staging, ignore_errors=True)

    # ---------------------------------------------------------------- Fehler
    def _fail(self, uid: str, message: str) -> None:
        self._last_failed[uid] = message
        self.db.mark_failed(uid, message)
        logger.warning("Fehlgeschlagen (%s): %s", uid[:12], message)

    # -------------------------------------------------------------- Fortschritt
    def _emit_progress(self, phase: str, *, force: bool = False) -> None:
        if self.progress is None:
            return
        now = time.monotonic()
        if not force and now - self._last_emit < PROGRESS_INTERVAL:
            return
        self._last_emit = now
        try:
            self.progress(self._done_items, self._total_items, self._done_bytes, phase)
        except Exception:  # pragma: no cover
            logger.debug("Fortschritts-Callback warf eine Ausnahme", exc_info=True)

    def _on_cli_line(self, line: str, is_stderr: bool) -> None:
        text = line.strip()
        if not text:
            return
        if is_stderr:
            logger.info("CLI: %s", text)
        else:
            logger.debug("CLI: %s", text)


def is_partial_name(name: str) -> bool:
    """Hilfsfunktion für Aufräumarbeiten: typische Teil-Dateinamen."""
    lowered = name.lower()
    return lowered.endswith((".part", ".tmp", ".crdownload", ".download")) or lowered.startswith(".tmp-")
