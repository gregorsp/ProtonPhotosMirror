"""System-Tray über pystray (best effort, mit sauberem Fallback)."""

from __future__ import annotations

import threading
from collections.abc import Callable

from ..logging_setup import get_logger

logger = get_logger("tray")

PAUSE_HOURS = (1, 2, 4, 8, 12, 24, 48)


class TrayController:
    """Kapselt pystray; scheitert das, bleibt die App über die Taskleiste nutzbar."""

    def __init__(
        self,
        *,
        on_show: Callable[[], None],
        on_quit: Callable[[], None],
        on_sync: Callable[[], None],
        on_stop: Callable[[], None],
        on_pause: Callable[[float], None],
        on_resume: Callable[[], None],
        on_retry: Callable[[], None],
        dispatch: Callable[[Callable[[], None]], None],
    ) -> None:
        self.available = False
        self._icon = None
        self._dispatch = dispatch
        try:
            import pystray
            from PIL import Image, ImageDraw
        except Exception as exc:  # pragma: no cover - optionale Abhängigkeit
            logger.warning("Tray nicht verfügbar: %s", exc)
            return

        image = self._build_image(Image, ImageDraw)
        pause_menu = pystray.Menu(
            *[
                pystray.MenuItem(
                    f"{hours} Stunde(n)",
                    self._wrap(lambda hours=hours: on_pause(hours)),
                )
                for hours in PAUSE_HOURS
            ]
        )
        menu = pystray.Menu(
            pystray.MenuItem("Fenster öffnen", self._wrap(on_show), default=True),
            pystray.MenuItem("Jetzt spiegeln", self._wrap(on_sync)),
            pystray.MenuItem("Sync stoppen", self._wrap(on_stop)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Pausieren", pause_menu),
            pystray.MenuItem("Fortsetzen", self._wrap(on_resume)),
            pystray.MenuItem("Fehlgeschlagene wiederholen", self._wrap(on_retry)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Beenden", self._wrap(on_quit)),
        )
        try:
            self._icon = pystray.Icon("proton-photos-mirror", image, "Proton Photos Mirror", menu)
            try:
                self._icon.run_detached()
            except Exception:
                threading.Thread(target=self._icon.run, name="ppm-tray", daemon=True).start()
            self.available = True
            logger.info("System-Tray aktiv")
        except Exception as exc:  # pragma: no cover
            logger.warning("System-Tray konnte nicht gestartet werden: %s", exc)
            self._icon = None

    def _wrap(self, callback: Callable[[], None]):
        def _handler(icon=None, item=None) -> None:
            try:
                self._dispatch(callback)
            except Exception:
                logger.debug("Tray-Callback fehlgeschlagen", exc_info=True)

        return _handler

    @staticmethod
    def _build_image(image_module, draw_module):
        size = 64
        image = image_module.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = draw_module.Draw(image)
        draw.rounded_rectangle((4, 4, size - 4, size - 4), radius=14, fill=(86, 97, 240, 255))
        draw.ellipse((18, 22, 46, 50), fill=(255, 255, 255, 235))
        draw.ellipse((25, 29, 39, 43), fill=(86, 97, 240, 255))
        draw.rectangle((20, 16, 44, 22), fill=(255, 255, 255, 235))
        return image

    def notify(self, message: str) -> None:
        if not self._icon:
            return
        try:
            self._icon.notify(message, "Proton Photos Mirror")
        except Exception:
            logger.debug("Tray-Benachrichtigung fehlgeschlagen", exc_info=True)

    def stop(self) -> None:
        if self._icon is not None:
            try:
                self._icon.stop()
            except Exception:
                pass
            self._icon = None
