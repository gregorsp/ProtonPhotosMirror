"""Fenster-Screenshot für die manuelle Sichtprüfung (Windows, Pillow)."""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

from PIL import ImageGrab

title = sys.argv[1] if len(sys.argv) > 1 else "Proton Photos Mirror"
output = sys.argv[2] if len(sys.argv) > 2 else "ui.png"

user32 = ctypes.windll.user32
hwnd = user32.FindWindowW(None, title)
if not hwnd:
    print("Fenster nicht gefunden:", title)
    raise SystemExit(1)

user32.SetForegroundWindow(hwnd)
user32.ShowWindow(hwnd, 9)  # SW_RESTORE

rect = wintypes.RECT()
if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
    print("Fenstergröße nicht lesbar")
    raise SystemExit(2)

box = (rect.left, rect.top, rect.right, rect.bottom)
image = ImageGrab.grab(bbox=box)
image.save(output)
print("gespeichert:", output, image.size)
