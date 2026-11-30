"""Regressionstests für die Wiederholungs-Sperre, Abbrüche und die Lauf-Historie.

Hintergrund: Ohne Wiederholungs-Sperre startete ein sofort scheiternder Lauf im
Sekundentakt neu. In 15 Tagen entstanden so über 170.000 Fehlläufe, eine 200 MB
große Datenbank und eine dauerhaft blockierte Foto-Timeline.
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from queue import Queue

import pytest

from proton_photos_mirror.cli import CLIError
from proton_photos_mirror.config import Config
from proton_photos_mirror.drive import TargetStatus
from proton_photos_mirror.scheduler import (
    AUTH_BACKOFF_SECONDS,
    FAILURE_BACKOFF_SECONDS,
    Scheduler,
)
from proton_photos_mirror.workers import SyncWorker


class _Clock:
    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def _make_scheduler(clock: _Clock, *, interval: str = "6h", auto: bool = True):
    triggered: list[str] = []
    config = Config(target_dir="/tmp/ziel", auto_enabled=auto, interval=interval, pause_until=None)
    ready = TargetStatus(
        path="/tmp/ziel", exists=True, is_dir=True, writable=True, free_bytes=10**12
    )
    last_success = {"value": clock.now - timedelta(days=15)}

    scheduler = Scheduler(
        lambda: config,
        lambda: last_success["value"],
        triggered.append,
        now_fn=clock,
        drive_provider=lambda _path: ready,
        tick_seconds=0.01,
    )
    return scheduler, triggered, last_success


# --------------------------------------------------------------- Wiederholung
def test_scheduler_does_not_retrigger_every_tick_after_failure():
    """Der Kernfehler: ein gescheiterter Lauf wurde jede Sekunde neu gestartet."""
    clock = _Clock()
    scheduler, triggered, _ = _make_scheduler(clock)

    scheduler.tick()
    assert triggered == ["schedule"], "erster Tick muss den fälligen Lauf starten"

    # Der Lauf scheitert sofort (z. B. abgelaufener Login).
    scheduler.set_busy(False)
    scheduler.note_run_finished(False, error_kind="auth")

    for _ in range(30):
        clock.advance(1)
        scheduler.tick()
    assert triggered == ["schedule"], "nach einem Fehler darf nicht im Sekundentakt wiederholt werden"

    # Erst nach Ablauf der Sperre geht es weiter.
    clock.advance(AUTH_BACKOFF_SECONDS)
    scheduler.tick()
    assert len(triggered) == 2


def test_scheduler_backoff_grows_with_consecutive_failures():
    clock = _Clock()
    scheduler, triggered, _ = _make_scheduler(clock)

    delays = []
    for index in range(len(FAILURE_BACKOFF_SECONDS) + 2):
        scheduler.note_run_finished(False, error_kind="network")
        not_before = scheduler.retry_not_before
        delays.append(int((not_before - clock.now).total_seconds()))
        clock.advance(delays[-1] + 1)

    assert delays[: len(FAILURE_BACKOFF_SECONDS)] == list(FAILURE_BACKOFF_SECONDS)
    assert delays[-1] == FAILURE_BACKOFF_SECONDS[-1], "die Wartezeit ist nach oben begrenzt"


def test_scheduler_success_clears_backoff():
    clock = _Clock()
    scheduler, triggered, _ = _make_scheduler(clock)

    scheduler.note_run_finished(False, error_kind="network")
    assert scheduler.retry_not_before is not None

    clock.advance(10)
    scheduler.tick()
    assert triggered == [], "während der Sperre darf nichts starten"

    scheduler.note_run_finished(True)
    assert scheduler.retry_not_before is None
    assert scheduler.consecutive_failures == 0


def test_scheduler_abort_does_not_restart_immediately():
    clock = _Clock()
    scheduler, triggered, _ = _make_scheduler(clock)

    scheduler.note_run_finished(False, error_kind="aborted")
    clock.advance(1)
    scheduler.tick()
    assert triggered == []


def test_next_run_at_shows_retry_time():
    clock = _Clock()
    scheduler, _, _ = _make_scheduler(clock)

    scheduler.note_run_finished(False, error_kind="network")
    expected = clock.now + timedelta(seconds=FAILURE_BACKOFF_SECONDS[0])
    assert scheduler.next_run_at() == expected
    assert scheduler.state().next_run_at == expected


# ---------------------------------------------------------------- Timeline
def test_fetch_timeline_reports_abort_not_network_error(fake_state, make_cli):
    """Ein Abbruch darf nicht als „Cloud nicht erreichbar" gemeldet werden."""
    stop = threading.Event()
    stop.set()
    cli = make_cli()

    with pytest.raises(CLIError) as excinfo:
        cli.fetch_timeline(stop_event=stop)

    assert excinfo.value.kind == "aborted"


