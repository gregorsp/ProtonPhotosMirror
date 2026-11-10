"""Lokaler Papierkorb: verschwundene Fotos werden verschoben, nie gelöscht."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .config import Config
from .db import Database
from .logging_setup import get_logger
from .planner import TrashedPhoto
from .util import utcnow

logger = get_logger("trash")

TRASH_DIRNAME = "_gelöscht"


@dataclass
class TrashResult:
    moved: int = 0
    missing: int = 0
    failed: int = 0

    @property
    def handled(self) -> int:
        return self.moved + self.missing + self.failed


def confirmation_needed(count: int, total_present: int, config: Config) -> bool:
    """Große Löschwellen brauchen eine bewusste Bestätigung."""
    if count <= 0:
        return False
    if config.trash_confirm_count and count > config.trash_confirm_count:
        return True
    if total_present > 0 and config.trash_confirm_percent > 0:
        share = count / total_present * 100.0
        if share > config.trash_confirm_percent:
            return True
    return False


def _unique_path(path: Path) -> Path:
    counter = 2
    stem, suffix = path.stem, path.suffix
    while True:
        candidate = path.with_name(f"{stem} ({counter}){suffix}")
        if not candidate.exists():
            return candidate
        counter += 1


def move_to_trash(
    photos: list[TrashedPhoto],
    target: Path,
    db: Database,
    when: datetime | None = None,
) -> TrashResult:
    """Verschiebt Dateien nach ``_gelöscht/<Datum>/<relativer Pfad>``."""
    stamp = (when or utcnow()).astimezone().strftime("%Y-%m-%d")
    base = target / TRASH_DIRNAME / stamp
    result = TrashResult()
    for photo in photos:
        source = target / photo.relpath
        destination = base / photo.relpath
        try:
            if not source.exists():
                db.mark_trashed(photo.uid, None)
                result.missing += 1
                logger.info("War bereits verschwunden: %s", photo.relpath)
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                destination = _unique_path(destination)
            os.replace(source, destination)
            relpath = destination.relative_to(target).as_posix()
            db.mark_trashed(photo.uid, relpath)
            result.moved += 1
            logger.info("In Papierkorb verschoben: %s", relpath)
        except OSError as exc:
            result.failed += 1
            logger.warning("Konnte %s nicht verschieben: %s", photo.relpath, exc)
    return result
