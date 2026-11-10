from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from support import FAKE_CLI  # noqa: E402


@pytest.fixture
def fake_state(tmp_path, monkeypatch) -> Path:
    state = tmp_path / "fake-state"
    state.mkdir()
    monkeypatch.setenv("FAKE_CLI_STATE", str(state))
    return state


@pytest.fixture
def make_cli():
    from proton_photos_mirror.cli import ProtonDriveCLI

    def _make() -> ProtonDriveCLI:
        return ProtonDriveCLI([sys.executable, str(FAKE_CLI)])

    return _make


@pytest.fixture
def database(tmp_path):
    from proton_photos_mirror.db import Database

    db = Database(tmp_path / "sync_history.db")
    db.initialize()
    return db
