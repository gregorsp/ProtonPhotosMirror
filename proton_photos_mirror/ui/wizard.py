"""Erststart-Assistent: CLI wählen, anmelden, Zielordner wählen."""

from __future__ import annotations

import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk

from ..logging_setup import get_logger
from . import theme

logger = get_logger("wizard")


class WizardDialog:
    def __init__(self, app, root, on_close=None) -> None:
        self.app = app
        self.root = root
        self.on_close = on_close
        self.window = ctk.CTkToplevel(root)
        self.window.title("Einrichtung – Proton Photos Mirror")
        self.window.geometry("680x460")
        self.window.resizable(False, True)
        self.window.transient(root)
        self.window.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            self.window,
            text="Einrichtung",
            font=theme.font(20, "bold"),
            anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=24, pady=(20, 4))
        ctk.CTkLabel(
            self.window,
            text=(
                "Die App liest ausschließlich aus Proton Drive. Sie lädt Fotos herunter, "
                "ändert oder löscht in der Cloud aber nie etwas."
            ),
            font=theme.font(12),
            text_color=theme.MUTED,
            anchor="w",
            justify="left",
            wraplength=620,
        ).grid(row=1, column=0, sticky="w", padx=24, pady=(0, 14))

        form = ctk.CTkFrame(self.window, fg_color=theme.CARD_BG, corner_radius=10)
        form.grid(row=2, column=0, sticky="ew", padx=24, pady=6)
        form.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(form, text="proton-drive CLI", font=theme.font(12, "bold"), anchor="w").grid(
            row=0, column=0, sticky="w", padx=14, pady=(14, 4)
        )
        ctk.CTkLabel(
            form,
            text="Die offizielle Proton-Drive-CLI (proton-drive.exe).",
            font=theme.font(11),
            text_color=theme.MUTED,
            anchor="w",
        ).grid(row=1, column=0, columnspan=3, sticky="w", padx=14, pady=(0, 6))

        self.entry_cli = ctk.CTkEntry(form, placeholder_text="Pfad zur proton-drive.exe")
        self.entry_cli.grid(row=2, column=0, columnspan=2, sticky="ew", padx=(14, 8), pady=(0, 12))
        ctk.CTkButton(form, text="Wählen …", width=100, command=self._browse_cli).grid(
            row=2, column=2, sticky="e", padx=(0, 14), pady=(0, 12)
        )

        ctk.CTkLabel(form, text="Zielordner", font=theme.font(12, "bold"), anchor="w").grid(
            row=3, column=0, sticky="w", padx=14, pady=(0, 4)
        )
        self.entry_target = ctk.CTkEntry(form, placeholder_text="z. B. D:\\Fotos")
        self.entry_target.grid(row=4, column=0, columnspan=2, sticky="ew", padx=(14, 8), pady=(0, 12))
        ctk.CTkButton(form, text="Wählen …", width=100, command=self._browse_target).grid(
            row=4, column=2, sticky="e", padx=(0, 14), pady=(0, 12)
        )

        actions = ctk.CTkFrame(self.window, fg_color="transparent")
        actions.grid(row=3, column=0, sticky="ew", padx=24, pady=12)
        actions.grid_columnconfigure(0, weight=1)
        self.btn_login = ctk.CTkButton(
            actions,
            text="Bei Proton anmelden",
            width=180,
            fg_color=theme.ACCENT,
            command=self._login,
        )
        self.btn_login.grid(row=0, column=1, padx=(0, 8))
        ctk.CTkButton(actions, text="Speichern", width=120, command=self._save).grid(row=0, column=2)

        self.status = ctk.CTkLabel(
            self.window, text="", font=theme.font(11), text_color=theme.MUTED, anchor="w"
        )
        self.status.grid(row=4, column=0, sticky="w", padx=24, pady=(0, 6))

        # Öffnet der Browser den Login nicht von selbst, hilft dieser Block weiter.
        self.link_frame = ctk.CTkFrame(self.window, fg_color="transparent")
        self.link_frame.grid(row=5, column=0, sticky="ew", padx=24, pady=(0, 4))
        self.link_frame.grid_columnconfigure(0, weight=1)
        self.link_entry = ctk.CTkEntry(self.link_frame, placeholder_text="Anmeldelink")
        self.link_entry.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self.btn_open_link = ctk.CTkButton(
            self.link_frame, text="Im Browser öffnen", width=150, command=self._open_login_url
        )
        self.btn_open_link.grid(row=0, column=1, sticky="e")
        self.link_frame.grid_remove()
        self._login_url = ""

        ctk.CTkLabel(
            self.window,
            text=(
                "Hinweis: Drittanbieter-Anwendung, nicht von Proton unterstützt. "
                "Der Login erfolgt im Browser; die App speichert kein Passwort."
            ),
            font=theme.font(10),
            text_color=theme.MUTED,
            anchor="w",
            justify="left",
            wraplength=620,
        ).grid(row=6, column=0, sticky="w", padx=24, pady=(0, 16))

        self._fill()
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.after(200, self.window.grab_set)

    def _fill(self) -> None:
        self.entry_cli.delete(0, "end")
        self.entry_cli.insert(0, self.app.config.cli_path)
        self.entry_target.delete(0, "end")
        self.entry_target.insert(0, self.app.config.target_dir)

    def _browse_cli(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.window,
            title="proton-drive CLI wählen",
            filetypes=[("Proton Drive CLI", "proton-drive*"), ("Programme", "*.exe"), ("Alle Dateien", "*.*")],
        )
        if path:
            self.entry_cli.delete(0, "end")
            self.entry_cli.insert(0, path)

    def _browse_target(self) -> None:
        path = filedialog.askdirectory(parent=self.window, title="Zielordner wählen")
        if path:
            self.entry_target.delete(0, "end")
            self.entry_target.insert(0, path)

    def _login(self) -> None:
        self._save(silent=True)
        self._login_url = ""
        self.link_frame.grid_remove()
        if self.app.login_async():
            self.btn_login.configure(state="disabled", text="Login läuft …")
            self.status.configure(text="Der Browser öffnet sich. Bitte dort anmelden …")
        else:
            self.status.configure(text="Login konnte nicht gestartet werden.")

    def show_login_url(self, url: str) -> None:
        """Zeigt den Anmeldelink an, falls sich der Browser nicht öffnet."""
        if not url or url == self._login_url:
            return
        self._login_url = url
        self.link_entry.delete(0, "end")
        self.link_entry.insert(0, url)
        self.link_frame.grid()
        self.status.configure(
            text="Falls sich der Browser nicht öffnet: Link kopieren oder hier öffnen."
        )
        logger.info("Anmeldelink in der Oberfläche angezeigt")

    def _open_login_url(self) -> None:
        url = self._login_url or self.link_entry.get().strip()
        if not url:
            return
        try:
            if not webbrowser.open(url, new=2):
                self.status.configure(text="Browser konnte nicht geöffnet werden – bitte Link kopieren.")
        except Exception as exc:
            self.status.configure(text=f"Browser konnte nicht geöffnet werden: {exc}")

    def login_finished(self, ok: bool) -> None:
        self.btn_login.configure(state="normal", text="Bei Proton anmelden")
        if ok:
            self.status.configure(text="Anmeldung erfolgreich.")
            self.link_frame.grid_remove()
        else:
            self.status.configure(text="Anmeldung nicht abgeschlossen. Bitte erneut versuchen.")

    def _save(self, silent: bool = False) -> None:
        cli_path = self.entry_cli.get().strip()
        target = self.entry_target.get().strip()
        self.app.update_config(cli_path=cli_path, target_dir=target)
        if not silent:
            self.status.configure(text="Gespeichert.")
            self.close()

    def close(self) -> None:
        try:
            self.window.grab_release()
        except Exception:
            pass
        self.window.destroy()
        if self.on_close is not None:
            self.on_close()
