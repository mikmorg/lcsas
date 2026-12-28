"""A computer whose clock is behind does not hide a failed disc check
(#1216, #1334).

What happened last to a disc is read from the dates of its events.  With
the clock set back, a failed check got a date before the older pass, so
``status`` said nothing of the disc.  A record made now is dated just
after the newest one of its volume when the clock is behind it, with one
warning.  The dates of a receipt stay as they are: a receipt imported
late must not count as the newest result.

The other way round, one record dated in the future by a clock that was
ahead does not date a disc's later checks and burns in the future.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lcsas.burn.receipt_import import _burned_before_stage
from lcsas.cli.main import main
from lcsas.consolidate.merger import consolidation_sources
from lcsas.db import volume_events
from lcsas.db.connection import get_connection, get_memory_connection
from lcsas.db.disc_failures import failed_discs
from lcsas.db.lifecycle import _status_before_burning
from lcsas.db.locations import ensure_location, merge_location
from lcsas.db.schema import create_all, migrate
from lcsas.db.volume_copies import (
    add_volume_copy,
    disc_has_passed,
    find_stale_copies,
    get_copies_for_volume,
    get_disc,
    move_volume_copy,
    stamp_disc_read,
    touch_last_verified,
)
from lcsas.db.volume_events import add_event, event_now, get_events_for_volume
from lcsas.db.volumes import create_volume
from tests.unit.older_catalog import add_history, as_older
from tests.unit.test_burn_keeps_status import _burn, one  # noqa: F401
from tests.unit.test_receipt_import_provenance import (  # noqa: F401
    _receipt,
    env,
)
from tests.unit.test_verify_records_disc import (  # noqa: F401
    LABEL,
    _catalog,
    _needs,
    _verify,
    disc_says,
)

BEHIND = "2020-01-01T00:00:00.000+00:00"
WARNED = "This computer's clock says 2020-01-01 00:00:00"


@pytest.fixture(autouse=True)
def _not_warned_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(volume_events, "_clock_warned", False)


def _clock(monkeypatch: pytest.MonkeyPatch, text: str = BEHIND) -> None:
    monkeypatch.setattr(volume_events, "utc_now", lambda: text)


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    c = get_memory_connection()
    create_all(c)
    ensure_location(c, "Home")
    yield c
    c.close()


def _volume(conn: sqlite3.Connection, label: str = "V",
            status: str = "VERIFIED") -> int:
    return create_volume(conn, label, f"uuid-{label}", "BD25", 25 * 10**9,
                         "Home", status).volume_id


# -- the date of a record made now -------------------------------------------

def test_a_right_clock_is_used_as_it_is(conn, monkeypatch, caplog):
    vid = _volume(conn)
    add_event(conn, vid, "NOTE", event_date="2026-06-01T00:00:00+00:00")
    _clock(monkeypatch, "2026-06-01T00:00:00.000+00:00")
    assert event_now(conn, vid) == "2026-06-01T00:00:00.000+00:00"
    assert "clock" not in caplog.text


def test_behind_an_event_or_a_disc_check(conn, monkeypatch, caplog):
    vid, other = _volume(conn), _volume(conn, "W")
    add_event(conn, vid, "NOTE", event_date="2026-06-01T10:00:00+02:00")
    _clock(monkeypatch)
    assert event_now(conn, vid) == "2026-06-01T08:00:00.001+00:00"
    add_volume_copy(conn, vid, "Home", burn_date="2026-01-01T00:00:00+00:00",
                    last_verified_at="2026-06-02T00:00:00+00:00")
    assert event_now(conn, vid) == "2026-06-02T00:00:00.001+00:00"
    # Another volume's records say nothing about this one.
    assert event_now(conn, other) == BEHIND
    # Said once, however many records are made.
    assert caplog.text.count(WARNED) == 1
    assert "holds a record of 2026-06-01 08:00:00" in caplog.text


def test_a_small_difference_is_corrected_without_a_word(
        conn, monkeypatch, caplog):
    vid = _volume(conn)
    add_event(conn, vid, "NOTE", event_date="2026-06-01T00:00:30+00:00")
    _clock(monkeypatch, "2026-06-01T00:00:00.000+00:00")
    assert event_now(conn, vid) == "2026-06-01T00:00:30.001+00:00"
    assert "clock" not in caplog.text


# -- what it is for ------------------------------------------------------------

def test_a_failed_check_after_a_pass_is_the_result(
        tmp_path, disc_says, monkeypatch, caplog):  # noqa: F811
    """Without the fix the failure sorts before the pass: no re-burn."""
    db, vid = _catalog(tmp_path)
    assert _verify(db, LABEL) == 0
    _clock(monkeypatch)
    disc_says["now"] = "FAIL"
    assert _verify(db, LABEL) == 1
    assert [need.label for need in _needs(db)] == [LABEL]
    assert WARNED in caplog.text
    # And a pass after it clears it, and stamps the disc.
    disc_says["now"] = "PASS"
    assert _verify(db, LABEL) == 0
    assert _needs(db) == []
    c = get_connection(db)
    try:
        newest = get_events_for_volume(c, vid, "VERIFY_FAIL")[0].event_date
        [disc] = get_copies_for_volume(c, vid)
        assert disc.last_verified_at is not None
        assert disc.last_verified_at > newest
    finally:
        c.close()


def test_a_burn_and_its_failed_reburn(one, monkeypatch):  # noqa: F811
    """One date for all that one burn records, later than the disc's
    before it: the failure is of the new disc, not of the one in service
    (``failed_replacement_sql`` pairs the events by that date)."""
    [first] = _burn(one)
    assert first.verify_passed
    _clock(monkeypatch)
    one["bad"].add(one["label"])
    [second] = _burn(one, reburn=True)
    assert second.verify_passed is False
    assert second.burn_date > first.burn_date
    dates = {e.event_date for kind in ("VERIFY_FAIL", "VERIFY_FAIL_REBURN")
             for e in get_events_for_volume(one["conn"], one["volume_id"],
                                            kind)}
    assert dates == {second.burn_date}
    assert failed_discs(one["conn"]) == frozenset()


def test_the_status_changes_are_read_by_date_too(conn):
    """A rebuilt catalog holds the events of several discs, not in the
    order they happened."""
    from lcsas.db.sessions import create_session

    vid = _volume(conn, status="BURNING")
    for old, when in (("BURNED", "2026-06-01T00:00:00+00:00"),
                      ("STAGING", "2026-01-01T00:00:00+00:00")):
        add_history(conn, vid, "NOTE",
                    detail=f"Status changed: {old} → BURNING",
                    event_date=when)
    assert _status_before_burning(conn, vid) == "BURNED"


def test_an_old_catalogs_newest_consolidation_note_counts(conn):
    """A source that was consolidated, freed and consolidated again has a
    note for each session.  The newest by date is the one it is in, read
    as it is and after the upgrade (schema v13)."""
    from lcsas.db.sessions import create_session

    source = _volume(conn, "SRC", "CONSOLIDATING")
    for sid, when in (("new", "2026-06-01T00:00:00+00:00"),
                      ("undone", "2026-01-01T00:00:00+00:00")):
        create_session(conn, "BD25", "/x", session_id=sid)
        add_event(conn, source, "NOTE", detail="consolidation: packs staged "
                  f"into burn session {sid}", event_date=when)
    as_older(conn, 12)
    for _ in ("as it is", "upgraded"):
        assert consolidation_sources(conn, "new") == [(source, "SRC")]
        assert consolidation_sources(conn, "undone") == []
        migrate(conn)


def _two_discs_passed_in_june(conn: sqlite3.Connection) -> tuple[int, int]:
    """Two discs of a volume in service at Home, both checked in June,
    then a failed check there that names no disc; one disc's number."""
    vid = _volume(conn)
    for month in ("01", "02"):
        add_volume_copy(conn, vid, "Home",
                        burn_date=f"2026-{month}-01T00:00:00+00:00",
                        last_verified_at="2026-06-01T00:00:00+00:00")
    conn.execute("UPDATE volume_copies SET status = 'ACTIVE'")
    add_event(conn, vid, "VERIFY_FAIL", location="Home",
              event_date="2026-07-01T00:00:00+00:00")
    return vid, get_copies_for_volume(conn, vid)[0].id


