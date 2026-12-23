"""#1159 part 2 (O1 S3): two hints that did not know about a password split.

- ``catalog import-receipts`` refuses a receipt whose ISO hash is not
  the one staged, and said "Copy the ISO again, check it with
  sha256sum, and re-burn."  When the session was staged before a
  password split, that re-burn is one ``burn`` refuses: the refusal
  gives the split's fix (:attr:`BurnPlan.next_step`) instead.
- The fix of a kept session at a location not named yet (``status``,
  ``burn``'s list of kept sessions, ``status``'s PARTIAL line) said to
  stage the packs again with ``stage --for-location <location>``.  A
  disc of it burned after the split (a receipt imported, #1152) does not
  show the split either, and while it is in service a stage for its
  location stages nothing.  The fix now says to deprecate each such disc
  where it is, and to stage that location again.  A disc burned before
  the split shows it: no step, the text is as before.

Exact owner-facing lines, on real catalog files
(``test_burn_keeps_status._setup``), with the time zone pinned to UTC.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from lcsas.burn.next_step import ABORT_FLAG_WHY
from lcsas.burn.receipt import BurnReceipt, receipt_now
from lcsas.cli.main import main
from lcsas.db.sessions import get_staged_iso
from lcsas.db.volume_copies import (
    add_volume_copy,
    deprecate_copy,
    move_volume_copy,
)
from lcsas.db.volumes import get_volume_by_label
from tests.unit.test_burn_keeps_status import _burn, _setup
from tests.unit.test_owner_leftovers_1144 import AFTER, BEFORE, _split
from tests.unit.tiny_media import tiny_pack_size
from tests.unit.volume_status import force_status

#: Receipt tests: the session was staged then, and split at SPLIT, after
#: the stage and before every receipt's burn date (now).
STAGED = "2020-01-01T00:00:00.000+00:00"
SPLIT = "2021-06-01T00:00:00.000+00:00"

BAD_SHA = "c" * 64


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


def _head(sid: str, labels: str, day: str) -> str:
    return (
        f"Burn session {sid} ({labels}) was staged before the password of "
        f"'Family' was split ({day}): its discs do not show that split, so "
        f"an heir reading them would not know which share cards rebuild "
        f"the password."
    )


def _run(argv: list[str], caplog: pytest.LogCaptureFixture,
         ) -> tuple[int, list[tuple[int, str]]]:
    with caplog.at_level(logging.INFO):
        caplog.clear()
        rc = main(argv)
        lines = [(r.levelno, r.getMessage()) for r in caplog.records]
    return rc, lines


def _text(lines: list[tuple[int, str]], level: int | None = None,
          ) -> list[str]:
    return [m for lv, m in lines if level is None or lv == level]


# == 1. the receipt's ISO hash is not the staged one ========================

@pytest.fixture
def one(tmp_path, monkeypatch):
    """One volume staged for Home, never burned in this catalog."""
    env = _setup(tmp_path, monkeypatch, num_packs=3, pack_size=50)
    env["conn"].execute("UPDATE burn_sessions SET created_at = ?", (STAGED,))
    env["conn"].commit()
    [manifest] = env["manifests"]
    env["label"] = manifest.volume_label
    yield env
    env["conn"].close()


def _receipt(env: dict, *, location: str = "Home", sha: str = BAD_SHA,
             name: str = "") -> Path:
    """A receipt of ``burn-iso --emit-receipt`` for the volume, with the
    ISO hash *sha*."""
    label = env["label"]
    vol = get_volume_by_label(env["conn"], label)
    _must(vol is not None, "the volume is in the catalog")
    assert vol is not None
    staged = get_staged_iso(env["conn"], vol.volume_id)
    _must(staged is not None, "the ISO's hash was recorded")
    assert staged is not None
    path = (Path(env["db"]).parent / "incoming"
            / f"{label}_{location}{name}.json")
    BurnReceipt(
        volume_label=label, session_id=env["session_id"], location=location,
        device="/dev/sr0", burn_date=receipt_now(),
        iso_sha256=sha, iso_size_bytes=staged[1], verify_passed=True,
    ).write(path)
    return path


def _staged_sha(env: dict) -> str:
    vol = get_volume_by_label(env["conn"], env["label"])
    assert vol is not None
    staged = get_staged_iso(env["conn"], vol.volume_id)
    assert staged is not None
    return staged[0]


def _mismatch(env: dict, receipt: Path) -> str:
    """The start of the refusal, up to its remedy."""
    return (
        f"Receipt '{receipt}' iso_sha256 {BAD_SHA} does not match the ISO "
        f"staged for volume '{env['label']}' ({_staged_sha(env)}): the disc "
        f"was burned from a different or damaged copy of the ISO; "
        f"rejecting.  "
    )


OLD_REMEDY = "Copy the ISO again, check it with sha256sum, and re-burn."


def _import(env: dict, caplog: pytest.LogCaptureFixture,
            receipt: Path) -> list[str]:
    rc, lines = _run(["--config", env["cfg"], "catalog", "import-receipts",
                      str(receipt)], caplog)
    _must(rc == 1, f"the receipt was refused (exit {rc})")
    return [m for m in _text(lines, logging.ERROR)
            if "does not match the ISO staged" in m]


@pytest.mark.parametrize("when", [None, BEFORE],
                         ids=["no split", "split before the stage"])
def test_mismatch_says_re_burn_when_burn_would_burn(one, caplog, when):
    if when is not None:
        _split(one, when=when)
    receipt = _receipt(one)
    assert _import(one, caplog, receipt) == [
        _mismatch(one, receipt) + OLD_REMEDY]


def test_mismatch_gives_the_split_fix_for_a_never_burned_volume(one, caplog):
    sid, label = one["session_id"], one["label"]
    _split(one, when=SPLIT)
    receipt = _receipt(one)
    assert _import(one, caplog, receipt) == [
        _mismatch(one, receipt)
        + f"{_head(sid, label, '2021-06-01')} Discard it and stage again: "
          f"'lcsas session abort {sid}', then 'lcsas stage --for-location "
          f"Home'."
    ]


def test_mismatch_gives_the_split_fix_for_a_burned_volume(one, caplog):
    """The volume has its disc at Home; a disc for Bank burned from a bad
    copy of its kept ISO.  Burning it again for Bank is refused (#1144)."""
    sid, label = one["session_id"], one["label"]
    _split(one, when=SPLIT)
    rc, _ = _run(["--config", one["cfg"], "catalog", "import-receipts",
                  str(_receipt(one, sha=_staged_sha(one), name="-good"))],
                 caplog)
    _must(rc == 0, "the disc at Home was recorded")
    receipt = _receipt(one, location="Bank")
    assert _import(one, caplog, receipt) == [
        _mismatch(one, receipt)
        + f"{_head(sid, label, '2021-06-01')} That volume was burned "
          f"before, so do not burn it again from this session: stage the "
          f"packs again with 'lcsas stage --for-location Bank' and burn the "
          f"new volumes. 'lcsas stage --clean --session {sid}' removes this "
          f"session's ISOs."
    ]


def test_mismatch_at_a_location_with_a_verified_disc(one, caplog):
    """The burn again at Home replaces the disc there (--reburn): the fix
    deprecates it first."""
    sid, label = one["session_id"], one["label"]
    _split(one, when=SPLIT)
    rc, _ = _run(["--config", one["cfg"], "catalog", "import-receipts",
                  str(_receipt(one, sha=_staged_sha(one), name="-good"))],
                 caplog)
    _must(rc == 0, "the disc at Home was recorded")
    receipt = _receipt(one, name="-bad")
    assert _import(one, caplog, receipt) == [
        _mismatch(one, receipt)
        + f"{_head(sid, label, '2021-06-01')} That volume was burned "
          f"before, so do not burn it again from this session: record its "
          f"disc at Home as deprecated ('lcsas disc deprecate {label} "
          f"Home'), then stage the packs again with 'lcsas stage "
          f"--for-location Home' and burn the new volumes. 'lcsas stage "
          f"--clean --session {sid}' removes this session's ISOs."
    ]


def test_mismatch_with_the_iso_gone_keeps_the_old_text(one, caplog):
    """No ISO of it is kept: no burn from this session to refuse."""
    _split(one, when=SPLIT)
    isos = [Path(r[0]) for r in one["conn"].execute(
        "SELECT iso_path FROM session_volumes")]
    _must(bool(isos) and all(p.is_file() for p in isos), "the ISO is kept")
    for iso in isos:
        iso.unlink()
    receipt = _receipt(one)
    assert _import(one, caplog, receipt) == [
        _mismatch(one, receipt) + OLD_REMEDY]


# == 2. a kept session, at a location not named yet ===========================

KEPT_HEADER = (
    "No burn session is waiting to be burned. These sessions' ISOs are "
    "still in the staging area, to burn discs for another location; name "
    "one with --session:"
)

#: The day of the split each kept fixture records: after its discs were
#: burned (``AFTER``), or after the stage and before them (``SPLIT``).
EARLY_DAY, LATE_DAY = "2999-01-01", "2021-06-01"


def _kept_env(tmp_path, monkeypatch, *, volumes: int, late: bool,
              bad: int | None = None):
    """*volumes* volumes of one session staged for Home and burned there
    (the volume at index *bad*: its disc failed verification and was not
    recorded).  *late*: the split is after the stage and before the
    discs were burned; else after the discs."""
    env = _setup(tmp_path, monkeypatch, num_packs=3,
                 pack_size=50 if volumes == 1 else tiny_pack_size(2))
    env["labels"] = [m.volume_label for m in env["manifests"]]
    env["volume_ids"] = [m.volume_id for m in env["manifests"]]
    _must(len(env["labels"]) == volumes, f"{volumes} volume(s)")
    if bad is not None:
        env["bad"].add(env["labels"][bad])
    _burn(env)
    good = volumes - (bad is not None)
    _must(env["conn"].execute(
        "SELECT COUNT(*) FROM volume_copies WHERE status = 'ACTIVE' "
        "AND location = 'Home'").fetchone()[0] == good,
        "the discs at Home are in service")
    if late:
        env["conn"].execute("UPDATE burn_sessions SET created_at = ?",
                            (STAGED,))
        env["conn"].commit()
        _split(env, when=SPLIT)
    else:
        _split(env, when=AFTER)
    env["day"] = LATE_DAY if late else EARLY_DAY
    return env


@pytest.fixture
def early(tmp_path, monkeypatch):
    """One volume, its disc at Home burned before the split."""
    env = _kept_env(tmp_path, monkeypatch, volumes=1, late=False)
    yield env
    env["conn"].close()


@pytest.fixture
def late(tmp_path, monkeypatch):
    """One volume, its disc at Home burned after the split."""
    env = _kept_env(tmp_path, monkeypatch, volumes=1, late=True)
    yield env
    env["conn"].close()


@pytest.fixture
def two_late(tmp_path, monkeypatch):
    """Two volumes, their discs at Home burned after the split."""
    env = _kept_env(tmp_path, monkeypatch, volumes=2, late=True)
    yield env
    env["conn"].close()


def _no_disc_recorded(env: dict, volume_id: int) -> None:
    """What ``catalog rebuild`` leaves for a volume whose own disc it
    read: BURNED, no disc record (``test_burn_keeps_status._make_burned``)."""
    conn = env["conn"]
    conn.execute("DELETE FROM volume_copies WHERE volume_id = ?",
                 (volume_id,))
    force_status(conn, volume_id, "BURNED")
    conn.commit()


def _fix(env: dict, step: str = "",
         stage: str = "'lcsas stage --for-location <location>'") -> str:
    """The fix of a one-volume kept session."""
    sid, [label] = env["session_id"], env["labels"]
    return (
        f"{_head(sid, label, env['day'])} That volume was burned before, so "
        f"do not burn it again from this session: {step}stage the packs "
        f"again with {stage} and burn the new volumes. 'lcsas stage --clean "
        f"--session {sid}' removes this session's ISOs."
    )


def _picker(env: dict, caplog: pytest.LogCaptureFixture) -> list[str]:
    rc, lines = _run(["--config", env["cfg"], "burn", "--device", env["db"],
                      "--no-prompt"], caplog)
    _must(rc == 1, f"burn with no --session ended as {rc}")
    return _text(lines, logging.ERROR)


def _status(env: dict, caplog: pytest.LogCaptureFixture) -> list[str]:
    rc, lines = _run(["--config", env["cfg"], "status"], caplog)
    _must(rc == 0, f"status ended as {rc}")
    return _text(lines)


def _partial(env: dict, caplog: pytest.LogCaptureFixture) -> list[str]:
    env["conn"].execute("UPDATE burn_sessions SET status = 'PARTIAL'")
    env["conn"].commit()
    start = f"WARNING: session {env['session_id']} is PARTIAL"
    return [m for m in _status(env, caplog) if m.startswith(start)]


def _partial_line(sid: str, fix: str) -> str:
    return (f"WARNING: session {sid} is PARTIAL — at least one burn failed "
            f"verification and recorded no disc. {fix}")


def _all_three(env: dict, caplog: pytest.LogCaptureFixture, fix: str) -> None:
    """The picker, status and the PARTIAL line each give *fix*."""
    assert _picker(env, caplog) == [KEPT_HEADER, f"  {fix}"]
    assert f"WARNING: {fix}" in _status(env, caplog)
    assert _partial(env, caplog) == [_partial_line(env["session_id"], fix)]


def test_a_disc_burned_before_the_split_gets_no_step(early, caplog):
    fix = _fix(early)
    _all_three(early, caplog, fix)
    assert not [m for m in _status(early, caplog) if "disc deprecate" in m]


def test_a_disc_burned_after_the_split_is_deprecated_where_it_is(late,
                                                                 caplog):
    [label] = late["labels"]
    fix = _fix(late,
               f"record its disc at Home as deprecated ('lcsas disc "
               f"deprecate {label} Home'), then ",
               "'lcsas stage --for-location Home'")
    _all_three(late, caplog, fix)


def test_a_disc_imported_after_the_split(one, caplog):
    """#1152's case: burn-iso burned it after the split, and its receipt
    was imported; the kept session's fix is the import warning's."""
    sid, label = one["session_id"], one["label"]
    _split(one, when=SPLIT)
    rc, _ = _run(["--config", one["cfg"], "catalog", "import-receipts",
                  str(_receipt(one, sha=_staged_sha(one), name="-good"))],
                 caplog)
    _must(rc == 0, "the disc at Home was recorded")
    fix = (
        f"{_head(sid, label, LATE_DAY)} That volume was burned before, so "
        f"do not burn it again from this session: record its disc at Home "
        f"as deprecated ('lcsas disc deprecate {label} Home'), then stage "
        f"the packs again with 'lcsas stage --for-location Home' and burn "
        f"the new volumes. 'lcsas stage --clean --session {sid}' removes "
        f"this session's ISOs."
    )
    assert _picker(one, caplog) == [KEPT_HEADER, f"  {fix}"]
    assert f"WARNING: {fix}" in _status(one, caplog)


def test_two_late_discs_at_one_location_name_their_numbers(late, caplog):
    """'disc deprecate' needs --disc-number when the volume has two discs
    in service there."""
    conn, [vid], [label] = late["conn"], late["volume_ids"], late["labels"]
    add_volume_copy(conn, vid, "Bank", verified=True)
    move_volume_copy(conn, vid, "Bank", "Home")
    first, second = (int(r[0]) for r in conn.execute(
        "SELECT id FROM volume_copies WHERE status = 'ACTIVE' "
        "AND location = 'Home' ORDER BY id"))
    fix = _fix(late,
               f"record its discs at Home as deprecated ('lcsas disc "
               f"deprecate {label} Home --disc-number {first}', 'lcsas disc "
               f"deprecate {label} Home --disc-number {second}'), then ",
               "'lcsas stage --for-location Home'")
    assert f"WARNING: {fix}" in _status(late, caplog)


def test_a_late_disc_deprecated_since_gets_no_step(late, caplog):
    """Its disc at Home is out of service already; another disc of it,
    at Bank, was burned before the split."""
    conn, [vid] = late["conn"], late["volume_ids"]
    add_volume_copy(conn, vid, "Bank", burn_date="2021-01-01T00:00:00+00:00",
                    verified=True)
    deprecate_copy(conn, vid, "Home")
    _must(conn.execute("SELECT status FROM volumes").fetchone()[0]
          == "VERIFIED", "the volume is still in service")
    _all_three(late, caplog, _fix(late))


def test_a_volume_with_no_disc_recorded_gets_no_step(late, caplog):
    _no_disc_recorded(late, late["volume_ids"][0])
    _all_three(late, caplog, _fix(late))


def _two_fix(env: dict, step: str, stage: str) -> str:
    sid, (first, second) = env["session_id"], env["labels"]
    return (
        f"{_head(sid, f'{first}, {second}', env['day'])} Those volumes were "
        f"burned before, so do not burn them again from this session: "
        f"{step}stage the packs again with {stage} and burn the new volumes. "
        f"'lcsas stage --clean --session {sid}' removes this session's ISOs."
    )


def test_late_discs_at_two_locations_name_each_one(two_late, caplog):
    first, second = two_late["labels"]
    move_volume_copy(two_late["conn"], two_late["volume_ids"][1], "Home",
                     "Bank")
    fix = _two_fix(
        two_late,
        f"record their discs as deprecated ('lcsas disc deprecate {first} "
        f"Home', 'lcsas disc deprecate {second} Bank'), then ",
        "'lcsas stage --for-location <location>', once for each of Bank "
        "and Home,")
    assert _picker(two_late, caplog) == [KEPT_HEADER, f"  {fix}"]
    assert f"WARNING: {fix}" in _status(two_late, caplog)


def test_only_the_late_disc_is_named(two_late, caplog):
    _first, second = two_late["labels"]
    two_late["conn"].execute(
        "UPDATE volume_copies SET burn_date = '2021-01-01T00:00:00+00:00' "
        "WHERE volume_id = ?", (two_late["volume_ids"][0],))
    two_late["conn"].commit()
    fix = _two_fix(
        two_late,
        f"record the disc of {second} at Home as deprecated ('lcsas disc "
        f"deprecate {second} Home'), then ",
        "'lcsas stage --for-location Home'")
    assert f"WARNING: {fix}" in _status(two_late, caplog)


def _mixed_fix(env: dict, then: str) -> str:
    sid, (first, _second) = env["session_id"], env["labels"]
    return (
        f"{_head(sid, first, env['day'])} That volume was burned before, so "
        f"do not burn it again from this session. First run 'lcsas session "
        f"abort {sid} --allow-incomplete-location'. It deletes the "
        f"session's volumes that were never burned and removes all its "
        f"ISOs ('lcsas stage --clean' refuses the session while those "
        f"volumes remain).{ABORT_FLAG_WHY} Then {then} and burn the new "
        f"volumes."
    )


@pytest.mark.parametrize("is_late", [False, True], ids=["early", "late"])
def test_mixed_session_says_abort_first(tmp_path, monkeypatch, caplog,
                                        is_late):
    """The second volume's disc failed verification (never burned)."""
    env = _kept_env(tmp_path, monkeypatch, volumes=2, late=is_late, bad=1)
    try:
        first = env["labels"][0]
        then = (f"record its disc at Home as deprecated ('lcsas disc "
                f"deprecate {first} Home'), then stage the packs again with "
                f"'lcsas stage --for-location Home'" if is_late else
                "stage the packs again with 'lcsas stage --for-location "
                "<location>'")
        assert f"WARNING: {_mixed_fix(env, then)}" in _status(env, caplog)
    finally:
        env["conn"].close()
