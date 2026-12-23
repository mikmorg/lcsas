"""Characterization of what ``lcsas burn`` would do with a burn session,
as each command says it (O1 S0, before the burn plan of #1155).

``burn``, ``burn --dry-run``, ``burn``'s picker (no ``--session``),
``status``, ``stage --clean``, ``stage``'s refusal while a session
waits (#946), ``stage``'s hold-back warning and its "No packs need
staging" hint (#672), and ``reburn_hint`` each decide on their own what
the burn of a session does, and what to say about it.  These tests pin
the exact text and exit code of each, per scenario, on a real catalog
file (``test_burn_keeps_status._setup``; only xorriso and the drive are
faked), so the burn plan that replaces those decisions changes no text
but the ones it means to.

The ``test_1155_*`` tests are #1155 (``plan_burn``): no line names a
burn that ``burn`` refuses once a password was split after the stage
(the hold-back warning, the hint, the staged-elsewhere lines and the
dry run's "To burn:" line), and the dry run's "To burn:" carries
``--allow-other-location`` and ``--create-location``.  They were strict
xfails before the fix.  The dry run of a session ``burn`` refuses for
another reason (a stage killed hard, a CONSOLIDATING volume) does not
print "To burn:" either: O1 S4 made the dry run render the burn plan
the burn itself carries out (``test_burn_plan_execution``).  Those two
were strict xfails until then.  Setup goes through :func:`_must`, which
raises ``RuntimeError``, so a broken setup is a hard failure.

Not here, and why:

- #668 (a volume left BURNING by a burn that stopped): ``burn`` resets
  it while it burns, which needs the burn itself; covered by
  ``test_burn_keeps_status`` and ``test_burn_plan_execution``.
- #968's real burn: with its ISO gone the burn gets as far as the
  drive (xorriso), which a unit test has no stub for here; its dry run
  is pinned.
- #1152 (``catalog import-receipts`` of a disc burned after a split):
  pinned by ``test_receipt_split_warn_1152``; nothing here changes it.

The time zone is pinned to UTC (``TZ`` and ``time.tzset()``): a split
recorded from a card is compared by its day (#1159).
"""

from __future__ import annotations

import dataclasses
import json
import logging
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from lcsas.burn.next_step import ABORT_FLAG_WHY
from lcsas.burn.orchestrator import (
    BurnOrchestrator,
    NothingToStageError,
    WaitingSessionGapError,
)
from lcsas.cli.main import main
from lcsas.db.packs import register_pack
from lcsas.db.sessions import create_session
from tests.unit.split_rows import write_split_row
from tests.unit.test_burn_keeps_status import _burn, _setup
from tests.unit.test_owner_leftovers_1144 import AFTER, _split
from tests.unit.test_session_pipeline import _pack_content
from tests.unit.tiny_media import tiny_pack_size
from tests.unit.volume_status import force_status

#: The day of the split :func:`_split` records with ``AFTER``.
DAY = "2999-01-01"

DRY_DONE = "[DRY RUN] Nothing was burned."


@pytest.fixture(autouse=True)
def _utc() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TZ", "UTC")
        time.tzset()
        yield
    time.tzset()


def _must(ok: bool, what: str) -> None:
    """Setup that did not go as planned: never an AssertionError."""
    if not ok:
        raise RuntimeError(f"setup: {what}")


# -- the split's texts, as burn/next_step.py writes them ---------------------

def _head(sid: str, labels: str, day: str = DAY) -> str:
    return (
        f"Burn session {sid} ({labels}) was staged before the password of "
        f"'Family' was split ({day}): its discs do not show that split, so "
        f"an heir reading them would not know which share cards rebuild "
        f"the password."
    )


def _never_burned_fix(sid: str, label: str, location: str = "Home",
                      day: str = DAY) -> str:
    return (
        f"{_head(sid, label, day)} Discard it and stage again: 'lcsas "
        f"session abort {sid}', then 'lcsas stage --for-location "
        f"{location}'."
    )


def _burned_fix(sid: str, label: str, location: str, *,
                deprecate: bool = False) -> str:
    first = (f"record its disc at {location} as deprecated ('lcsas disc "
             f"deprecate {label} {location}'), then " if deprecate else "")
    return (
        f"{_head(sid, label)} That volume was burned before, so do not "
        f"burn it again from this session: {first}stage the packs again "
        f"with 'lcsas stage --for-location {location}' and burn the new "
        f"volumes. 'lcsas stage --clean --session {sid}' removes this "
        f"session's ISOs."
    )


