"""#1159 part 2 (O1 S3): two hints that did not know about a password split.

- ``catalog import-receipts`` refuses a receipt whose ISO hash is not
  the one staged, and said "Copy the ISO again, check it with
  sha256sum, and re-burn."  When the session was staged before a
  password split, that re-burn is one ``burn`` refuses: the refusal
  gives the split's fix (:attr:`BurnPlan.next_step`) instead.
- The fix of a kept session at a location not named yet (``status``,
  ``burn``'s list of kept sessions, ``status``'s PARTIAL line) said to
  stage the packs again with ``stage --for-location <location>``.  At a
  location where a disc of the volume is in service, that stage stages
  nothing (the disc there holds the packs).  The fix now says to
  deprecate that disc first, when the volume has a disc in service; a
  volume with none recorded (as ``catalog rebuild`` leaves one) gets no
  such step.

Exact owner-facing lines, on real catalog files
(``test_burn_keeps_status._setup``), with the time zone pinned to UTC.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from lcsas.burn.receipt import BurnReceipt, receipt_now
from lcsas.cli.main import main
from lcsas.db.sessions import get_staged_iso
from lcsas.db.volumes import get_volume_by_label
from tests.unit.test_burn_keeps_status import _burn, _setup
from tests.unit.test_owner_leftovers_1144 import AFTER, BEFORE, _split
from tests.unit.volume_status import force_status

XFAIL_S3 = pytest.mark.xfail(
    strict=True, raises=AssertionError,
    reason="O1 S3 (#1159 part 2): not fixed yet",
)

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


@XFAIL_S3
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


@XFAIL_S3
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


# == 2. a kept session, at a location not named yet ===========================

DAY = "2999-01-01"

KEPT_HEADER = (
    "No burn session is waiting to be burned. These sessions' ISOs are "
    "still in the staging area, to burn discs for another location; name "
    "one with --session:"
)


@pytest.fixture
def kept(tmp_path, monkeypatch):
    """One volume burned and verified at Home (the location it was staged
    for); its ISO is kept.  A password split after the stage."""
    env = _setup(tmp_path, monkeypatch, num_packs=3, pack_size=50)
    [manifest] = env["manifests"]
    env["label"] = manifest.volume_label
    env["volume_id"] = manifest.volume_id
    _burn(env)
    _must([tuple(r) for r in env["conn"].execute(
        "SELECT status FROM volume_copies WHERE location = 'Home'",
    )] == [("ACTIVE",)], "its disc at Home is in service")
    _split(env, when=AFTER)
    yield env
    env["conn"].close()


def _no_disc_recorded(env: dict, *volume_ids: int) -> None:
    """What ``catalog rebuild`` leaves for a volume whose own disc it
    read: BURNED, no disc record (``test_burn_keeps_status._make_burned``)."""
    conn = env["conn"]
    for vid in volume_ids:
        conn.execute("DELETE FROM volume_copies WHERE volume_id = ?", (vid,))
        force_status(conn, vid, "BURNED")
    conn.commit()


def _kept_fix(sid: str, label: str, *, deprecate: bool) -> str:
    first = (f"if a disc of it is in service at <location>, record it as "
             f"deprecated first ('lcsas disc deprecate {label} <location>'), "
             f"then " if deprecate else "")
    return (
        f"{_head(sid, label, DAY)} That volume was burned before, so do not "
        f"burn it again from this session: {first}stage the packs again "
        f"with 'lcsas stage --for-location <location>' and burn the new "
        f"volumes. 'lcsas stage --clean --session {sid}' removes this "
        f"session's ISOs."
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


@XFAIL_S3
def test_kept_session_with_a_disc_in_service_says_deprecate_first(kept,
                                                                  caplog):
    sid, label = kept["session_id"], kept["label"]
    fix = _kept_fix(sid, label, deprecate=True)
    assert _picker(kept, caplog) == [KEPT_HEADER, f"  {fix}"]
    assert f"WARNING: {fix}" in _status(kept, caplog)
    assert _partial(kept, caplog) == [_partial_line(sid, fix)]


def test_kept_session_with_no_disc_recorded_has_no_deprecate_step(kept,
                                                                  caplog):
    sid, label = kept["session_id"], kept["label"]
    _no_disc_recorded(kept, kept["volume_id"])
    fix = _kept_fix(sid, label, deprecate=False)
    assert _picker(kept, caplog) == [KEPT_HEADER, f"  {fix}"]
    status = _status(kept, caplog)
    assert f"WARNING: {fix}" in status
    assert not [m for m in status if "disc deprecate" in m]
    assert _partial(kept, caplog) == [_partial_line(sid, fix)]


@pytest.fixture
def two_kept(tmp_path, monkeypatch):
    """Two volumes of one session, both burned and verified at Home."""
    env = _setup(tmp_path, monkeypatch, num_packs=3, pack_size=400_000)
    env["labels"] = [m.volume_label for m in env["manifests"]]
    env["volume_ids"] = [m.volume_id for m in env["manifests"]]
    _must(len(env["labels"]) == 2, "two volumes")
    _burn(env)
    _must(env["conn"].execute(
        "SELECT COUNT(*) FROM volume_copies WHERE status = 'ACTIVE'",
    ).fetchone()[0] == 2, "both discs are in service")
    _split(env, when=AFTER)
    yield env
    env["conn"].close()


@XFAIL_S3
def test_two_kept_volumes_name_each_disc_to_deprecate(two_kept, caplog):
    sid = two_kept["session_id"]
    first, second = two_kept["labels"]
    fix = (
        f"{_head(sid, f'{first}, {second}', DAY)} Those volumes were burned "
        f"before, so do not burn them again from this session: if discs of "
        f"them are in service at <location>, record those discs as "
        f"deprecated first ('lcsas disc deprecate {first} <location>', "
        f"'lcsas disc deprecate {second} <location>'), then stage the packs "
        f"again with 'lcsas stage --for-location <location>' and burn the "
        f"new volumes. 'lcsas stage --clean --session {sid}' removes this "
        f"session's ISOs."
    )
    assert _picker(two_kept, caplog) == [KEPT_HEADER, f"  {fix}"]
    assert f"WARNING: {fix}" in _status(two_kept, caplog)


@XFAIL_S3
def test_only_the_volume_with_a_disc_is_named(two_kept, caplog):
    sid = two_kept["session_id"]
    first, second = two_kept["labels"]
    _no_disc_recorded(two_kept, two_kept["volume_ids"][0])
    fix = (
        f"{_head(sid, f'{first}, {second}', DAY)} Those volumes were burned "
        f"before, so do not burn them again from this session: if a disc of "
        f"{second} is in service at <location>, record it as deprecated "
        f"first ('lcsas disc deprecate {second} <location>'), then stage the "
        f"packs again with 'lcsas stage --for-location <location>' and burn "
        f"the new volumes. 'lcsas stage --clean --session {sid}' removes "
        f"this session's ISOs."
    )
    assert f"WARNING: {fix}" in _status(two_kept, caplog)


@pytest.fixture
def mixed(tmp_path, monkeypatch):
    """Two volumes of one session staged for Home: the first burned and
    verified there, the second never burned (its disc failed
    verification and was not recorded).  A split after the stage."""
    env = _setup(tmp_path, monkeypatch, num_packs=3, pack_size=400_000)
    first, second = (m.volume_label for m in env["manifests"])
    env["bad"].add(second)
    _burn(env)
    env["labels"] = (first, second)
    _split(env, when=AFTER)
    yield env
    env["conn"].close()


@XFAIL_S3
def test_mixed_session_says_abort_then_deprecate(mixed, caplog):
    sid = mixed["session_id"]
    first, _second = mixed["labels"]
    fix = (
        f"{_head(sid, first, DAY)} That volume was burned before, so do not "
        f"burn it again from this session. First run 'lcsas session abort "
        f"{sid}'. It deletes the session's volumes that were never burned "
        f"and removes all its ISOs ('lcsas stage --clean' refuses the "
        f"session while those volumes remain). Then, if a disc of it is in "
        f"service at <location>, record it as deprecated first ('lcsas disc "
        f"deprecate {first} <location>'), then stage the packs again with "
        f"'lcsas stage --for-location <location>' and burn the new volumes."
    )
    assert f"WARNING: {fix}" in _status(mixed, caplog)

