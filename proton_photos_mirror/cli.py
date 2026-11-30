"""Anbindung an die offizielle ``proton-drive`` CLI.

Sicherheitsregel: Jeder Aufruf läuft durch :meth:`ProtonDriveCLI._validate`.
Erlaubt sind ausschließlich lesende bzw. herunterladende Kommandos sowie der
Browser-Login. Es gibt keinen Codepfad, der Upload, Löschen, Verschieben oder
Umbenennen in der Cloud auslösen könnte.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .logging_setup import get_logger

MIN_VERSION = (0, 9, 0)
MIN_VERSION_TEXT = "0.9.0"

#: Die Timeline einer großen Bibliothek ist ein sehr großer JSON-Block (bei
#: ~57k Fotos rund 140 MB) und braucht mehrere Minuten. Deshalb: großzügiges
#: Gesamtlimit, aber ein enges Stillstandslimit, damit ein echter Hänger nicht
#: mit einem langsamen Lauf verwechselt wird.
TIMELINE_TIMEOUT = 45 * 60
TIMELINE_STALL_TIMEOUT = 10 * 60
CHECK_TIMEOUT = 180
CHECK_STALL_TIMEOUT = 90
PROGRESS_INTERVAL = 1.0

logger = get_logger("cli")

LineCallback = Callable[[str, bool], None]
TickCallback = Callable[[], bool | None]
ProgressCallback = Callable[[int], None]


class CLIError(RuntimeError):
    """Fehler beim Aufruf oder bei der Auswertung der CLI."""

    def __init__(self, kind: str, message: str, details: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.details = details

    def __str__(self) -> str:  # pragma: no cover - nur Anzeige
        if self.details:
            return f"{super().__str__()} ({self.details.strip()[:400]})"
        return super().__str__()


@dataclass
class ProcessResult:
    exit_code: int
    stdout: str
    stderr: str
    interrupted: bool = False
    #: ``"stop"`` (Benutzer/App), ``"timeout"`` (Gesamtlimit) oder ``"stall"``
    #: (keine Ausgabe mehr) – ``None``, wenn der Prozess selbst geendet hat.
    abort_reason: str | None = None
    #: Vom Prozess insgesamt geschriebene Ausgabebytes (Fortschritt).
    output_bytes: int = 0


@dataclass
class DownloadSummary:
    transferred_items: int = 0
    transferred_bytes: int = 0
    skipped_items: int = 0
    failed_items: int = 0
    failures: list[dict] = field(default_factory=list)


@dataclass
class DownloadResult:
    exit_code: int
    summary: DownloadSummary | None
    stdout: str
    stderr: str
    interrupted: bool


def _extract_last_json_object(text: str) -> dict | None:
    """Findet das letzte JSON-Objekt, das bis zum Ende des Textes reicht."""
    stripped = text.strip()
    if not stripped:
        return None
    try:
        value = json.loads(stripped)
        if isinstance(value, dict):
            return value
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    for index, character in enumerate(text):
        if character != "{":
            continue
        try:
            value, end = decoder.raw_decode(text, index)
        except ValueError:
            continue
        if isinstance(value, dict) and not text[end:].strip():
            return value
    return None


def parse_semver(text: str) -> tuple[int, int, int] | None:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


class ProtonDriveCLI:
    """Dünner, testbarer Wrapper um den CLI-Prozess."""

    def __init__(
        self,
        executable: str | os.PathLike[str] | Sequence[str],
        *,
        environment: dict[str, str] | None = None,
    ) -> None:
        if isinstance(executable, (str, os.PathLike)):
            self._prefix = [str(executable)]
        else:
            self._prefix = [str(part) for part in executable]
        self._environment = dict(environment) if environment is not None else None
        self._process: subprocess.Popen[str] | None = None
        self._process_lock = threading.Lock()

    # ------------------------------------------------------------- Metadaten
    @property
    def display_name(self) -> str:
        return " ".join(self._prefix)

    @property
    def executable_path(self) -> Path | None:
        if len(self._prefix) == 1:
            return Path(self._prefix[0])
        return Path(self._prefix[-1])

    def exists(self) -> bool:
        if not self._prefix:
            return False
        candidate = self._prefix[0]
        if os.path.sep in candidate or "/" in candidate:
            return Path(candidate).is_file()
        return shutil.which(candidate) is not None

    # ------------------------------------------------------------- Sicherheit
    @staticmethod
    def _validate(args: list[str]) -> None:
        if args == ["version"]:
            return
        if args == ["auth", "login"]:
            return
        if args == ["filesystem", "list", "/", "--json"]:
            return
        if args == ["photo", "timeline", "-d", "--json"]:
            return
        if len(args) >= 7 and args[:5] == ["photo", "download", "-c", "skip", "--json"]:
            remote_paths = args[5:-1]
            local_folder = args[-1]
            if not remote_paths:
                raise CLIError("protocol", "Download ohne Pfade ist nicht erlaubt")
            if any(not path.startswith("/photos/") for path in remote_paths):
                raise CLIError("protocol", f"Unerlaubter Remotepfad: {remote_paths!r}")
            if ".proton-mirror" not in Path(local_folder).parts:
                raise CLIError("protocol", f"Download außerhalb des Staging-Ordners: {local_folder}")
            return
        raise CLIError("protocol", f"Befehl ist nicht erlaubt: {' '.join(args)}")

    # --------------------------------------------------------------- Ausführen
    def _execute(
        self,
        args: list[str],
        *,
        on_line: LineCallback | None = None,
        on_tick: TickCallback | None = None,
        stop_event: threading.Event | None = None,
        timeout: float | None = None,
        stall_timeout: float | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> ProcessResult:
        self._validate(args)
        command = [*self._prefix, *args]
        logger.debug("Starte CLI: %s", " ".join(command))
        creationflags = 0
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=self._environment,
                creationflags=creationflags,
                start_new_session=sys.platform != "win32",
            )
        except OSError as exc:
            raise CLIError("missing", f"CLI konnte nicht gestartet werden: {exc}", str(exc)) from exc

        with self._process_lock:
            self._process = process

        stdout_lines: list[str] = []
        stderr_lines: list[str] = []
        #: Gemeinsamer Aktivitätsmarker: (Monotonie-Zeitpunkt, Bytes).
        activity = [time.monotonic(), 0]

        def _reader(stream, sink: list[str], is_stderr: bool) -> None:  # type: ignore[no-untyped-def]
            try:
                for raw in iter(stream.readline, ""):
                    sink.append(raw)
                    activity[0] = time.monotonic()
                    activity[1] += len(raw)
                    if on_line is not None:
                        try:
                            on_line(raw.rstrip("\r\n"), is_stderr)
                        except Exception:  # pragma: no cover - Callback darf nicht killen
                            logger.debug("Log-Callback warf eine Ausnahme", exc_info=True)
            finally:
                try:
                    stream.close()
                except Exception:
                    pass

        readers = [
            threading.Thread(target=_reader, args=(process.stdout, stdout_lines, False), daemon=True),
            threading.Thread(target=_reader, args=(process.stderr, stderr_lines, True), daemon=True),
        ]
        for reader in readers:
            reader.start()

        aborted = False
        abort_reason: str | None = None
        started = time.monotonic()
        last_progress = started

        def _report_progress() -> None:
            if on_progress is None:
                return
            try:
                on_progress(activity[1])
            except Exception:  # pragma: no cover
                logger.debug("Fortschritts-Callback warf eine Ausnahme", exc_info=True)

        try:
            while process.poll() is None:
                now = time.monotonic()
                if stop_event is not None and stop_event.is_set():
                    aborted, abort_reason = True, "stop"
                    self._terminate_locked(process)
                    break
                if timeout is not None and now - started > timeout:
                    aborted, abort_reason = True, "timeout"
                    logger.warning("CLI-Aufruf überschritt das Zeitlimit (%.0f s)", timeout)
                    self._terminate_locked(process)
                    break
                if stall_timeout is not None and now - activity[0] > stall_timeout:
                    aborted, abort_reason = True, "stall"
                    logger.warning(
                        "CLI lieferte seit %.0f s keine Ausgabe mehr (%s)",
                        stall_timeout,
                        " ".join(args),
                    )
                    self._terminate_locked(process)
                    break
                if on_progress is not None and now - last_progress >= PROGRESS_INTERVAL:
                    last_progress = now
                    _report_progress()
                if on_tick is not None:
                    try:
                        if on_tick():
                            aborted, abort_reason = True, "stop"
                            self._terminate_locked(process)
                            break
                    except Exception:  # pragma: no cover
                        logger.debug("Tick-Callback warf eine Ausnahme", exc_info=True)
                time.sleep(0.2)
        finally:
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except OSError:
                    pass
            for reader in readers:
                reader.join(timeout=10)
            with self._process_lock:
                self._process = None

        _report_progress()
        stdout = "".join(stdout_lines)
        stderr = "".join(stderr_lines)
        exit_code = process.returncode if process.returncode is not None else -1
        logger.debug("CLI beendet (Code %s, interrupted=%s)", exit_code, aborted)
        return ProcessResult(
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            interrupted=aborted,
            abort_reason=abort_reason,
            output_bytes=activity[1],
        )

    def _terminate_locked(self, process: subprocess.Popen[str]) -> None:
        if process.poll() is not None:
            return
        try:
            process.terminate()
        except OSError:
            return
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except OSError:
                pass

    def terminate(self) -> None:
        """Bricht einen laufenden Aufruf ab (z. B. beim Beenden der App)."""
        with self._process_lock:
            process = self._process
        if process is not None:
            self._terminate_locked(process)

    # ---------------------------------------------------------------- Befehle
    @staticmethod
    def _abort_error(result: ProcessResult, what: str) -> CLIError:
        """Übersetzt einen Abbruch in einen eigenen Fehlertyp (kein Netzfehler)."""
        if result.abort_reason == "timeout":
            return CLIError("timeout", f"{what} hat das Zeitlimit überschritten.")
        if result.abort_reason == "stall":
            return CLIError("stall", f"{what} reagiert nicht mehr – der CLI-Prozess wurde beendet.")
        return CLIError("aborted", f"{what} wurde abgebrochen.")

    def check_version(self, *, stop_event: threading.Event | None = None) -> tuple[int, int, int]:
        result = self._execute(
            ["version"], stop_event=stop_event, timeout=60, stall_timeout=60
        )
        if result.interrupted:
            raise self._abort_error(result, "Die Versionsabfrage")
        if result.exit_code != 0:
            raise CLIError("version", "Die CLI antwortet nicht auf 'version'.", result.stderr)
        version = parse_semver(result.stdout + "\n" + result.stderr)
        if version is None:
            raise CLIError("version", "Die CLI-Version konnte nicht erkannt werden.", result.stdout)
        if version < MIN_VERSION:
            raise CLIError(
                "version",
                f"Die CLI ist zu alt ({'.'.join(map(str, version))}); benötigt wird mindestens {MIN_VERSION_TEXT}.",
                result.stdout,
            )
        return version

    def check_login(self, *, stop_event: threading.Event | None = None) -> bool:
        """Prüft den Login über einen lesenden Aufruf (es gibt kein ``auth status``)."""
        result = self._execute(
            ["filesystem", "list", "/", "--json"],
            stop_event=stop_event,
            timeout=CHECK_TIMEOUT,
            stall_timeout=CHECK_STALL_TIMEOUT,
        )
        if result.interrupted:
            raise self._abort_error(result, "Die Anmelde-Prüfung")
        if result.exit_code == 0:
            return True
        if "You need to login first" in (result.stderr + result.stdout):
            return False
        raise CLIError("network", "Login-Status konnte nicht geprüft werden.", result.stderr or result.stdout)

    def login(self, on_line: LineCallback | None = None) -> bool:
        result = self._execute(["auth", "login"], on_line=on_line)
        if result.exit_code == 0:
            return True
        raise CLIError("auth", "Der Login wurde nicht abgeschlossen.", result.stderr or result.stdout)

    def fetch_timeline(
        self,
        on_line: LineCallback | None = None,
        *,
        on_progress: ProgressCallback | None = None,
        stop_event: threading.Event | None = None,
        timeout: float | None = TIMELINE_TIMEOUT,
        stall_timeout: float | None = TIMELINE_STALL_TIMEOUT,
    ) -> list[dict]:
        """Lädt die Foto-Timeline.

        Die Antwort ist bei großen Bibliotheken sehr umfangreich (gut 100 MB) und
        braucht mehrere Minuten. ``on_progress`` meldet die bisher gelesenen Bytes,
        damit die Oberfläche zeigt, dass der Lauf lebt.
        """
        result = self._execute(
            ["photo", "timeline", "-d", "--json"],
            on_line=on_line,
            on_progress=on_progress,
            stop_event=stop_event,
            timeout=timeout,
            stall_timeout=stall_timeout,
        )
        if result.interrupted:
            raise self._abort_error(result, "Das Laden der Foto-Timeline")
        if result.exit_code != 0:
            raise CLIError("network", "Die Foto-Timeline konnte nicht geladen werden.", result.stderr)
        text = result.stdout.strip()
        if not text:
            raise CLIError("protocol", "Die CLI lieferte keine Timeline zurück.", result.stderr)
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise CLIError("protocol", "Die Timeline-Antwort war kein gültiges JSON.", f"{exc}: {text[:400]}") from exc
        del text
        if not isinstance(payload, list):
            raise CLIError("protocol", "Die Timeline-Antwort hatte ein unerwartetes Format.")
        return payload

    def download(
        self,
        uids: Sequence[str],
        staging_dir: Path,
        *,
        on_line: LineCallback | None = None,
        on_tick: TickCallback | None = None,
        stop_event: threading.Event | None = None,
    ) -> DownloadResult:
        remote_paths = [f"/photos/{uid}" for uid in uids]
        args = ["photo", "download", "-c", "skip", "--json", *remote_paths, str(staging_dir)]
        result = self._execute(args, on_line=on_line, on_tick=on_tick, stop_event=stop_event)

        summary = None
        payload = _extract_last_json_object(result.stdout)
        if payload is not None:
            failures = payload.get("failures")
            summary = DownloadSummary(
                transferred_items=int(payload.get("transferredItems") or 0),
                transferred_bytes=int(payload.get("transferredBytes") or 0),
                skipped_items=int(payload.get("skippedItems") or 0),
                failed_items=int(payload.get("failedItems") or 0),
                failures=failures if isinstance(failures, list) else [],
            )
        return DownloadResult(
            exit_code=result.exit_code,
            summary=summary,
            stdout=result.stdout,
            stderr=result.stderr,
            interrupted=result.interrupted,
        )


def friendly_cli_error(error: CLIError) -> str:
    """Übersetzt technische Fehler in verständliche deutsche Sätze."""
    mapping = {
        "missing": "Die proton-drive CLI wurde nicht gefunden. Bitte den Pfad in den Einstellungen prüfen.",
        "version": "Die installierte CLI-Version wird nicht unterstützt.",
        "auth": "Die Anmeldung bei Proton ist nicht abgeschlossen.",
        "network": "Die Cloud ist gerade nicht erreichbar.",
        "protocol": "Die CLI hat unerwartet geantwortet.",
        "disk": "Auf dem Ziellaufwerk ist nicht genug Platz oder es ist nicht beschreibbar.",
        "aborted": "Der Vorgang wurde abgebrochen.",
        "timeout": "Der Vorgang hat zu lange gedauert und wurde beendet.",
        "stall": "Die CLI hat nicht mehr geantwortet; der Prozess wurde beendet.",
    }
    prefix = mapping.get(error.kind, "Unbekannter Fehler bei der CLI.")
    return f"{prefix} {error}"
