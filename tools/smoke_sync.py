"""Ende-zu-Ende-Smoketest ohne echten Proton-Account.

Baut eine Fake-CLI als ``.cmd``-Wrapper, konfiguriert die App darauf und lässt
einen kompletten Sync-Lauf durchlaufen.

Aufruf:  .venv\\Scripts\\python.exe tools\\smoke_sync.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

tmp = Path(tempfile.mkdtemp(prefix="ppm-sync-"))
appdata = tmp / "appdata"
target = tmp / "target"
state = tmp / "state"
for directory in (appdata, target, state):
    directory.mkdir()

os.environ["PPM_APPDATA"] = str(appdata)
os.environ["FAKE_CLI_STATE"] = str(state)

timeline = [
    {
        "uid": "uid-main-1",
        "name": {"ok": True, "value": "IMG_0001.JPG"},
        "activeRevision": {"claimedSize": 11, "claimedDigests": {}},
        "photo": {"captureTime": "2024-05-12T10:30:00.000Z", "relatedPhotoNodeUids": [], "tags": [], "albums": []},
        "mediaType": "image/jpeg",
    }
]
(state / "timeline.json").write_text(json.dumps(timeline), encoding="utf-8")

wrapper = tmp / "proton-drive.cmd"
wrapper.write_text(
    f'@echo off\r\n"{sys.executable}" "{ROOT / "tests" / "fake_cli.py"}" %*\r\n',
    encoding="utf-8",
)

from proton_photos_mirror.config import Config, default_config_path  # noqa: E402

Config(
    cli_path=str(wrapper),
    target_dir=str(target),
    free_space_reserve_gb=0.0,
).save(default_config_path())

from proton_photos_mirror.app import Application  # noqa: E402

app = Application()
app.startup(start_scheduler=False, preflight=False)

if not app.start_sync("manual"):
    print("SYNC-START-FEHLGESCHLAGEN")
    raise SystemExit(2)

deadline = time.time() + 60
finished = None
while time.time() < deadline:
    try:
        event = app.events.get(timeout=1)
    except Exception:
        continue
    if event.get("type") == "run_done":
        finished = event
        break
    if event.get("type") == "error":
        print("FEHLER:", event.get("message"))
        break

path = target / "2024" / "05" / "IMG_0001.JPG"
row = app.db.photo("uid-main-1")
app.shutdown()

print("run_done:", finished)
print("datei:", path.exists(), path.stat().st_size if path.exists() else None)
print("db:", row["state"] if row else None, row["local_relpath"] if row else None)
raise SystemExit(0 if path.exists() and row is not None and row["state"] == "present" else 1)