@pytest.mark.parametrize("how", ["move", "merge"])
def test_a_move_after_a_failure_that_names_no_disc(conn, monkeypatch, how):
    """Dated before the June check, the move was left out, and with it
    the failure at the place the disc came from."""
    vid, number = _two_discs_passed_in_june(conn)
    ensure_location(conn, "Bank")
    _clock(monkeypatch)
    if how == "move":
        move_volume_copy(conn, vid, "Home", "Bank", disc_number=number)
    else:
        merge_location(conn, "Home", "Bank")
    disc = get_disc(conn, number)
    assert disc is not None and disc.location == "Bank"
    assert not disc_has_passed(conn, disc)
    dates = [e.event_date for e in
             get_events_for_volume(conn, vid, "LOCATION_MOVE")]
    assert dates and all(d > "2026-07-01T00:00:00.000" for d in dates)


# -- a record dated in the future ----------------------------------------------

NOW = "2026-12-28T00:00:00.000+00:00"
FUTURE = "2036-01-01T00:00:00+00:00"


def test_a_future_record_does_not_date_a_check(conn, monkeypatch):
    """The disc would not be listed again until 2037."""
    vid = _volume(conn)
    add_volume_copy(conn, vid, "Home", burn_date="2026-01-01T00:00:00+00:00")
    add_event(conn, vid, "NOTE", event_date=FUTURE)
    _clock(monkeypatch, NOW)
    assert touch_last_verified(conn, vid, "Home")
    [disc] = get_copies_for_volume(conn, vid)
    assert disc.last_verified_at == NOW
    assert disc_has_passed(conn, disc)
    # After a failure dated then, the pass must still be the later one.
    add_event(conn, vid, "VERIFY_FAIL", location="Home")
    assert not disc_has_passed(conn, disc)
    assert touch_last_verified(conn, vid, "Home")
    [disc] = get_copies_for_volume(conn, vid)
    assert disc_has_passed(conn, disc)


