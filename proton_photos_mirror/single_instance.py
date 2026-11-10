"""Ein-Instanz-Sperre über einen lokalen Socket."""

from __future__ import annotations

import json
import os
import socket
import threading
from collections.abc import Callable
from pathlib import Path

from .logging_setup import get_logger

logger = get_logger("instance")


class SingleInstance:
    """Verhindert zwei gleichzeitig laufende Fenster und holt das alte nach vorn."""

    def __init__(self, directory: Path) -> None:
        self.path = Path(directory) / "instance.json"
        self._socket: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def acquire(self) -> bool:
        if self._notify_existing():
            return False
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", 0))
            sock.listen(2)
        except OSError as exc:
            logger.warning("Ein-Instanz-Sperre konnte nicht angelegt werden: %s", exc)
            return False
        port = int(sock.getsockname()[1])
        try:
            self.path.write_text(
                json.dumps({"pid": os.getpid(), "port": port}), encoding="utf-8"
            )
        except OSError:
            sock.close()
            return False
        self._socket = sock
        return True

    def _notify_existing(self) -> bool:
        if not self.path.exists():
            return False
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            port = int(data["port"])
            with socket.create_connection(("127.0.0.1", port), timeout=1.5) as connection:
                connection.sendall(b"SHOW\n")
            return True
        except (OSError, ValueError, KeyError, TypeError):
            try:
                self.path.unlink()
            except OSError:
                pass
            return False

    def notify_existing(self) -> bool:
        return self._notify_existing()

    def listen(self, on_show: Callable[[], None]) -> None:
        if self._socket is None:
            return

        def _loop() -> None:
            assert self._socket is not None
            while not self._stop.is_set():
                try:
                    connection, _ = self._socket.accept()
                except OSError:
                    break
                try:
                    payload = connection.recv(64)
                    if b"SHOW" in payload:
                        try:
                            on_show()
                        except Exception:  # pragma: no cover
                            logger.debug("Show-Callback fehlgeschlagen", exc_info=True)
                finally:
                    connection.close()

        self._thread = threading.Thread(target=_loop, name="ppm-instance", daemon=True)
        self._thread.start()

    def release(self) -> None:
        self._stop.set()
        if self._socket is not None:
            try:
                self._socket.close()
            except OSError:
                pass
        self._socket = None
        try:
            self.path.unlink()
        except OSError:
            pass
