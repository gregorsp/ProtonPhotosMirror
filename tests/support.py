"""Gemeinsame Test-Helfer."""

from __future__ import annotations

import json
from pathlib import Path

FAKE_CLI = Path(__file__).resolve().parent / "fake_cli.py"


def write_state(state: Path, name: str, payload) -> None:
    (state / name).write_text(json.dumps(payload), encoding="utf-8")


def photo_entity(
    uid: str,
    name: str,
    size: int,
    *,
    capture: str = "2024-05-12T10:30:00.000Z",
    sha1: str | None = None,
    related: list[str] | None = None,
    tags: list[int] | None = None,
    media_type: str = "image/jpeg",
) -> dict:
    digests = {"sha1": sha1} if sha1 else {}
    return {
        "uid": uid,
        "name": {"ok": True, "value": name},
        "activeRevision": {"claimedSize": size, "claimedDigests": digests},
        "photo": {
            "captureTime": capture,
            "relatedPhotoNodeUids": related or [],
            "tags": tags or [],
            "albums": [],
        },
        "mediaType": media_type,
    }