def test_worker_marks_stopped_run_as_interrupted(fake_state, make_cli, database, tmp_path):
    from support import photo_entity, write_state

    write_state(fake_state, "timeline.json", [photo_entity("u1", "IMG_1.JPG", 4)])
    target = tmp_path / "target"
    target.mkdir()
    stop = threading.Event()
    stop.set()

    worker = SyncWorker(
        db=database,
        cli=make_cli(),
        config=Config(target_dir=str(target), free_space_reserve_gb=0.0),
        target=target,
        events=Queue(),
        stop_event=stop,
        trigger="manual",
    )
    worker.run()

    assert database.recent_runs(1)[0]["status"] == "interrupted"
    assert worker.error_kind == "aborted"


# ------------------------------------------------------------ Lauf-Historie
def test_prune_runs_keeps_newest_and_last_success(database):
    for _ in range(40):
        run_id = database.start_run("schedule")
        database.finish_run(run_id, "error", error="kaputt")
    good = database.start_run("schedule")
    database.finish_run(good, "completed")
    for _ in range(40):
        run_id = database.start_run("schedule")
        database.finish_run(run_id, "error", error="kaputt")

    assert len(database.recent_runs(1000)) == 81

    removed = database.prune_runs(keep=10)
    # Die neuesten 10 Läufe plus der letzte erfolgreiche Lauf (liegt älter).
    assert removed == 70
    assert database.last_success() is not None, "der letzte erfolgreiche Lauf muss erhalten bleiben"
    assert len(database.recent_runs(1000)) == 11


def test_prune_runs_is_noop_for_small_history(database):
    run_id = database.start_run("manual")
    database.finish_run(run_id, "completed")
    assert database.prune_runs(keep=500) == 0
    assert len(database.recent_runs(10)) == 1


# ------------------------------------------------------------------- Alben
def test_sync_albums_stores_album_uids_not_photo_uids(database):
    """Regression: hier wurden einmal Foto-UIDs als Album-UIDs abgelegt."""
    links = [
        ("photo-1", "album-A", "2024-05-01T00:00:00Z"),
        ("photo-2", "album-A", "2024-05-02T00:00:00Z"),
        ("photo-3", "album-B", None),
    ]
    database.sync_albums(links)

    assert database.album_count() == 2
    with database.connection() as conn:
        stored = {row["uid"] for row in conn.execute("SELECT uid FROM albums")}
    assert stored == {"album-A", "album-B"}


def test_sync_albums_removes_stale_album_rows(database):
    """Alben, die keine Verknüpfung mehr haben, verschwinden wieder."""
    database.sync_albums([("photo-1", "album-A", None)])
    with database.connection() as conn:
        # Rest einer früheren, fehlerhaften Version.
        conn.execute("INSERT OR IGNORE INTO albums(uid) VALUES('photo-1')")
    assert database.album_count() == 2

    database.sync_albums([("photo-2", "album-C", None)])

    with database.connection() as conn:
        stored = {row["uid"] for row in conn.execute("SELECT uid FROM albums")}
    assert stored == {"album-C"}
