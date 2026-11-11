"""Einstiegspunkt: ``python -m proton_photos_mirror``."""

from __future__ import annotations

import argparse
import json
import sys

from . import __version__
from .app import Application
from .config import app_data_dir
from .logging_setup import get_logger, install_excepthook
from .single_instance import SingleInstance

_CONSOLE_AVAILABLE = sys.stdout is not None


class _NullStream:
    """Ersatz für stdout/stderr im PyInstaller-``--windowed``-Modus."""

    def write(self, *_args, **_kwargs) -> int:
        return 0

    def flush(self) -> None:
        return None

    def isatty(self) -> bool:
        return False


def _ensure_standard_streams() -> None:
    if sys.stdout is None:
        sys.stdout = _NullStream()  # type: ignore[assignment]
    if sys.stderr is None:
        sys.stderr = _NullStream()  # type: ignore[assignment]


def _emit_text(text: str) -> None:
    if _CONSOLE_AVAILABLE:
        try:
            print(text)
        except Exception:
            pass


def _emit_json(payload: dict, app: Application) -> None:
    text = json.dumps(payload, ensure_ascii=True, indent=2)
    if _CONSOLE_AVAILABLE:
        try:
            print(text)
            return
        except Exception:
            pass
    try:
        (app.config_path.parent / "check.json").write_text(text, encoding="utf-8")
    except OSError:
        pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="proton-photos-mirror",
        description="Einweg-Spiegelung der Proton-Drive-Foto-Timeline auf eine lokale Festplatte.",
    )
    parser.add_argument("--tray", action="store_true", help="minimiert im System-Tray starten")
    parser.add_argument("--check", action="store_true", help="nur prüfen (CLI, Login, Ziel) und beenden")
    parser.add_argument("--version", action="store_true", help="Version ausgeben")
    parser.add_argument("--config", default=None, help="alternativer Pfad zur config.json")
    parser.add_argument("--db", default=None, help="alternativer Pfad zur sync_history.db")
    return parser


def _headless_check(app: Application) -> int:
    from .cli import CLIError, friendly_cli_error
    from .drive import inspect_target

    app.startup(start_scheduler=False, preflight=False, recover=False)
    payload: dict = {
        "config": str(app.config_path),
        "db": str(app.db_path),
        "target": app.config.target_dir,
        "cli": app.config.cli_path,
    }
    ok = True
    try:
        if not app.config.cli_path:
            raise CLIError("missing", "Kein CLI-Pfad konfiguriert.")
        cli = app.make_cli()
        if not cli.exists():
            raise CLIError("missing", f"Datei nicht gefunden: {app.config.cli_path}")
        version = cli.check_version()
        payload["version"] = ".".join(map(str, version))
        payload["logged_in"] = bool(cli.check_login())
        ok = payload["logged_in"]
    except CLIError as exc:
        payload["error"] = friendly_cli_error(exc)
        ok = False

    status = inspect_target(app.config.target_dir)
    payload.update(
        {
            "target_ready": status.ready,
            "target_error": status.error,
            "free_bytes": status.free_bytes,
        }
    )
    ok = ok and status.ready
    payload["ok"] = ok
    _emit_json(payload, app)
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    _ensure_standard_streams()
    args = build_parser().parse_args(argv)
    install_excepthook()

    if args.version:
        _emit_text(f"Proton Photos Mirror {__version__}")
        return 0

    if args.check:
        app = Application(config_path=args.config, db_path=args.db)
        try:
            return _headless_check(app)
        finally:
            app.shutdown()

    instance = SingleInstance(app_data_dir())
    if not instance.acquire():
        instance.notify_existing()
        print("Proton Photos Mirror läuft bereits – das Fenster wurde nach vorn geholt.")
        return 0

    app = Application(config_path=args.config, db_path=args.db)
    root = None
    try:
        app.startup()
        import customtkinter as ctk

        from .ui.main_window import MainWindow

        ctk.set_appearance_mode(app.config.appearance)
        ctk.set_default_color_theme("blue")
        root = ctk.CTk()
        window = MainWindow(app, root, start_hidden=args.tray)
        instance.listen(lambda: root.after(0, window.show))
        root.mainloop()
    except Exception:
        get_logger("main").exception("Die Anwendung konnte nicht gestartet werden")
        return 1
    finally:
        app.shutdown()
        instance.release()
        if root is not None:
            try:
                root.destroy()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