# -- fixtures and helpers ----------------------------------------------------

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
    _must(waiting["conn"].execute("SELECT status FROM volumes").fetchone()[0]
          == "VERIFIED", "the volume is VERIFIED")
    return waiting


@pytest.fixture
def fake_burn(monkeypatch):
    """``burn_session`` replaced: the calls the CLI would have made."""
    calls: list[dict] = []

    def _fake(self, **kwargs):
        calls.append(kwargs)
        return []

    monkeypatch.setattr(BurnOrchestrator, "burn_session", _fake)
    return calls


@pytest.fixture
def no_drive(monkeypatch):
    """The real ``burn_session``, whose own refusals (#665, #862, #905,
    #958) run before any drive is touched; reaching the drive fails."""
    def _drive(self, *args, **kwargs):
        raise AssertionError("burn_session reached the drive")

    monkeypatch.setattr(BurnOrchestrator, "_assert_blank_media", _drive)


def _run(argv: list[str], caplog: pytest.LogCaptureFixture,
         ) -> tuple[int, list[tuple[int, str]]]:
    """``main(argv)``: its exit code, and each line it logged with its
    level."""
    with caplog.at_level(logging.INFO):
        caplog.clear()
        rc = main(argv)
        lines = [(r.levelno, r.getMessage()) for r in caplog.records]
    return rc, lines


def _text(lines: list[tuple[int, str]], level: int | None = None,
          ) -> list[str]:
    return [m for lv, m in lines if level is None or lv == level]


def _burn_argv(env: dict, *extra: str) -> list[str]:
    # The device is a file that exists: the drive check passes.
    return ["--config", env["cfg"], "burn", "--session", env["session_id"],
            "--device", env["db"], "--no-prompt", *extra]


def _dry_run(env: dict, caplog: pytest.LogCaptureFixture,
             *extra: str) -> list[str]:
    rc, lines = _run(_burn_argv(env, *extra, "--dry-run"), caplog)
    _must(rc == 0, f"the dry run ended as {rc}")
    return _text(lines)


def _new_pack(env: dict, i: int = 99) -> None:
    """A pack that arrived after the stage, on no volume."""
    sha, content = _pack_content(i, 50)
    register_pack(env["conn"], sha256=sha, size_bytes=50, repo_id="family")
    mirror = env["orch"]._config.repositories["family"].mirror_path
    (mirror / "data" / sha).write_bytes(content)
    env["conn"].commit()


def _split_orch(env: dict) -> BurnOrchestrator:
    """An orchestrator whose config states the 2-of-3 split that
    :func:`_split` records, so a stage passes the drift check (#1157)."""
    orch = env["orch"]
    config = dataclasses.replace(orch._config, key_split=True,
                                 key_threshold=2, key_shares=3)
    return BurnOrchestrator(config, env["conn"], env["xorriso"],
                            orch._dvdisaster,
                            device_reader=orch._device_reader,
                            prompt=env["prompt"])


def _held_warnings(orch: BurnOrchestrator,
                   caplog: pytest.LogCaptureFixture) -> list[str]:
    """The "Not staging packs ..." warnings of a plain stage that stages
    the new pack."""
    with caplog.at_level(logging.INFO):
        caplog.clear()
        orch.stage()
        return [r.getMessage() for r in caplog.records
                if r.getMessage().startswith("Not staging packs")]


def _nothing_to_stage(orch: BurnOrchestrator) -> NothingToStageError:
    try:
        orch.stage()
    except NothingToStageError as exc:
        return exc
    raise RuntimeError("setup: the stage staged something")


def _gap(env: dict) -> str:
    """``stage``'s refusal for a snapshot that needs a waiting pack."""
    sha, repo_id = env["conn"].execute(
        """SELECT p.sha256, p.repo_id FROM packs p
           JOIN volume_packs vp ON vp.pack_id = p.pack_id
           WHERE vp.volume_id = ? LIMIT 1""", (env["volume_id"],),
    ).fetchone()
    try:
        env["orch"]._refuse_waiting_gap(
            {str(repo_id): {"snap1": frozenset({str(sha)})}}, set())
    except WaitingSessionGapError as exc:
        return str(exc)
    raise RuntimeError("setup: the stage was not refused")


