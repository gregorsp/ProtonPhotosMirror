"""Tests für Konfiguration, Datenbank, CLI-Wrapper und Timeline-Parsing."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from proton_photos_mirror.cli import CLIError, ProtonDriveCLI, parse_semver
from proton_photos_mirror.config import Config, INTERVAL_LABELS
from proton_photos_mirror.timeline import month_key, parse_timeline, sanitize_name
from support import photo_entity, write_state


# --------------------------------------------------------------------- Config
def test_config_roundtrip(tmp_path):
    path = tmp_path / "config.json"
    moment = datetime(2026, 11, 10, 20, 0, tzinfo=timezone.utc)
    config = Config(cli_path="C:/tools/proton-drive.exe", target_dir="D:/Fotos", interval="1h", pause_until=moment)
    config.save(path)
    loaded = Config.load(path)
    assert loaded.cli_path.endswith("proton-drive.exe")
    assert loaded.target_dir == "D:/Fotos"
    assert loaded.interval == "1h"
    assert loaded.pause_until == moment


def test_config_corrupt_file_returns_defaults(tmp_path):
    path = tmp_path / "config.json"
    path.write_text("{kein json", encoding="utf-8")
    config = Config.load(path)
    assert config.interval in INTERVAL_LABELS
    backups = list(tmp_path.glob("config.corrupt-*.json"))
    assert backups, "defekte Datei sollte gesichert werden"


def test_config_accepts_utf8_bom(tmp_path):
    path = tmp_path / "config.json"
    payload = json.dumps({"cli_path": "C:/cli.exe", "target_dir": "D:/Fotos"})
    path.write_text("\ufeff" + payload, encoding="utf-8")
    config = Config.load(path)
    assert config.cli_path == "C:/cli.exe"
    assert config.target_dir == "D:/Fotos"


def test_config_validates_values(tmp_path):
    config = Config(interval="unsinn", appearance="neon", batch_size=0, free_space_reserve_gb=-3)
    config.validate()
    assert config.interval == "6h"
    assert config.appearance == "system"
    assert config.batch_size >= 1
    assert config.free_space_reserve_gb == 0


def test_pause_and_resume():
    config = Config()
    now = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    config.pause_for(2, now=now)
    assert config.is_paused(now + timedelta(hours=1))
    assert not config.is_paused(now + timedelta(hours=3))
    config.clear_pause()
    assert config.pause_until is None


# ------------------------------------------------------------------- Datenbank
def test_database_run_lifecycle(database, tmp_path):
    run_id = database.start_run("manual")
    database.finish_run(run_id, "completed", downloaded_count=3, downloaded_bytes=42)
    run = database.run(run_id)
    assert run["status"] == "completed"
    assert run["downloaded_count"] == 3
    assert database.last_success()["id"] == run_id

    backup_dir = tmp_path / "backups"
    backup = database.backup(backup_dir)
    assert backup is not None and backup.exists()


def test_database_interrupted_run_detection(database):
    run_id = database.start_run("schedule")
    assert database.mark_interrupted_runs() == 1
    assert database.run(run_id)["status"] == "interrupted"


def test_database_photo_states_and_counts(database):
    database.upsert_pending("u1", "a.jpg", 10, None)
    database.mark_present("u1", "2024/05/a.jpg", size=10)
    database.upsert_pending("u2", "b.jpg", 20, None)
    database.mark_failed("u2", "kaputt")
    counts = database.counts()
    assert counts["present"] == 1
    assert counts["failed"] == 1
    assert counts["total"] == 2
    assert database.present_bytes() == 10
    assert database.present_map()["u1"]["local_relpath"] == "2024/05/a.jpg"
    assert database.photo_at_relpath("2024/05/a.jpg")["uid"] == "u1"
    assert database.photo_at_relpath("2024/05/b.jpg") is None


def test_database_failures_and_albums(database):
    run_id = database.start_run("manual")
    database.record_failure(run_id, "u1", "download", "Netzwerkfehler")
    assert len(database.failures_for_run(run_id)) == 1
    database.sync_albums([("u1", "album-1", "2024-01-01T00:00:00Z")])
    assert database.album_count() == 1


# ------------------------------------------------------------------------ CLI
def test_cli_version_and_login(fake_state, make_cli):
    write_state(fake_state, "timeline.json", [])
    write_state(fake_state, "behavior.json", {"version": "proton-drive 0.9.0 (fake)", "logged_in": True})
    cli = make_cli()
    assert cli.check_version() == (0, 9, 0)
    assert cli.check_login() is True


def test_cli_rejects_old_version(fake_state, make_cli):
    write_state(fake_state, "behavior.json", {"version": "proton-drive 0.7.0"})
    cli = make_cli()
    with pytest.raises(CLIError) as excinfo:
        cli.check_version()
    assert excinfo.value.kind == "version"


def test_cli_detects_missing_login(fake_state, make_cli):
    write_state(fake_state, "behavior.json", {"logged_in": False})
    cli = make_cli()
    assert cli.check_login() is False


def test_cli_timeline_roundtrip(fake_state, make_cli):
    entity = photo_entity("u1", "IMG_1.JPG", 10)
    write_state(fake_state, "timeline.json", [entity])
    cli = make_cli()
    raw = cli.fetch_timeline()
    assert raw[0]["uid"] == "u1"
    assert parse_timeline(raw)[0].name == "IMG_1.JPG"


def test_cli_timeline_failure(fake_state, make_cli):
    write_state(fake_state, "behavior.json", {"timeline_fail": True})
    cli = make_cli()
    with pytest.raises(CLIError) as excinfo:
        cli.fetch_timeline()
    assert excinfo.value.kind == "network"


def test_cli_download_summary(fake_state, make_cli, tmp_path):
    entity = photo_entity("u1", "IMG_1.JPG", 7)
    write_state(fake_state, "timeline.json", [entity])
    cli = make_cli()
    staging = tmp_path / ".proton-mirror" / "staging" / "batch-1"
    staging.mkdir(parents=True)
    result = cli.download(["u1"], staging)
    assert result.exit_code == 0
    assert result.summary is not None
    assert result.summary.transferred_items == 1
    assert (staging / "IMG_1.JPG").read_bytes() == b"x" * 7


def test_cli_allowlist_blocks_mutating_commands(tmp_path):
    cli = ProtonDriveCLI("proton-drive")
    with pytest.raises(CLIError):
        cli._validate(["filesystem", "upload", "./x", "/my-files"])
    with pytest.raises(CLIError):
        cli._validate(["filesystem", "trash", "/my-files/x"])
    with pytest.raises(CLIError):
        cli._validate(["photo", "download", "-c", "skip", "--json", "/photos/u1", str(tmp_path)])
    staging = tmp_path / ".proton-mirror" / "staging" / "b1"
    cli._validate(["photo", "download", "-c", "skip", "--json", "/photos/u1", str(staging)])


def test_cli_rejects_remote_path_outside_photos(tmp_path):
    cli = ProtonDriveCLI("proton-drive")
    staging = tmp_path / ".proton-mirror" / "staging" / "b1"
    with pytest.raises(CLIError):
        cli._validate(["photo", "download", "-c", "skip", "--json", "/my-files/u1", str(staging)])


def test_parse_semver():
    assert parse_semver("proton-drive 0.9.0 (abc)") == (0, 9, 0)
    assert parse_semver("keine Version") is None


# ------------------------------------------------------------------- Timeline
def test_timeline_parse_fields():
    entity = photo_entity(
        "u1",
        "IMG_1.JPG",
        123,
        sha1="abc",
        related=["r1"],
        tags=[2, 3],
        media_type="video/mp4",
    )
    record = parse_timeline([entity])[0]
    assert record.size == 123
    assert record.sha1 == "abc"
    assert record.related_uids == ("r1",)
    assert record.is_video is True
    assert record.is_live_photo is True
    assert record.month == "2024-05"


def test_timeline_missing_name_falls_back_to_uid():
    entity = photo_entity("u1", "x.jpg", 1)
    entity["name"] = {"ok": False, "error": {}}
    record = parse_timeline([entity])[0]
    assert record.name == "u1"


def test_month_key_undated():
    assert month_key(None) == "undated"
    assert month_key(datetime(2024, 5, 1, tzinfo=timezone.utc)) == "2024-05"


def test_sanitize_name_rules():
    assert sanitize_name("a:b?.jpg") == "a_b_.jpg"
    assert sanitize_name("CON.txt") == "_CON.txt"
    assert sanitize_name("bild.") == "bild_"
    assert sanitize_name("") == "_"
