"""O1 S4: ``burn`` and ``burn --dry-run`` carry out the burn plan.

``burn_session`` used to decide on its own what it refuses (#665, #862,
#668, #905, #958), and ``burn --dry-run`` only knew of a password split
(#1009).  Both now carry out :func:`~lcsas.burn.next_step.plan_burn`, so:

- ``burn_session`` raises ``BurnError``, before any catalog write, if
  and only if the plan is refused, with the plan's own message and hint
  (equivalence, over the scenarios of
  ``test_burn_plan_characterization``);
- ``plan_burn`` writes nothing;
- the dry run warns of exactly what the burn refuses with, and then
  names no burn;
- one deliberate change (#668): a burn that is refused no longer resets
  a volume left BURNING by a burn killed outright; the next burn that is
  not refused does;
- the owner's decision of 2026-12-12 (O1 fork 1): six hints that name
  a burn give, when ``burn`` refuses that burn for a reason other than
  a split, the refusal's fix (its message without "Nothing was
  burned.", then its hint); the others still name the burn then, as
  before (``BurnPlan.split_refused``; O1 S5 reworks them), but for
  ``lcsas status``'s "Burn them with:" list (owner, 2026-12-18): it
  names no burn that ``burn`` refuses, and gives the refusal's fix;
- ``burn_session`` itself refuses a session staged before a password
  split, also with ``skip_burn``: before, only ``lcsas burn`` did.

Real catalogs (``test_burn_keeps_status._setup``); xorriso and the drive
are faked, and reaching the drive raises :class:`_DriveReachedError`, so a burn that
is not refused stops there, before its loop looks for a missing ISO.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from lcsas.burn.next_step import (
    ANY_LOCATION,
    RefusalKind,
    Why,
    plan_burn,
    reburn_hint,
    reburn_plan,
    replacement_hint,
    staged_for_unknown_burn_refusal,
)
from lcsas.burn.orchestrator import BurnOrchestrator, NothingToStageError
from lcsas.db.locations import list_locations
from lcsas.db.volume_copies import add_volume_copy
from lcsas.exceptions import BurnError
from tests.unit.older_catalog import as_older
from tests.unit.test_burn_keeps_status import (
    _burn,
    _left_burning_by_older_lcsas,
    _setup,
)
from tests.unit.test_burn_plan_characterization import (
    DRY_DONE,
    _burn_argv,
    _elsewhere,
    _gap,
    _run,
    _text,
)
from tests.unit.test_owner_leftovers_1144 import AFTER, BEFORE, _split
from tests.unit.tiny_media import tiny_pack_size
from tests.unit.volume_status import force_status, update_status

K = RefusalKind


@pytest.fixture(autouse=True)
def _utc() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TZ", "UTC")
        time.tzset()
        yield
    time.tzset()


class _DriveReachedError(Exception):
    """The burn reached the drive: nothing refused it.  Its one argument
    is the label of the volume the burn asked a blank disc for."""


def _stop_at_the_drive(monkeypatch) -> None:
    def _reached(self, device: str, label: str) -> None:
        raise _DriveReachedError(label)

    monkeypatch.setattr(BurnOrchestrator, "_assert_blank_media", _reached)


@pytest.fixture
def drive(scenario, monkeypatch):
    """Reaching the drive raises :class:`_DriveReachedError`; only after
    :func:`scenario`, whose burned sessions burn their first discs."""
    _stop_at_the_drive(monkeypatch)


# -- the burn sessions ---------------------------------------------------------

def _waiting(tmp_path, monkeypatch) -> dict:
    """One volume staged for Home, waiting to be burned."""
    env = _setup(tmp_path, monkeypatch, num_packs=3, pack_size=50)
    [manifest] = env["manifests"]
    env["label"] = manifest.volume_label
    env["volume_id"] = manifest.volume_id
    return env


def _burned(tmp_path, monkeypatch) -> dict:
    """That volume burned and verified at Home; its ISO is kept."""
    env = _waiting(tmp_path, monkeypatch)
    _burn(env)
    return env


def _mixed(tmp_path, monkeypatch) -> dict:
    """Two volumes of one session staged for Home: the first burned and
    verified there, the second never burned (its disc failed)."""
    env = _setup(tmp_path, monkeypatch, num_packs=3,
                 pack_size=tiny_pack_size(2))
    first, second = env["manifests"]
    env["bad"].add(second.volume_label)
    _burn(env)
    env["label"] = first.volume_label
    env["volume_id"] = first.volume_id
    return env


def _pair(tmp_path, monkeypatch) -> dict:
    """Two volumes of one session staged for Home, waiting to be burned:
    ``volume_id`` is the first, ``other_id`` the second."""
    env = _setup(tmp_path, monkeypatch, num_packs=3,
                 pack_size=tiny_pack_size(2))
    first, second = env["manifests"]
    env["label"] = first.volume_label
    env["volume_id"] = first.volume_id
    env["other_label"] = second.volume_label
    env["other_id"] = second.volume_id
    return env


_BASES: dict[str, Callable[..., dict]] = {
    "waiting": _waiting, "burned": _burned, "mixed": _mixed, "pair": _pair,
}


def _no_hash(env: dict) -> None:
    env["conn"].execute("UPDATE volumes SET iso_sha256 = NULL")


def _killed(env: dict) -> None:
    folder = Path(env["conn"].execute(
        "SELECT staging_dir FROM burn_sessions").fetchone()[0])
    (folder / "session.json").unlink()


def _no_iso_path(env: dict) -> None:
    env["conn"].execute("UPDATE session_volumes SET iso_path = ''")


def _isos_gone(env: dict) -> None:
    for (iso,) in env["conn"].execute("SELECT iso_path FROM session_volumes"):
        Path(iso).unlink()


def _status_to(status: str) -> Callable[[dict], None]:
    def _set(env: dict) -> None:
        force_status(env["conn"], env["volume_id"], status)
    return _set


def _burning(env: dict) -> None:
    update_status(env["conn"], env["volume_id"], "BURNING")


def _split_after(env: dict) -> None:
    _split(env, when=AFTER)


def _split_before(env: dict) -> None:
    _split(env, when=BEFORE)


def _nothing(env: dict) -> None:
    pass


def _both(*steps: Callable[[dict], None]) -> Callable[[dict], None]:
    def _do(env: dict) -> None:
        for step in steps:
            step(env)
    return _do


def _second(step: Callable[[dict], None]) -> Callable[[dict], None]:
    """*step*, done to the second volume of a :func:`_pair`."""
    def _do(env: dict) -> None:
        step({**env, "volume_id": env["other_id"]})
    return _do


def _no_hash_of(env: dict) -> None:
    env["conn"].execute(
        "UPDATE volumes SET iso_sha256 = NULL WHERE volume_id = ?",
        (env["volume_id"],))


def _no_iso_path_of(env: dict) -> None:
    env["conn"].execute(
        "UPDATE session_volumes SET iso_path = '' WHERE volume_id = ?",
        (env["volume_id"],))


def _iso_gone_of(env: dict) -> None:
    [(iso,)] = env["conn"].execute(
        "SELECT iso_path FROM session_volumes WHERE volume_id = ?",
        (env["volume_id"],)).fetchall()
    Path(iso).unlink()


def _disc_at_home(env: dict) -> None:
    add_volume_copy(env["conn"], env["volume_id"], "Home")


#: name -> (session, what is done to it, location, --reburn, what the
#: burn refuses with).  The rows of test_burn_plan_characterization.
SCENARIOS: dict[str, tuple[str, Callable[[dict], None], str, bool,
                           tuple[RefusalKind, ...]]] = {
    "waiting": ("waiting", _nothing, "Home", False, ()),
    "#665 incomplete stage": ("waiting", _no_hash, "Home", False,
                              (K.STAGE_INCOMPLETE,)),
    "#862 killed stage": ("waiting", _killed, "Home", False,
                          (K.STAGE_UNFINISHED,)),
    "#668 BURNING, was STAGING": ("waiting", _burning, "Home", False, ()),
    "#668 BURNING, was BURNED": ("waiting", _left_burning_by_older_lcsas,
                                 "Home", False, ()),
    "#668 BURNING with a disc": ("burned", _status_to("BURNING"), "Home",
                                 False, (K.BURNING_WITH_DISC,)),
    "#814 verified there": ("burned", _nothing, "Home", False, ()),
    "#814 verified there, --reburn": ("burned", _nothing, "Home", True, ()),
    "#814 verified there, ISO gone": ("burned", _isos_gone, "Home", False,
                                      ()),
    "another location": ("burned", _nothing, "Bank", False, ()),
    "#905 CONSOLIDATING": ("burned", _status_to("CONSOLIDATING"), "Bank",
                           False, (K.MAY_NOT_BURN,)),
    "#958 no ISO path": ("waiting", _no_iso_path, "Home", False,
                         (K.ISO_NOT_HERE,)),
    "#1221 ISO gone": ("waiting", _isos_gone, "Home", False,
                       (K.ISO_NOT_HERE,)),
    "#1221 the second ISO gone": ("pair", _second(_iso_gone_of), "Home",
                                  False, (K.ISO_NOT_HERE,)),
    "#1221 ISO gone, another location": ("burned", _isos_gone, "Bank", False,
                                         (K.ISO_NOT_HERE,)),
    "#1009 split, never burned": ("waiting", _split_after, "Home", False,
                                  (K.SPLIT_NEVER_BURNED,)),
    "split before the stage": ("waiting", _split_before, "Home", False, ()),
    "#1144 split, another location": ("burned", _split_after, "Bank", False,
                                      (K.SPLIT_BURNED,)),
    "#1144 split, verified there": ("burned", _split_after, "Home", False,
                                    ()),
    "#1144 split, --reburn": ("burned", _split_after, "Home", True,
                              (K.SPLIT_BURNED,)),
    "#1147 mixed session, split": ("mixed", _split_after, "Home", False,
                                   (K.SPLIT_NEVER_BURNED,)),
    "#1147 mixed session, split, --reburn": (
        "mixed", _split_after, "Home", True,
        (K.SPLIT_NEVER_BURNED, K.SPLIT_BURNED)),
    "#1147 kept session, location not named": (
        "burned", _split_after, ANY_LOCATION, False, (K.SPLIT_BURNED,)),
    # Two refusals in one session: the burn raises the one master's
    # burn_session raised first (#665, then #862, then #668, then #905,
    # then #958).
    "#665 and CONSOLIDATING": (
        "pair", _both(_no_hash_of, _second(_status_to("CONSOLIDATING"))),
        "Home", False, (K.STAGE_INCOMPLETE,)),
    # Master reset the first volume, then refused; now nothing is reset.
    "#668 reset and CONSOLIDATING": (
        "pair", _both(_burning, _second(_status_to("CONSOLIDATING"))),
        "Home", False, (K.MAY_NOT_BURN,)),
    "CONSOLIDATING and #958 no ISO path": (
        "pair", _both(_status_to("CONSOLIDATING"), _second(_no_iso_path_of)),
        "Home", False, (K.MAY_NOT_BURN,)),
    "#668 BURNING with a disc and #665": (
        "pair", _both(_burning, _disc_at_home, _second(_no_hash_of)),
        "Home", False, (K.STAGE_INCOMPLETE,)),
}


@pytest.fixture(params=sorted(SCENARIOS))
def scenario(request, tmp_path, monkeypatch) -> Iterator[dict]:
    base, prepare, location, reburn, kinds = SCENARIOS[request.param]
    env = _BASES[base](tmp_path, monkeypatch)
    prepare(env)
    env["conn"].commit()
    env.update(location=location, reburn=reburn, kinds=kinds)
    yield env
    env["conn"].close()


def _statuses(env: dict) -> list[tuple[str, str]]:
    return [tuple(r) for r in env["conn"].execute(
        "SELECT label, status FROM volumes ORDER BY volume_id")]


def _burn_there(env: dict, **kwargs) -> list:
    return env["orch"].burn_session(
        env["session_id"], location=env["location"], device="/dev/sr0",
        interactive=True, reburn=env["reburn"], **kwargs)


def _refused_with(env: dict) -> BurnError | None:
    """What ``burn_session`` refuses with; None when it reached the drive
    or had nothing to burn (#814)."""
    try:
        _burn_there(env)
    except BurnError as exc:
        return exc
    except _DriveReachedError:
        pass
    return None


# -- 1. burn_session refuses if and only if its plan does ----------------------

def test_burn_refuses_before_any_write_iff_the_plan_does(scenario, drive):
    conn = scenario["conn"]
    plan = plan_burn(conn, scenario["session_id"], scenario["location"],
                     reburn=scenario["reburn"])
    assert tuple(r.kind for r in plan.refusals) == scenario["kinds"]
    before, statuses = conn.total_changes, _statuses(scenario)
    try:
        receipts = _burn_there(scenario)
    except BurnError as exc:
        assert plan.refused
        assert conn.total_changes == before
        assert _statuses(scenario) == statuses
        split = [r for r in plan.refusals if r.split is not None]
        if split:
            assert str(exc) == " ".join(r.message for r in split)
            assert exc.recovery_hint == ""
        else:
            [refusal] = plan.refusals
            assert str(exc) == refusal.message
            assert exc.recovery_hint == (refusal.hint or "")
    except _DriveReachedError as reached:
        assert not plan.refused
        # The first volume the plan burns is the one it asks a disc for.
        assert reached.args == (plan.to_burn[0].label,)
    else:
        # #814: every volume has its verified disc there.
        assert not plan.refused and not plan.to_burn
        assert receipts == [] and conn.total_changes == before


def test_plan_burn_writes_nothing(scenario):
    conn = scenario["conn"]
    locations = [loc.name for loc in list_locations(conn)]
    before = conn.total_changes
    for location in (scenario["location"], None, ANY_LOCATION, "Vault"):
        for reburn in (False, True):
            plan_burn(conn, scenario["session_id"], location, reburn=reburn)
    assert conn.total_changes == before
    assert [loc.name for loc in list_locations(conn)] == locations


def test_skip_burn_reads_no_iso_so_a_blank_path_is_not_refused(
        tmp_path, monkeypatch):
    """#958 is about the ISO file, which skip_burn never reads."""
    env = _waiting(tmp_path, monkeypatch)
    _no_iso_path(env)
    env["conn"].commit()
    env.update(location="Home", reburn=False)
    [refusal] = plan_burn(env["conn"], env["session_id"], "Home").refusals
    assert refusal.kind is K.ISO_NOT_HERE
    [receipt] = _burn_there(env, skip_burn=True)
    assert receipt.verify_passed


@pytest.mark.parametrize("skip_burn", [False, True])
def test_burn_session_refuses_a_session_split_after_its_stage(
        tmp_path, monkeypatch, skip_burn):
    """Master's burn_session left the split to 'lcsas burn' (#1009):
    called itself, it went on to the drive, or with skip_burn returned a
    receipt.  Its burn plan refuses the session now, before any write."""
    env = _waiting(tmp_path, monkeypatch)
    _split(env, when=AFTER)
    env["conn"].commit()
    env.update(location="Home", reburn=False)
    _stop_at_the_drive(monkeypatch)
    [refusal] = plan_burn(env["conn"], env["session_id"], "Home").refusals
    assert refusal.kind is K.SPLIT_NEVER_BURNED
    before = env["conn"].total_changes
    with pytest.raises(BurnError) as refused:
        _burn_there(env, skip_burn=skip_burn)
    assert str(refused.value) == refusal.message
    assert env["conn"].total_changes == before
    assert _statuses(env) == [(env["label"], "STAGING")]


# -- 2. the dry run warns of what the burn refuses with ------------------------

def _fix_of(exc: BurnError) -> str:
    """What the dry run says in place of a burn ``burn`` refuses: the
    refusal without "Nothing was burned.", then its hint."""
    fix = str(exc).replace(" Nothing was burned.", "")
    return f"{fix} {exc.recovery_hint}" if exc.recovery_hint else fix


#: The scenarios a dry run can name: '--location <location>' is none.
NAMED = [name for name, row in sorted(SCENARIOS.items())
         if row[2] != ANY_LOCATION]


@pytest.mark.parametrize("scenario", NAMED, indirect=True)
def test_dry_run_warns_of_what_the_burn_refuses(scenario, drive, caplog):
    extra = ["--location", scenario["location"], "--dry-run"]
    if scenario["reburn"]:
        extra.append("--reburn")
    rc, lines = _run(_burn_argv(scenario, *extra), caplog)
    assert rc == 0  # owner decision 2026-12-12 (O1 fork 2)
    text = _text(lines)
    warned = [
        line.removeprefix("WARNING: ").removesuffix(
            " A burn refuses this session.")
        for line in text if line.startswith("WARNING: ")
    ]
    refused = _refused_with(scenario)
    if refused is None:
        assert warned == []
        assert text[-1].startswith(f"{DRY_DONE} To burn: ")
    else:
        assert warned
        assert " ".join(warned) == _fix_of(refused)
        assert text[-1] == DRY_DONE


# -- 3. the dry run of each refusal, in full -----------------------------------

def _killed_fix(sid: str) -> str:
    return (
        f"The stage of burn session {sid} did not finish: its staging "
        f"folder has no session.json. Its discs could name a snapshot "
        f"whose packs are on no disc. Remove the session with 'lcsas "
        f"session abort {sid}', then run 'lcsas stage' again."
    )


def _incomplete_fix(sid: str, label: str) -> str:
    return (
        f"Staging of {label} did not finish: the ISO has no recorded hash "
        f"and may lack its error-correction data. lcsas session abort "
        f"{sid}, then lcsas stage again."
    )


def _consolidating_fix(label: str) -> str:
    return (
        f"Cannot burn volume {label}: it is CONSOLIDATING; its packs are "
        f"being consolidated onto a new volume; burn that session and run "
        f"'lcsas consolidate --deprecate', or 'lcsas session abort' it to "
        f"make this volume VERIFIED again."
    )


def _burning_fix(label: str) -> str:
    return (
        f"Volume {label} is BURNING but already has a disc recorded. Check "
        f"it with 'lcsas catalog reconcile' and 'lcsas verify {label} "
        f"--disc'."
    )


def _not_here_fix(label: str) -> str:
    return (
        f"The ISO of {label} is not on this computer: the catalog records "
        f"no ISO path for it (a catalog rebuilt from discs has none). To "
        f"burn another disc of these volumes, stage them again: lcsas "
        f"stage --for-location Home, then lcsas burn --session latest "
        f"--location Home."
    )


def _gone_fix(label: str) -> str:
    """#1221: *label*, the second of two volumes, was never burned."""
    return (
        f"The ISO of {label} is not in the staging area: 'lcsas stage "
        f"--clean' removed it, or the file was deleted. If {label} was "
        f"burned on another computer, import the receipt (lcsas catalog "
        f"import-receipts <receipt files>). If not, 'lcsas catalog "
        f"reconcile --fix' deletes it from the catalog, and the next 'lcsas "
        f"stage' takes the packs again. The other volumes of this session "
        f"can be burned after that."
    )


def _head(env: dict, location: str, status: str) -> list[str]:
    return [
        f"[DRY RUN] Session {env['session_id']}: 1 volume(s)",
        f"  Location: {location} (the discs would be recorded there)",
        f"  Device:   {env['db']}",
        f"  {env['label']}  status={status}",
    ]


def _warning(fix: str) -> str:
    return f"WARNING: {fix} A burn refuses this session."


def test_dry_run_of_a_killed_stage(tmp_path, monkeypatch, caplog):
    """O1 S5: a refused burn needs no blank disc, whatever the refusal."""
    env = _waiting(tmp_path, monkeypatch)
    _killed(env)
    rc, lines = _run(_burn_argv(env, "--location", "Home", "--dry-run"),
                     caplog)
    assert rc == 0
    assert _text(lines) == [
        *_head(env, "Home", "STAGING"),
        "  Blank discs needed: none",
        _warning(_killed_fix(env["session_id"])),
        DRY_DONE,
    ]


def test_dry_run_of_an_incomplete_stage(tmp_path, monkeypatch, caplog):
    """#665: the volume is not burned, so it needs no blank disc."""
    env = _waiting(tmp_path, monkeypatch)
    _no_hash(env)
    env["conn"].commit()
    rc, lines = _run(_burn_argv(env, "--location", "Home", "--dry-run"),
                     caplog)
    assert rc == 0
    assert _text(lines) == [
        *_head(env, "Home", "STAGING"),
        "  Blank discs needed: none",
        _warning(_incomplete_fix(env["session_id"], env["label"])),
        DRY_DONE,
    ]


def test_dry_run_of_a_consolidating_volume(tmp_path, monkeypatch, caplog):
    env = _burned(tmp_path, monkeypatch)
    force_status(env["conn"], env["volume_id"], "CONSOLIDATING")
    env["conn"].commit()
    rc, lines = _run(_burn_argv(env, "--location", "Bank", "--dry-run"),
                     caplog)
    assert rc == 0
    assert _text(lines) == [
        *_head(env, "Bank", "CONSOLIDATING"),
        "  Blank discs needed: none",  # O1 S5: refused
        _warning(_consolidating_fix(env["label"])),
        DRY_DONE,
    ]


def test_dry_run_of_a_blank_iso_path(tmp_path, monkeypatch, caplog):
    env = _waiting(tmp_path, monkeypatch)
    _no_iso_path(env)
    env["conn"].commit()
    rc, lines = _run(_burn_argv(env, "--location", "Home", "--dry-run"),
                     caplog)
    assert rc == 0
    note = "  (its ISO is gone: a burn refuses this session)"
    head = _head(env, "Home", "STAGING")
    head[-1] += note
    assert _text(lines) == [
        *head,
        "  Blank discs needed: none",
        "  Stops: 1 volume(s) have no ISO to burn.",
        _warning(_not_here_fix(env["label"])),
        DRY_DONE,
    ]


def test_dry_run_of_a_burning_volume_with_a_disc(tmp_path, monkeypatch,
                                                 caplog):
    """#668: refused even though its verified disc there is skipped."""
    env = _burned(tmp_path, monkeypatch)
    force_status(env["conn"], env["volume_id"], "BURNING")
    env["conn"].commit()
    rc, lines = _run(_burn_argv(env, "--location", "Home", "--dry-run"),
                     caplog)
    assert rc == 0
    head = _head(env, "Home", "BURNING")
    head[-1] += "  (verified disc at Home: skipped)"
    assert _text(lines) == [
        *head,
        "  Blank discs needed: none",
        "  Skipped: 1 volume(s) already have a verified disc at Home "
        "(--reburn burns them again).",
        _warning(_burning_fix(env["label"])),
        DRY_DONE,
    ]


@pytest.mark.parametrize(("base", "prep", "location", "kind"), [
    ("waiting", _split_after, "Home", K.SPLIT_NEVER_BURNED),
    ("burned", _split_after, "Bank", K.SPLIT_BURNED),
    ("waiting", _killed, "Home", K.STAGE_UNFINISHED),
    ("waiting", _no_hash, "Home", K.STAGE_INCOMPLETE),
    ("burned", _status_to("CONSOLIDATING"), "Bank", K.MAY_NOT_BURN),
    ("burned", _status_to("BURNING"), "Home", K.BURNING_WITH_DISC),
    ("pair", _second(_no_iso_path_of), "Home", K.ISO_NOT_HERE),
])
def test_a_refused_burn_needs_no_blank_disc(tmp_path, monkeypatch, caplog,
                                            base, prep, location, kind):
    """O1 S5: "Blank discs needed" counts only the volumes a burn that is
    not refused would burn, whatever the refusal; before, only an
    incomplete stage (#665) gave "none"."""
    env = _BASES[base](tmp_path, monkeypatch)
    prep(env)
    env["conn"].commit()
    plan = plan_burn(env["conn"], env["session_id"], location)
    assert [r.kind for r in plan.refusals] == [kind]
    assert plan.blanks() == {}
    rc, lines = _run(_burn_argv(env, "--location", location, "--dry-run"),
                     caplog)
    assert rc == 0
    assert "  Blank discs needed: none" in _text(lines)


def test_an_iso_gone_is_said_before_the_first_disc(tmp_path, monkeypatch,
                                                   caplog):
    """#1221: the burn wrote the first disc, asked for the second blank
    and then stopped with "Unexpected error" on the ISO that was gone all
    along.  Now it burns nothing and says what to do; after that step the
    first volume burns."""
    env = _pair(tmp_path, monkeypatch)
    _second(_iso_gone_of)(env)
    fix = _gone_fix(env["other_label"])
    with pytest.raises(BurnError) as exc:
        _burn(env)
    assert _fix_of(exc.value) == fix
    env["xorriso"].burn_iso.assert_not_called()
    assert env["prompt"].messages == []
    assert _statuses(env) == [(env["label"], "STAGING"),
                              (env["other_label"], "STAGING")]
    env["conn"].execute("DELETE FROM session_volumes WHERE volume_id = ?",
                        (env["other_id"],))
    env["conn"].commit()
    [receipt] = _burn(env)
    assert receipt.volume_label == env["label"] and receipt.verify_passed


def test_an_iso_deleted_during_the_burn(tmp_path, monkeypatch):
    """The burn still looks for the file at each disc, and says what is
    recorded: a BurnError, never "Unexpected error" (#1221)."""
    env = _pair(tmp_path, monkeypatch)
    burned = env["xorriso"].burn_iso.side_effect

    def _burn_then_delete(*args, **kwargs):
        _second(_iso_gone_of)(env)
        return burned(*args, **kwargs) if burned else None

    env["xorriso"].burn_iso.side_effect = _burn_then_delete
    with pytest.raises(BurnError, match="was deleted while this burn ran"
                       ) as exc:
        _burn(env)
    assert "1 of 2 disc(s) of this run are burned" in str(exc.value)
    assert "--dry-run" in exc.value.recovery_hint
    assert _statuses(env) == [(env["label"], "VERIFIED"),
                              (env["other_label"], "STAGING")]


def test_a_burn_not_refused_counts_its_blank_discs(tmp_path, monkeypatch):
    env = _pair(tmp_path, monkeypatch)
    plan = plan_burn(env["conn"], env["session_id"], "Home")
    assert not plan.refused
    assert plan.blanks() == {"TEST_TINY": 2}


def test_a_skipped_volume_whose_iso_is_gone_is_skipped(tmp_path,
                                                       monkeypatch, caplog):
    """#814 before #968: a burn for a location that has its discs burns
    nothing, also once the ISOs were cleaned."""
    env = _burned(tmp_path, monkeypatch)
    _isos_gone(env)
    [step] = plan_burn(env["conn"], env["session_id"], "Home").volumes
    assert step.why is Why.DONE
    with caplog.at_level(logging.INFO):
        caplog.clear()
        assert _burn(env) == []
    assert (f"Every volume of burn session {env['session_id']} already has "
            f"a verified disc at Home. Nothing to burn.") in caplog.text


# -- 4. #668: a refused burn resets nothing; the next burn does ----------------

@pytest.mark.parametrize("cause", ["no ISO path", "split"])
def test_a_refused_burn_leaves_a_burning_volume_burning(tmp_path, monkeypatch,
                                                        caplog, cause):
    env = _waiting(tmp_path, monkeypatch)
    conn, label = env["conn"], env["label"]
    update_status(conn, env["volume_id"], "BURNING")  # a burn killed outright
    (iso,) = conn.execute("SELECT iso_path FROM session_volumes").fetchone()
    if cause == "split":
        _split(env, when=AFTER)
    else:
        _no_iso_path(env)
    conn.commit()
    before = conn.total_changes
    with caplog.at_level(logging.INFO):
        caplog.clear()
        with pytest.raises(BurnError):
            _burn(env)
        assert "resetting it" not in caplog.text
    assert conn.total_changes == before
    assert _statuses(env) == [(label, "BURNING")]

    # The cause gone, the next burn resets the volume, then burns it.
    if cause == "split":
        conn.execute("DELETE FROM key_escrow")
    else:
        conn.execute("UPDATE session_volumes SET iso_path = ?", (iso,))
    conn.commit()
    with caplog.at_level(logging.INFO):
        caplog.clear()
        [receipt] = _burn(env)
        warnings = [r.getMessage() for r in caplog.records
                    if r.levelno == logging.WARNING]
    assert (f"Volume {label} was left BURNING by an interrupted burn; "
            f"resetting it to STAGING and burning it again.") in warnings
    assert receipt.verify_passed
    assert _statuses(env) == [(label, "VERIFIED")]


# -- 5. O1 fork 1: six hints give the refusal's fix ----------------------------

def test_picker_list_gives_the_fix(tmp_path, monkeypatch, caplog):
    """Two sessions wait; ``burn`` refuses the first (BURNING with a
    disc recorded)."""
    env = _setup(tmp_path, monkeypatch, num_packs=3,
                 pack_size=tiny_pack_size(2))
    conn = env["conn"]
    first, second = env["manifests"]
    from lcsas.db.sessions import create_session

    create_session(conn, media_type="TEST_TINY",
                   staging_dir=str(tmp_path / "other"), session_id="sess-2")
    conn.execute("UPDATE burn_sessions SET created_at = "
                 "'3000-01-01T00:00:00.000+00:00' WHERE session_id = 'sess-2'")
    conn.execute("UPDATE session_volumes SET session_id = 'sess-2' "
                 "WHERE volume_id = ?", (second.volume_id,))
    update_status(conn, first.volume_id, "BURNING")
    add_volume_copy(conn, first.volume_id, "Home")
    conn.commit()
    rc, lines = _run(["--config", env["cfg"], "burn", "--device", env["db"],
                      "--no-prompt"], caplog)
    assert rc == 1
    assert _text(lines, logging.ERROR) == [
        "2 burn sessions are waiting to be burned; name one with --session:",
        f"  {_burning_fix(first.volume_label)}",
        f"  lcsas burn --session sess-2 --location Home    "
        f"({second.volume_label})",
    ]
    conn.close()


def test_a_stored_partial_is_not_said(tmp_path, monkeypatch, caplog):
    """#1216: a PARTIAL an older LCSAS stored, for a session whose volume
    is burned: status says nothing of a failed burn."""
    env = _burned(tmp_path, monkeypatch)
    as_older(env["conn"], 12)
    env["conn"].execute("UPDATE burn_sessions SET status = 'PARTIAL'")
    force_status(env["conn"], env["volume_id"], "CONSOLIDATING")
    env["conn"].commit()
    rc, lines = _run(["--config", env["cfg"], "status"], caplog)
    assert rc == 0
    assert not [x for x in _text(lines)
                if "PARTIAL" in x or "failed verification" in x]


def _clean_refusal(env: dict, caplog) -> str:
    rc, lines = _run(["--config", env["cfg"], "stage", "--clean",
                      "--session", env["session_id"]], caplog)
    assert rc == 1
    [line] = _text(lines, logging.ERROR)
    return line


def test_clean_refusal_gives_the_fix(tmp_path, monkeypatch, caplog):
    """The killed stage's fix names the abort, so it is not said twice."""
    env = _waiting(tmp_path, monkeypatch)
    sid, label = env["session_id"], env["label"]
    _killed(env)
    assert _clean_refusal(env, caplog) == (
        f"Session {sid} has 1 volume(s) with no verified disc ({label}) — "
        f"never burned, or burned but post-burn verification failed. "
        f"Cleaning now would permanently strand their packs as falsely "
        f"'archived'. Re-burning the session is refused. {_killed_fix(sid)}"
    )


def test_clean_refusal_keeps_the_abort(tmp_path, monkeypatch, caplog):
    """A fix that does not name the abort: master's "or abort it" stays."""
    env = _pair(tmp_path, monkeypatch)
    sid = env["session_id"]
    force_status(env["conn"], env["other_id"], "CONSOLIDATING")
    env["conn"].commit()
    line = _clean_refusal(env, caplog)
    assert line.startswith(f"Session {sid} has ")
    assert line.endswith(
        f"Cleaning now would permanently strand their packs as falsely "
        f"'archived'. Re-burning the session is refused. "
        f"{_consolidating_fix(env['other_label'])} Or abort it ('lcsas "
        f"session abort {sid}') to return the packs to the unarchived pool."
    )


def test_gap_refusal_gives_the_fix(tmp_path, monkeypatch):
    env = _waiting(tmp_path, monkeypatch)
    sid, label = env["session_id"], env["label"]
    _no_hash(env)
    env["conn"].commit()
    assert _gap(env) == (
        f"Session {sid} ({label}) is staged and waits to be burned. "
        f"Staging now would leave 1 snapshot(s) of 'Family' off the new "
        f"discs for good. {_incomplete_fix(sid, label)}")


def test_reburn_hint_gives_the_fix(tmp_path, monkeypatch):
    env = _burned(tmp_path, monkeypatch)
    force_status(env["conn"], env["volume_id"], "CONSOLIDATING")
    env["conn"].commit()
    assert reburn_hint(env["conn"], env["volume_id"], "Home") == (
        _consolidating_fix(env["label"]))


def test_staged_elsewhere_gives_the_fix(tmp_path, monkeypatch, caplog):
    env = _waiting(tmp_path, monkeypatch)
    _killed(env)
    rc, lines = _run(_burn_argv(env, "--location", "Bank"), caplog)
    assert rc == 1
    assert _text(lines, logging.ERROR) == [
        _elsewhere(env["label"]),
        _killed_fix(env["session_id"]),
    ]


def _no_disc_home(env: dict) -> None:
    """The first volume of a :func:`_pair` BURNING with a disc recorded."""
    update_status(env["conn"], env["volume_id"], "BURNING")
    add_volume_copy(env["conn"], env["volume_id"], "Home")


@pytest.mark.parametrize(("step", "kind", "fix"), [
    (_second(_status_to("CONSOLIDATING")), K.MAY_NOT_BURN,
     lambda env: _consolidating_fix(env["other_label"])),
    (_second(_no_iso_path_of), K.ISO_NOT_HERE,
     lambda env: _not_here_fix(env["other_label"])),
    (_second(_iso_gone_of), K.ISO_NOT_HERE,
     lambda env: _gone_fix(env["other_label"])),
    (_no_disc_home, K.BURNING_WITH_DISC,
     lambda env: _burning_fix(env["label"])),
], ids=["consolidating", "iso-not-here", "iso-gone", "burning-with-disc"])
def test_status_gives_the_fix_of_a_refused_burn(tmp_path, monkeypatch,
                                                caplog, step, kind, fix):
    """Owner, 2026-12-18 (the O1 S5 question): a waiting session that
    ``burn`` refuses for a reason other than a split is left out of
    "Burn them with:", and ``status`` gives the refusal's fix, once."""
    env = _pair(tmp_path, monkeypatch)
    sid = env["session_id"]
    step(env)
    env["conn"].commit()
    [refusal] = plan_burn(env["conn"], sid).refusals
    assert refusal.kind is kind
    rc, lines = _run(["--config", env["cfg"], "status"], caplog)
    assert rc == 0
    text = _text(lines)
    assert "  Burn them with:" not in text
    assert not [x for x in text if f"lcsas burn --session {sid} " in x]
    assert text.count(f"WARNING: {fix(env)}") == 1


def test_status_gives_no_second_fix_for_an_unfinished_stage(
        tmp_path, monkeypatch, caplog):
    """A waiting session refused as its stage did not finish: the
    INCOMPLETE warning gives the fix, and no burn line names it."""
    env = _pair(tmp_path, monkeypatch)
    sid = env["session_id"]
    _second(_no_hash_of)(env)
    env["conn"].commit()
    [refusal] = plan_burn(env["conn"], sid).refusals
    assert refusal.kind is K.STAGE_INCOMPLETE
    rc, lines = _run(["--config", env["cfg"], "status"], caplog)
    assert rc == 0
    text = _text(lines)
    assert "  Burn them with:" not in text
    assert not [x for x in text if f"lcsas burn --session {sid} " in x]
    assert f"WARNING: {refusal.fix}" not in text
    assert [x for x in text if x.startswith("WARNING: 1 volume(s) are "
                                            "INCOMPLETE")]


def test_status_gives_a_stage_refusal_no_other_line_gives(
        tmp_path, monkeypatch, caplog):
    """Review of the O1 S5 change: a never-finished stage of a volume
    that status does not list as INCOMPLETE (BURNING with a disc
    recorded) still refuses the burn: its fix is printed, not lost."""
    env = _pair(tmp_path, monkeypatch)
    sid = env["session_id"]
    _second(_no_disc_home)(env)
    _second(_no_hash_of)(env)
    env["conn"].commit()
    [refusal] = plan_burn(env["conn"], sid).refusals
    assert refusal.kind is K.STAGE_INCOMPLETE
    rc, lines = _run(["--config", env["cfg"], "status"], caplog)
    assert rc == 0
    text = _text(lines)
    assert not [x for x in text if x.startswith("WARNING: 1 volume(s) are "
                                                "INCOMPLETE")]
    assert "  Burn them with:" not in text
    assert not [x for x in text if f"lcsas burn --session {sid} " in x]
    assert text.count(f"WARNING: {refusal.fix}") == 1


# -- 6. the other hints still name the burn unless a split refuses it ----------

def _burn_again(sid: str, location: str, *, reburn: bool = False) -> str:
    flag = " --reburn" if reburn else ""
    return (f"Its ISO is still in the staging area: burn it again with "
            f"'lcsas burn --session {sid} --location {location}{flag}'.")


def test_replacement_and_receipt_hints_name_the_burn(tmp_path, monkeypatch,
                                                     caplog):
    """A failed replacement disc's "To try again:" and the receipt's
    hash-mismatch sentence (only a split's refusal replaces its
    "re-burn": reburn_plan's split_refused): as on master."""
    env = _burned(tmp_path, monkeypatch)
    conn, vid, sid = env["conn"], env["volume_id"], env["session_id"]
    force_status(conn, vid, "CONSOLIDATING")
    conn.commit()
    assert plan_burn(conn, sid, "Home", reburn=True).refused
    assert replacement_hint(conn, vid, "Home") == (
        "To try again: " + _burn_again(sid, "Home", reburn=True))
    again = reburn_plan(conn, vid, "Home")
    assert again is not None and again.refused and not again.split_refused
    # The receipt's hash-mismatch refusal through import-receipts.
    from lcsas.burn.receipt import BurnReceipt, receipt_now

    receipt = Path(env["db"]).parent / "incoming" / "mismatch.json"
    BurnReceipt(
        volume_label=env["label"], session_id=sid, location="Home",
        device="/dev/sr0", burn_date=receipt_now(), iso_sha256="f" * 64,
        iso_size_bytes=None, verify_passed=True,
    ).write(receipt)
    _rc, lines = _run(["--config", env["cfg"], "catalog", "import-receipts",
                       str(receipt)], caplog)
    [refusal] = [m for m in _text(lines, logging.ERROR)
                 if "does not match the ISO staged" in m]
    assert refusal.endswith(
        "rejecting.  Copy the ISO again, check it with sha256sum, and "
        "re-burn.")


def _consolidating_sibling(tmp_path, monkeypatch) -> dict:
    """A waiting session ``burn`` refuses for a CONSOLIDATING volume."""
    env = _pair(tmp_path, monkeypatch)
    force_status(env["conn"], env["other_id"], "CONSOLIDATING")
    env["conn"].commit()
    [refusal] = plan_burn(env["conn"], env["session_id"]).refusals
    assert refusal.kind is K.MAY_NOT_BURN
    return env


def test_nothing_to_stage_hint_names_the_burn(tmp_path, monkeypatch):
    env = _consolidating_sibling(tmp_path, monkeypatch)
    with pytest.raises(NothingToStageError) as raised:
        env["orch"].stage()
    assert raised.value.recovery_hint == (
        "lcsas burn --session <id> --location <name>, or lcsas session "
        "abort <id> to discard the waiting ISOs.")


def test_rc7_text_names_the_burn(tmp_path, monkeypatch):
    """#1204: the text for a session staged by rc7 or older."""
    env = _consolidating_sibling(tmp_path, monkeypatch)
    sid = env["session_id"]
    text = staged_for_unknown_burn_refusal(
        env["conn"], sid, [env["label"], env["other_label"]])
    assert text is not None
    assert text.endswith(
        f"Name the location when you burn them: lcsas burn --session {sid} "
        f"--location <location>.")


def test_stage_holdback_warning_names_the_burn(tmp_path, monkeypatch,
                                               caplog):
    """A waiting session ``burn`` refuses (no ISO path for its second
    volume): plain ``stage``'s warning that it leaves out its packs."""
    env = _pair(tmp_path, monkeypatch)
    sid = env["session_id"]
    _second(_no_iso_path_of)(env)
    env["conn"].commit()
    [refusal] = plan_burn(env["conn"], sid).refusals
    assert refusal.kind is K.ISO_NOT_HERE
    with caplog.at_level(logging.WARNING):
        caplog.clear()
        env["orch"].stage()
    assert (f"Not staging packs that are already on volumes waiting to be "
            f"burned: {env['label']} in session {sid}. Burn them with "
            f"'lcsas burn --session <id>', or 'lcsas session abort <id>' to "
            f"stage their packs again.") in [r.getMessage()
                                             for r in caplog.records]