def _elsewhere(label: str) -> str:
    return (f"{label} was staged for Home, not Bank: a volume's first disc "
            f"is recorded at the location it was staged for. Nothing was "
            f"burned.")


ALLOW_LINE = ("If these discs really are to be kept at Bank, run the same "
              "command again with --allow-other-location.")


# == 1. no split: the texts the plan must keep ===============================

def test_dry_run_of_a_waiting_session(waiting, caplog):
    sid, label = waiting["session_id"], waiting["label"]
    assert _dry_run(waiting, caplog, "--location", "Home") == [
        f"[DRY RUN] Session {sid}: 1 volume(s)",
        "  Location: Home (the discs would be recorded there)",
        f"  Device:   {waiting['db']}",
        f"  {label}  status=STAGING",
        "  Blank discs needed: 1 x TEST_TINY (TEST)",
        f"{DRY_DONE} To burn: lcsas burn --session {sid} --location Home",
    ]


def test_staged_elsewhere_names_the_burn(waiting, fake_burn, caplog):
    sid, label = waiting["session_id"], waiting["label"]
    rc, lines = _run(_burn_argv(waiting, "--location", "Bank"), caplog)
    assert rc == 1 and fake_burn == []
    assert _text(lines, logging.ERROR) == [
        _elsewhere(label),
        f"To burn them for Home: lcsas burn --session {sid}",
        ALLOW_LINE,
    ]


def test_hold_back_warning_names_the_burn(waiting, caplog):
    sid, label = waiting["session_id"], waiting["label"]
    _new_pack(waiting)
    assert _held_warnings(waiting["orch"], caplog) == [
        f"Not staging packs that are already on volumes waiting to be "
        f"burned: {label} in session {sid}. Burn them with 'lcsas burn "
        f"--session <id>', or 'lcsas session abort <id>' to stage their "
        f"packs again.",
    ]


def test_nothing_to_stage_hint_names_the_burn(waiting):
    sid, label = waiting["session_id"], waiting["label"]
    exc = _nothing_to_stage(waiting["orch"])
    assert str(exc) == (
        f"No packs need staging: every unarchived pack is on a volume "
        f"waiting to be burned ({label} in session {sid}).")
    assert exc.recovery_hint == (
        "lcsas burn --session <id> --location <name>, or lcsas session "
        "abort <id> to discard the waiting ISOs.")


def test_clean_and_gap_refusals_name_the_burn(waiting, caplog):
    sid, label = waiting["session_id"], waiting["label"]
    rc, lines = _run(["--config", waiting["cfg"], "stage", "--clean",
                      "--session", sid], caplog)
    assert rc == 1
    assert _text(lines, logging.ERROR) == [
        f"Session {sid} has 1 volume(s) with no verified disc ({label}) — "
        f"never burned, or burned but post-burn verification failed. "
        f"Cleaning now would permanently strand their packs as falsely "
        f"'archived'. Re-burn the session ('lcsas burn --session {sid}'); "
        f"or, if its discs were burned on another computer, import their "
        f"receipts ('lcsas catalog import-receipts <receipt files>'); or, "
        f"only if none of its discs was burned, abort it ('lcsas session "
        f"abort {sid}') to return the packs to the unarchived pool.",
    ]
    assert _gap(waiting) == (
        f"Session {sid} ({label}) is staged and waits to be burned. "
        f"Staging now would leave 1 snapshot(s) of 'Family' off the new "
        f"discs for good. Burn it first (lcsas burn --session {sid} "
        f"--location Home). If its discs were burned on another computer, "
        f"import their receipts instead (lcsas catalog import-receipts "
        f"<receipt files>). Only if none of its discs was burned, you can "
        f"discard it (lcsas session abort {sid}). Then stage again.")


def test_status_names_the_burn(waiting, caplog):
    sid = waiting["session_id"]
    rc, lines = _run(["--config", waiting["cfg"], "status"], caplog)
    assert rc == 0
    text = _text(lines)
    start = text.index("  Burn them with:")
    assert text[start:start + 3] == [
        "  Burn them with:",
        f"    lcsas burn --session {sid} --location Home",
        "  Or burn the ISOs elsewhere with 'lcsas burn-iso --emit-receipt' "
        "and import the receipts with 'lcsas catalog import-receipts'.",
    ]


