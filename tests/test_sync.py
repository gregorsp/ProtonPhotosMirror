"""Tests für Planung, Download-Engine, Papierkorb, Prüfung und Scheduler."""

from __future__ import annotations

import hashlib
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from proton_photos_mirror.config import Config
from proton_photos_mirror.downloader import (
    DownloadFailure,
    Downloader,
    SyncInterrupted,
    plan_batches,
)
from proton_photos_mirror.drive import TargetStatus, cleanup_staging
from proton_photos_mirror.planner import TrashedPhoto, build_plan
from proton_photos_mirror.recovery import rebuild_index
from proton_photos_mirror.scheduler import Scheduler
from proton_photos_mirror.timeline import parse_timeline
from proton_photos_mirror.trash import confirmation_needed, move_to_trash
from proton_photos_mirror.verify import verify_hashes, verify_sizes
from support import photo_entity, write_state


def _plan(entities):
    from proton_photos_mirror.planner import Plan

    return Plan(pending=parse_timeline(entities))


# ------------------------------------------------------------------- Planung
def test_planner_detects_new_and_present(database, tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    records = parse_timeline([photo_entity("u1", "IMG_1.JPG", 10)])
    plan = build_plan(records, database, target, Config())
    assert len(plan.pending) == 1
    assert plan.present_ok == 0

    (target / "2024" / "05").mkdir(parents=True)
    (target / "2024" / "05" / "IMG_1.JPG").write_bytes(b"x" * 10)
    database.upsert_pending("u1", "IMG_1.JPG", 10, records[0].capture_time)
    database.mark_present("u1", "2024/05/IMG_1.JPG", size=10)

    plan = build_plan(records, database, target, Config())
    assert plan.pending == []
    assert plan.present_ok == 1


def test_planner_marks_changed_without_overwriting(database, tmp_path):
    target = tmp_path / "target"
    (target / "2024" / "05").mkdir(parents=True)
    (target / "2024" / "05" / "a.jpg").write_bytes(b"x" * 10)
    database.upsert_pending("u1", "a.jpg", 10, None)
    database.mark_present("u1", "2024/05/a.jpg", size=10)

    records = parse_timeline([photo_entity("u1", "a.jpg", 99)])
    plan = build_plan(records, database, target, Config())
    assert [record.uid for record in plan.changed] == ["u1"]
    assert plan.pending == []


def test_planner_repairs_missing_local_file(database, tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    database.upsert_pending("u1", "a.jpg", 10, None)
    database.mark_present("u1", "2024/05/a.jpg", size=10)
    records = parse_timeline([photo_entity("u1", "a.jpg", 10)])
    plan = build_plan(records, database, target, Config())
    assert [record.uid for record in plan.pending] == ["u1"]


def test_planner_detects_trashed(database, tmp_path):
    target = tmp_path / "target"
    (target / "2024" / "05").mkdir(parents=True)
    (target / "2024" / "05" / "a.jpg").write_bytes(b"x" * 4)
    database.upsert_pending("u1", "a.jpg", 4, None)
    database.mark_present("u1", "2024/05/a.jpg", size=4)
    plan = build_plan([], database, target, Config())
    assert [item.uid for item in plan.trashed] == ["u1"]


def test_planner_skips_videos_when_disabled(database, tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    records = parse_timeline([photo_entity("u1", "clip.mp4", 10, tags=[2])])
    plan = build_plan(records, database, target, Config(include_videos=False))
    assert plan.pending == []
    assert plan.excluded == 1


def test_planner_collects_live_video_companions(database, tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    records = parse_timeline([photo_entity("main", "IMG_1.JPG", 10, related=["live1"])])
    plan = build_plan(records, database, target, Config())
    assert [companion.uid for companion in plan.companions] == ["live1"]

    database.upsert_pending("live1", "IMG_1.MOV", 8, None, kind="live_video")
    database.mark_present("live1", "2024/05/IMG_1.MOV", size=8)
    plan = build_plan(records, database, target, Config())
    assert plan.companions == []


# ------------------------------------------------------------------ Batches
def test_plan_batches_chunks_and_splits_duplicates():
    records = parse_timeline(
        [photo_entity(f"u{index}", "same.jpg", 10 + index) for index in range(3)]
        + [photo_entity(f"v{index}", f"v{index}.jpg", 10) for index in range(250)]
    )
    batches = plan_batches(records, max_items=100)
    assert len(batches) == 3 + 2  # 251 eindeutige Namen -> 100/100/51, plus zwei Dubletten
    assert all(len(batch) <= 100 for batch in batches)
    assert sum(1 for batch in batches if len(batch) == 1) == 2


# ---------------------------------------------------------------- Downloader
def test_downloader_success(fake_state, make_cli, database, tmp_path):
    entity = photo_entity("u1", "IMG_1.JPG", 12, sha1="a" * 40)
    write_state(fake_state, "timeline.json", [entity])
    target = tmp_path / "target"
    target.mkdir()
    run_id = database.start_run("test")
    downloader = Downloader(database, make_cli(), target, Config(), stop_event=threading.Event())

    stats = downloader.run(_plan([entity]), run_id)

    assert stats.downloaded == 1
    assert stats.failed == 0
    path = target / "2024" / "05" / "IMG_1.JPG"
    assert path.read_bytes() == b"x" * 12
    row = database.photo("u1")
    assert row["state"] == "present"
    assert row["local_relpath"] == "2024/05/IMG_1.JPG"
    assert row["size"] == 12


def test_downloader_renames_name_collisions(fake_state, make_cli, database, tmp_path):
    entities = [
        photo_entity("u1", "IMG.JPG", 5),
        photo_entity("u2", "IMG.JPG", 7),
    ]
    write_state(fake_state, "timeline.json", entities)
    target = tmp_path / "target"
    target.mkdir()
    run_id = database.start_run("test")
    downloader = Downloader(database, make_cli(), target, Config(), stop_event=threading.Event())

    stats = downloader.run(_plan(entities), run_id)

    assert stats.downloaded == 2
    files = sorted(path.name for path in (target / "2024" / "05").iterdir())
    assert files == ["IMG (2).JPG", "IMG.JPG"]
    assert database.photo("u2")["local_relpath"] == "2024/05/IMG (2).JPG"


def test_downloader_marks_failures(fake_state, make_cli, database, tmp_path):
    entity = photo_entity("u1", "IMG_1.JPG", 10)
    write_state(fake_state, "timeline.json", [entity])
    write_state(fake_state, "behavior.json", {"fail_uids": ["u1"]})
    target = tmp_path / "target"
    target.mkdir()
    run_id = database.start_run("test")
    downloader = Downloader(database, make_cli(), target, Config(), stop_event=threading.Event())

    stats = downloader.run(_plan([entity]), run_id)

    assert stats.failed == 1
    assert database.photo("u1")["state"] == "failed"
    assert not (target / "2024" / "05" / "IMG_1.JPG").exists()


def test_downloader_interruption_leaves_no_files(fake_state, make_cli, database, tmp_path):
    entity = photo_entity("u1", "IMG_1.JPG", 10)
    write_state(fake_state, "timeline.json", [entity])
    write_state(fake_state, "behavior.json", {"delay": 30})
    target = tmp_path / "target"
    target.mkdir()
    run_id = database.start_run("test")
    stop = threading.Event()
    downloader = Downloader(database, make_cli(), target, Config(), stop_event=stop)
    errors: list[BaseException] = []

    def _run() -> None:
        try:
            downloader.run(_plan([entity]), run_id)
        except BaseException as exc:  # noqa: BLE001 - Test sammelt die Ausnahme
            errors.append(exc)

    thread = threading.Thread(target=_run)
    thread.start()
    time.sleep(1.5)
    stop.set()
    thread.join(25)

    assert errors and isinstance(errors[0], SyncInterrupted)
    assert not list(target.rglob("*.JPG"))
    assert not (target / ".proton-mirror" / "staging" / f"run-{run_id}").exists()


def test_downloader_killed_process_is_detected(fake_state, make_cli, database, tmp_path):
    entity = photo_entity("u1", "IMG_1.JPG", 10)
    write_state(fake_state, "timeline.json", [entity])
    write_state(fake_state, "behavior.json", {"kill_mid": True})
    target = tmp_path / "target"
    target.mkdir()
    run_id = database.start_run("test")
    downloader = Downloader(database, make_cli(), target, Config(), stop_event=threading.Event())

    with pytest.raises(DownloadFailure):
        downloader.run(_plan([entity]), run_id)

    assert not list(target.rglob("*.JPG"))


def test_downloader_fetches_live_video_companions(fake_state, make_cli, database, tmp_path):
    entity = photo_entity("main", "IMG_1.JPG", 10, related=["live1"])
    write_state(fake_state, "timeline.json", [entity])
    write_state(
        fake_state,
        "behavior.json",
        {"virtual_photos": {"live1": {"name": "IMG_1.MOV", "size": 6}}},
    )
    target = tmp_path / "target"
    target.mkdir()
    records = parse_timeline([entity])
    plan = build_plan(records, database, target, Config())
    run_id = database.start_run("test")
    downloader = Downloader(database, make_cli(), target, Config(), stop_event=threading.Event())

    stats = downloader.run(plan, run_id)

    assert stats.downloaded == 2
    assert (target / "2024" / "05" / "IMG_1.MOV").stat().st_size == 6
    row = database.photo("live1")
    assert row["kind"] == "live_video"
    assert row["state"] == "present"
    assert row["parent_uid"] == "main"


# ------------------------------------------------------------------ Papierkorb
def test_trash_moves_files_and_updates_database(database, tmp_path):
    target = tmp_path / "target"
    (target / "2024" / "05").mkdir(parents=True)
    source = target / "2024" / "05" / "a.jpg"
    source.write_bytes(b"123")
    database.upsert_pending("u1", "a.jpg", 3, None)
    database.mark_present("u1", "2024/05/a.jpg", size=3)

    assert confirmation_needed(1, 1, Config()) is True
    assert confirmation_needed(1, 1, Config(trash_confirm_count=100, trash_confirm_percent=0)) is False

    result = move_to_trash(
        [TrashedPhoto(uid="u1", name="a.jpg", relpath="2024/05/a.jpg")], target, database
    )

    assert result.moved == 1
    assert not source.exists()
    moved = list((target / "_gelöscht").rglob("a.jpg"))
    assert len(moved) == 1
    row = database.photo("u1")
    assert row["state"] == "trashed"
    assert row["local_relpath"].startswith("_gelöscht/")


# ------------------------------------------------------------------- Prüfung
def test_verify_sizes_marks_missing_and_wrong_size(database, tmp_path):
    target = tmp_path / "target"
    (target / "2024" / "05").mkdir(parents=True)
    (target / "2024" / "05" / "a.jpg").write_bytes(b"x" * 4)
    database.upsert_pending("u1", "a.jpg", 10, None)
    database.mark_present("u1", "2024/05/a.jpg", size=10)
    database.upsert_pending("u2", "b.jpg", 10, None)
    database.mark_present("u2", "2024/05/b.jpg", size=10)

    report = verify_sizes(database, target)

    assert report.checked == 2
    assert report.size_mismatch == ["u1"]
    assert report.missing == ["u2"]
    assert database.photo("u1")["state"] == "pending"
    assert database.photo("u2")["state"] == "pending"


def test_verify_hashes_detects_corruption(database, tmp_path):
    content = b"correct"
    digest = hashlib.sha1(content).hexdigest()
    target = tmp_path / "target"
    (target / "2024" / "05").mkdir(parents=True)
    path = target / "2024" / "05" / "a.jpg"
    path.write_bytes(content)
    database.upsert_pending("u1", "a.jpg", len(content), None, sha1=digest)
    database.mark_present("u1", "2024/05/a.jpg", size=len(content), sha1=digest)
    assert verify_hashes(database, target).problems == 0

    path.write_bytes(b"wrong!!")
    report = verify_hashes(database, target)
    assert report.hash_mismatch == ["u1"]
    assert database.photo("u1")["state"] == "pending"


# ---------------------------------------------------------------- Scheduler
def _ready_status(path: str) -> TargetStatus:
    return TargetStatus(path=Path(path), exists=True, is_dir=True, writable=True, free_bytes=10**12)


def test_scheduler_runs_when_due():
    now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    config = Config(auto_enabled=True, interval="1h")
    last = now - timedelta(hours=2)
    calls: list[str] = []
    scheduler = Scheduler(
        lambda: config,
        lambda: last,
        calls.append,
        now_fn=lambda: now,
        drive_provider=_ready_status,
    )
    scheduler.tick()
    assert calls == ["schedule"]


def test_scheduler_respects_pause_and_busy():
    now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    config = Config(auto_enabled=True, interval="1h", pause_until=now + timedelta(hours=1))
    calls: list[str] = []
    scheduler = Scheduler(
        lambda: config,
        lambda: now - timedelta(hours=5),
        calls.append,
        now_fn=lambda: now,
        drive_provider=_ready_status,
    )
    scheduler.tick()
    assert calls == []

    config.pause_until = None
    scheduler.set_busy(True)
    scheduler.tick()
    assert calls == []
    scheduler.set_busy(False)
    scheduler.tick()
    assert calls == ["schedule"]


def test_scheduler_on_connect_trigger_once():
    now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    config = Config(auto_enabled=True, interval="on_connect")
    ready = {"value": False}
    calls: list[str] = []
    scheduler = Scheduler(
        lambda: config,
        lambda: None,
        calls.append,
        now_fn=lambda: now,
        drive_provider=lambda path: TargetStatus(path=Path(path), exists=True, is_dir=True, writable=ready["value"]),
        drive_poll_seconds=0,
    )
    scheduler.tick()
    assert calls == []
    ready["value"] = True
    scheduler.tick()
    scheduler.tick()
    assert calls == ["drive_connect"]


# ------------------------------------------------------------------ Recovery
def test_rebuild_index_matches_existing_files(database, tmp_path):
    target = tmp_path / "target"
    (target / "2024" / "05").mkdir(parents=True)
    (target / "2024" / "05" / "IMG_1.JPG").write_bytes(b"x" * 10)
    (target / "2024" / "05" / "IMG_2.JPG").write_bytes(b"x" * 3)
    records = parse_timeline(
        [
            photo_entity("u1", "IMG_1.JPG", 10),
            photo_entity("u2", "IMG_2.JPG", 10),
        ]
    )
    matched = rebuild_index(database, target, records)
    assert matched == 1
    assert database.photo("u1")["state"] == "present"
    assert database.photo("u2") is None
    plan = build_plan(records, database, target, Config())
    assert [record.uid for record in plan.pending] == ["u2"]


def test_recovery_marks_runs_and_cleans_staging(database, tmp_path):
    target = tmp_path / "target"
    staging = target / ".proton-mirror" / "staging" / "run-1"
    staging.mkdir(parents=True)
    (staging / "half.jpg").write_bytes(b"x")
    run_id = database.start_run("manual")

    assert database.mark_interrupted_runs() == 1
    assert database.run(run_id)["status"] == "interrupted"
    assert cleanup_staging(target) == 1
    assert not staging.exists()
