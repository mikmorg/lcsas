"""Verify records name their disc (#1183, #1202, schema v12).

Before schema v12 a volume event named at most a location: ``lcsas verify
LABEL`` recorded none, an ISO image check was a ``VERIFY_PASS`` /
``VERIFY_FAIL`` like a disc check, and ``status`` took the newest result
per volume and location.  So a disc check never cleared a failure found
by ``verify --all`` (a), a check of the ISO image cleared a disc's
failure (b), a failed check of a staged volume's ISO released its packs
for staging again (c), and the ISO's full path went into the event, and
so onto every later disc (#1202).

Now a disc check names the disc it read (``volume_events.disc_id``) and
where it is kept; an ISO image check is a ``CONDITION_CHECK`` naming the
ISO by its file name; ``status`` and ``disc deprecate`` take a check that
names its disc as that disc's result alone.  Catalogs older than v12,
which a read-only command does not migrate, are read as before.
"""

from __future__ import annotations

import gzip
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from lcsas.cli.commands.status import ReburnNeed, _reburn_needs
from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.locations import ensure_location
from lcsas.db.packs import register_pack
from lcsas.db.queries import get_unarchived_or_missing_at_location
from lcsas.db.repos import register_repo
from lcsas.db.schema import CURRENT_SCHEMA_VERSION, create_all, ensure_schema
from lcsas.db.sessions import add_session_volume, create_session
from lcsas.db.volume_copies import (
    add_volume_copy,
    get_copies_for_volume,
    why_disc_not_passed,
)
from lcsas.db.volume_events import (
    add_event,
    get_events_for_volume,
    has_disc_column,
    iso_check_detail,
)
from lcsas.db.volume_packs import bulk_link_packs
from lcsas.db.volumes import create_volume

LABEL = "LCSAS_BD25_2026_0001"
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "catalogs"


def _catalog(tmp_path: Path, status: str = "VERIFIED",
             discs: tuple[str, ...] = ("Home",)) -> tuple[Path, int]:
    """A catalog with volume LABEL, its staged ISO in the staging area
    and a disc in service at each of *discs*: two at one place both stay
    in service (a second disc recorded there replaces the first, so the
    first is put back, as the owner would with ``disc reinstate``)."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    db = tmp_path / "catalog.db"
    conn = get_connection(db)
    try:
        create_all(conn)
        for name in ("Home", "Bank"):
            ensure_location(conn, name)
        vol = create_volume(conn, LABEL, "uuid-1", "BD25", 25 * 10**9,
                            "Home", status)
        iso = tmp_path / "staging" / f"{LABEL}.iso"
        iso.parent.mkdir()
        iso.write_bytes(b"\0" * 4096)
        # A finished stage leaves its session.json (#862): without it
        # the burn, and every hint over its plan, refuses the session.
        (iso.parent / "session.json").write_text("{}\n")
        create_session(conn, "BD25", str(iso.parent), session_id="s1")
        add_session_volume(conn, "s1", vol.volume_id, str(iso),
                           iso_sha256="ab" * 32, iso_size_bytes=4096)
        for n, where in enumerate(discs, 1):
            add_volume_copy(conn, vol.volume_id, where,
                            burn_date=f"2026-01-0{n}T00:00:00+00:00",
                            last_verified_at=f"2026-01-0{n}T00:00:00+00:00")
        conn.execute("UPDATE volume_copies SET status = 'ACTIVE'")
        conn.commit()
    finally:
        conn.close()
    return db, vol.volume_id


@pytest.fixture
def disc_says(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The drive reads back the disc as ``disc_says["now"]`` says;
    ``verify --all`` gets Enter at each prompt."""
    said = {"now": "PASS"}
    monkeypatch.setattr(
        "lcsas.cli.commands.verify._check_disc_for_volume",
        lambda conn, volume_id, label, device: said["now"])
    monkeypatch.setattr("builtins.input", lambda prompt="": "")
    return said


