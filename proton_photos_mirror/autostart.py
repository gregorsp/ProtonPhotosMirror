"""Autostart unter Windows (Registry) und Linux (XDG-Autostart)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from .logging_setup import get_logger

logger = get_logger("autostart")

APP_ID = "ProtonPhotosMirror"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def _command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--tray"]
    entry = Path(__file__).resolve().parent.parent / "run.py"
    return [sys.executable, str(entry), "--tray"]


def _desktop_file() -> Path:
    return Path.home() / ".config" / "autostart" / "proton-photos-mirror.desktop"


def is_enabled() -> bool:
    if sys.platform == "win32":
        try:
            import winreg
        except ImportError:  # pragma: no cover
            return False
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
                value, _ = winreg.QueryValueEx(key, APP_ID)
                return bool(value)
        except OSError:
            return False
    if sys.platform.startswith("linux"):
        return _desktop_file().exists()
    return False


def enable() -> None:
    if sys.platform == "win32":
        import winreg

        command = subprocess.list2cmdline(_command())
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.SetValueEx(key, APP_ID, 0, winreg.REG_SZ, command)
        logger.info("Autostart aktiviert: %s", command)
        return
    if sys.platform.startswith("linux"):
        path = _desktop_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        command = " ".join(_command())
        path.write_text(
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=Proton Photos Mirror\n"
            f"Exec={command}\n"
            "X-GNOME-Autostart-enabled=true\n"
            "Terminal=false\n",
            encoding="utf-8",
        )
        logger.info("Autostart aktiviert: %s", path)
        return
    raise RuntimeError("Autostart wird auf dieser Plattform nicht unterstützt.")


def disable() -> None:
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, APP_ID)
        except OSError:
            pass
        logger.info("Autostart deaktiviert")
        return
    if sys.platform.startswith("linux"):
        try:
            _desktop_file().unlink()
        except OSError:
            pass
        logger.info("Autostart deaktiviert")
        return
    raise RuntimeError("Autostart wird auf dieser Plattform nicht unterstützt.")
