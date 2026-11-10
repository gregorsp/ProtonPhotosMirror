"""Ende-zu-Ende-Tests des Sync-Workers (ohne GUI)."""

from __future__ import annotations

import threading
from queue import Queue

from proton_photos_mirror.config import Config
from proton_photos_mirror.workers import SyncWorker
from support import photo_entity, write_state


def _make_worker(database, cli, target, events: Queue) -> SyncWorker:
    return SyncWorker(
        db=database,
        cli=cli,
        config=Config(target_dir=str(target), free_space_reserve_gb=0.0),
        target=target,
        events=events,
        stop_event=threading.Event(),
        trigger="test",
    )


def _drain(events: Queue) -> list[str]:
    kinds: list[str] = []
    while True:
        try:
            kinds.append(events.get_nowait()["type"])
        except Exception:
            return kinds


def test_worker_completes_run(fake_state, make_cli, database, tmp_path):
    entity = photo_entity("u1", "IMG_1.JPG", 9)
    write_state(fake_state, "timeline.json", [entity])
    target = tmp_path / "target"
    target.mkdir()
    events: Queue = Queue()

    worker = _make_worker(database, make_cli(), target, events)
    worker.run()

    assert (target / "2024" / "05" / "IMG_1.JPG").stat().st_size == 9
    run = database.recent_runs(1)[0]
    assert run["status"] == "completed"
    assert run["downloaded_count"] == 1
    assert run["downloaded_bytes"] == 9
    assert "run_done" in _drain(events)


def test_worker_retries_failed_photos_on_next_run(fake_state, make_cli, database, tmp_path):
    entity = photo_entity("u1", "IMG_1.JPG", 5)
    write_state(fake_state, "timeline.json", [entity])
    write_state(fake_state, "behavior.json", {"fail_uids": ["u1"]})
    target = tmp_path / "target"
    target.mkdir()

    _make_worker(database, make_cli(), target, Queue()).run()
    assert database.photo("u1")["state"] == "failed"
    assert not (target / "2024" / "05" / "IMG_1.JPG").exists()

    write_state(fake_state, "behavior.json", {})
    _make_worker(database, make_cli(), target, Queue()).run()
    assert database.photo("u1")["state"] == "present"
    assert (target / "2024" / "05" / "IMG_1.JPG").stat().st_size == 5


def test_worker_asks_before_large_trash_move(fake_state, make_cli, database, tmp_path):
    target = tmp_path / "target"
    (target / "2024" / "05").mkdir(parents=True)
    (target / "2024" / "05" / "a.jpg").write_bytes(b"x" * 3)
    database.upsert_pending("u1", "a.jpg", 3, None)
    database.mark_present("u1", "2024/05/a.jpg", size=3)
    write_state(fake_state, "timeline.json", [])
    events: Queue = Queue()

    _make_worker(database, make_cli(), target, events).run()

    kinds = _drain(events)
    assert "trash_prompt" in kinds
    assert (target / "2024" / "05" / "a.jpg").exists()
    assert database.photo("u1")["state"] == "present"


def test_worker_records_error_when_timeline_fails(fake_state, make_cli, database, tmp_path):
    write_state(fake_state, "behavior.json", {"timeline_fail": True})
    target = tmp_path / "target"
    target.mkdir()
    events: Queue = Queue()

    _make_worker(database, make_cli(), target, events).run()

    assert database.recent_runs(1)[0]["status"] == "error"
    assert "error" in _drain(events)
