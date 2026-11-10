"""Manueller GUI-Smoketest: baut das Fenster auf und schließt es wieder.

Aufruf:  .venv\\Scripts\\python.exe tools\\smoke_gui.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

tmp = Path(tempfile.mkdtemp(prefix="ppm-smoke-"))
os.environ["PPM_APPDATA"] = str(tmp / "appdata")
(tmp / "appdata").mkdir(parents=True, exist_ok=True)
target = tmp / "target"
target.mkdir()

from proton_photos_mirror.config import Config, default_config_path  # noqa: E402

config = Config(
    cli_path=str(tmp / "does-not-exist" / "proton-drive.exe"),
    target_dir=str(target),
    interval="6h",
)
config.save(default_config_path())

from proton_photos_mirror.app import Application  # noqa: E402

app = Application()
app.startup(start_scheduler=False, preflight=False)

import customtkinter as ctk  # noqa: E402

from proton_photos_mirror.ui.main_window import MainWindow  # noqa: E402

ctk.set_appearance_mode("dark")
root = ctk.CTk()
window = MainWindow(app, root, start_hidden=False)
root.update_idletasks()
root.update()
print("Fenster aufgebaut, Widgets:", len(root.winfo_children()))
root.after(700, window.quit)
root.mainloop()
print("GUI-SMOKE-OK")
