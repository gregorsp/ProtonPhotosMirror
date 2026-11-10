"""Integritätsprüfung der lokalen Sammlung (Größe und SHA-1)."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .db import Database
from .logging_setup import get_logger

logger = get_logger("verify")

CHUNK = 1024 * 1024


@dataclass
class VerificationReport:
    checked: int = 0
    missing: list[str] = field(default_factory=list)
    size_mismatch: list[str] = field(default_factory=list)
    hash_mismatch: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def problems(self) -> int:
        return len(self.missing) + len(self.size_mismatch) + len(self.hash_mismatch)

    def summary(self) -> str:
        return (
            f"{self.checked} Dateien geprüft · {len(self.missing)} fehlen · "
            f"{len(self.size_mismatch)} Größenfehler · {len(self.hash_mismatch)} Hash-Fehler"
        )


def sha1_of(path: Path) -> str:
    digest = hashlib.sha1()
    with path.open("rb") as handle:
        while True:
            block = handle.read(CHUNK)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def verify_sizes(db: Database, target: Path) -> VerificationReport:
    """Prüft, ob jede als vorhanden markierte Datei existiert und passt."""
    report = VerificationReport()
    for row in db.present_map().values():
        report.checked += 1
        relpath = row["local_relpath"]
        if not relpath:
            report.missing.append(row["uid"])
            db.mark_pending(row["uid"], "Kein lokaler Pfad hinterlegt")
            continue
        path = target / relpath
        try:
            if not path.is_file():
                report.missing.append(row["uid"])
                db.mark_pending(row["uid"], "Datei fehlt auf der Festplatte")
                continue
            expected = int(row["size"] or 0)
            if expected > 0 and path.stat().st_size != expected:
                report.size_mismatch.append(row["uid"])
                db.mark_pending(row["uid"], "Dateigröße weicht ab")
        except OSError as exc:
            report.errors.append(f"{relpath}: {exc}")
    logger.info("Größenprüfung: %s", report.summary())
    return report


def verify_hashes(
    db: Database,
    target: Path,
    progress: Callable[[int, int], None] | None = None,
) -> VerificationReport:
    """Berechnet SHA-1 für alle Fotos mit bekanntem Cloud-Hash."""
    report = VerificationReport()
    rows = [row for row in db.present_map().values() if row["sha1"]]
    total = len(rows)
    for index, row in enumerate(rows, start=1):
        report.checked += 1
        relpath = row["local_relpath"]
        path = target / relpath if relpath else None
        try:
            if path is None or not path.is_file():
                report.missing.append(row["uid"])
                db.mark_pending(row["uid"], "Datei fehlt bei der Hash-Prüfung")
                continue
            actual = sha1_of(path)
            if actual.lower() != str(row["sha1"]).lower():
                report.hash_mismatch.append(row["uid"])
                db.mark_pending(row["uid"], "SHA-1 stimmt nicht mit der Cloud überein")
            if path.stat().st_size != int(row["size"] or 0):
                report.size_mismatch.append(row["uid"])
        except OSError as exc:
            report.errors.append(f"{relpath}: {exc}")
        if progress is not None and (index % 50 == 0 or index == total):
            progress(index, total)
    logger.info("Hash-Prüfung: %s", report.summary())
    return report
