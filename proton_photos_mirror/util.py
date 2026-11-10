"""Kleine, abhängigkeitsfreie Hilfsfunktionen."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone


def utcnow() -> datetime:
    """Aktueller Zeitpunkt als timezone-aware UTC-Datetime."""
    return datetime.now(timezone.utc)


def to_iso(value: datetime | None) -> str | None:
    """Datetime als ISO-8601-String in UTC (mit ``Z``)."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def from_iso(text: str | None) -> datetime | None:
    """ISO-8601-String tolerant parsen (naiv = UTC)."""
    if not text:
        return None
    try:
        value = text.strip()
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def human_bytes(number: float | int | None) -> str:
    """Menschlich lesbare Byte-Größe, deutsch formatiert."""
    if number is None:
        return "–"
    value = float(number)
    sign = "-" if value < 0 else ""
    value = abs(value)
    if value < 1024:
        return f"{sign}{int(value)} B"
    for unit in ("KB", "MB", "GB", "TB", "PB"):
        value /= 1024.0
        if value < 1024 or unit == "PB":
            return f"{sign}{value:.1f} {unit}".replace(".", ",")
    return f"{sign}{value:.1f} PB"


def human_duration(seconds: float | None) -> str:
    """Dauer als ``1 h 03 min`` / ``12 min 04 s`` / ``42 s``."""
    if seconds is None or seconds < 0:
        return "–"
    total = int(round(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours} h {minutes:02d} min"
    if minutes:
        return f"{minutes} min {secs:02d} s"
    return f"{secs} s"


def human_timestamp(value: datetime | None) -> str:
    """Lokale, lesbare Zeitangabe; UTC-Datetimes werden umgerechnet."""
    if value is None:
        return "–"
    if value.tzinfo is not None:
        value = value.astimezone()
    return value.strftime("%d.%m.%Y %H:%M")


def plural(count: int, singular: str, plural_form: str | None = None) -> str:
    """Einfache deutsche Pluralisierung."""
    if count == 1:
        return singular
    return plural_form or (singular + "en")


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def safe_relative(path_value: str) -> str:
    """Normalisiert einen relativen Pfad auf POSIX-Schreibweise."""
    return path_value.replace("\\", "/").strip("/")


def months_between(start: datetime, end: datetime) -> int:
    """Anzahl Kalendermonate zwischen zwei Zeitpunkten (>= 0)."""
    if end <= start:
        return 0
    months = (end.year - start.year) * 12 + (end.month - start.month)
    if end.day < start.day:
        months -= 1
    return max(0, months)


def add_hours(base: datetime, hours: float) -> datetime:
    return base + timedelta(hours=hours)
