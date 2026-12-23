"""#1147: no hint names a burn that ``burn`` refuses after a password split.

Since #1144, ``burn`` refuses a session staged before a password split,
for its never-burned volumes and for a burned volume's kept ISO.  The
hints that would name such a burn give the split's fix instead:

- ``reburn_hint`` (``status``'s needs-re-burn lines, ``catalog
  import-receipts``);
- ``burn``'s list of kept sessions;
- ``status`` and ``status --json`` warn of a kept session whose ISOs
  predate a split.

A session with both burned and never-burned volumes says the order:
``session abort`` first, since ``stage --clean`` refuses the session
while a never-burned volume remains.  #1318: when the burned volume's
disc is in service where the never-burned one was to go, that abort is
refused without ``--allow-incomplete-location``, so the fix names it.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from lcsas.burn.next_step import (
    ABORT_FLAG_WHY,
    ANY_LOCATION,
    RefusalKind,
    burn_plans,
    plan_burn,
    reburn_hint,
)
from lcsas.cli.main import main
from tests.unit.test_burn_keeps_status import _burn, _setup
from tests.unit.test_owner_leftovers_1144 import AFTER, _split
from tests.unit.tiny_media import tiny_pack_size

#: #1318: what a split's fix says after an abort that needs the flag
#: (its words: test_mixed_session_says_abort_first).
FLAG_WHY = ABORT_FLAG_WHY.strip()


def _messages(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(r.getMessage() for r in caplog.records)


def _vid(env: dict, label: str) -> int:
    return int(env["conn"].execute(
        "SELECT volume_id FROM volumes WHERE label = ?", (label,),
    ).fetchone()[0])


@pytest.fixture
def burned(tmp_path, monkeypatch):
    """One volume burned and verified at Home; its ISO is kept."""
    env = _setup(tmp_path, monkeypatch, num_packs=3, pack_size=50)
    [manifest] = env["manifests"]
    env["label"] = manifest.volume_label
    _burn(env)
    yield env
    env["conn"].close()


@pytest.fixture
def partial(tmp_path, monkeypatch):
    """Two volumes of one session: the first burned and verified at Home,
    the second's disc failed verification (no disc recorded, never
    burned)."""
    env = _setup(tmp_path, monkeypatch, num_packs=3,
                 pack_size=tiny_pack_size(2))
    first, second = (m.volume_label for m in env["manifests"])
    env["bad"].add(second)
    _burn(env)
    env["labels"] = (first, second)
    status = dict(env["conn"].execute("SELECT label, status FROM volumes"))
    assert status[first] == "VERIFIED"
    assert status[second] in ("STAGING", "BURNING")
    yield env
    env["conn"].close()


# -- 1. reburn_hint ---------------------------------------------------------

def test_reburn_hint_gives_the_split_fix_for_a_burned_volume(burned):
    conn, sid, label = burned["conn"], burned["session_id"], burned["label"]
    vid = _vid(burned, label)
    before = reburn_hint(conn, vid, "Bank")
    assert before.endswith(f"'lcsas burn --session {sid} --location Bank'.")
    _split(burned, when=AFTER)
    bank = reburn_hint(conn, vid, "Bank")
    assert "lcsas burn" not in bank
    assert bank.startswith(f"Burn session {sid} ({label}) was staged before "
                           f"the password of 'Family' was split")
    assert "'lcsas stage --for-location Bank'" in bank
    assert f"'lcsas stage --clean --session {sid}'" in bank
    # At Home the hint would add --reburn: that burn replaces the disc
    # there, so the fix deprecates it first.
    home = reburn_hint(conn, vid, "Home")
    assert "lcsas burn" not in home
    assert f"'lcsas disc deprecate {label} Home'" in home


def test_reburn_hint_gives_the_split_fix_for_a_never_burned_volume(partial):
    conn, sid = partial["conn"], partial["session_id"]
    _first, second = partial["labels"]
    _split(partial, when=AFTER)
    hint = reburn_hint(conn, _vid(partial, second), "Home")
    assert "lcsas burn" not in hint
    assert f"Burn session {sid} ({second}) was staged before" in hint
    # #1318: the first volume's disc is in service at Home, so the abort
    # is named with the flag it needs.
    assert (f"Discard it and stage again: 'lcsas session abort {sid} "
            f"--allow-incomplete-location', then 'lcsas stage "
            f"--for-location Home'. {FLAG_WHY}") in hint


# -- 2. burn's list of kept sessions -------------------------------------------

def _burn_no_session(env: dict, *extra: str) -> list[str]:
    return ["--config", env["cfg"], "burn", "--device", env["db"],
            "--no-prompt", *extra]


def test_kept_list_names_the_burn_until_a_split(burned, caplog):
    sid = burned["session_id"]
    with caplog.at_level(logging.INFO):
        caplog.clear()
        assert main(_burn_no_session(burned)) == 1
    assert (f"lcsas burn --session {sid} --location <location>"
            in _messages(caplog))


def test_kept_list_gives_the_split_fix(burned, caplog):
    sid, label = burned["session_id"], burned["label"]
    _split(burned, when=AFTER)
    with caplog.at_level(logging.INFO):
        caplog.clear()
        assert main(_burn_no_session(burned)) == 1
        anywhere = _messages(caplog)
        caplog.clear()
        assert main(_burn_no_session(burned, "--location", "Bank")) == 1
        bank = _messages(caplog)
        caplog.clear()
        assert main(_burn_no_session(burned, "--location", "Home")) == 1
        home = _messages(caplog)
    assert "lcsas burn --session" not in anywhere
    assert f"Burn session {sid} ({label}) was staged before" in anywhere
    assert "'lcsas stage --for-location <location>'" in anywhere
    assert "'lcsas stage --for-location Bank'" in bank
    assert "lcsas burn --session" not in bank
    # At Home its verified disc is skipped: that burn burns nothing and
    # is not refused (#814), so the command stays.
    assert f"lcsas burn --session {sid} --location Home" in home
    assert "was staged before" not in home


# -- 3. status -----------------------------------------------------------------

def test_status_warns_of_a_kept_session_staged_before_a_split(burned, capsys,
                                                              caplog):
    cfg, sid, label = burned["cfg"], burned["session_id"], burned["label"]
    assert main(["--config", cfg, "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["staged_before_split"] == []
    _split(burned, when=AFTER)
    assert main(["--config", cfg, "status", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["waiting"] == []
    assert doc["staged_before_split"] == [{
        "session_id": sid, "labels": [label],
        "repositories": ["Family"], "split_on": "2999-01-01",
    }]
    with caplog.at_level(logging.INFO):
        caplog.clear()
        assert main(["--config", cfg, "status"]) == 0
    text = _messages(caplog)
    assert f"WARNING: Burn session {sid} ({label}) was staged before" in text
    assert "That volume was burned before" in text
    assert "'lcsas stage --for-location <location>'" in text
    assert f"'lcsas stage --clean --session {sid}'" in text


def test_status_is_quiet_once_the_session_is_cleaned(burned, capsys):
    _split(burned, when=AFTER)
    assert main(["--config", burned["cfg"], "stage", "--clean",
                 "--session", burned["session_id"]]) == 0
    assert burn_plans(burned["conn"], ANY_LOCATION) == []
    capsys.readouterr()
    assert main(["--config", burned["cfg"], "status", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["staged_before_split"] == []


def test_status_of_a_mixed_session_names_no_refused_burn(partial, capsys,
                                                       caplog):
    """The failed volume's needs-re-burn line gives the split fix, and
    the burned volume's kept ISO is warned of: no line names a burn."""
    cfg, sid = partial["cfg"], partial["session_id"]
    first, second = partial["labels"]
    _split(partial, when=AFTER)
    with caplog.at_level(logging.INFO):
        caplog.clear()
        assert main(["--config", cfg, "status"]) == 0
    text = _messages(caplog)
    # (The single-disc line's general 'lcsas burn --session <id>' is not
    # a burn of this session.)
    assert f"lcsas burn --session {sid}" not in text, text
    assert f"{second} needs re-burn at Home" in text
    assert (f"'lcsas session abort {sid} --allow-incomplete-location'"
            in text)
    # No line names the abort as 'session abort' refuses it (#1318).
    assert f"session abort {sid}'" not in text
    assert f"Burn session {sid} ({first}) was staged before" in text
    capsys.readouterr()
    assert main(["--config", cfg, "status", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["staged_before_split"] == [{
        "session_id": sid, "labels": [first],
        "repositories": ["Family"], "split_on": "2999-01-01",
    }]


def test_status_json_lists_both_kinds_of_one_session(partial, capsys):
    """A session with a volume waiting to be burned and a burned one has
    one entry (#1150), with the labels of both."""
    cfg, sid = partial["cfg"], partial["session_id"]
    first, second = partial["labels"]
    # Take the failed verification away: the second volume waits.
    partial["conn"].execute(
        "DELETE FROM volume_events WHERE event_type LIKE 'VERIFY_FAIL%'")
    partial["conn"].commit()
    _split(partial, when=AFTER)
    assert main(["--config", cfg, "status", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["waiting"] == [second]
    assert doc["staged_before_split"] == [
        {"session_id": sid, "labels": sorted([first, second]),
         "repositories": ["Family"], "split_on": "2999-01-01"},
    ]


# -- 4. the order in a mixed session ---------------------------------------------

def _burned_refusal(conn, sid: str, location: str, *, reburn: bool = False):
    """The refusal of the session's burned volumes' kept ISOs (#1144)."""
    plan = plan_burn(conn, sid, location, reburn=reburn)
    [found] = [r for r in plan.refusals
               if r.kind is RefusalKind.SPLIT_BURNED]
    return plan, found


def test_mixed_session_says_abort_first(partial):
    conn, sid = partial["conn"], partial["session_id"]
    first, second = partial["labels"]
    _split(partial, when=AFTER)
    plan, found = _burned_refusal(conn, sid, ANY_LOCATION)
    # The session also has a volume never burned.
    assert plan.waiting == (second,)
    assert found.split is not None and found.split.labels == (first,)
    text = found.fix
    abort = text.index(f"First run 'lcsas session abort {sid} "
                       f"--allow-incomplete-location'.")
    assert abort < text.index("'lcsas stage --for-location <location>'")
    assert "'lcsas stage --clean' refuses the session" in text
    # #1318: why the flag, said once, after what the abort does.
    assert FLAG_WHY == (
        "(--allow-incomplete-location is needed: a disc of this session is "
        "in service where its never-burned volumes were to go, and until "
        "the new volumes are burned the discs there do not restore the "
        "newest backups. Stage and burn at once.)")
    assert (f"while those volumes remain). {FLAG_WHY} Then stage the packs "
            f"again") in text
    assert f"stage --clean --session {sid}" not in text
    # With a disc to deprecate, that comes after the abort.
    _plan, home = _burned_refusal(conn, sid, "Home", reburn=True)
    text = home.fix
    assert (text.index("session abort")
            < text.index(f"'lcsas disc deprecate {first} Home'")
            < text.index("'lcsas stage --for-location Home'"))


def test_the_order_is_what_the_commands_do(partial, caplog, capsys):
    """'stage --clean' refuses while the never-burned volume remains;
    'session abort', as the fix names it, deletes it and removes every
    ISO of the session, the burned volume's kept one too.  #1318: with
    the first volume's disc in service at Home the abort is refused
    without --allow-incomplete-location, and the fix names it with it
    (test_mixed_session_says_abort_first)."""
    conn, cfg, sid = partial["conn"], partial["cfg"], partial["session_id"]
    first, second = partial["labels"]
    isos = [Path(r[0]) for r in conn.execute(
        "SELECT iso_path FROM session_volumes WHERE session_id = ?", (sid,))]
    assert isos and all(p.is_file() for p in isos)
    with caplog.at_level(logging.INFO):
        caplog.clear()
        assert main(["--config", cfg, "stage", "--clean",
                     "--session", sid]) == 1
    assert "no verified disc" in caplog.text
    assert all(p.is_file() for p in isos)
    capsys.readouterr()
    assert main(["--config", cfg, "session", "abort", "--yes", sid]) == 1
    got = capsys.readouterr()
    assert f"Not deleting {second}: staged for Home" in got.out + got.err
    assert all(p.is_file() for p in isos)
    assert main(["--config", cfg, "session", "abort", "--yes", sid,
                 "--allow-incomplete-location"]) == 0
    assert not any(p.is_file() for p in isos)
    status = dict(conn.execute("SELECT label, status FROM volumes"))
    assert status == {first: "VERIFIED"}
    assert conn.execute(
        "SELECT status FROM burn_sessions WHERE session_id = ?", (sid,),
    ).fetchone()[0] == "CLEANED"
