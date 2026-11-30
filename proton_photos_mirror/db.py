"""SQLite-Index: Läufe, Batches, Fotos, Fehler und Album-Verknüpfungen.

Die Datenbank ist gleichzeitig das Journal für abgebrochene Läufe: Ein Batch
wird *vor* dem Download dauerhaft eingetragen, „present" erst nach der
Verifikation. Nach einem Absturz ist damit eindeutig, was noch fehlt.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from threading import RLock
from typing import Any

from .config import CONFIG_SCHEMA_VERSION
from .util import from_iso, to_iso, utcnow

DB_SCHEMA_VERSION = CONFIG_SCHEMA_VERSION

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at       TEXT NOT NULL,
    finished_at      TEXT,
    status           TEXT NOT NULL CHECK (status IN ('running','completed','aborted','interrupted','error')),
    trigger          TEXT NOT NULL,
    planned_count    INTEGER NOT NULL DEFAULT 0,
    planned_bytes    INTEGER NOT NULL DEFAULT 0,
    downloaded_count INTEGER NOT NULL DEFAULT 0,
    downloaded_bytes INTEGER NOT NULL DEFAULT 0,
    skipped_count    INTEGER NOT NULL DEFAULT 0,
    failed_count     INTEGER NOT NULL DEFAULT 0,
    trashed_count    INTEGER NOT NULL DEFAULT 0,
    error            TEXT
);

CREATE TABLE IF NOT EXISTS batches (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id         INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    month          TEXT NOT NULL,
    kind           TEXT NOT NULL CHECK (kind IN ('photo','live_video')),
    uids_json      TEXT NOT NULL,
    expected_bytes INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL CHECK (status IN ('pending','running','done','failed')),
    created_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS photos (
    uid           TEXT PRIMARY KEY,
    name          TEXT NOT NULL DEFAULT '',
    size          INTEGER NOT NULL DEFAULT 0,
    capture_time  TEXT,
    kind          TEXT NOT NULL CHECK (kind IN ('photo','live_video')),
    state         TEXT NOT NULL CHECK (state IN ('pending','present','failed','trashed','changed')),
    local_relpath TEXT,
    sha1          TEXT,
    parent_uid    TEXT,
    first_seen_at TEXT NOT NULL,
    downloaded_at TEXT,
    trashed_at    TEXT,
    last_error    TEXT
);

CREATE TABLE IF NOT EXISTS failures (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id     INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    uid        TEXT,
    stage      TEXT NOT NULL,
    message    TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS albums (
    uid         TEXT PRIMARY KEY,
    name        TEXT,
    photo_count INTEGER,
    updated_at  TEXT
);

CREATE TABLE IF NOT EXISTS album_photos (
    album_uid TEXT NOT NULL,
    photo_uid TEXT NOT NULL,
    added_at  TEXT,
    PRIMARY KEY (album_uid, photo_uid)
);

CREATE INDEX IF NOT EXISTS idx_photos_state ON photos(state);
CREATE INDEX IF NOT EXISTS idx_photos_capture ON photos(capture_time);
CREATE INDEX IF NOT EXISTS idx_batches_run ON batches(run_id);
CREATE INDEX IF NOT EXISTS idx_failures_run ON failures(run_id);
"""

_ALLOWED_RUN_COLUMNS = {
    "finished_at",
    "status",
    "planned_count",
    "planned_bytes",
    "downloaded_count",
    "downloaded_bytes",
    "skipped_count",
    "failed_count",
    "trashed_count",
    "error",
}


