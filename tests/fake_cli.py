#!/usr/bin/env python3
"""Fake-CLI für Tests: simuliert die offizielle proton-drive CLI.

Steuerung über eine JSON-Datei im Verzeichnis ``FAKE_CLI_STATE``:

* ``timeline.json``      – Liste von Node-Entities (Antwort auf ``photo timeline -d --json``)
* ``behavior.json``      – Schalter: logged_in, timeline_fail, fail_uids, delay,
                           kill_mid, version, virtual_photos
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path


def _state_dir() -> Path:
    return Path(os.environ["FAKE_CLI_STATE"])


def _load(name: str, default):
    path = _state_dir() / name
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return default


def _name_of(entity: dict, fallback: str) -> str:
    value = entity.get("name")
    if isinstance(value, dict):
        return str(value.get("value") or fallback)
    return str(value or fallback)


def _size_of(entity: dict) -> int:
    revision = entity.get("activeRevision") or {}
    try:
        return int(revision.get("claimedSize") or 0)
    except (TypeError, ValueError):
        return 0


def main(argv: list[str]) -> int:
    behavior = _load("behavior.json", {})
    timeline = _load("timeline.json", [])
    by_uid = {str(item.get("uid")): item for item in timeline if isinstance(item, dict)}

    if argv == ["version"]:
        print(behavior.get("version", "proton-drive 0.9.0 (fake build)"))
        return int(behavior.get("version_exit", 0))

    if argv == ["auth", "login"]:
        print("Sign in in your browser. Keep the terminal open.")
        print("Authentication successful")
        return 0 if behavior.get("login_ok", True) else 1

    if argv == ["filesystem", "list", "/", "--json"]:
        if not behavior.get("logged_in", True):
            print("You need to login first", file=sys.stderr)
            return 1
        print(json.dumps(["/my-files", "/devices", "/photos"]))
        return 0

    if argv[:4] == ["photo", "timeline", "-d", "--json"]:
        if behavior.get("timeline_fail"):
            print("Network error: could not reach the server", file=sys.stderr)
            return 1
        print(json.dumps(timeline))
        return 0

    if argv[:5] == ["photo", "download", "-c", "skip", "--json"]:
        rest = argv[5:]
        if len(rest) < 2:
            print("Expected at least one remote path and a local folder", file=sys.stderr)
            return 1
        local = Path(rest[-1])
        local.mkdir(parents=True, exist_ok=True)
        paths = rest[:-1]
        virtual = behavior.get("virtual_photos", {})
        fail_uids = {str(uid) for uid in behavior.get("fail_uids", [])}
        delay = float(behavior.get("delay", 0) or 0)
        kill_mid = bool(behavior.get("kill_mid"))
        transferred = 0
        transferred_bytes = 0
        failures: list[dict] = []
        first = True

        for remote in paths:
            uid = str(remote).rsplit("/", 1)[-1]
            entity = by_uid.get(uid)
            if entity is None and uid in virtual:
                entity = {
                    "uid": uid,
                    "name": {"ok": True, "value": virtual[uid]["name"]},
                    "activeRevision": {"claimedSize": virtual[uid].get("size", 4)},
                    "photo": {"captureTime": virtual[uid].get("captureTime")},
                }
            if entity is None:
                failures.append({"name": uid, "nodeUid": uid, "error": "Node not found"})
                continue
            if uid in fail_uids:
                failures.append(
                    {"name": _name_of(entity, uid), "nodeUid": uid, "error": "Simulierter Fehler"}
                )
                continue

            name = _name_of(entity, uid)
            size = _size_of(entity)
            target = local / name
            if kill_mid and first:
                with target.open("wb") as handle:
                    handle.write(b"x" * max(1, size // 2))
                    handle.flush()
                os._exit(9)
            if delay:
                time.sleep(delay)
            with target.open("wb") as handle:
                handle.write(b"x" * max(0, size))
            transferred += 1
            transferred_bytes += size
            first = False

        summary = {
            "transferredItems": transferred,
            "transferredBytes": transferred_bytes,
            "skippedItems": 0,
            "failedItems": len(failures),
            "failures": failures,
        }
        print(json.dumps(summary))
        return 1 if failures else 0

    print(f"Command not found: {' '.join(argv)}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
