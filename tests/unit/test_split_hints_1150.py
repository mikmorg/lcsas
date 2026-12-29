"""#1150: the rest of the hints that named a burn ``burn`` refuses after a
password split (#1147 fixed ``reburn_hint`` and ``burn``'s kept list).

Each place asks ``plan_burn``, as ``burn`` does, and gives the split's
fix instead of a burn it refuses:

- ``status``: a session stored PARTIAL, the single-disc line, and the
  "Burn them with:" list of sessions waiting to be burned;
- ``stage --clean``'s refusal;
- ``burn``'s list when several sessions wait;
- ``stage``'s refusal while a waiting session holds packs a snapshot
  needs.

Before the split every text is as it was.  ``status --json``'s
``staged_before_split`` has one entry per burn session.
"""

from __future__ import annotations

import json
import logging

import pytest

from lcsas.burn.next_step import ANY_LOCATION, burn_plans
from lcsas.burn.orchestrator import WaitingSessionGapError
from lcsas.cli.main import main
from lcsas.db.sessions import create_session
from tests.unit.older_catalog import as_older
from tests.unit.test_burn_keeps_status import _burn, _setup
from tests.unit.test_owner_leftovers_1144 import AFTER, _split
from tests.unit.tiny_media import tiny_pack_size

#: The head of every split text.
_LATE = "was staged before the password of 'Family' was split (2999-01-01)"


