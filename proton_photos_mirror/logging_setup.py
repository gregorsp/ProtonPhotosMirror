"""Logging: Ringpuffer für die GUI, lokale Datei, optionales Ziel-Log."""

from __future__ import annotations

import logging
import sys
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path
from threading import Lock
from typing import Callable

LOGGER_NAME = "ppm"
LOG_FORMAT = "%(asctime)s  %(levelname)-7s  %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
MAX_BYTES = 5 * 1024 * 1024
BACKUP_COUNT = 3


class RingBufferHandler(logging.Handler):
    """Hält die letzten Logzeilen für die GUI-Konsole bereit."""

    def __init__(self, capacity: int = 5000, sink: Callable[[str], None] | None = None) -> None:
        super().__init__()
        self._lock = Lock()
        self._records: deque[str] = deque(maxlen=capacity)
        self._sink = sink
        self.setFormatter(logging.Formatter(LOG_FORMAT, DATE_FORMAT))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
        except Exception:  # pragma: no cover – Logging darf nie crashen
            return
        with self._lock:
            self._records.append(message)
        if self._sink is not None:
            try:
                self._sink(message)
            except Exception:
                pass

    def snapshot(self) -> list[str]:
        with self._lock:
            return list(self._records)

    def clear(self) -> None:
        with self._lock:
            self._records.clear()


_state_lock = Lock()
_ring: RingBufferHandler | None = None
_file_handler: RotatingFileHandler | None = None
_target_handler: RotatingFileHandler | None = None
_target_path: Path | None = None
_configured = False


def _root() -> logging.Logger:
    return logging.getLogger(LOGGER_NAME)


def configure(local_log_dir: Path | str, level: str = "INFO", sink: Callable[[str], None] | None = None) -> RingBufferHandler:
    """Initialisiert das Logging genau einmal pro Prozess."""
    global _ring, _file_handler, _configured
    with _state_lock:
        if _configured and _ring is not None:
            _ring._sink = sink
            _root().setLevel(getattr(logging, str(level).upper(), logging.INFO))
            return _ring

        logger = _root()
        logger.setLevel(getattr(logging, str(level).upper(), logging.INFO))
        logger.propagate = False
        for handler in list(logger.handlers):
            logger.removeHandler(handler)

        _ring = RingBufferHandler(sink=sink)
        logger.addHandler(_ring)

        directory = Path(local_log_dir)
        try:
            directory.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                directory / "proton-mirror.log",
                maxBytes=MAX_BYTES,
                backupCount=BACKUP_COUNT,
                encoding="utf-8",
            )
            handler.setFormatter(logging.Formatter(LOG_FORMAT, DATE_FORMAT))
            logger.addHandler(handler)
            _file_handler = handler
        except OSError:
            logger.addHandler(logging.NullHandler())

        _configured = True
        return _ring


def set_level(level: str) -> None:
    _root().setLevel(getattr(logging, str(level).upper(), logging.INFO))


def get_ring() -> RingBufferHandler:
    if _ring is None:
        raise RuntimeError("Logging wurde noch nicht konfiguriert")
    return _ring


def attach_target_log(path: Path | str) -> bool:
    """Zweites Logfile im Zielordner (best effort, Ziel kann fehlen)."""
    global _target_handler, _target_path
    target = Path(path) / "proton_mirror.log"
    with _state_lock:
        if _target_handler is not None and _target_path == target:
            return True
        if _target_handler is not None:
            _detach_locked()
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                target, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8"
            )
            handler.setFormatter(logging.Formatter(LOG_FORMAT, DATE_FORMAT))
            _root().addHandler(handler)
            _target_handler = handler
            _target_path = target
            return True
        except OSError:
            _target_handler = None
            _target_path = None
            return False


def detach_target_log() -> None:
    with _state_lock:
        _detach_locked()


def _detach_locked() -> None:
    global _target_handler, _target_path
    if _target_handler is not None:
        try:
            _root().removeHandler(_target_handler)
            _target_handler.close()
        except Exception:
            pass
    _target_handler = None
    _target_path = None


def target_log_path() -> Path | None:
    return _target_path


def get_logger(name: str = "") -> logging.Logger:
    return _root().getChild(name) if name else _root()


def install_excepthook() -> None:
    """Unbehandelte Ausnahmen landen im Log statt nur auf stderr."""

    def _hook(exc_type, exc_value, exc_tb):  # type: ignore[no-untyped-def]
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        get_logger("crash").critical("Unbehandelte Ausnahme", exc_info=(exc_type, exc_value, exc_tb))

    sys.excepthook = _hook
