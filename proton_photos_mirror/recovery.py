"""Wiederaufbau des Index, wenn ``sync_history.db`` verloren gegangen ist."""

from __future__ import annotations

from pathlib import Path

from .db import Database
from .logging_setup import get_logger
from .timeline import PhotoRecord, month_path_parts, sanitize_name

logger = get_logger("recovery")


def rebuild_index(db: Database, target: Path, records: list[PhotoRecord]) -> int:
    """Ordnet vorhandene Dateien heuristisch per Name, Größe und Monat zu.

    Es wird nichts verschoben und nichts überschrieben: Nur wenn eine Datei am
    erwarteten Ort liegt und exakt die Cloud-Größe hat, gilt sie als vorhanden.
    """
    matched = 0
    for record in records:
        if record.size <= 0:
            continue
        directory = target.joinpath(*month_path_parts(record.month))
        if not directory.is_dir():
            continue
        candidate = directory / sanitize_name(record.name)
        try:
            if not candidate.is_file():
                continue
            if candidate.stat().st_size != record.size:
                continue
            relpath = candidate.relative_to(target).as_posix()
            if db.photo_at_relpath(relpath) is not None:
                continue
            db.add_present_from_scan(
                record.uid, record.name, record.size, record.capture_time, relpath
            )
            matched += 1
        except OSError:
            continue
    if matched:
        logger.info("Index aus der Festplatte rekonstruiert: %d Fotos", matched)
    return matched