class Database:
    """Dünne, thread-sichere Fassade über SQLite (eine Verbindung pro Aufruf)."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._lock = RLock()

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.path), timeout=30.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=30000")
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------ Grundlagen
    def initialize(self) -> None:
        with self.connection() as conn:
            conn.executescript(SCHEMA)
            row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES('schema_version', ?)",
                    (str(DB_SCHEMA_VERSION),),
                )
            else:
                version = int(row["value"])
                if version > DB_SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Die Datenbank wurde mit einer neueren Version erstellt (Schema {version})."
                    )
                if version < DB_SCHEMA_VERSION:
                    conn.execute(
                        "UPDATE meta SET value = ? WHERE key = 'schema_version'",
                        (str(DB_SCHEMA_VERSION),),
                    )

    def schema_version(self) -> int:
        with self.connection() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        return int(row["value"]) if row else 0

    def set_meta(self, key: str, value: str) -> None:
        with self.connection() as conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def get_meta(self, key: str) -> str | None:
        with self.connection() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    # ------------------------------------------------------------------ Runs
    def start_run(self, trigger: str) -> int:
        with self.connection() as conn:
            cursor = conn.execute(
                "INSERT INTO runs(started_at, status, trigger) VALUES(?, 'running', ?)",
                (to_iso(utcnow()), trigger),
            )
            return int(cursor.lastrowid)

    def finish_run(self, run_id: int, status: str, **counters: Any) -> None:
        fields: dict[str, Any] = {key: value for key, value in counters.items() if key in _ALLOWED_RUN_COLUMNS}
        fields["status"] = status
        fields["finished_at"] = to_iso(utcnow())
        assignments = ", ".join(f"{key} = ?" for key in fields)
        values = list(fields.values()) + [run_id]
        with self.connection() as conn:
            conn.execute(f"UPDATE runs SET {assignments} WHERE id = ?", values)

    def mark_interrupted_runs(self) -> int:
        with self.connection() as conn:
            cursor = conn.execute(
                "UPDATE runs SET status = 'interrupted', finished_at = ? WHERE status = 'running'",
                (to_iso(utcnow()),),
            )
            return cursor.rowcount or 0

    def last_success(self) -> sqlite3.Row | None:
        with self.connection() as conn:
            return conn.execute(
                "SELECT * FROM runs WHERE status = 'completed' ORDER BY finished_at DESC LIMIT 1"
            ).fetchone()

    def prune_runs(self, keep: int = 500) -> int:
        """Löscht alte Läufe samt Batches/Fehlern.

        Ohne diese Kürzung wächst ``runs`` unbegrenzt – bei einer
        Wiederholungsschleife kostete das schon einmal über 200 MB.
        """
        if keep <= 0:
            return 0
        with self.connection() as conn:
            keep_ids = {
                int(row["id"])
                for row in conn.execute("SELECT id FROM runs ORDER BY id DESC LIMIT ?", (keep,))
            }
            last_ok = conn.execute(
                "SELECT id FROM runs WHERE status = 'completed' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if last_ok is not None:
                keep_ids.add(int(last_ok["id"]))
            if not keep_ids:
                return 0
            placeholders = ", ".join("?" for _ in keep_ids)
            cursor = conn.execute(
                f"DELETE FROM runs WHERE id NOT IN ({placeholders})", tuple(sorted(keep_ids))
            )
            return int(cursor.rowcount or 0)

    def compact(self) -> None:
        """Gibt ungenutzten Platz frei, nachdem Läufe gelöscht wurden."""
        with self.connection() as conn:
            conn.execute("VACUUM")

    def recent_runs(self, limit: int = 20) -> list[sqlite3.Row]:
        with self.connection() as conn:
            return conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    def run(self, run_id: int) -> sqlite3.Row | None:
        with self.connection() as conn:
            return conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()

    # --------------------------------------------------------------- Batches
    def create_batch(
        self,
        run_id: int,
        month: str,
        kind: str,
        uids: Iterable[str],
        expected_bytes: int,
    ) -> int:
        import json

        with self.connection() as conn:
            cursor = conn.execute(
                "INSERT INTO batches(run_id, month, kind, uids_json, expected_bytes, status, created_at)"
                " VALUES(?, ?, ?, ?, ?, 'pending', ?)",
                (run_id, month, kind, json.dumps(list(uids)), int(expected_bytes), to_iso(utcnow())),
            )
            return int(cursor.lastrowid)

    def set_batch_status(self, batch_id: int, status: str) -> None:
        with self.connection() as conn:
            conn.execute("UPDATE batches SET status = ? WHERE id = ?", (status, batch_id))

    def open_batches(self) -> list[sqlite3.Row]:
        with self.connection() as conn:
            return conn.execute(
                "SELECT * FROM batches WHERE status IN ('pending','running') ORDER BY id"
            ).fetchall()

    # ---------------------------------------------------------------- Fotos
    def upsert_pending(
        self,
        uid: str,
        name: str,
        size: int,
        capture_time: datetime | None,
        kind: str = "photo",
        sha1: str | None = None,
        parent_uid: str | None = None,
    ) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO photos(uid, name, size, capture_time, kind, state, sha1, parent_uid, first_seen_at)
                VALUES(?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                ON CONFLICT(uid) DO UPDATE SET
                    name = excluded.name,
                    size = excluded.size,
                    capture_time = excluded.capture_time,
                    kind = excluded.kind,
                    sha1 = COALESCE(excluded.sha1, photos.sha1),
                    parent_uid = COALESCE(excluded.parent_uid, photos.parent_uid),
                    state = 'pending',
                    last_error = NULL
                """,
                (uid, name, int(size), to_iso(capture_time), kind, sha1, parent_uid, to_iso(utcnow())),
            )

    def mark_present(
        self,
        uid: str,
        relpath: str,
        size: int | None = None,
        sha1: str | None = None,
        name: str | None = None,
    ) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                UPDATE photos SET
                    state = 'present',
                    local_relpath = ?,
                    size = COALESCE(?, size),
                    sha1 = COALESCE(?, sha1),
                    name = COALESCE(?, name),
                    downloaded_at = ?,
                    last_error = NULL
                WHERE uid = ?
                """,
                (relpath, size, sha1, name, to_iso(utcnow()), uid),
            )

    def mark_pending(self, uid: str, error: str | None = None) -> None:
        with self.connection() as conn:
            conn.execute(
                "UPDATE photos SET state = 'pending', last_error = COALESCE(?, last_error) WHERE uid = ?",
                (error[:2000] if error else None, uid),
            )

    def mark_failed(self, uid: str, error: str) -> None:
        with self.connection() as conn:
            conn.execute(
                "UPDATE photos SET state = 'failed', last_error = ? WHERE uid = ?",
                (error[:2000], uid),
            )

    def mark_changed(self, uid: str, error: str) -> None:
        with self.connection() as conn:
            conn.execute(
                "UPDATE photos SET state = 'changed', last_error = ? WHERE uid = ?",
                (error[:2000], uid),
            )

    def mark_trashed(self, uid: str, relpath: str | None) -> None:
        with self.connection() as conn:
            conn.execute(
                "UPDATE photos SET state = 'trashed', local_relpath = COALESCE(?, local_relpath),"
                " trashed_at = ?, last_error = NULL WHERE uid = ?",
                (relpath, to_iso(utcnow()), uid),
            )

    def photo(self, uid: str) -> sqlite3.Row | None:
        with self.connection() as conn:
            return conn.execute("SELECT * FROM photos WHERE uid = ?", (uid,)).fetchone()

    def photo_at_relpath(self, relpath: str) -> sqlite3.Row | None:
        with self.connection() as conn:
            return conn.execute(
                "SELECT * FROM photos WHERE local_relpath = ? AND state IN ('present','changed') LIMIT 1",
                (relpath,),
            ).fetchone()

    def photos_by_state(self, state: str) -> list[sqlite3.Row]:
        with self.connection() as conn:
            return conn.execute(
                "SELECT * FROM photos WHERE state = ? ORDER BY capture_time, uid", (state,)
            ).fetchall()

    def present_map(self) -> dict[str, sqlite3.Row]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM photos WHERE state IN ('present','changed')"
            ).fetchall()
        return {row["uid"]: row for row in rows}

    def known_uids(self) -> set[str]:
        with self.connection() as conn:
            rows = conn.execute("SELECT uid FROM photos").fetchall()
        return {row["uid"] for row in rows}

    def counts(self) -> dict[str, int]:
        result = {"pending": 0, "present": 0, "failed": 0, "trashed": 0, "changed": 0}
        with self.connection() as conn:
            for row in conn.execute("SELECT state, COUNT(*) AS c FROM photos GROUP BY state"):
                result[row["state"]] = int(row["c"])
        result["total"] = sum(value for key, value in result.items() if key != "total")
        return result

    def present_bytes(self) -> int:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(size), 0) AS total FROM photos WHERE state IN ('present','changed')"
            ).fetchone()
        return int(row["total"])

    def downloaded_since(self, moment: datetime) -> tuple[int, int]:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c, COALESCE(SUM(size),0) AS b FROM photos"
                " WHERE downloaded_at IS NOT NULL AND downloaded_at >= ?",
                (to_iso(moment),),
            ).fetchone()
        return int(row["c"]), int(row["b"])

    # --------------------------------------------------------------- Fehler
    def record_failure(self, run_id: int, uid: str | None, stage: str, message: str) -> None:
        with self.connection() as conn:
            conn.execute(
                "INSERT INTO failures(run_id, uid, stage, message, created_at) VALUES(?, ?, ?, ?, ?)",
                (run_id, uid, stage, message[:2000], to_iso(utcnow())),
            )

    def failures_for_run(self, run_id: int) -> list[sqlite3.Row]:
        with self.connection() as conn:
            return conn.execute(
                "SELECT * FROM failures WHERE run_id = ? ORDER BY id", (run_id,)
            ).fetchall()

    def recent_failures(self, limit: int = 200) -> list[sqlite3.Row]:
        with self.connection() as conn:
            return conn.execute(
                "SELECT * FROM failures ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()

    # --------------------------------------------------------------- Alben
    def sync_albums(self, links: Iterable[tuple[str, str, str | None]]) -> None:
        """Ersetzt die Album-Verknüpfungen der aktuellen Timeline."""
        with self.connection() as conn:
            conn.execute("DELETE FROM album_photos")
            payload = [(album, photo, added) for photo, album, added in links]
            conn.executemany(
                "INSERT OR IGNORE INTO album_photos(album_uid, photo_uid, added_at) VALUES(?, ?, ?)",
                payload,
            )
            conn.executemany(
                "INSERT OR IGNORE INTO albums(uid) VALUES(?)",
                [(album_uid,) for album_uid, _photo_uid, _added_at in payload],
            )
            # Alben ohne Verknüpfung entfernen. Das räumt auch die Reste einer
            # früheren Version auf, die hier versehentlich Foto-UIDs eingetragen hat.
            conn.execute(
                "DELETE FROM albums WHERE uid NOT IN (SELECT DISTINCT album_uid FROM album_photos)"
            )

    def album_count(self) -> int:
        with self.connection() as conn:
            row = conn.execute("SELECT COUNT(*) AS c FROM albums").fetchone()
        return int(row["c"])

    # --------------------------------------------------------------- Backup
    def backup(self, directory: Path | str | None = None, keep: int = 3) -> Path | None:
        target_dir = Path(directory) if directory else self.path.parent / "backups"
        target_dir.mkdir(parents=True, exist_ok=True)
        stamp = utcnow().strftime("%Y%m%d-%H%M%S")
        temporary = target_dir / f".sync_history-{stamp}.db"
        if temporary.exists():
            temporary.unlink()
        with self.connection() as conn:
            conn.execute("VACUUM INTO ?", (str(temporary),))
        destination = target_dir / f"sync_history-{stamp}.db"
        temporary.replace(destination)
        backups = sorted(target_dir.glob("sync_history-*.db"))
        for old in backups[:-keep] if keep > 0 else backups:
            try:
                old.unlink()
            except OSError:
                pass
        return destination

    # ------------------------------------------------------------- Hilfen
    def add_present_from_scan(
        self,
        uid: str,
        name: str,
        size: int,
        capture_time: datetime | None,
        relpath: str,
    ) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO photos(uid, name, size, capture_time, kind, state, local_relpath, first_seen_at, downloaded_at)
                VALUES(?, ?, ?, ?, 'photo', 'present', ?, ?, ?)
                ON CONFLICT(uid) DO UPDATE SET
                    state = 'present',
                    local_relpath = excluded.local_relpath,
                    size = excluded.size,
                    downloaded_at = COALESCE(photos.downloaded_at, excluded.downloaded_at)
                """,
                (uid, name, int(size), to_iso(capture_time), relpath, to_iso(utcnow()), to_iso(utcnow())),
            )

    def last_run_started(self) -> datetime | None:
        with self.connection() as conn:
            row = conn.execute("SELECT started_at FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        return from_iso(row["started_at"]) if row else None