@pytest.fixture
def iso_says(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    """The ISO image check passes when ``iso_says["ok"]``."""
    said = {"ok": True}

    class _Runner:
        def verify_iso(self, iso: Any) -> bool:
            return said["ok"]

    monkeypatch.setattr("lcsas.ecc.dvdisaster.select_ecc_runner",
                        lambda: _Runner())
    return said


def _verify(db: Path, *args: str) -> int:
    return main(["--catalog", str(db), "verify", *args,
                 "--device", "/dev/null"])


def _needs(db: Path) -> list[ReburnNeed]:
    conn = get_connection(db)
    try:
        return _reburn_needs(conn)
    finally:
        conn.close()


def _checks(db: Path, vid: int) -> list[tuple[str, str | None, int | None]]:
    conn = get_connection(db)
    try:
        return [(e.event_type, e.location, e.disc_id)
                for e in reversed(get_events_for_volume(conn, vid))
                if e.event_type != "NOTE"]
    finally:
        conn.close()


def _why(db: Path, vid: int) -> list[str | None]:
    conn = get_connection(db)
    try:
        return [why_disc_not_passed(conn, d)
                for d in get_copies_for_volume(conn, vid)]
    finally:
        conn.close()


# ---------------------------------------------------------------------
# The three cases of #1183
# ---------------------------------------------------------------------


def test_a_disc_check_clears_a_failure_found_by_verify_all(
    tmp_path: Path, disc_says: dict[str, str],
) -> None:
    """(a) ``verify --all`` finds the disc at Home bad; it is read again
    with plain ``verify LABEL`` and passes: no re-burn is needed."""
    db, vid = _catalog(tmp_path)
    disc_says["now"] = "FAIL"
    assert main(["--catalog", str(db), "verify", "--all",
                 "--device", "/dev/null"]) == 1
    assert _needs(db) == [ReburnNeed(LABEL, "Home", True)]
    assert _why(db, vid) == ["its last check failed"]

    disc_says["now"] = "PASS"
    assert _verify(db, LABEL) == 0
    assert _needs(db) == []
    assert _why(db, vid) == [None]
    assert _checks(db, vid) == [("VERIFY_FAIL", "Home", 1),
                                ("VERIFY_PASS", "Home", 1)]


def test_an_iso_check_does_not_clear_a_disc_failure(
    tmp_path: Path, disc_says: dict[str, str], iso_says: dict[str, bool],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """(b) A disc fails, then its ISO image passes: the disc still needs
    a re-burn.  The ISO check is a CONDITION_CHECK naming the ISO by its
    file name only (#1202)."""
    db, vid = _catalog(tmp_path)
    disc_says["now"] = "FAIL"
    assert _verify(db, LABEL) == 1
    assert _verify(db, LABEL, "--iso") == 0
    assert main(["--catalog", str(db), "verify", "--all", "--iso"]) == 0

    assert _needs(db) == [ReburnNeed(LABEL, "Home", True)]
    assert _why(db, vid) == ["its last check failed"]
    conn = get_connection(db)
    try:
        events = [(e.event_type, e.location, e.disc_id, e.detail)
                  for e in reversed(get_events_for_volume(conn, vid))]
    finally:
        conn.close()
    assert events == [
        ("VERIFY_FAIL", "Home", 1, "Disc verify"),
        ("CONDITION_CHECK", None, None,
         f"ISO image check passed (ECC): {LABEL}.iso; no disc was read"),
        ("CONDITION_CHECK", None, None,
         f"ISO image check passed (batch, ECC): {LABEL}.iso; "
         f"no disc was read"),
    ]
    capsys.readouterr()
    assert main(["--catalog", str(db), "status"]) == 0
    out = capsys.readouterr()
    assert (f"WARNING: {LABEL} needs re-burn at Home: its disc there "
            f"failed verification. Check it with 'lcsas verify {LABEL} "
            f"--location Home'") in out.out + out.err


def test_a_failed_iso_check_keeps_the_staged_packs_held(
    tmp_path: Path, iso_says: dict[str, bool],
) -> None:
    """(c) A failed check of a staged volume's ISO image is no failed
    disc: its packs stay held for it, as they are for any volume waiting
    to be burned.  A VERIFY_FAIL of the disc releases them (BURN-05)
    once the ISO is gone (#1216), which no ISO check does, a legacy one
    neither."""
    db, vid = _catalog(tmp_path, status="STAGING", discs=())
    conn = get_connection(db)
    try:
        register_repo(conn, "repo1", "Repo 1", "/mirror/repo1")
        pack = register_pack(conn, "f" * 64, 100, "repo1")
        bulk_link_packs(conn, vid, [pack.pack_id])
        conn.commit()
    finally:
        conn.close()

    def released() -> bool:
        conn = get_connection(db)
        try:
            return pack.pack_id in {
                p.pack_id
                for p in get_unarchived_or_missing_at_location(conn, "Home")}
        finally:
            conn.close()

    assert not released()
    iso_says["ok"] = False
    assert _verify(db, LABEL, "--iso") == 1
    assert _checks(db, vid) == [("CONDITION_CHECK", None, None)]
    assert not released()
    # No ISO is kept below: only a failed disc releases the packs then.
    (tmp_path / "staging" / f"{LABEL}.iso").unlink()
    assert not released()

    conn = get_connection(db)
    try:
        # What 'verify --iso' recorded before schema v12.
        add_event(conn, vid, "VERIFY_FAIL",
                  detail=f"ISO verify: {tmp_path}/staging/{LABEL}.iso")
    finally:
        conn.close()
    assert not released()

    conn = get_connection(db)
    try:
        add_event(conn, vid, "VERIFY_FAIL", location="Home",
                  detail="Post-burn read-back failed")
    finally:
        conn.close()
    assert released()


# ---------------------------------------------------------------------
# One disc's result is that disc's alone
# ---------------------------------------------------------------------


def test_a_pass_of_another_disc_there_does_not_clear_a_failure(
    tmp_path: Path,
) -> None:
    db, vid = _catalog(tmp_path, discs=("Home", "Home"))
    conn = get_connection(db)
    try:
        bad, good = get_copies_for_volume(conn, vid)
        add_event(conn, vid, "VERIFY_FAIL", location="Home",
                  detail="Batch disc verify",
                  event_date="2026-02-01T00:00:00+00:00", disc_id=bad.id)
        add_event(conn, vid, "VERIFY_PASS", location="Home",
                  detail="Batch disc verify",
                  event_date="2026-02-02T00:00:00+00:00", disc_id=good.id)
    finally:
        conn.close()
    assert _needs(db) == [ReburnNeed(LABEL, "Home", True, disc_number=bad.id)]
    assert _why(db, vid) == ["its last check failed", None]


@pytest.mark.parametrize("kinds", [
    # 'burn --reburn', or a burn where a disc is in service there.
    ("VERIFY_FAIL", "VERIFY_FAIL_REBURN"),
    # A failing receipt where a disc is recorded.
    ("VERIFY_FAIL_REBURN",),
])
def test_a_failed_replacement_burn_is_no_failure_of_the_disc_there(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
    kinds: tuple[str, ...],
) -> None:
    """#1207: the events of a burn whose new disc failed (no disc named)
    after the disc there passed: status says a replacement failed, not
    that the disc there needs a re-burn, and only while the ISO is in
    the staging area (``--json`` says so too); the disc there still
    counts as passed; a later pass of that disc clears it."""
    import json

    db, vid = _catalog(tmp_path)
    conn = get_connection(db)
    try:
        [disc] = get_copies_for_volume(conn, vid)
        add_event(conn, vid, "VERIFY_PASS", location="Home",
                  detail="Post-burn", disc_id=disc.id,
                  event_date="2026-01-01T00:00:00+00:00")
        for kind in kinds:
            add_event(conn, vid, kind, location="Home", detail="re-burn",
                      event_date="2026-03-01T00:00:00+00:00")
    finally:
        conn.close()
    assert _needs(db) == [
        ReburnNeed(LABEL, "Home", True, replacement_failed=True)]
    assert _why(db, vid) == [None]
    capsys.readouterr()
    assert main(["--catalog", str(db), "status"]) == 0
    out = capsys.readouterr()
    text = out.out + out.err
    assert (f"WARNING: {LABEL}: a new disc burned to replace its disc at "
            f"Home failed verification and was not recorded; the disc "
            f"recorded there is unchanged. To try again: Its ISO is still "
            f"in the staging area: burn it again with 'lcsas burn "
            f"--session s1 --location Home --reburn'. This is shown while "
            f"the ISO is in the staging area.") in text
    assert "needs re-burn at Home" not in text
    assert main(["--catalog", str(db), "status", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["needs_reburn"] == [
        {"label": LABEL, "location": "Home", "disc_at_location": True,
         "replacement_failed": True}]
    assert doc["locations"]["Home"]["needs_reburn"] == []

    # Once the ISO is gone there is nothing to burn again.
    (tmp_path / "staging" / f"{LABEL}.iso").unlink()
    assert _needs(db) == []

    conn = get_connection(db)
    try:
        add_event(conn, vid, "VERIFY_PASS", location="Home",
                  detail="Disc verify", disc_id=disc.id,
                  event_date="2026-04-01T00:00:00+00:00")
    finally:
        conn.close()
    assert _needs(db) == []


def _failed_replacement(db: Path, vid: int) -> None:
    """The two events of a burn whose new disc failed its read-back at
    Home while a disc is in service there (#1207), as the burn writes
    them: no disc named, one date."""
    conn = get_connection(db)
    try:
        for kind in ("VERIFY_FAIL", "VERIFY_FAIL_REBURN"):
            add_event(conn, vid, kind, location="Home", detail="re-burn",
                      event_date="2026-03-01T10:00:00.123+00:00")
    finally:
        conn.close()


def _status(db: Path, capsys: pytest.CaptureFixture[str],
            *args: str) -> str:
    capsys.readouterr()
    assert main(["--catalog", str(db), "status", *args]) == 0
    out = capsys.readouterr()
    return out.out + out.err


@pytest.mark.parametrize("where", ["Home", None])
def test_a_failed_replacement_burn_does_not_hide_an_earlier_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], where: str | None,
) -> None:
    """#1207: a failure of the disc at Home recorded before schema v12
    (no disc named; at Home, or with no location and Home the one place
    with a disc), then a burn whose new disc failed there.  The failure
    stays: status lists it beside the failed replacement while the ISO
    is in the staging area, and alone once it is gone, as
    ``why_disc_not_passed`` says."""
    import json

    db, vid = _catalog(tmp_path)
    conn = get_connection(db)
    try:
        add_event(conn, vid, "VERIFY_FAIL", location=where,
                  detail="Disc verify",
                  event_date="2026-02-01T00:00:00+00:00")
    finally:
        conn.close()
    _failed_replacement(db, vid)
    failed = ReburnNeed(LABEL, "Home", True)
    assert _needs(db) == [
        failed, ReburnNeed(LABEL, "Home", True, replacement_failed=True)]
    assert _why(db, vid) == ["its last check failed"]
    text = _status(db, capsys)
    assert (f"WARNING: {LABEL} needs re-burn at Home: its disc there "
            f"failed verification.") in text
    assert (f"WARNING: {LABEL}: a new disc burned to replace its disc at "
            f"Home failed verification") in text
    doc = json.loads(_status(db, capsys, "--json"))
    assert doc["locations"]["Home"]["needs_reburn"] == [LABEL]

    (tmp_path / "staging" / f"{LABEL}.iso").unlink()
    assert _needs(db) == [failed]
    assert _why(db, vid) == ["its last check failed"]
    text = _status(db, capsys)
    assert f"{LABEL} needs re-burn at Home: its disc there failed" in text
    assert "a new disc burned to replace" not in text


def test_status_json_keeps_a_disc_failure_beside_a_failed_replacement(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """#1207: two discs at Home, one failed by name, then a burn whose
    new disc failed there.  ``status --json`` lists the disc's failure
    and the failed replacement as two entries, and Home needs a re-burn,
    as the text says."""
    import json

    db, vid = _catalog(tmp_path, discs=("Home", "Home"))
    conn = get_connection(db)
    try:
        bad, good = get_copies_for_volume(conn, vid)
        add_event(conn, vid, "VERIFY_FAIL", location="Home",
                  detail="Disc verify", disc_id=bad.id,
                  event_date="2026-02-01T00:00:00+00:00")
    finally:
        conn.close()
    _failed_replacement(db, vid)
    assert _needs(db) == [
        ReburnNeed(LABEL, "Home", True, disc_number=bad.id),
        ReburnNeed(LABEL, "Home", True, replacement_failed=True)]
    assert _why(db, vid) == ["its last check failed", None]
    text = _status(db, capsys)
    assert (f"{LABEL} needs re-burn at Home: its disc number {bad.id} "
            f"there failed verification.") in text
    assert "a new disc burned to replace its disc at Home" in text
    doc = json.loads(_status(db, capsys, "--json"))
    assert doc["needs_reburn"] == [
        {"label": LABEL, "location": "Home", "disc_at_location": True,
         "replacement_failed": False},
        {"label": LABEL, "location": "Home", "disc_at_location": True,
         "replacement_failed": True}]
    assert doc["locations"]["Home"]["needs_reburn"] == [LABEL]


# Steps of the table below: ("fail" | "pass", location, disc (index into
# the discs, or None: no disc named), day); a pass that names its disc
# stamps it, as a read of it does.  ("replace", day): the two events of
# a failed replacement burn at Home.  ("deprecate", disc): it goes.
Step = tuple[Any, ...]


@pytest.mark.parametrize(("discs", "steps", "needs", "why"), [
    pytest.param(  # A disc's own failure, then a failed replacement.
        ("Home",),
        [("fail", "Home", 0, 1), ("replace", 2)],
        [ReburnNeed(LABEL, "Home", True),
         ReburnNeed(LABEL, "Home", True, replacement_failed=True)],
        ["its last check failed"], id="named-failure-then-replacement"),
    pytest.param(  # A failed replacement, then a failure of the disc.
        ("Home",),
        [("replace", 1), ("fail", "Home", 0, 2)],
        [ReburnNeed(LABEL, "Home", True),
         ReburnNeed(LABEL, "Home", True, replacement_failed=True)],
        ["its last check failed"], id="replacement-then-named-failure"),
    pytest.param(  # The pass of a disc that came since clears it.
        ("Home",),
        [("replace", 1), ("pass", "Home", 0, 2)],
        [], [None], id="replacement-then-pass"),
    pytest.param(  # No location; the other disc went, this one passed.
        ("Home", "Bank"),
        [("fail", None, None, 1), ("deprecate", 1),
         ("pass", "Home", 0, 2)],
        [], [None], id="no-location-other-disc-gone"),
    pytest.param(  # At Home, no disc named: one of two discs passed.
        ("Home", "Home"),
        [("fail", "Home", None, 1), ("pass", "Home", 0, 2)],
        [ReburnNeed(LABEL, "Home", True)],
        [None, "its last check failed"], id="location-one-of-two-passed"),
    pytest.param(  # ... and then both.
        ("Home", "Home"),
        [("fail", "Home", None, 1), ("pass", "Home", 0, 2),
         ("pass", "Home", 1, 3)],
        [], [None, None], id="location-both-passed"),
    pytest.param(  # A pass at another place does not clear it.
        ("Home", "Bank"),
        [("fail", "Home", None, 1), ("pass", "Bank", 1, 2)],
        [ReburnNeed(LABEL, "Home", True)],
        ["its last check failed", None], id="location-other-place-passed"),
    pytest.param(  # A pass there that names no disc clears status; it
        # stamps no disc, so 'consolidate --deprecate' stays strict.
        ("Home",),
        [("fail", "Home", None, 1), ("pass", "Home", None, 2)],
        [], ["its last check failed"], id="location-pass-names-no-disc"),
])
def test_which_failures_status_lists(
    tmp_path: Path, discs: tuple[str, ...], steps: list[Step],
    needs: list[ReburnNeed], why: list[str | None],
) -> None:
    """#1183, #1207: what ``_reburn_needs`` lists after each history,
    and what ``why_disc_not_passed`` says of each disc in service (the
    staged ISO is kept)."""
    db, vid = _catalog(tmp_path, discs=discs)
    conn = get_connection(db)
    try:
        ids = [d.id for d in get_copies_for_volume(conn, vid,
                                                   active_only=False)]
        for step in steps:
            if step[0] == "replace":
                for kind in ("VERIFY_FAIL", "VERIFY_FAIL_REBURN"):
                    add_event(conn, vid, kind, location="Home",
                              detail="re-burn",
                              event_date=f"2026-03-0{step[1]}T10:00:00+00:00")
                continue
            if step[0] == "deprecate":
                conn.execute("UPDATE volume_copies SET status = "
                             "'DEPRECATED' WHERE id = ?", (ids[step[1]],))
                conn.commit()
                continue
            kind, where, disc, day = step
            date = f"2026-03-0{day}T12:00:00+00:00"
            named = None if disc is None else ids[disc]
            add_event(conn, vid, f"VERIFY_{kind.upper()}", location=where,
                      detail="Disc verify", event_date=date, disc_id=named)
            if kind == "pass" and named is not None:
                conn.execute("UPDATE volume_copies SET last_verified_at = ? "
                             "WHERE id = ?", (date, named))
                conn.commit()
    finally:
        conn.close()
    assert _needs(db) == needs
    assert _why(db, vid) == why


def test_an_old_failure_with_no_location_waits_for_every_disc(
    tmp_path: Path,
) -> None:
    """#1183: a failure recorded with no location before schema v12, for
    a volume with discs at two places, is cleared by a pass of both
    discs, not by a pass of one of them; ``disc deprecate``'s check
    agrees."""
    db, vid = _catalog(tmp_path, discs=("Home", "Bank"))
    conn = get_connection(db)
    try:
        home, bank = get_copies_for_volume(conn, vid)
        add_event(conn, vid, "VERIFY_FAIL", detail="Disc verify",
                  event_date="2026-02-01T00:00:00+00:00")
        unknown = [ReburnNeed(LABEL, "<unknown>", False)]
        assert _reburn_needs(conn) == unknown
        add_event(conn, vid, "VERIFY_PASS", location="Home",
                  detail="Batch disc verify", disc_id=home.id,
                  event_date="2026-03-01T00:00:00+00:00")
        assert _reburn_needs(conn) == unknown
        add_event(conn, vid, "VERIFY_PASS", location="Bank",
                  detail="Batch disc verify", disc_id=bank.id,
                  event_date="2026-03-02T00:00:00+00:00")
        assert _reburn_needs(conn) == []
    finally:
        conn.close()


def test_mark_failed_names_the_disc(tmp_path: Path, caplog) -> None:
    """``verify --mark-failed`` records the failure of a disc as a disc
    check does: where the volume has one place with discs, that disc;
    with several places, --location says which, else nothing is
    recorded."""
    db, vid = _catalog(tmp_path)
    assert _verify(db, LABEL, "--mark-failed") == 0
    assert _checks(db, vid) == [("VERIFY_FAIL", "Home", 1)]

    db2, vid2 = _catalog(tmp_path / "two", discs=("Home", "Bank"))
    assert _verify(db2, LABEL, "--mark-failed") == 1
    assert (f"Volume {LABEL} has discs in service at Bank, Home.  Give "
            f"--location to say which disc failed.  Nothing was "
            f"recorded.") in caplog.text
    assert _checks(db2, vid2) == []
    assert _verify(db2, LABEL, "--mark-failed", "--location", "Bank") == 0
    assert _checks(db2, vid2) == [("VERIFY_FAIL", "Bank", 2)]
    assert _needs(db2) == [ReburnNeed(LABEL, "Bank", True)]

    # A place where the volume has no disc in service is refused.
    caplog.clear()
    assert _verify(db, LABEL, "--mark-failed", "--location", "Bank") == 1
    assert (f"Volume {LABEL} has no disc in service at Bank; it has discs "
            f"in service at Home.  Give the --location of the disc that "
            f"failed.  Nothing was recorded.") in caplog.text
    assert _checks(db, vid) == [("VERIFY_FAIL", "Home", 1)]


# ---------------------------------------------------------------------
# Catalogs older than v12
# ---------------------------------------------------------------------


def _as_v11(db: Path) -> None:
    """*db* as schema v11 left it: no volume_events.disc_id."""
    conn = sqlite3.connect(db)
    try:
        conn.execute("ALTER TABLE volume_events DROP COLUMN disc_id")
        conn.execute("UPDATE schema_version SET version = 11 "
                     "WHERE version = 12")
        conn.commit()
    finally:
        conn.close()


def test_events_of_a_v11_catalog_are_read_as_before(tmp_path: Path) -> None:
    """A read-only command does not migrate: status and disc deprecate's
    check read a v11 catalog's events by location; an old ISO check
    (no location, ``ISO verify:``) is still no disc check."""
    db, vid = _catalog(tmp_path)
    _as_v11(db)
    conn = get_connection(db)
    try:
        assert not has_disc_column(conn)
        add_event(conn, vid, "VERIFY_FAIL", location="Home",
                  detail="Batch disc verify", disc_id=1,
                  event_date="2026-02-01T00:00:00+00:00")
        add_event(conn, vid, "VERIFY_PASS",
                  detail=f"ISO verify: {tmp_path}/{LABEL}.iso",
                  event_date="2026-03-01T00:00:00+00:00")
        assert [e.disc_id for e in get_events_for_volume(conn, vid)] == [
            None, None]
        assert _reburn_needs(conn) == [ReburnNeed(LABEL, "Home", True)]
        [disc] = get_copies_for_volume(conn, vid)
        assert why_disc_not_passed(conn, disc) == "its last check failed"
        # Before v12 'verify LABEL' recorded no location: it counts for
        # the one place the volume has discs.
        add_event(conn, vid, "VERIFY_PASS", detail="Disc verify",
                  event_date="2026-04-01T00:00:00+00:00")
        assert _reburn_needs(conn) == []
    finally:
        conn.close()


def test_v11_to_v12_adds_the_column_and_keeps_the_events(
    tmp_path: Path,
) -> None:
    """The v12 step adds ``volume_events.disc_id`` (no rebuild), keeps
    every event, and saves the catalog first; the migrated table has the
    shape of a new one."""
    db, vid = _catalog(tmp_path)
    _as_v11(db)
    conn = get_connection(db)
    try:
        add_event(conn, vid, "VERIFY_PASS", location="Home",
                  detail="Batch disc verify")
        before = [tuple(r) for r in conn.execute(
            "SELECT * FROM volume_events ORDER BY event_id")]
        assert ensure_schema(conn) == CURRENT_SCHEMA_VERSION == 12
        after = [tuple(r) for r in conn.execute(
            "SELECT * FROM volume_events ORDER BY event_id")]
        assert after == [(*row, None) for row in before]
        assert [r[0] for r in conn.execute(
            "SELECT version FROM schema_version ORDER BY version")][-2:] == [
            11, 12]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

        def shape(c: sqlite3.Connection) -> list[tuple[Any, ...]]:
            return [tuple(r)[1:6] for r in c.execute(
                "PRAGMA table_info(volume_events)")]

        fresh = get_connection(tmp_path / "fresh.db")
        try:
            create_all(fresh)
            assert shape(conn) == shape(fresh)
        finally:
            fresh.close()
    finally:
        conn.close()
    assert (tmp_path / "catalog.db.v11-before-upgrade").exists()


def test_the_kept_v10_catalog_migrates_to_v12(tmp_path: Path) -> None:
    db = tmp_path / "catalog.db"
    with gzip.open(FIXTURES / "schema-v10" / "catalog.db.gz", "rb") as f:
        db.write_bytes(f.read())
    conn = get_connection(db)
    try:
        assert ensure_schema(conn) == CURRENT_SCHEMA_VERSION
        assert has_disc_column(conn)
    finally:
        conn.close()


# ---------------------------------------------------------------------
# #1202: a disc catalog names no ISO path of this computer
# ---------------------------------------------------------------------


def test_the_disc_catalog_cuts_old_iso_paths_to_file_names(
    tmp_path: Path,
) -> None:
    from lcsas.staging.metadata import _blank_disc_columns

    db, vid = _catalog(tmp_path)
    conn = get_connection(db)
    try:
        for detail in (f"ISO verify: /home/owner/staging/{LABEL}.iso",
                       f"Batch ISO verify: /srv/st/{LABEL}.iso",
                       f"Batch SHA-256 verify: C:\\st\\{LABEL}.iso",
                       iso_check_detail(True, "ECC", f"{LABEL}.iso")):
            add_event(conn, vid, "VERIFY_PASS" if "verify:" in detail
                      else "CONDITION_CHECK", detail=detail)
    finally:
        conn.close()
    _blank_disc_columns(db)
    conn = get_connection(db)
    try:
        details = [str(r[0]) for r in conn.execute(
            "SELECT detail FROM volume_events ORDER BY event_id")]
    finally:
        conn.close()
    assert details == [
        f"ISO verify: {LABEL}.iso",
        f"Batch ISO verify: {LABEL}.iso",
        f"Batch SHA-256 verify: {LABEL}.iso",
        f"ISO image check passed (ECC): {LABEL}.iso; no disc was read",
    ]


@pytest.mark.parametrize("batch", [False, True])
def test_a_passed_check_is_recorded_whole_or_not_at_all(
    tmp_path: Path, disc_says: dict[str, str],
    monkeypatch: pytest.MonkeyPatch, batch: bool,
) -> None:
    """#1216: the disc, its VERIFY_PASS and the volume's new status are
    one commit.  A command killed between them left a STAGING volume with
    a verified disc, which no later check made VERIFIED."""
    from lcsas.db.lifecycle import VolumeLifecycle

    if batch:
        db, vid = _catalog(tmp_path, status="BURNED")
        args = ("--all", "--disc")
    else:
        db, vid = _catalog(tmp_path, status="STAGING", discs=())
        args = (LABEL, "--disc", "--location", "Home")

    def recorded() -> tuple[str, list[tuple[str, str | None]], list[str]]:
        conn = get_connection(db)
        try:
            return (
                conn.execute("SELECT status FROM volumes").fetchone()[0],
                [(c.location, c.last_verified_at)
                 for c in get_copies_for_volume(conn, vid)],
                [e.event_type for e in get_events_for_volume(conn, vid)])
        finally:
            conn.close()

    before = recorded()

    class Killed(BaseException):
        pass

    def killed(self: object, *_args: object, **_kw: object) -> None:
        raise Killed

    with monkeypatch.context() as patched:
        patched.setattr(VolumeLifecycle, "disc_check_passed", killed)
        with pytest.raises(Killed):
            _verify(db, *args)
    assert recorded() == before

    assert _verify(db, *args) == 0
    status, discs, events = recorded()
    assert status == "VERIFIED"
    assert [where for where, _checked in discs] == ["Home"]
    assert discs != before[1]
    assert "VERIFY_PASS" in events
    # Nothing to promote any more: the pass is committed all the same.
    assert _verify(db, *args) == 0
    assert recorded()[2].count("VERIFY_PASS") == 2
