"""Prüfungen rund um das Ziellaufwerk (eingebunden, beschreibbar, frei)."""

from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

STAGING_DIRNAME = ".proton-mirror"


@dataclass(frozen=True)
class TargetStatus:
    path: Path
    exists: bool = False
    is_dir: bool = False
    writable: bool = False
    free_bytes: int | None = None
    total_bytes: int | None = None
    error: str | None = None

    @property
    def ready(self) -> bool:
        return self.exists and self.is_dir and self.writable

    def free_gb(self) -> float | None:
        if self.free_bytes is None:
            return None
        return self.free_bytes / (1024**3)


def inspect_target(path_value: str | os.PathLike[str] | None) -> TargetStatus:
    """Prüft Existenz, Beschreibbarkeit und freien Platz – ohne zu werfen."""
    if not path_value:
        return TargetStatus(path=Path("."), error="Kein Zielordner gewählt")
    path = Path(path_value).expanduser()
    try:
        if not path.exists():
            return TargetStatus(path=path, error="Ziellaufwerk ist nicht verbunden")
        if not path.is_dir():
            return TargetStatus(path=path, exists=True, error="Ziel ist kein Ordner")
    except OSError as exc:
        return TargetStatus(path=path, error=f"Ziel nicht erreichbar: {exc}")

    writable = _probe_writable(path)
    free_bytes: int | None = None
    total_bytes: int | None = None
    try:
        usage = shutil.disk_usage(str(path))
        free_bytes = int(usage.free)
        total_bytes = int(usage.total)
    except OSError as exc:
        return TargetStatus(
            path=path,
            exists=True,
            is_dir=True,
            writable=writable,
            error=f"Speicherplatz nicht lesbar: {exc}",
        )

    error = None if writable else "Zielordner ist nicht beschreibbar"
    return TargetStatus(
        path=path,
        exists=True,
        is_dir=True,
        writable=writable,
        free_bytes=free_bytes,
        total_bytes=total_bytes,
        error=error,
    )


def _probe_writable(directory: Path) -> bool:
    try:
        probe_dir = directory / STAGING_DIRNAME
        probe_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=probe_dir, prefix=".write-test-", delete=True):
            pass
        return True
    except OSError:
        return False


def staging_root(target: Path) -> Path:
    return target / STAGING_DIRNAME / "staging"


def ensure_staging(target: Path) -> Path:
    root = staging_root(target)
    root.mkdir(parents=True, exist_ok=True)
    return root


def cleanup_staging(target: Path) -> int:
    """Entfernt Staging-Reste abgebrochener Läufe; gibt die Anzahl zurück."""
    root = staging_root(target)
    if not root.exists():
        return 0
    removed = 0
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0
    for entry in entries:
        try:
            if entry.is_dir():
                shutil.rmtree(entry)
            else:
                entry.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def space_check(free_bytes: int | None, needed_bytes: int, reserve_gb: float) -> tuple[bool, str]:
    """Prüft, ob der Platz für den geplanten Lauf plus Reserve reicht."""
    if free_bytes is None:
        return True, "Speicherplatz unbekannt"
    reserve = int(max(0.0, reserve_gb) * (1024**3))
    required = int(needed_bytes) + reserve
    if free_bytes >= required:
        return True, ""
    free_gb = free_bytes / (1024**3)
    required_gb = required / (1024**3)
    return (
        False,
        f"Nicht genug Speicherplatz: {free_gb:.1f} GB frei, benötigt werden {required_gb:.1f} GB "
        f"(inkl. {reserve_gb:.1f} GB Reserve).",
    )
