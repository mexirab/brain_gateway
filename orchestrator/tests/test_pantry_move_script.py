"""scripts/pantry_move_places.py: the owner's one-off bulk move client.

The orchestrator is not running here: ``post_moves`` is replaced by a stub
that calls ``pantry_manager.move_items`` directly (what the route does). Item
names are generic.
"""

import glob
import json
import sqlite3
from pathlib import Path

import pytest

from orchestrator import pantry_manager as pm
from orchestrator import state_store
from orchestrator.tests._helpers import REPO_ROOT, load_script
from orchestrator.tests.fixtures_pantry import add

pytestmark = pytest.mark.usefixtures("pantry_env")

script = load_script(REPO_ROOT / "scripts" / "pantry_move_places.py", "pantry_move_places_under_test")


@pytest.fixture
def wired(monkeypatch):
    calls = []

    def fake_post(moves, dry_run, token):
        calls.append(dry_run)
        assert token == "t0ken"
        return pm.move_items(moves, "manual", dry_run)

    monkeypatch.setattr(script, "post_moves", fake_post)
    monkeypatch.setattr(script, "DB_PATH", state_store.DB_PATH)
    monkeypatch.setenv("API_TOKEN", "t0ken")
    return calls


def _moves_file(tmp_path, moves):
    p = tmp_path / "moves.json"
    p.write_text(json.dumps({"moves": moves}))
    return str(p)


def test_dry_run_changes_nothing(wired, tmp_path, capsys):
    a = add("Fenugreek", category="spice", location="pantry")
    assert script.main([_moves_file(tmp_path, [[a["id"], "spice_rack"]])]) == 0
    assert wired == [True]
    assert pm.get_item(a["id"])["location"] == "pantry"
    out = capsys.readouterr().out
    assert "Would move 1 item(s)." in out and "Dry run" in out
    assert "Fenugreek" not in out  # ids and counts only


def test_apply_backs_up_moves_and_writes_an_undo(wired, tmp_path, capsys):
    a = add("Fenugreek", category="spice", location="pantry")
    there = add("Asafoetida", category="spice", location="spice_rack")
    moves = [[a["id"], "spice_rack"], [there["id"], "spice_rack"]]
    assert script.main(["--apply", _moves_file(tmp_path, moves)]) == 0
    assert wired == [True, False]
    assert pm.get_item(a["id"])["location"] == "spice_rack"
    out = capsys.readouterr().out
    assert "Moved 1 item(s)." in out and f"skipped (already_there): 1: [{there['id']}]" in out
    assert "Fenugreek" not in out and "Asafoetida" not in out

    db = Path(state_store.DB_PATH)
    (folder,) = [Path(p) for p in glob.glob(f"{db.parent}/app-backup-pantry-move-*")]
    backup = folder / db.name
    with sqlite3.connect(backup) as conn:  # the snapshot predates the move
        row = conn.execute("SELECT location FROM pantry_items WHERE id = ?", (a["id"],)).fetchone()
    assert row[0] == "pantry"
    assert oct(backup.stat().st_mode & 0o777) == "0o600"
    assert oct(folder.stat().st_mode & 0o777) == "0o700"
    # The nightly backup skips the folder: a full state copy stays out of the archives.
    backup_state = load_script(REPO_ROOT / "scripts" / "backup_state.py", "backup_state_for_move_test")
    assert folder.name.startswith(backup_state.EXCLUDE_DIR_PREFIXES)

    undo = folder / "undo.json"
    assert json.loads(undo.read_text()) == {"moves": [[a["id"], "pantry"]]}
    assert f'Undo moves (ids and old places): {{"moves": [[{a["id"]}, "pantry"]]}}' in out
    assert f"delete {folder}" in out
    wired.clear()
    assert script.main(["--apply", str(undo)]) == 0  # its own stamped folder
    assert pm.get_item(a["id"])["location"] == "pantry"


def test_redirects_are_refused():
    # urllib would carry the bearer header to the redirect's target.
    assert script._NoRedirect().redirect_request(None, None, 302, "Found", {}, "http://elsewhere.test/") is None
    assert script.API_URL == "http://127.0.0.1:8888/api/pantry/move"


def test_refusal_and_bad_input(wired, tmp_path, capsys):
    assert script.main([_moves_file(tmp_path, [[1, "garage"]])]) == 1
    assert "Refused" in capsys.readouterr().err
    bad = tmp_path / "bad.json"
    bad.write_text('{"moves": []}')
    assert script.main([str(bad)]) == 2
    bad.write_text("not json")
    assert script.main([str(bad)]) == 2


def test_token_from_env_file(monkeypatch, tmp_path):
    monkeypatch.delenv("API_TOKEN", raising=False)
    env = tmp_path / ".env"
    env.write_text("OTHER=x\nAPI_TOKEN='abc123'\n")
    monkeypatch.setattr(script, "ENV_FILE", str(env))
    assert script._token() == "abc123"
    monkeypatch.setattr(script, "ENV_FILE", str(tmp_path / "missing"))
    assert script._token() is None
