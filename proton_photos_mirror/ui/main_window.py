"""Hauptfenster: Dashboard, Einstellungen, Aktionen, Statistik und Live-Log."""

from __future__ import annotations

import os
import queue
import subprocess
import sys
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk

from ..config import INTERVAL_LABELS
from ..logging_setup import get_logger
from ..util import human_bytes, human_duration, human_timestamp, utcnow
from . import theme
from .tray import TrayController
from .wizard import WizardDialog

logger = get_logger("ui")

INTERVAL_BY_LABEL = {label: key for key, label in INTERVAL_LABELS.items()}
APPEARANCE_LABELS = {"system": "System", "dark": "Dunkel", "light": "Hell"}
APPEARANCE_BY_LABEL = {label: key for key, label in APPEARANCE_LABELS.items()}
PAUSE_OPTIONS = ("1", "2", "4", "8", "12", "24", "48")


class MainWindow:
    def __init__(self, app, root: ctk.CTk, start_hidden: bool = False) -> None:
        self.app = app
        self.root = root
        self._log_count = 0
        self._tick_count = 0
        self._suppress = False
        self._wizard: WizardDialog | None = None
        self._tray: TrayController | None = None
        self._last_skipped = 0
        self._stats: dict = {}

        self._configure_root()
        self._build_menu()
        self._build_header()
        self._build_body()
        self._build_log()
        self._apply_config()
        self._start_tray()
        self._load_existing_log()
        self._refresh_stats()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(150, self._poll_events)
        self.root.after(1000, self._tick)

        if start_hidden:
            self.root.withdraw()
        if not self.app.config.configured:
            self.root.after(400, self._open_wizard)

    # ------------------------------------------------------------------ Aufbau
    def _configure_root(self) -> None:
        self.root.title("Proton Photos Mirror")
        self.root.geometry("1200x860")
        self.root.minsize(1080, 740)
        self.root.grid_columnconfigure(0, weight=1)
        self.root.grid_rowconfigure(1, weight=1)

    def _build_menu(self) -> None:
        menubar = tk.Menu(self.root)
        datei = tk.Menu(menubar, tearoff=0)
        datei.add_command(label="Jetzt spiegeln", command=self._start_sync)
        datei.add_command(label="Sync stoppen", command=self.app.stop_sync)
        datei.add_separator()
        datei.add_command(label="Einrichtung …", command=self._open_wizard)
        datei.add_command(label="Log-Datei öffnen", command=self._open_log)
        datei.add_separator()
        datei.add_command(label="Beenden", command=self.quit)
        menubar.add_cascade(label="Datei", menu=datei)

        hilfe = tk.Menu(menubar, tearoff=0)
        hilfe.add_command(label="Über", command=self._about)
        menubar.add_cascade(label="Hilfe", menu=hilfe)
        try:
            self.root.tk.call(self.root._w, "configure", "-menu", menubar)
        except Exception:
            try:
                self.root.configure(menu=menubar)
            except Exception:
                logger.warning("Menüleiste konnte nicht angehängt werden", exc_info=True)

    def _chip(self, parent, column: int):
        frame = ctk.CTkFrame(parent, fg_color=theme.CARD_BG, corner_radius=8)
        frame.grid(row=0, column=column, padx=(0, 10), sticky="w")
        dot = ctk.CTkLabel(frame, text="●", width=14, font=theme.font(11), text_color=theme.GRAY)
        dot.grid(row=0, column=0, padx=(10, 2), pady=6)
        label = ctk.CTkLabel(frame, text="–", font=theme.font(11), text_color=theme.MUTED)
        label.grid(row=0, column=1, padx=(0, 10), pady=6)
        return dot, label

    def _build_header(self) -> None:
        header = ctk.CTkFrame(self.root, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=18, pady=(14, 4))
        header.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            header, text="Proton Photos Mirror", font=theme.font(22, "bold"), anchor="w"
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            header,
            text="Einweg-Spiegelung der Foto-Timeline · Cloud → Festplatte · nur lesend",
            font=theme.font(12),
            text_color=theme.MUTED,
            anchor="w",
        ).grid(row=1, column=0, sticky="w", pady=(0, 8))

        chips = ctk.CTkFrame(header, fg_color="transparent")
        chips.grid(row=2, column=0, sticky="w")
        self.dot_cli, self.chip_cli = self._chip(chips, 0)
        self.dot_auth, self.chip_auth = self._chip(chips, 1)
        self.dot_target, self.chip_target = self._chip(chips, 2)
        self.dot_auto, self.chip_auto = self._chip(chips, 3)

    def _section(self, parent, title: str) -> ctk.CTkFrame:
        frame = ctk.CTkFrame(parent, fg_color=theme.CARD_BG, corner_radius=10)
        frame.pack(fill="x", pady=(0, 10))
        frame.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(frame, text=title, font=theme.font(13, "bold"), anchor="w").grid(
            row=0, column=0, columnspan=3, sticky="w", padx=14, pady=(12, 8)
        )
        return frame

    def _build_body(self) -> None:
        body = ctk.CTkFrame(self.root, fg_color="transparent")
        body.grid(row=1, column=0, sticky="nsew", padx=18, pady=(4, 0))
        body.grid_columnconfigure(0, weight=0, minsize=390)
        body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(0, weight=1)

        left = ctk.CTkScrollableFrame(body, width=380, fg_color="transparent")
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        left.grid_columnconfigure(0, weight=1)

        self._build_config_section(left)
        self._build_automation_section(left)
        self._build_maintenance_section(left)

        right = ctk.CTkFrame(body, fg_color="transparent")
        right.grid(row=0, column=1, sticky="nsew")
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(5, weight=1)
        self._build_right(right)

    def _build_config_section(self, parent) -> None:
        frame = self._section(parent, "Konfiguration")
        frame.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(frame, text="Zielordner", font=theme.font(11), text_color=theme.MUTED, anchor="w").grid(
            row=1, column=0, columnspan=3, sticky="w", padx=14
        )
        self.entry_target = ctk.CTkEntry(frame, placeholder_text="z. B. D:\\Fotos")
        self.entry_target.grid(row=2, column=0, columnspan=2, sticky="ew", padx=(14, 6), pady=(2, 8))
        ctk.CTkButton(frame, text="Wählen", width=84, command=self._browse_target).grid(
            row=2, column=2, padx=(0, 14), pady=(2, 8)
        )

        ctk.CTkLabel(frame, text="proton-drive CLI", font=theme.font(11), text_color=theme.MUTED, anchor="w").grid(
            row=3, column=0, columnspan=3, sticky="w", padx=14
        )
        self.entry_cli = ctk.CTkEntry(frame, placeholder_text="Pfad zur proton-drive.exe")
        self.entry_cli.grid(row=4, column=0, columnspan=2, sticky="ew", padx=(14, 6), pady=(2, 10))
        ctk.CTkButton(frame, text="Wählen", width=84, command=self._browse_cli).grid(
            row=4, column=2, padx=(0, 14), pady=(2, 10)
        )

        self.cb_videos = ctk.CTkCheckBox(
            frame, text="Videos mitnehmen", font=theme.font(12), command=self._on_options_changed
        )
        self.cb_videos.grid(row=5, column=0, columnspan=3, sticky="w", padx=14, pady=2)
        self.cb_live = ctk.CTkCheckBox(
            frame,
            text="Live-Photo-Videos mitnehmen",
            font=theme.font(12),
            command=self._on_options_changed,
        )
        self.cb_live.grid(row=6, column=0, columnspan=3, sticky="w", padx=14, pady=2)
        self.cb_shared = ctk.CTkCheckBox(
            frame, text="Geteilte Fotos (in dieser Version nicht unterstützt)", font=theme.font(12)
        )
        self.cb_shared.grid(row=7, column=0, columnspan=3, sticky="w", padx=14, pady=2)
        self.cb_shared.configure(state="disabled")

        ctk.CTkLabel(frame, text="Darstellung", font=theme.font(11), text_color=theme.MUTED, anchor="w").grid(
            row=8, column=0, sticky="w", padx=14, pady=(8, 0)
        )
        self.opt_appearance = ctk.CTkOptionMenu(
            frame, values=list(APPEARANCE_LABELS.values()), width=120, command=self._on_appearance
        )
        self.opt_appearance.grid(row=8, column=1, sticky="w", pady=(8, 0))

        self.sw_autostart = ctk.CTkSwitch(
            frame,
            text="Mit Windows/Linux automatisch starten",
            font=theme.font(12),
            command=self._on_autostart,
        )
        self.sw_autostart.grid(row=9, column=0, columnspan=3, sticky="w", padx=14, pady=(10, 4))

        ctk.CTkButton(
            frame, text="Einstellungen speichern", height=30, command=self._persist_paths
        ).grid(row=10, column=0, columnspan=3, sticky="ew", padx=14, pady=(4, 14))

        for entry in (self.entry_target, self.entry_cli):
            entry.bind("<FocusOut>", lambda _event: self._persist_paths())
            entry.bind("<Return>", lambda _event: self._persist_paths())

    def _build_automation_section(self, parent) -> None:
        frame = self._section(parent, "Automatisierung")
        frame.grid_columnconfigure(1, weight=1)

        self.sw_auto = ctk.CTkSwitch(
            frame,
            text="Automatische Hintergrund-Spiegelung",
            font=theme.font(12),
            command=self._on_auto_changed,
        )
        self.sw_auto.grid(row=1, column=0, columnspan=3, sticky="w", padx=14, pady=(0, 10))

        ctk.CTkLabel(frame, text="Intervall", font=theme.font(11), text_color=theme.MUTED, anchor="w").grid(
            row=2, column=0, sticky="w", padx=14
        )
        self.opt_interval = ctk.CTkOptionMenu(
            frame,
            values=list(INTERVAL_LABELS.values()),
            width=190,
            command=self._on_interval,
        )
        self.opt_interval.grid(row=2, column=1, columnspan=2, sticky="e", padx=(0, 14), pady=2)

        ctk.CTkLabel(frame, text="Pausieren für", font=theme.font(11), text_color=theme.MUTED, anchor="w").grid(
            row=3, column=0, sticky="w", padx=14, pady=(8, 0)
        )
        self.opt_pause = ctk.CTkOptionMenu(frame, values=[f"{value} h" for value in PAUSE_OPTIONS], width=90)
        self.opt_pause.grid(row=3, column=1, sticky="w", pady=(8, 0))

        pause_actions = ctk.CTkFrame(frame, fg_color="transparent")
        pause_actions.grid(row=3, column=2, sticky="e", padx=(0, 14), pady=(8, 0))
        ctk.CTkButton(pause_actions, text="Pausieren", width=90, command=self._pause).grid(row=0, column=0)
        ctk.CTkButton(pause_actions, text="Bis morgen", width=90, command=self._pause_tomorrow).grid(
            row=0, column=1, padx=(6, 0)
        )

        self.pause_label = ctk.CTkLabel(
            frame, text="Automatik aus", font=theme.font(11), text_color=theme.MUTED, anchor="w"
        )
        self.pause_label.grid(row=4, column=0, columnspan=2, sticky="w", padx=14, pady=(8, 0))
        ctk.CTkButton(frame, text="Fortsetzen", width=90, command=self.app.resume).grid(
            row=4, column=2, sticky="e", padx=(0, 14), pady=(8, 12)
        )

    def _build_maintenance_section(self, parent) -> None:
        frame = self._section(parent, "Wartung")
        frame.grid_columnconfigure(0, weight=1)

        ctk.CTkButton(
            frame, text="Fehlgeschlagene wiederholen", command=self._retry_failed
        ).grid(row=1, column=0, sticky="ew", padx=14, pady=2)
        ctk.CTkButton(frame, text="Integrität prüfen (SHA-1)", command=self._verify).grid(
            row=2, column=0, sticky="ew", padx=14, pady=2
        )
        self.cb_integrity = ctk.CTkCheckBox(
            frame,
            text="Monatlich automatisch prüfen",
            font=theme.font(11),
            command=self._on_options_changed,
        )
        self.cb_integrity.grid(row=3, column=0, sticky="w", padx=14, pady=(6, 2))
        self.failed_label = ctk.CTkLabel(
            frame, text="Keine fehlgeschlagenen Fotos", font=theme.font(11), text_color=theme.MUTED, anchor="w"
        )
        self.failed_label.grid(row=4, column=0, sticky="w", padx=14, pady=(4, 12))

    def _build_right(self, parent) -> None:
        self.banner = ctk.CTkLabel(
            parent, text="", font=theme.font(11), text_color=theme.RED, anchor="w", justify="left", wraplength=740
        )
        self.banner.grid(row=0, column=0, sticky="ew", pady=(0, 4))

        stats = ctk.CTkFrame(parent, fg_color="transparent")
        stats.grid(row=1, column=0, sticky="ew")
        for column in range(4):
            stats.grid_columnconfigure(column, weight=1, uniform="cards")

        self.card_present = self._card(stats, 0, 0, "Auf der Platte")
        self.card_today = self._card(stats, 0, 1, "Heute neu geladen")
        self.card_last = self._card(stats, 0, 2, "Letzter erfolgreicher Sync")
        self.card_next = self._card(stats, 0, 3, "Nächster geplanter Lauf")
        self.card_skipped = self._card(stats, 1, 0, "Übersprungen")
        self.card_failed = self._card(stats, 1, 1, "Fehlgeschlagen")
        self.card_free = self._card(stats, 1, 2, "Freier Speicher")
        self.card_trash = self._card(stats, 1, 3, "Im Papierkorb")

        actions = ctk.CTkFrame(parent, fg_color="transparent")
        actions.grid(row=2, column=0, sticky="ew", pady=(10, 4))
        actions.grid_columnconfigure(0, weight=1)
        self.btn_start = ctk.CTkButton(
            actions,
            text="Jetzt spiegeln (nur neue Fotos laden)",
            height=48,
            font=theme.font(15, "bold"),
            command=self._start_sync,
        )
        self.btn_start.grid(row=0, column=0, sticky="ew", padx=(0, 10))
        self.btn_stop = ctk.CTkButton(
            actions,
            text="Sync stoppen",
            height=48,
            width=150,
            fg_color="#8a2f38",
            hover_color="#a33a45",
            command=self.app.stop_sync,
            state="disabled",
        )
        self.btn_stop.grid(row=0, column=1)

        secondary = ctk.CTkFrame(parent, fg_color="transparent")
        secondary.grid(row=3, column=0, sticky="ew", pady=(4, 4))
        ctk.CTkButton(secondary, text="Log-Datei öffnen", width=150, command=self._open_log).grid(
            row=0, column=0, padx=(0, 8)
        )
        ctk.CTkButton(secondary, text="Jetzt prüfen", width=130, command=self.app.preflight_async).grid(
            row=0, column=1
        )

        progress_frame = ctk.CTkFrame(parent, fg_color="transparent")
        progress_frame.grid(row=4, column=0, sticky="ew", pady=(6, 0))
        progress_frame.grid_columnconfigure(0, weight=1)
        self.progress = ctk.CTkProgressBar(progress_frame, height=14)
        self.progress.grid(row=0, column=0, sticky="ew")
        self.progress.set(0)
        self.progress_label = ctk.CTkLabel(
            progress_frame, text="Bereit", font=theme.font(11), text_color=theme.MUTED, anchor="w"
        )
        self.progress_label.grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.plan_label = ctk.CTkLabel(
            progress_frame, text="", font=theme.font(11), text_color=theme.MUTED, anchor="w"
        )
        self.plan_label.grid(row=2, column=0, sticky="w")

    def _card(self, parent, row: int, column: int, title: str) -> ctk.CTkLabel:
        frame = ctk.CTkFrame(parent, fg_color=theme.CARD_BG, corner_radius=10)
        frame.grid(row=row, column=column, sticky="nsew", padx=5, pady=5)
        frame.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            frame, text=title, font=theme.font(10), text_color=theme.MUTED, anchor="w"
        ).grid(row=0, column=0, sticky="w", padx=12, pady=(10, 0))
        value = ctk.CTkLabel(frame, text="–", font=theme.font(16, "bold"), anchor="w")
        value.grid(row=1, column=0, sticky="w", padx=12, pady=(0, 10))
        return value

    def _build_log(self) -> None:
        frame = ctk.CTkFrame(self.root, fg_color=theme.CARD_BG, corner_radius=10)
        frame.grid(row=2, column=0, sticky="nsew", padx=18, pady=(6, 14))
        frame.grid_columnconfigure(0, weight=1)
        frame.grid_rowconfigure(1, weight=1)

        head = ctk.CTkFrame(frame, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=14, pady=(10, 0))
        head.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(head, text="Live-Log", font=theme.font(12, "bold"), anchor="w").grid(
            row=0, column=0, sticky="w"
        )
        ctk.CTkButton(head, text="Log-Datei öffnen", width=140, command=self._open_log).grid(
            row=0, column=1, sticky="e"
        )

        mono = "Consolas" if sys.platform == "win32" else "DejaVu Sans Mono"
        self.log_box = ctk.CTkTextbox(
            frame,
            height=170,
            font=ctk.CTkFont(family=mono, size=11),
            wrap="none",
        )
        self.log_box.grid(row=1, column=0, sticky="nsew", padx=14, pady=(6, 12))
        self.log_box.configure(state="disabled")

    # ------------------------------------------------------------- Konfiguration
    def _apply_config(self) -> None:
        config = self.app.config
        self._suppress = True
        try:
            self._set_entry(self.entry_target, config.target_dir)
            self._set_entry(self.entry_cli, config.cli_path)
            self._set_switch(self.sw_auto, config.auto_enabled)
            self._set_switch(self.sw_autostart, config.autostart)
            self._set_checkbox(self.cb_videos, config.include_videos)
            self._set_checkbox(self.cb_live, config.include_live_videos)
            self._set_checkbox(self.cb_integrity, config.integrity_monthly)
            self.opt_interval.set(INTERVAL_LABELS.get(config.interval, INTERVAL_LABELS["6h"]))
            self.opt_appearance.set(APPEARANCE_LABELS.get(config.appearance, "System"))
            ctk.set_appearance_mode(config.appearance)
        finally:
            self._suppress = False

    @staticmethod
    def _set_entry(entry: ctk.CTkEntry, value: str) -> None:
        entry.delete(0, "end")
        if value:
            entry.insert(0, value)

    @staticmethod
    def _set_switch(switch: ctk.CTkSwitch, value: bool) -> None:
        if value:
            switch.select()
        else:
            switch.deselect()

    @staticmethod
    def _set_checkbox(box: ctk.CTkCheckBox, value: bool) -> None:
        if value:
            box.select()
        else:
            box.deselect()

    def _persist_paths(self) -> None:
        if self._suppress:
            return
        target = self.entry_target.get().strip()
        cli_path = self.entry_cli.get().strip()
        if target == self.app.config.target_dir and cli_path == self.app.config.cli_path:
            return
        cli_changed = cli_path != self.app.config.cli_path
        self.app.update_config(target_dir=target, cli_path=cli_path)
        if cli_changed:
            self.app.preflight_async()

    def _browse_target(self) -> None:
        path = filedialog.askdirectory(parent=self.root, title="Zielordner wählen")
        if path:
            self._set_entry(self.entry_target, path)
            self._persist_paths()
            self._refresh_stats()

    def _browse_cli(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.root,
            title="proton-drive CLI wählen",
            filetypes=[("Proton Drive CLI", "proton-drive*"), ("Programme", "*.exe"), ("Alle Dateien", "*.*")],
        )
        if path:
            self._set_entry(self.entry_cli, path)
            self._persist_paths()
            self.app.preflight_async()

    def _on_auto_changed(self) -> None:
        if self._suppress:
            return
        self.app.update_config(auto_enabled=bool(self.sw_auto.get()))
        self._refresh_stats()

    def _on_interval(self, label: str) -> None:
        if self._suppress:
            return
        key = INTERVAL_BY_LABEL.get(label, "6h")
        if key == "30m":
            logger.warning(
                "30-Minuten-Intervall: häufige Timeline-Abfragen können zu Rate-Limits führen."
            )
        self.app.update_config(interval=key)
        self._refresh_stats()

    def _on_options_changed(self) -> None:
        if self._suppress:
            return
        self.app.update_config(
            include_videos=bool(self.cb_videos.get()),
            include_live_videos=bool(self.cb_live.get()),
            integrity_monthly=bool(self.cb_integrity.get()),
        )

    def _on_appearance(self, label: str) -> None:
        if self._suppress:
            return
        mode = APPEARANCE_BY_LABEL.get(label, "system")
        ctk.set_appearance_mode(mode)
        self.app.update_config(appearance=mode)

    def _on_autostart(self) -> None:
        if self._suppress:
            return
        from .. import autostart

        enabled = bool(self.sw_autostart.get())
        try:
            if enabled:
                autostart.enable()
            else:
                autostart.disable()
            self.app.update_config(autostart=enabled)
        except Exception as exc:
            messagebox.showerror("Autostart", f"Autostart konnte nicht geändert werden:\n{exc}", parent=self.root)
            self._suppress = True
            try:
                self._set_switch(self.sw_autostart, not enabled)
            finally:
                self._suppress = False

    def _pause(self) -> None:
        try:
            hours = float(self.opt_pause.get().split()[0])
        except (ValueError, IndexError):
            hours = 4.0
        self.app.pause(hours)

    def _pause_tomorrow(self) -> None:
        self.app.pause_until_tomorrow()

    # ------------------------------------------------------------------ Aktionen
    def _start_sync(self) -> None:
        self._persist_paths()
        self.banner.configure(text="")
        if not self.app.start_sync("manual"):
            return

    def _retry_failed(self) -> None:
        self._persist_paths()
        if self._stats.get("failed", 0) <= 0:
            messagebox.showinfo("Wiederholen", "Es gibt keine fehlgeschlagenen Fotos.", parent=self.root)
            return
        self.app.start_sync("retry")

    def _verify(self) -> None:
        if not self.app.config.target_dir:
            messagebox.showinfo("Prüfung", "Bitte zuerst einen Zielordner wählen.", parent=self.root)
            return
        if self.app.verify_async(with_hashes=True):
            self.banner.configure(text="")

    def _open_log(self) -> None:
        path = self.app.log_path()
        try:
            if not path.exists():
                messagebox.showinfo("Log-Datei", f"Noch keine Log-Datei vorhanden:\n{path}", parent=self.root)
                return
            if sys.platform == "win32":
                os.startfile(str(path))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(path)])
            else:
                subprocess.Popen(["xdg-open", str(path)])
        except Exception as exc:
            messagebox.showerror("Log-Datei", f"Konnte die Log-Datei nicht öffnen:\n{exc}", parent=self.root)

    def _open_wizard(self) -> None:
        if self._wizard is not None:
            return
        self._wizard = WizardDialog(self.app, self.root, on_close=self._wizard_closed)

    def _wizard_closed(self) -> None:
        self._wizard = None
        self._apply_config()
        self._refresh_stats()
        self.app.preflight_async()

    def _about(self) -> None:
        messagebox.showinfo(
            "Über Proton Photos Mirror",
            "Proton Photos Mirror\n\n"
            "Einweg-Spiegelung der eigenen Proton-Drive-Foto-Timeline auf eine lokale Festplatte.\n\n"
            "Drittanbieter-Anwendung – nicht von Proton unterstützt.\n"
            "Es werden ausschließlich lesende CLI-Befehle verwendet.",
            parent=self.root,
        )

    # -------------------------------------------------------------------- Tray
    def _start_tray(self) -> None:
        try:
            self._tray = TrayController(
                on_show=self.show,
                on_quit=self.quit,
                on_sync=self._start_sync,
                on_stop=self.app.stop_sync,
                on_pause=self.app.pause,
                on_resume=self.app.resume,
                on_retry=self._retry_failed,
                dispatch=lambda callback: self.root.after(0, callback),
            )
        except Exception as exc:  # pragma: no cover
            logger.warning("Tray-Start fehlgeschlagen: %s", exc)
            self._tray = None
        if self._tray is None or not self._tray.available:
            logger.info("Kein System-Tray verfügbar – das Fenster wird in die Taskleiste minimiert.")

    def _on_close(self) -> None:
        if self._tray is not None and self._tray.available:
            self.root.withdraw()
        else:
            self.root.iconify()

    def show(self) -> None:
        self.root.deiconify()
        self.root.lift()
        try:
            self.root.focus_force()
        except Exception:
            pass

    def quit(self) -> None:
        if self.app.is_running():
            answer = messagebox.askyesno(
                "Beenden",
                "Ein Sync läuft. Beenden?\n\nDer Lauf wird unterbrochen und beim nächsten Start "
                "automatisch fortgesetzt.",
                parent=self.root,
            )
            if not answer:
                return
        self.app.shutdown()
        self.shutdown()
        try:
            self.root.destroy()
        except Exception:
            pass

    def shutdown(self) -> None:
        if self._tray is not None:
            self._tray.stop()
            self._tray = None

    # ------------------------------------------------------------------ Events
    def _poll_events(self) -> None:
        try:
            while True:
                event = self.app.events.get_nowait()
                try:
                    self._handle_event(event)
                except Exception:
                    logger.exception("Fehler beim Verarbeiten eines GUI-Events")
        except queue.Empty:
            pass
        self.root.after(150, self._poll_events)

    def _handle_event(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "log":
            self._append_log(event.get("message", ""))
        elif kind == "status":
            self.progress_label.configure(text=event.get("text", ""))
        elif kind == "progress":
            self._on_progress(event)
        elif kind == "plan":
            self._last_skipped = int(event.get("present", 0))
            self.plan_label.configure(text=event.get("summary", ""))
        elif kind == "run_queued":
            self.banner.configure(text="")
        elif kind == "run_started":
            self._set_running(True)
            self.banner.configure(text="")
            self._start_indeterminate()
        elif kind == "run_done":
            self._set_running(False)
            self._stop_indeterminate()
            self.progress.set(1.0)
            downloaded = int(event.get("downloaded", 0))
            failed = int(event.get("failed", 0))
            text = f"{self._fmt(downloaded)} neu geladen"
            if failed:
                text += f", {self._fmt(failed)} fehlgeschlagen"
            self.progress_label.configure(text=text)
            self._notify(text)
            self._refresh_stats()
        elif kind == "run_interrupted":
            self._set_running(False)
            self._stop_indeterminate()
            self.banner.configure(text="Lauf unterbrochen – offene Fotos werden beim nächsten Lauf geladen.")
            self._refresh_stats()
        elif kind == "error":
            self._set_running(False)
            self._stop_indeterminate()
            message = event.get("message", "Unbekannter Fehler")
            self.banner.configure(text=message, text_color=theme.RED)
            self._notify(message)
            self._refresh_stats()
        elif kind == "warning":
            self.banner.configure(text=event.get("message", ""), text_color=theme.AMBER)
        elif kind == "preflight":
            self._refresh_stats()
        elif kind == "stats":
            self._refresh_stats()
        elif kind == "trash_prompt":
            self._ask_trash(event)
        elif kind == "trash_done":
            moved = int(event.get("moved", 0))
            if moved:
                logger.info("%d Fotos in den Papierkorb verschoben", moved)
            self._refresh_stats()
        elif kind == "verify_done":
            messagebox.showinfo("Integritätsprüfung", event.get("summary", "Prüfung beendet."), parent=self.root)
            self._refresh_stats()
        elif kind == "login_done":
            self.app.preflight_async()
            if event.get("ok"):
                messagebox.showinfo("Anmeldung", "Die Anmeldung war erfolgreich.", parent=self.root)
        elif kind == "config_saved":
            self._apply_config()
        elif kind == "cli_version":
            self._refresh_stats()

    def _on_progress(self, event: dict) -> None:
        done = int(event.get("done", 0))
        total = int(event.get("total", 0))
        loaded = int(event.get("bytes", 0))
        phase = event.get("phase", "")
        self._stop_indeterminate()
        if total > 0:
            self.progress.configure(mode="determinate")
            self.progress.set(min(1.0, max(0.0, done / total)))
            label = f"{self._fmt(done)} von {self._fmt(total)} Fotos · {human_bytes(loaded)}"
        else:
            label = human_bytes(loaded)
        if phase == "verify":
            label = f"Prüfe Dateien: {self._fmt(done)} von {self._fmt(total)}"
        self.progress_label.configure(text=label)

    def _ask_trash(self, event: dict) -> None:
        count = int(event.get("count", 0))
        total = int(event.get("total", 0))
        answer = messagebox.askyesno(
            "Fotos in der Cloud verschwunden",
            f"{self._fmt(count)} von {self._fmt(total)} Fotos sind nicht mehr in der Cloud.\n\n"
            "Sollen die lokalen Kopien in den Papierkorb-Ordner verschoben werden?\n"
            "Es wird nichts gelöscht – du kannst die Dateien jederzeit zurückholen.",
            parent=self.root,
        )
        if answer:
            self.app.move_trash(event.get("photos", []))
        else:
            logger.warning("Verschieben in den Papierkorb wurde abgelehnt; beim nächsten Lauf wird erneut gefragt.")

    # ------------------------------------------------------------------ Status
    def _refresh_stats(self) -> None:
        try:
            stats = self.app.stats()
        except Exception:
            logger.exception("Statistiken nicht lesbar")
            return
        self._stats = stats
        counts = stats.get("counts", {})
        present = int(counts.get("present", 0))
        failed = int(counts.get("failed", 0))
        trashed = int(counts.get("trashed", 0))

        self.card_present.configure(text=f"{self._fmt(present)} · {human_bytes(stats.get('present_bytes'))}")
        self.card_today.configure(
            text=f"{self._fmt(int(stats.get('today_count', 0)))} · {human_bytes(stats.get('today_bytes'))}"
        )
        last = stats.get("last_success")
        if last:
            duration = human_duration(stats.get("last_duration"))
            self.card_last.configure(text=f"{human_timestamp(last)} · {duration}")
        else:
            self.card_last.configure(text="Noch nie")
        next_run = stats.get("next_run")
        if stats.get("paused_until") and stats["paused_until"] > utcnow():
            self.card_next.configure(text="Pausiert")
        elif not stats.get("auto_enabled"):
            self.card_next.configure(text="Automatik aus")
        elif next_run:
            self.card_next.configure(text=human_timestamp(next_run))
        else:
            self.card_next.configure(text="–")
        self.card_skipped.configure(text=self._fmt(self._last_skipped))
        self.card_failed.configure(text=self._fmt(failed))
        self.card_free.configure(text=human_bytes(stats.get("free_bytes")))
        self.card_trash.configure(text=self._fmt(trashed))
        self.failed_label.configure(
            text="Keine fehlgeschlagenen Fotos" if failed == 0 else f"{self._fmt(failed)} fehlgeschlagene Fotos"
        )
        self._update_chips(stats)
        self._update_pause_label()

    def _update_chips(self, stats: dict) -> None:
        cli_path = self.app.config.cli_path
        if not cli_path:
            self._chip_state(self.dot_cli, self.chip_cli, "grau", "CLI nicht gewählt")
        elif stats.get("cli_ok"):
            self._chip_state(self.dot_cli, self.chip_cli, "gruen", f"CLI {stats.get('cli_version', '')}")
        else:
            self._chip_state(self.dot_cli, self.chip_cli, "rot", "CLI-Fehler")

        logged_in = stats.get("logged_in")
        if logged_in is True:
            self._chip_state(self.dot_auth, self.chip_auth, "gruen", "Angemeldet")
        elif logged_in is False:
            self._chip_state(self.dot_auth, self.chip_auth, "rot", "Nicht angemeldet")
        else:
            self._chip_state(self.dot_auth, self.chip_auth, "grau", "Login unbekannt")

        if not self.app.config.target_dir:
            self._chip_state(self.dot_target, self.chip_target, "grau", "Kein Zielordner")
        elif stats.get("target_ready"):
            self._chip_state(
                self.dot_target, self.chip_target, "gruen", f"Ziel verbunden · {human_bytes(stats.get('free_bytes'))}"
            )
        else:
            self._chip_state(self.dot_target, self.chip_target, "rot", "Ziel nicht verbunden")

        if not stats.get("auto_enabled"):
            self._chip_state(self.dot_auto, self.chip_auto, "grau", "Automatik aus")
        elif stats.get("paused_until") and stats["paused_until"] > utcnow():
            self._chip_state(self.dot_auto, self.chip_auto, "gelb", "Automatik pausiert")
        else:
            label = INTERVAL_LABELS.get(self.app.config.interval, "")
            self._chip_state(self.dot_auto, self.chip_auto, "gruen", f"Auto · {label}")

    def _chip_state(self, dot: ctk.CTkLabel, label: ctk.CTkLabel, state: str, text: str) -> None:
        colors = {"gruen": theme.GREEN, "rot": theme.RED, "gelb": theme.AMBER, "grau": theme.GRAY}
        dot.configure(text_color=colors.get(state, theme.GRAY))
        label.configure(text=text)

    def _update_pause_label(self) -> None:
        config = self.app.config
        if config.pause_until and config.pause_until > utcnow():
            remaining = (config.pause_until - utcnow()).total_seconds()
            self.pause_label.configure(text=f"Pausiert noch {human_duration(remaining)}")
        elif config.auto_enabled:
            self.pause_label.configure(text="Automatik aktiv")
        else:
            self.pause_label.configure(text="Automatik aus")

    def _set_running(self, running: bool) -> None:
        self.btn_start.configure(state="disabled" if running else "normal")
        self.btn_stop.configure(state="normal" if running else "disabled")

    def _start_indeterminate(self) -> None:
        try:
            self.progress.configure(mode="indeterminate")
            self.progress.start()
        except Exception:
            pass

    def _stop_indeterminate(self) -> None:
        try:
            self.progress.stop()
            self.progress.configure(mode="determinate")
        except Exception:
            pass

    # --------------------------------------------------------------------- Log
    def _load_existing_log(self) -> None:
        for line in self.app.log_snapshot()[-400:]:
            self._append_log(line, scroll=False)
        self._scroll_log()

    def _append_log(self, message: str, scroll: bool = True) -> None:
        if not message:
            return
        self.log_box.configure(state="normal")
        self.log_box.insert("end", message + "\n")
        self._log_count += 1
        if self._log_count > 4000:
            self.log_box.delete("1.0", "1001.0")
            self._log_count -= 1000
        if scroll:
            self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _scroll_log(self) -> None:
        self.log_box.see("end")

    # ------------------------------------------------------------------- Ticks
    def _tick(self) -> None:
        self._tick_count += 1
        self._update_pause_label()
        if self._tick_count % 5 == 0:
            self._refresh_stats()
        self.root.after(1000, self._tick)

    def _notify(self, message: str) -> None:
        if self._tray is not None and self._tray.available:
            self._tray.notify(message)

    @staticmethod
    def _fmt(value: int) -> str:
        return f"{int(value):,}".replace(",", ".")
