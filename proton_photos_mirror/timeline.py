"""Parsen der ``photo timeline -d --json``-Antwort und Namensregeln."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .util import from_iso

# PhotoTag-Werte der Proton-SDK (siehe client/js/src/interface/photos.ts)
TAG_FAVORITES = 0
TAG_SCREENSHOTS = 1
TAG_VIDEOS = 2
TAG_LIVE_PHOTOS = 3
TAG_MOTION_PHOTOS = 4
TAG_SELFIES = 5
TAG_PORTRAITS = 6
TAG_BURSTS = 7
TAG_PANORAMAS = 8
TAG_RAW = 9

UNDATED = "undated"

_INVALID_CHARS = re.compile(r'[\x00-\x1f\x7f<>:"|?*\\/]')
_TRAILING = re.compile(r"[. ]+$")
_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{index}" for index in range(1, 10)),
    *(f"LPT{index}" for index in range(1, 10)),
}


@dataclass(frozen=True)
class PhotoRecord:
    """Ein Foto (oder Video) aus der Timeline."""

    uid: str
    name: str
    size: int
    sha1: str | None = None
    capture_time: datetime | None = None
    related_uids: tuple[str, ...] = ()
    tags: tuple[int, ...] = ()
    albums: tuple[tuple[str, datetime | None], ...] = ()
    media_type: str | None = None

    @property
    def kind(self) -> str:
        return "photo"

    @property
    def is_video(self) -> bool:
        if TAG_VIDEOS in self.tags:
            return True
        return bool(self.media_type and self.media_type.lower().startswith("video/"))

    @property
    def is_live_photo(self) -> bool:
        return TAG_LIVE_PHOTOS in self.tags or TAG_MOTION_PHOTOS in self.tags

    @property
    def month(self) -> str:
        return month_key(self.capture_time)


@dataclass(frozen=True)
class CompanionRef:
    """Video-Hälfte einer Live-Photo (Name/Größe vorab unbekannt)."""

    uid: str
    parent_uid: str
    month: str


def _unwrap(value: Any) -> Any:
    """Entpackt ``{ok, value}``-Result-Objekte der SDK."""
    if isinstance(value, dict) and "ok" in value:
        return value.get("value") if value.get("ok") else None
    return value


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def month_key(moment: datetime | None) -> str:
    """UTC-Monatsschlüssel ``YYYY-MM``; ohne Aufnahmezeit ``undated``."""
    if moment is None:
        return UNDATED
    return moment.astimezone(timezone.utc).strftime("%Y-%m")


def month_path_parts(month: str) -> tuple[str, ...]:
    if month == UNDATED:
        return (UNDATED,)
    year, _, month_number = month.partition("-")
    if not year or not month_number:
        return (UNDATED,)
    return (year, month_number)


def sanitize_name(name: str) -> str:
    """Bildet die lokal sicheren Dateinamen der CLI nach (Windows-Regeln)."""
    cleaned = _INVALID_CHARS.sub("_", name or "")
    cleaned = _TRAILING.sub(lambda match: "_" * len(match.group(0)), cleaned)
    if not cleaned:
        cleaned = "_"
    stem = cleaned.split(".", 1)[0].upper()
    if stem in _RESERVED:
        cleaned = "_" + cleaned
    return cleaned


def parse_timeline(raw: list[dict]) -> list[PhotoRecord]:
    """Wandelt die JSON-Antwort in :class:`PhotoRecord`-Objekte um."""
    records: list[PhotoRecord] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("uid") or "").strip()
        if not uid or uid in seen:
            continue
        seen.add(uid)
        name = _unwrap(item.get("name"))
        name = str(name) if name else uid
        revision = item.get("activeRevision") or {}
        if not isinstance(revision, dict):
            revision = {}
        size = _as_int(revision.get("claimedSize"))
        if size <= 0:
            size = _as_int(item.get("totalStorageSize"))
        digests = revision.get("claimedDigests") or {}
        sha1 = digests.get("sha1") if isinstance(digests, dict) else None
        photo = item.get("photo") or {}
        if not isinstance(photo, dict):
            photo = {}
        capture = from_iso(photo.get("captureTime")) or from_iso(item.get("creationTime"))
        related = tuple(str(value) for value in (photo.get("relatedPhotoNodeUids") or []) if value)
        tags_raw = photo.get("tags") or []
        tags = tuple(int(tag) for tag in tags_raw if isinstance(tag, (int, float)))
        albums_raw = photo.get("albums") or []
        albums: list[tuple[str, datetime | None]] = []
        for album in albums_raw:
            if not isinstance(album, dict):
                continue
            album_uid = str(album.get("nodeUid") or "").strip()
            if album_uid:
                albums.append((album_uid, from_iso(album.get("additionTime"))))
        media_type = item.get("mediaType")
        records.append(
            PhotoRecord(
                uid=uid,
                name=name,
                size=size,
                sha1=sha1 if isinstance(sha1, str) else None,
                capture_time=capture,
                related_uids=related,
                tags=tags,
                albums=tuple(albums),
                media_type=media_type if isinstance(media_type, str) else None,
            )
        )
    return records


def album_links(records: list[PhotoRecord]) -> list[tuple[str, str, str | None]]:
    """(photo_uid, album_uid, added_at)-Tripel für die Datenbank."""
    from .util import to_iso

    links: list[tuple[str, str, str | None]] = []
    for record in records:
        for album_uid, added in record.albums:
            links.append((record.uid, album_uid, to_iso(added)))
    return links