def test_a_check_dated_in_the_future_is_stale_until_the_next(
        conn, monkeypatch):
    vid = _volume(conn)
    now = datetime(2026, 12, 28, tzinfo=UTC)
    add_volume_copy(conn, vid, "Home", burn_date="2026-01-01T00:00:00+00:00",
                    last_verified_at=FUTURE)
    assert [s[0] for s in find_stale_copies(conn, now=now)] == ["V"]
    _clock(monkeypatch, NOW)
    assert touch_last_verified(conn, vid, "Home")
    assert find_stale_copies(conn, now=now) == []
    # Two clocks an hour apart are no wrong clock.
    assert find_stale_copies(conn, now=now - timedelta(hours=1)) == []


def test_status_says_that_a_check_is_dated_in_the_future(tmp_path, capsys):
    db = tmp_path / "catalog.db"
    c = get_connection(db)
    try:
        create_all(c)
        ensure_location(c, "Home")
        add_volume_copy(c, _volume(c), "Home",
                        burn_date="2026-01-01T00:00:00+00:00",
                        last_verified_at="2999-01-01T00:00:00+00:00")
    finally:
        c.close()
    assert main(["--catalog", str(db), "status", "--stale-discs"]) == 0
    assert "on a date in the future (2999-01-01)" in capsys.readouterr().out
    assert main(["--catalog", str(db), "volume", "impact", "V"]) == 0
    assert "on a date in the future (2999-01-01)" in capsys.readouterr().out


def test_a_receipt_s_check_replaces_a_future_one(conn):
    vid = _volume(conn)
    disc = add_volume_copy(conn, vid, "Home",
                           burn_date="2026-01-01T00:00:00+00:00",
                           last_verified_at="2999-01-01T00:00:00+00:00")
    read = "2026-06-01T00:00:00+00:00"
    # A failure since that check: the later stamp may have cleared it.
    add_event(conn, vid, "VERIFY_FAIL", location="Home",
              event_date="2026-07-01T00:00:00+00:00")
    stamp_disc_read(conn, disc, read)
    assert get_disc(conn, disc.id).last_verified_at == disc.last_verified_at
    conn.execute("DELETE FROM volume_events WHERE event_type = 'VERIFY_FAIL'")
    stamp_disc_read(conn, disc, read)
    assert get_disc(conn, disc.id).last_verified_at == read


def test_a_disc_burned_after_one_dated_in_the_future_is_recorded(
        env, tmp_path: Path):  # noqa: F811
    """It was refused as older than the disc 'burned' in 2999."""
    cfg, db = env
    c = get_connection(db)
    try:
        [vid] = [r[0] for r in c.execute(
            "SELECT volume_id FROM volumes WHERE label = 'VOL_A'")]
        add_volume_copy(c, vid, "Offsite",
                        burn_date="2999-01-01T00:00:00+00:00")
    finally:
        c.close()
    assert main(["--config", str(cfg), "catalog", "import-receipts",
                 str(_receipt(tmp_path, "VOL_A"))]) == 0
    c = get_connection(db)
    try:
        [disc] = get_copies_for_volume(c, vid)
        assert disc.burn_date == "2026-04-14T12:00:00+00:00"
    finally:
        c.close()


# -- a receipt from a computer whose clock was behind --------------------------

def test_a_receipt_dated_before_its_stage_is_named(
        env, tmp_path: Path, capsys):  # noqa: F811
    cfg, _db = env
    early = _receipt(tmp_path, "VOL_A", burn_date="2020-01-01T00:00:00+00:00")
    assert main(["--config", str(cfg), "catalog", "import-receipts",
                 str(early)]) == 0
    got = capsys.readouterr()
    said = " ".join((got.out + got.err).split())
    assert "it is dated 2020-01-01 00:00:00, before its volume was " in said
    assert "The date was recorded as the receipt gives it." in said


@pytest.mark.parametrize("burned", [
    "2026-06-01T10:00:00+00:00", "2026-06-01T09:59:30+00:00",
    "2026-06-01T12:00:00+02:00", "", "no date", None,
])
def test_a_receipt_of_the_right_time_is_not_named(burned):
    assert _burned_before_stage(burned, "2026-06-01T10:00:00.000+00:00") == ""