# #814: a verified disc at the location is skipped, unless --reburn.

def test_dry_run_skips_a_verified_disc(burned, caplog):
    sid, label = burned["session_id"], burned["label"]
    assert _dry_run(burned, caplog, "--location", "Home") == [
        f"[DRY RUN] Session {sid}: 1 volume(s)",
        "  Location: Home (the discs would be recorded there)",
        f"  Device:   {burned['db']}",
        f"  {label}  status=VERIFIED  (verified disc at Home: skipped)",
        "  Blank discs needed: none",
        "  Skipped: 1 volume(s) already have a verified disc at Home "
        "(--reburn burns them again).",
        f"{DRY_DONE} To burn: lcsas burn --session {sid} --location Home",
    ]
    assert _dry_run(burned, caplog, "--location", "Home", "--reburn")[-1] == (
        f"{DRY_DONE} To burn: lcsas burn --session {sid} --location Home "
        f"--reburn")


def test_reburn_hint_names_the_burn(burned):
    from lcsas.burn.next_step import reburn_hint

    sid = burned["session_id"]
    assert reburn_hint(burned["conn"], burned["volume_id"], "Home") == (
        f"Its ISO is still in the staging area: burn it again with 'lcsas "
        f"burn --session {sid} --location Home --reburn'.")


# == 2. #1009: never burned, staged before a split ==========================

def test_burn_refuses_a_session_staged_before_a_split(waiting, fake_burn,
                                                      caplog):
    sid, label = waiting["session_id"], waiting["label"]
    _split(waiting, when=AFTER)
    rc, lines = _run(_burn_argv(waiting, "--location", "Home"), caplog)
    assert rc == 1 and fake_burn == []
    assert _text(lines, logging.ERROR) == [
        f"{_never_burned_fix(sid, label)} Nothing was burned."]


def test_picker_takes_the_one_waiting_session_then_refuses(waiting,
                                                           fake_burn, caplog):
    sid, label = waiting["session_id"], waiting["label"]
    _split(waiting, when=AFTER)
    rc, lines = _run(["--config", waiting["cfg"], "burn", "--device",
                      waiting["db"], "--no-prompt"], caplog)
    assert rc == 1 and fake_burn == []
    assert _text(lines) == [
        f"Burn session {sid} is the one waiting to be burned ({label}; for "
        f"location Home).",
        f"{_never_burned_fix(sid, label)} Nothing was burned.",
    ]


def test_dry_run_warns_of_the_split(waiting, caplog):
    sid, label = waiting["session_id"], waiting["label"]
    _split(waiting, when=AFTER)
    text = _dry_run(waiting, caplog, "--location", "Home")
    assert text[:5] == [
        f"[DRY RUN] Session {sid}: 1 volume(s)",
        "  Location: Home (the discs would be recorded there)",
        f"  Device:   {waiting['db']}",
        f"  {label}  status=STAGING",
        # O1 S5: a burn that is refused needs no blank disc.
        "  Blank discs needed: none",
    ]
    assert text[5] == (f"WARNING: {_never_burned_fix(sid, label)} A burn "
                       f"refuses this session.")


def test_1155_4_dry_run_names_no_refused_burn(waiting, caplog):
    _split(waiting, when=AFTER)
    text = _dry_run(waiting, caplog, "--location", "Home")
    assert text[-1] == DRY_DONE
    assert not [line for line in text if "To burn:" in line]


def test_1155_3_staged_elsewhere_gives_the_split_fix(waiting, fake_burn,
                                                     caplog):
    """The burn the line names, and the one --allow-other-location would
    run, are both refused: the split's fix, once."""
    sid, label = waiting["session_id"], waiting["label"]
    _split(waiting, when=AFTER)
    rc, lines = _run(_burn_argv(waiting, "--location", "Bank"), caplog)
    _must(rc == 1 and fake_burn == [], "the burn was refused")
    assert _text(lines, logging.ERROR) == [
        _elsewhere(label),
        _never_burned_fix(sid, label),
    ]


def test_1155_1_hold_back_warning_gives_the_split_fix(waiting, caplog):
    sid, label = waiting["session_id"], waiting["label"]
    _split(waiting, when=AFTER)
    _new_pack(waiting)
    assert _held_warnings(_split_orch(waiting), caplog) == [
        f"Not staging packs that are already on volumes waiting to be "
        f"burned: {label} in session {sid}. "
        f"{_never_burned_fix(sid, label)}",
    ]


