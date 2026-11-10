"""Konfiguration (``config.json``) inklusive Pfaden und Migration."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .util import add_hours, from_iso, to_iso, utcnow

APP_NAME = "ProtonPhotosMirror"
CONFIG_SCHEMA_VERSION = 1

INTERVAL_LABELS: dict[str, str] = {
    "30m": "Alle 30 Minuten",
    "1h": "Stündlich",
    "6h": "Alle 6 Stunden",
    "24h": "Täglich",
    "on_connect": "Bei Laufwerksanschluss",
}
INTERVAL_SECONDS: dict[str, int] = {
    "30m": 30 * 60,
    "1h": 60 * 60,
    "6h": 6 * 60 * 60,
    "24h": 24 * 60 * 60,
}
DEFAULT_INTERVAL = "6h"
APPEARANCE_MODES = ("system", "dark", "light")
PAUSE_CHOICES = (1, 2, 4, 8, 12, 24, 48)


def _base_dir() -> Path:
    override = os.environ.get("PPM_APPDATA")
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        root = os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming")
        return Path(root) / APP_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    root = os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")
    return Path(root) / "proton-photos-mirror"


def app_data_dir() -> Path:
    directory = _base_dir()
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def default_config_path() -> Path:
    return app_data_dir() / "config.json"


def default_db_path() -> Path:
    return app_data_dir() / "sync_history.db"


def local_log_dir() -> Path:
    directory = app_data_dir() / "logs"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


@dataclass
class Config:
    """Alle Benutzereinstellungen. Wird atomar als JSON gespeichert."""

    schema_version: int = CONFIG_SCHEMA_VERSION
    cli_path: str = ""
    target_dir: str = ""
    auto_enabled: bool = False
    interval: str = DEFAULT_INTERVAL
    pause_until: datetime | None = None
    minimize_to_tray: bool = True
    autostart: bool = False
    include_videos: bool = True
    include_live_videos: bool = True
    include_shared: bool = False
    free_space_reserve_gb: float = 2.0
    trash_confirm_count: int = 20
    trash_confirm_percent: float = 5.0
    integrity_monthly: bool = False
    appearance: str = "system"
    log_level: str = "INFO"
    batch_size: int = 100

    # ---------------------------------------------------------------- Serde
    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["pause_until"] = to_iso(self.pause_until)
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Config":
        known = {f.name for f in fields(cls)}
        data = {key: value for key, value in raw.items() if key in known}
        if "pause_until" in data:
            data["pause_until"] = from_iso(data["pause_until"]) if isinstance(data["pause_until"], str) else None
        return cls(**data)

    def copy(self) -> "Config":
        return Config.from_dict(self.to_dict())

    # ---------------------------------------------------------------- Pfade
    @classmethod
    def load(cls, path: Path | str | None = None) -> "Config":
        config_path = Path(path) if path else default_config_path()
        if not config_path.exists():
            return cls()
        try:
            raw = json.loads(config_path.read_text(encoding="utf-8-sig"))
            if not isinstance(raw, dict):
                raise ValueError("config.json enthält kein Objekt")
        except (OSError, ValueError):
            backup = config_path.with_suffix(f".corrupt-{utcnow():%Y%m%d-%H%M%S}.json")
            try:
                config_path.replace(backup)
            except OSError:
                pass
            return cls()
        config = cls.from_dict(raw)
        config.validate()
        return config

    def save(self, path: Path | str | None = None) -> Path:
        self.validate()
        config_path = Path(path) if path else default_config_path()
        config_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = config_path.with_suffix(".json.tmp")
        payload = json.dumps(self.to_dict(), indent=2, ensure_ascii=False) + "\n"
        temporary.write_text(payload, encoding="utf-8")
        os.replace(temporary, config_path)
        return config_path

    # ------------------------------------------------------------ Validierung
    def validate(self) -> "Config":
        """Korrigiert unplausible Werte, statt später zu überraschen."""
        if self.interval not in INTERVAL_LABELS:
            self.interval = DEFAULT_INTERVAL
        if self.appearance not in APPEARANCE_MODES:
            self.appearance = "system"
        if self.log_level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
            self.log_level = "INFO"
        self.free_space_reserve_gb = max(0.0, float(self.free_space_reserve_gb))
        self.trash_confirm_count = max(0, int(self.trash_confirm_count))
        self.trash_confirm_percent = max(0.0, min(100.0, float(self.trash_confirm_percent)))
        self.batch_size = max(1, min(500, int(self.batch_size)))
        self.cli_path = str(self.cli_path or "").strip().strip('"')
        self.target_dir = str(self.target_dir or "").strip().strip('"')
        if self.pause_until is not None and self.pause_until.tzinfo is None:
            self.pause_until = self.pause_until.replace(tzinfo=utcnow().tzinfo)
        return self

    # ------------------------------------------------------------- Zeitplan
    def next_interval_seconds(self) -> int | None:
        return INTERVAL_SECONDS.get(self.interval)

    def is_paused(self, now: datetime | None = None) -> bool:
        if self.pause_until is None:
            return False
        moment = now or utcnow()
        if self.pause_until <= moment:
            return False
        return True

    def pause_for(self, hours: float, now: datetime | None = None) -> None:
        self.pause_until = add_hours(now or utcnow(), hours)

    def pause_until_tomorrow(self, now: datetime | None = None) -> None:
        moment = (now or utcnow()).astimezone()
        tomorrow = (moment + timedelta(days=1)).replace(hour=7, minute=0, second=0, microsecond=0)
        self.pause_until = tomorrow.astimezone(moment.tzinfo)

    def clear_pause(self) -> None:
        self.pause_until = None

    # ---------------------------------------------------------------- Status
    @property
    def configured(self) -> bool:
        return bool(self.cli_path) and bool(self.target_dir)

    def summary(self) -> str:
        target = self.target_dir or "kein Zielordner"
        cli = self.cli_path or "keine CLI"
        return f"CLI: {cli} · Ziel: {target} · Intervall: {INTERVAL_LABELS.get(self.interval, self.interval)}"