def _messages(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(r.getMessage() for r in caplog.records)


def _status(env: dict, caplog: pytest.LogCaptureFixture) -> str:
    with caplog.at_level(logging.INFO):
        caplog.clear()
        assert main(["--config", env["cfg"], "status"]) == 0
    return _messages(caplog)


def _line(text: str, start: str) -> str:
    (line,) = [x for x in text.splitlines() if x.startswith(start)]
    return line


@pytest.fixture
def waiting(tmp_path, monkeypatch):
    """One volume staged for Home, waiting to be burned."""
    env = _setup(tmp_path, monkeypatch, num_packs=3, pack_size=50)
    [manifest] = env["manifests"]
    env["label"] = manifest.volume_label
    env["volume_id"] = manifest.volume_id
    yield env
    env["conn"].close()


@pytest.fixture
def burned(waiting):
    """That volume burned and verified at Home; its ISO is kept."""
    _burn(waiting)
    return waiting


@pytest.fixture
def two(tmp_path, monkeypatch):
    """Two burn sessions waiting to be burned, one volume each; the
    second (``sess-2``) was made after the split the tests record."""
    env = _setup(tmp_path, monkeypatch, num_packs=3,
                 pack_size=tiny_pack_size(2))
    conn = env["conn"]
    _first, second = env["manifests"]
    create_session(conn, media_type="TEST_TINY",
                   staging_dir=str(tmp_path / "other"), session_id="sess-2")
    conn.execute("UPDATE burn_sessions SET created_at = "
                 "'3000-01-01T00:00:00.000+00:00' WHERE session_id = 'sess-2'")
    conn.execute("UPDATE session_volumes SET session_id = 'sess-2' "
                 "WHERE volume_id = ?", (second.volume_id,))
    conn.commit()
    yield env
    conn.close()


# -- 1. status: a session stored PARTIAL -------------------------------------

def test_a_stored_partial_asks_for_no_burn(burned, caplog):
    """#1216: a PARTIAL an older LCSAS left stored made status say that a
    burn failed, for a session whose volume is burned.  The split's fix
    is said once, in its own warning."""
    sid = burned["session_id"]
    as_older(burned["conn"], 12)
    burned["conn"].execute("UPDATE burn_sessions SET status = 'PARTIAL'")
    burned["conn"].commit()
    before = _status(burned, caplog)
    assert "PARTIAL" not in before
    assert f"lcsas burn --session {sid}" not in before
    _split(burned, when=AFTER)
    text = _status(burned, caplog)
    assert "PARTIAL" not in text
    after = _line(text, f"WARNING: Burn session {sid} ")
    assert "lcsas burn" not in after
    assert f"Burn session {sid} ({burned['label']}) {_LATE}" in after
    assert "'lcsas stage --for-location <location>'" in after
    assert f"'lcsas stage --clean --session {sid}'" in after


# -- 2. status: the single-disc line -------------------------------------------

def test_single_disc_line_leaves_out_a_refused_burn(burned, caplog):
    start = "WARNING: 3 pack(s)"
    before = _line(_status(burned, caplog), start)
    assert "'lcsas burn --session <id> --location <location>'" in before
    _split(burned, when=AFTER)
    after = _line(_status(burned, caplog), start)
    assert "lcsas burn" not in after
    assert ("exist on only one disc. To put them on a second disc at "
            "another location, stage new volumes for that location with "
            "'lcsas stage --for-location <location>' and burn them.") in after
    assert "staged before a password split, so do not burn them again" in after


def test_single_disc_line_keeps_the_burn_of_a_session_not_refused(burned,
                                                                 caplog):
    """A kept session made after the split is burned as before."""
    burned["conn"].execute("UPDATE burn_sessions SET created_at = "
                           "'3000-01-01T00:00:00.000+00:00'")
    burned["conn"].commit()
    _split(burned, when=AFTER)
    assert [plan.refusals for plan in burn_plans(burned["conn"],
                                                 ANY_LOCATION)] == [()]
    line = _line(_status(burned, caplog), "WARNING: 3 pack(s)")
    assert "'lcsas burn --session <id> --location <location>'" in line


# -- 3. status: the "Burn them with:" list -----------------------------------------

def test_waiting_list_leaves_out_a_refused_session(waiting, caplog):
    sid = waiting["session_id"]
    before = _status(waiting, caplog)
    assert "  Burn them with:" in before
    assert f"    lcsas burn --session {sid} --location Home" in before
    assert "Or burn the ISOs elsewhere" in before
    _split(waiting, when=AFTER)
    after = _status(waiting, caplog)
    assert "volume(s) are staged and waiting to be burned" in after
    assert "Burn them with:" not in after
    assert "lcsas burn" not in after
    assert "Or burn the ISOs elsewhere" not in after
    # The split warning gives the fix, once.
    assert after.count(f"Burn session {sid} ({waiting['label']}) {_LATE}") == 1
    assert f"'lcsas session abort {sid}'" in after


def test_waiting_list_changes_only_the_refused_session(two, caplog):
    sid = two["session_id"]
    _split(two, when=AFTER)
    text = _status(two, caplog)
    assert "  Burn them with:" in text
    assert "    lcsas burn --session sess-2 --location Home" in text
    assert f"lcsas burn --session {sid}" not in text
    assert f"Burn session {sid} (" in text and _LATE in text
    assert "Burn session sess-2" not in text
    assert "Or burn the ISOs elsewhere" in text


# -- 4. status --json: one entry per session -----------------------------------------

def test_json_has_one_entry_per_session(tmp_path, monkeypatch, capsys):
    """A session with a burned volume and one waiting to be burned."""
    env = _setup(tmp_path, monkeypatch, num_packs=3,
                 pack_size=tiny_pack_size(2))
    first, second = (m.volume_label for m in env["manifests"])
    env["bad"].add(second)
    _burn(env)
    # Take the failed verification away: the second volume waits.
    env["conn"].execute(
        "DELETE FROM volume_events WHERE event_type LIKE 'VERIFY_FAIL%'")
    env["conn"].commit()
    _split(env, when=AFTER)
    capsys.readouterr()
    assert main(["--config", env["cfg"], "status", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["format"] == 1
    assert doc["staged_before_split"] == [{
        "session_id": env["session_id"], "labels": sorted([first, second]),
        "repositories": ["Family"], "split_on": "2999-01-01",
    }]
    env["conn"].close()


# -- 5. stage --clean's refusal -----------------------------------------------------

def _clean(env: dict, caplog: pytest.LogCaptureFixture) -> str:
    with caplog.at_level(logging.INFO):
        caplog.clear()
        assert main(["--config", env["cfg"], "stage", "--clean",
                     "--session", env["session_id"]]) == 1
    return _messages(caplog)


def test_clean_refusal_gives_the_split_fix(waiting, caplog):
    sid, label = waiting["session_id"], waiting["label"]
    before = _clean(waiting, caplog)
    assert (f"Re-burn the session ('lcsas burn --session {sid}'); or, if "
            f"its discs were burned on another computer, import their "
            f"receipts ('lcsas catalog import-receipts <receipt files>'); "
            f"or, only if none of its discs was burned, abort it ('lcsas "
            f"session abort {sid}') to return the packs to the unarchived "
            f"pool.") in before
    # #1208: stage --clean has no --force to point at.
    assert "--force" not in before
    _split(waiting, when=AFTER)
    after = _clean(waiting, caplog)
    assert "lcsas burn" not in after
    assert "Cleaning now would permanently strand their packs" in after
    assert (f"Burn session {sid} ({label}) {_LATE}: its discs do not show "
            f"that split") in after
    assert (f"Discard it and stage again: 'lcsas session abort {sid}', then "
            f"'lcsas stage --for-location Home'.") in after
    assert "--force" not in after
    # Nothing was cleaned.
    assert waiting["conn"].execute(
        "SELECT status FROM burn_sessions").fetchone()[0] != "CLEANED"


# -- 6. burn: the list of several waiting sessions -------------------------------------

def test_several_waiting_list_changes_only_the_refused_session(two, caplog):
    sid = two["session_id"]
    _split(two, when=AFTER)
    with caplog.at_level(logging.INFO):
        caplog.clear()
        assert main(["--config", two["cfg"], "burn", "--location",
                     "Home"]) == 1
    text = _messages(caplog)
    assert ("2 burn sessions are waiting to be burned; name one with "
            "--session:") in text
    assert "lcsas burn --session sess-2 --location Home" in text
    assert f"lcsas burn --session {sid}" not in text
    assert f"  Burn session {sid} (" in text and _LATE in text
    assert (f"Discard it and stage again: 'lcsas session abort {sid}', then "
            f"'lcsas stage --for-location Home'.") in text


# -- 7. stage's refusal while a session waits --------------------------------------------

def _gap(env: dict) -> str:
    """``stage``'s refusal for a snapshot that needs a waiting pack."""
    conn = env["conn"]
    sha, repo_id = conn.execute(
        """SELECT p.sha256, p.repo_id FROM packs p
           JOIN volume_packs vp ON vp.pack_id = p.pack_id
           WHERE vp.volume_id = ? LIMIT 1""", (env["volume_id"],),
    ).fetchone()
    with pytest.raises(WaitingSessionGapError) as caught:
        env["orch"]._refuse_waiting_gap(
            {str(repo_id): {"snap1": frozenset({str(sha)})}}, set())
    return str(caught.value)


def test_stage_refusal_gives_the_split_fix(waiting):
    sid, label = waiting["session_id"], waiting["label"]
    before = _gap(waiting)
    assert (f"Burn it first (lcsas burn --session {sid} --location "
            f"Home).") in before
    assert f"discard it (lcsas session abort {sid}). Then stage again." in before
    _split(waiting, when=AFTER)
    after = _gap(waiting)
    assert "lcsas burn --session" not in after
    assert after.startswith(f"Session {sid} ({label}) is staged and waits "
                            f"to be burned. Staging now would leave")
    assert (f"Burn session {sid} ({label}) {_LATE}: its discs do not show "
            f"that split") in after
    # #1299: the receipts of discs burned with burn-iso come first (#1265).
    assert "import its receipt first" in after
    assert after.endswith(f"Then discard the session and stage again: 'lcsas "
                          f"session abort {sid}', then 'lcsas stage "
                          f"--for-location Home'.")