def test_1155_2_nothing_to_stage_hint_gives_the_split_fix(waiting):
    sid, label = waiting["session_id"], waiting["label"]
    _split(waiting, when=AFTER)
    exc = _nothing_to_stage(waiting["orch"])
    _must(str(exc).startswith("No packs need staging: every unarchived "
                              "pack is on a volume waiting to be burned"),
          f"the refusal is the hold-back's: {exc}")
    assert exc.recovery_hint == _never_burned_fix(sid, label)


def test_status_gives_the_split_fix(waiting, caplog, capsys):
    sid, label = waiting["session_id"], waiting["label"]
    _split(waiting, when=AFTER)
    rc, lines = _run(["--config", waiting["cfg"], "status"], caplog)
    assert rc == 0
    text = _text(lines)
    assert "  Burn them with:" not in text
    assert f"WARNING: {_never_burned_fix(sid, label)}" in text
    capsys.readouterr()
    assert main(["--config", waiting["cfg"], "status", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["staged_before_split"] == [{
        "session_id": sid, "labels": [label], "repositories": ["Family"],
        "split_on": DAY,
    }]


def test_clean_and_gap_refusals_give_the_split_fix(waiting, caplog):
    sid, label = waiting["session_id"], waiting["label"]
    _split(waiting, when=AFTER)
    rc, lines = _run(["--config", waiting["cfg"], "stage", "--clean",
                      "--session", sid], caplog)
    assert rc == 1
    assert _text(lines, logging.ERROR) == [
        f"Session {sid} has 1 volume(s) with no verified disc ({label}) — "
        f"never burned, or burned but post-burn verification failed. "
        f"Cleaning now would permanently strand their packs as falsely "
        f"'archived'. {_never_burned_fix(sid, label)}",
    ]
    assert _gap(waiting) == (
        f"Session {sid} ({label}) is staged and waits to be burned. "
        f"Staging now would leave 1 snapshot(s) of 'Family' off the new "
        f"discs for good. {_head(sid, label)} If a volume of this session "
        f"that has no disc recorded was burned with 'lcsas burn-iso', "
        f"import its receipt first: 'lcsas session abort' deletes such a "
        f"volume. Then discard the session and stage again: 'lcsas session "
        f"abort {sid}', then 'lcsas stage --for-location Home'.")


@pytest.fixture
def two(tmp_path, monkeypatch):
    """Two burn sessions waiting to be burned, one volume each; the
    second (``sess-2``) was made after the split the tests record."""
    env = _setup(tmp_path, monkeypatch, num_packs=3,
                 pack_size=tiny_pack_size(2))
    conn = env["conn"]
    first, second = env["manifests"]
    create_session(conn, media_type="TEST_TINY",
                   staging_dir=str(tmp_path / "other"), session_id="sess-2")
    conn.execute("UPDATE burn_sessions SET created_at = "
                 "'3000-01-01T00:00:00.000+00:00' WHERE session_id = 'sess-2'")
    conn.execute("UPDATE session_volumes SET session_id = 'sess-2' "
                 "WHERE volume_id = ?", (second.volume_id,))
    conn.commit()
    env["labels"] = (first.volume_label, second.volume_label)
    yield env
    conn.close()


def test_picker_lists_several_waiting_sessions(two, caplog):
    sid = two["session_id"]
    first, second = two["labels"]
    _split(two, when=AFTER)
    rc, lines = _run(["--config", two["cfg"], "burn", "--device", two["db"],
                      "--no-prompt"], caplog)
    assert rc == 1
    assert _text(lines, logging.ERROR) == [
        "2 burn sessions are waiting to be burned; name one with --session:",
        f"  {_never_burned_fix(sid, first)}",
        f"  lcsas burn --session sess-2 --location Home    ({second})",
    ]


# == 3. #1144 / #1147: burned, its ISO kept, staged before a split ==========

def test_burn_refuses_a_disc_for_another_location(burned, fake_burn, caplog):
    sid, label = burned["session_id"], burned["label"]
    _split(burned, when=AFTER)
    rc, lines = _run(_burn_argv(burned, "--location", "Bank"), caplog)
    assert rc == 1 and fake_burn == []
    assert _text(lines, logging.ERROR) == [
        f"{_burned_fix(sid, label, 'Bank')} Nothing was burned."]
    text = _dry_run(burned, caplog, "--location", "Bank")
    assert text[5] == (f"WARNING: {_burned_fix(sid, label, 'Bank')} A burn "
                       f"refuses this session.")


def test_burn_refuses_a_reburn(burned, fake_burn, caplog):
    sid, label = burned["session_id"], burned["label"]
    _split(burned, when=AFTER)
    rc, lines = _run(_burn_argv(burned, "--location", "Home", "--reburn"),
                     caplog)
    assert rc == 1 and fake_burn == []
    fix = _burned_fix(sid, label, "Home", deprecate=True)
    assert _text(lines, logging.ERROR) == [f"{fix} Nothing was burned."]
    from lcsas.burn.next_step import reburn_hint

    assert reburn_hint(burned["conn"], burned["volume_id"], "Home") == fix


def test_a_verified_disc_there_is_skipped_not_refused(burned, fake_burn,
                                                      caplog):
    """#1144: a plain burn at Home burns nothing, so it is not refused,
    and its dry run names it."""
    sid = burned["session_id"]
    _split(burned, when=AFTER)
    rc, _lines = _run(_burn_argv(burned, "--location", "Home"), caplog)
    assert rc == 0 and len(fake_burn) == 1
    text = _dry_run(burned, caplog, "--location", "Home")
    assert not [line for line in text if line.startswith("WARNING:")]
    assert text[-1] == (f"{DRY_DONE} To burn: lcsas burn --session {sid} "
                        f"--location Home")


def test_1155_4_dry_run_of_a_refused_reburn(burned, caplog):
    _split(burned, when=AFTER)
    for where in (("--location", "Bank"), ("--location", "Home", "--reburn")):
        text = _dry_run(burned, caplog, *where)
        assert text[-1] == DRY_DONE
        assert not [line for line in text if "To burn:" in line]


def test_picker_kept_list_and_status_give_the_split_fix(burned, caplog):
    """#1147: a kept session at a location not named yet."""
    sid, label = burned["session_id"], burned["label"]
    _split(burned, when=AFTER)
    fix = _burned_fix(sid, label, "<location>")
    rc, lines = _run(["--config", burned["cfg"], "burn", "--device",
                      burned["db"], "--no-prompt"], caplog)
    assert rc == 1
    assert _text(lines, logging.ERROR) == [
        "No burn session is waiting to be burned. These sessions' ISOs are "
        "still in the staging area, to burn discs for another location; "
        "name one with --session:",
        f"  {fix}",
    ]
    rc, lines = _run(["--config", burned["cfg"], "status"], caplog)
    assert rc == 0
    assert f"WARNING: {fix}" in _text(lines)


@pytest.fixture
def mixed(tmp_path, monkeypatch):
    """#1147: two volumes of one session staged for Home, the first
    burned and verified there, the second never burned (its disc failed
    verification and was not recorded)."""
    env = _setup(tmp_path, monkeypatch, num_packs=3,
                 pack_size=tiny_pack_size(2))
    first, second = (m.volume_label for m in env["manifests"])
    env["bad"].add(second)
    _burn(env)
    env["labels"] = (first, second)
    yield env
    env["conn"].close()


def test_mixed_session_staged_elsewhere(mixed, fake_burn, caplog):
    sid = mixed["session_id"]
    _first, second = mixed["labels"]
    rc, lines = _run(_burn_argv(mixed, "--location", "Bank"), caplog)
    assert rc == 1 and fake_burn == []
    assert _text(lines, logging.ERROR) == [
        _elsewhere(second),
        f"To burn them for Home: lcsas burn --session {sid}",
        ALLOW_LINE,
    ]


def test_mixed_session_dry_run_warns_of_the_never_burned(mixed, caplog):
    sid = mixed["session_id"]
    first, second = mixed["labels"]
    _split(mixed, when=AFTER)
    text = _dry_run(mixed, caplog, "--location", "Home")
    assert text[3:7] == [
        f"  {first}  status=VERIFIED  (verified disc at Home: skipped)",
        f"  {second}  status=STAGING",
        "  Blank discs needed: none",  # O1 S5: refused
        "  Skipped: 1 volume(s) already have a verified disc at Home "
        "(--reburn burns them again).",
    ]
    # #1318: the first volume's disc is in service at Home, where the
    # second was to go: the abort of the fix carries the flag it needs.
    fix = _never_burned_fix(sid, second).replace(
        f"'lcsas session abort {sid}'",
        f"'lcsas session abort {sid} --allow-incomplete-location'")
    assert [line for line in text if line.startswith("WARNING:")] == [
        f"WARNING: {fix}{ABORT_FLAG_WHY} A burn refuses this session."]


# == 4. #1155: the dry run's "To burn:" carries what the burn needs =========

def test_1155_4_to_burn_carries_allow_other_location(waiting, caplog):
    sid = waiting["session_id"]
    text = _dry_run(waiting, caplog, "--location", "Bank",
                    "--allow-other-location")
    assert text[-1] == (f"{DRY_DONE} To burn: lcsas burn --session {sid} "
                        f"--location Bank --allow-other-location")


def test_1155_4_to_burn_carries_create_location(waiting, caplog):
    sid = waiting["session_id"]
    text = _dry_run(waiting, caplog, "--location", "Vault",
                    "--create-location", "--allow-other-location")
    _must("  Vault is not registered yet: the burn (--create-location) "
          "would register it." in text, "Vault is a new location")
    assert text[-1] == (f"{DRY_DONE} To burn: lcsas burn --session {sid} "
                        f"--location Vault --allow-other-location "
                        f"--create-location")


# == 5. sessions burn refuses for another reason ============================

def test_burn_refuses_an_unfinished_stage(waiting, no_drive, caplog):
    """#862: a stage killed hard left no session.json."""
    sid = waiting["session_id"]
    folder = Path(waiting["conn"].execute(
        "SELECT staging_dir FROM burn_sessions").fetchone()[0])
    (folder / "session.json").unlink()
    rc, lines = _run(_burn_argv(waiting, "--location", "Home"), caplog)
    assert rc == 1
    assert _text(lines, logging.ERROR) == [
        f"The stage of burn session {sid} did not finish: its staging "
        f"folder has no session.json. Its discs could name a snapshot "
        f"whose packs are on no disc. Nothing was burned. Remove the "
        f"session with 'lcsas session abort {sid}', then run 'lcsas stage' "
        f"again.",
    ]


def test_dry_run_of_an_unfinished_stage_names_no_burn(waiting, caplog):
    folder = Path(waiting["conn"].execute(
        "SELECT staging_dir FROM burn_sessions").fetchone()[0])
    (folder / "session.json").unlink()
    text = _dry_run(waiting, caplog, "--location", "Home")
    assert not [line for line in text if "To burn:" in line]


def test_burn_refuses_a_consolidating_volume(burned, no_drive, caplog):
    """#905: its packs are being moved onto a new volume."""
    label = burned["label"]
    force_status(burned["conn"], burned["volume_id"], "CONSOLIDATING")
    burned["conn"].commit()
    rc, lines = _run(_burn_argv(burned, "--location", "Bank"), caplog)
    assert rc == 1
    assert _text(lines, logging.ERROR) == [
        f"Cannot burn volume {label}: it is CONSOLIDATING; its packs are "
        f"being consolidated onto a new volume; burn that session and run "
        f"'lcsas consolidate --deprecate', or 'lcsas session abort' it to "
        f"make this volume VERIFIED again. Nothing was burned.",
    ]


def test_dry_run_of_a_consolidating_volume_names_no_burn(burned, caplog):
    force_status(burned["conn"], burned["volume_id"], "CONSOLIDATING")
    burned["conn"].commit()
    text = _dry_run(burned, caplog, "--location", "Bank")
    assert not [line for line in text if "To burn:" in line]


def test_burn_refuses_an_incomplete_stage(waiting, no_drive, caplog):
    """#665: the ISO's hash was never recorded."""
    sid, label = waiting["session_id"], waiting["label"]
    waiting["conn"].execute("UPDATE session_volumes SET iso_sha256 = ''")
    waiting["conn"].commit()
    rc, lines = _run(_burn_argv(waiting, "--location", "Home"), caplog)
    assert rc == 1
    assert _text(lines, logging.ERROR) == [
        f"Staging of {label} did not finish: the ISO has no recorded hash "
        f"and may lack its error-correction data. Nothing was burned.",
        f"Hint: lcsas session abort {sid}, then lcsas stage again.",
    ]


def _gone_note(label: str) -> str:
    return (f"  {label}  status=STAGING  (its ISO is gone: the session's "
            f"staging area was cleaned; a burn stops here. Stage it again "
            f"with 'lcsas stage --for-location Home')")


def test_dry_run_of_a_gone_iso(waiting, caplog):
    """#968: the burn stops on a volume whose ISO is gone."""
    label = waiting["label"]
    for (iso,) in waiting["conn"].execute(
            "SELECT iso_path FROM session_volumes"):
        Path(iso).unlink()
    text = _dry_run(waiting, caplog, "--location", "Home")
    assert text[3:6] == [
        _gone_note(label),
        "  Blank discs needed: none",
        "  Stops: 1 volume(s) have no ISO to burn.",
    ]


def test_burn_refuses_a_blank_iso_path(waiting, no_drive, caplog):
    """#958: a catalog rebuilt from discs records no ISO path."""
    label = waiting["label"]
    waiting["conn"].execute("UPDATE session_volumes SET iso_path = ''")
    waiting["conn"].commit()
    text = _dry_run(waiting, caplog, "--location", "Home")
    assert text[3:6] == [
        _gone_note(label),
        "  Blank discs needed: none",
        "  Stops: 1 volume(s) have no ISO to burn.",
    ]
    rc, lines = _run(_burn_argv(waiting, "--location", "Home"), caplog)
    assert rc == 1
    assert _text(lines, logging.ERROR) == [
        f"The ISO of {label} is not on this computer: the catalog records "
        f"no ISO path for it (a catalog rebuilt from discs has none). "
        f"Nothing was burned.",
        "Hint: To burn another disc of these volumes, stage them again: "
        "lcsas stage --for-location Home, then lcsas burn --session latest "
        "--location Home.",
    ]


# == 6. #1159: a split recorded from a card is compared by its day ===========

#: When the session of these tests was staged: midday UTC.
STAGED = "2030-06-01T12:00:00.000+00:00"


@pytest.mark.parametrize(("split_at", "day"), [
    # The card's day, recorded after the stage: the same day counts as
    # staged before the split.
    ("2030-06-01/2030-06-02T00:00:00.000+00:00", "2030-06-01"),
    # A card that prints no date, recorded after the stage.
    ("../2030-06-02T00:00:00.000+00:00", "date unknown"),
    # The rc15 form of a card's day (midnight UTC of it).
    ("2030-06-01T00:00:00.000+00:00", "2030-06-01"),
])
def test_a_split_known_to_the_day_refuses(waiting, fake_burn, caplog,
                                          split_at, day):
    sid, label = waiting["session_id"], waiting["label"]
    conn = waiting["conn"]
    conn.execute("UPDATE burn_sessions SET created_at = ?", (STAGED,))
    (repo_id,) = conn.execute("SELECT repo_id FROM repositories").fetchone()
    write_split_row(conn, repo_id, 2, 3, 12345, split_at=split_at)
    rc, lines = _run(_burn_argv(waiting, "--location", "Home"), caplog)
    assert rc == 1 and fake_burn == []
    assert _text(lines, logging.ERROR) == [
        f"{_never_burned_fix(sid, label, day=day)} Nothing was burned."]


@pytest.mark.parametrize("split_at", [
    # The day before the stage.
    "2030-05-31/2030-05-31T10:00:00.000+00:00",
    # The card's day, but recorded before the stage (#1160 fork 3).
    "2030-06-01/2030-06-01T08:00:00.000+00:00",
    # A card that prints no date, recorded before the stage.
    "../2030-05-31T00:00:00.000+00:00",
])
def test_a_split_before_the_stage_does_not_refuse(waiting, fake_burn, caplog,
                                                  split_at):
    sid = waiting["session_id"]
    conn = waiting["conn"]
    conn.execute("UPDATE burn_sessions SET created_at = ?", (STAGED,))
    (repo_id,) = conn.execute("SELECT repo_id FROM repositories").fetchone()
    write_split_row(conn, repo_id, 2, 3, 12345, split_at=split_at)
    rc, _lines = _run(_burn_argv(waiting, "--location", "Home"), caplog)
    assert rc == 0 and len(fake_burn) == 1
    text = _dry_run(waiting, caplog, "--location", "Home")
    assert not [line for line in text if line.startswith("WARNING:")]
    assert text[-1] == (f"{DRY_DONE} To burn: lcsas burn --session {sid} "
                        f"--location Home")
