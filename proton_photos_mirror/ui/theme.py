"""Farben und Schriften für die Oberfläche."""

from __future__ import annotations

import sys

import customtkinter as ctk

FONT_FAMILY = "Segoe UI" if sys.platform == "win32" else "DejaVu Sans"

CARD_BG = ("#f1f2f5", "#26262c")
PANEL_BG = ("#ffffff", "#1b1b1f")
MUTED = ("#5f6368", "#a0a4ab")
GREEN = "#2f9e57"
RED = "#d64550"
AMBER = "#c98a00"
GRAY = "#8b8f94"
ACCENT = "#5661f0"


def font(size: int = 13, weight: str = "normal") -> ctk.CTkFont:
    return ctk.CTkFont(family=FONT_FAMILY, size=size, weight=weight)
