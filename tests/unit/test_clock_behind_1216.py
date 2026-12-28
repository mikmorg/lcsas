"""A computer whose clock is behind does not hide a failed disc check
(#1216, #1334).

What happened last to a disc is read from the dates of its events.  With
the clock set back, a failed check got a date before the older pass, so
``status`` said nothing of the disc.  A record made now is dated just
after the newest one of its volume when the clock is behind it, with one
warning.  The dates of a receipt stay as they are: a receipt imported
late must not count as the newest result.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from lcsas.burn.receipt_import import _burned_before_stage
from lcsas.cli.main import main
from lcsas.consolidate.merger import consolidation_note, consolidation_sources
from lcsas.db import volume_events
from lcsas.db.connection import get_connection, get_memory_connection
from lcsas.db.disc_failures import failed_discs
from lcsas.db.lifecycle import _status_before_burning
from lcsas.db.locations import ensure_location
from lcsas.db.schema import create_all
from lcsas.db.volume_copies import get_copies_for_volume
from lcsas.db.volume_events import add_event, event_now, get_events_for_volume
from lcsas.db.volumes import create_volume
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
    from lcsas.db.volume_copies import add_volume_copy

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


def test_the_notes_are_read_by_date_too(conn):
    """A rebuilt catalog holds the events of several discs, not in the
    order they happened."""
    from lcsas.db.sessions import create_session

    vid = _volume(conn, status="BURNING")
    add_event(conn, vid, "NOTE", detail="Status changed: BURNED → BURNING",
              event_date="2026-06-01T00:00:00+00:00")
    add_event(conn, vid, "NOTE", detail="Status changed: STAGING → BURNING",
              event_date="2026-01-01T00:00:00+00:00")
    assert _status_before_burning(conn, vid) == "BURNED"

    source = _volume(conn, "SRC", "CONSOLIDATING")
    for sid, when in (("new", "2026-06-01T00:00:00+00:00"),
                      ("undone", "2026-01-01T00:00:00+00:00")):
        create_session(conn, "BD25", "/x", session_id=sid)
        add_event(conn, source, "NOTE", detail=consolidation_note(sid),
                  event_date=when)
    assert consolidation_sources(conn, "new") == [(source, "SRC")]
    assert consolidation_sources(conn, "undone") == []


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
