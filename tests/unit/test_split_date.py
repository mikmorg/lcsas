"""``SplitDate``: when a recorded split was made, to the precision known
(#1159, #1160 C2 PR3).

``key_escrow.split_at`` holds an instant (``password split``), a card's
day and when the record was written (``D/R``, ``password split
--record-existing``), an unknown date (``../R``, a card that prints no
date), or rc15's midnight UTC of a card's day (a day with no *R*).  A
split may follow a session staged on its local day before *R* (owner
fork 3), and may precede a disc burned on that day.

The time zone is the process's (``TZ`` and ``time.tzset()``), as it is
for the owner; the ``zone`` fixture puts the one before back.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from lcsas.burn.next_step import (
    SplitAfterStage,
    WaitingSession,
    split_after_stage_text,
)
from lcsas.cli.commands.status import _staged_before_split
from lcsas.db.connection import get_memory_connection
from lcsas.db.password_state import (
    PasswordChange,
    Split,
    SplitDate,
    password_states,
    set_split,
)
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all

SetZone = Callable[[str], None]


@pytest.fixture
def zone() -> Iterator[SetZone]:
    """Sets the process's time zone; monkeypatch puts ``TZ`` back, and
    the zone is read again after it has."""
    with pytest.MonkeyPatch.context() as mp:
        def use(name: str) -> None:
            mp.setenv("TZ", name)
            time.tzset()

        use("UTC")
        yield use
    time.tzset()


def _utc(local: str, zone_name: str) -> str:
    """The wall-clock time *local* (``YYYY-MM-DD HH:MM``) in *zone_name*,
    in the catalog's form (UTC, milliseconds)."""
    there = datetime.strptime(local, "%Y-%m-%d %H:%M").replace(
        tzinfo=ZoneInfo(zone_name))
    return there.astimezone(UTC).isoformat(timespec="milliseconds")


# ---------------------------------------------------------------------------
# The forms, as stored and as printed
# ---------------------------------------------------------------------------

DAY = "2021-06-01"
#: The record was written at noon UTC on the card's day.
RECORDED = "2021-06-01T12:00:00.000+00:00"
#: ``password split`` at 06:00 UTC on that day.
INSTANT = SplitDate("2021-06-01T06:00:00.000+00:00")
CARD_DAY = SplitDate(f"{DAY}/{RECORDED}")
UNDATED = SplitDate(f"../{RECORDED}")
RC15_DAY = SplitDate(f"{DAY}T00:00:00.000+00:00")


def test_from_card_writes_the_day_and_when_it_was_recorded() -> None:
    assert SplitDate.from_card(DAY, recorded_at=RECORDED) == CARD_DAY
    assert SplitDate.from_card(None, recorded_at=RECORDED) == UNDATED


def test_from_card_records_now_by_default() -> None:
    before = SplitDate.now().stored
    made = SplitDate.from_card(DAY)
    after = SplitDate.now().stored
    day, _, recorded = made.stored.partition("/")
    assert day == DAY and before <= recorded <= after
    assert SplitDate.from_card(None).stored.startswith("../")


def test_a_card_date_that_is_no_date_is_never_claimed() -> None:
    """The card regex reads any ``dddd-dd-dd``; a 13th month is an
    unknown date, never a wrong one."""
    assert SplitDate.from_card("2021-13-45", recorded_at=RECORDED) == UNDATED


def test_from_card_refuses_a_recording_time_that_is_no_time() -> None:
    with pytest.raises(ValueError, match="not a time"):
        SplitDate.from_card(DAY, recorded_at="noon")


@pytest.mark.parametrize(
    ("made", "precision", "printed", "day_text", "on_day"),
    [
        (INSTANT, "instant", "2021-06-01T06:00:00.000+00:00", DAY, DAY),
        (CARD_DAY, "day", DAY, DAY, DAY),
        (UNDATED, "unknown", "an unknown date", "date unknown",
         "an unknown date"),
        (RC15_DAY, "day", "2021-06-01T00:00:00.000+00:00", DAY, DAY),
        # No milliseconds: not rc15's form, an instant.
        (SplitDate("2021-06-01T00:00:00+00:00"), "instant",
         "2021-06-01T00:00:00+00:00", DAY, DAY),
        # An R that falls on midnight UTC is still a card's day.
        (SplitDate(f"{DAY}/2021-06-02T00:00:00.000+00:00"), "day", DAY, DAY,
         DAY),
    ],
    ids=["instant", "card's day", "undated card", "rc15 day",
         "instant at midnight", "card's day recorded at midnight"],
)
def test_the_forms_print(
    made: SplitDate, precision: str, printed: str, day_text: str,
    on_day: str,
) -> None:
    """An instant and an rc15 day print as stored, so no line printed
    before rc16 moves."""
    assert made.precision == precision
    assert str(made) == printed
    assert made.day_text == day_text
    assert made.on_day == on_day


# ---------------------------------------------------------------------------
# The matrix: may the split follow a stage, or precede a burn?
# ---------------------------------------------------------------------------

#: Instants on and around the card's day, in UTC.
EARLIER_DAY = "2021-05-31T12:00:00.000+00:00"
SAME_DAY_BEFORE_R = "2021-06-01T08:00:00.000+00:00"
SAME_DAY_AFTER_R = "2021-06-01T16:00:00.000+00:00"
LATER_DAY = "2021-06-02T08:00:00.000+00:00"
WHEN = [EARLIER_DAY, SAME_DAY_BEFORE_R, SAME_DAY_AFTER_R, LATER_DAY]
WHEN_IDS = ["earlier day", "same day before R", "same day after R",
            "later day"]

#: (split, may it follow each of WHEN, may it precede each of WHEN).
MATRIX = [
    pytest.param(INSTANT, (True, False, False, False),
                 (False, True, True, True), id="instant"),
    # Fork 3: a stage after the record read it.
    pytest.param(CARD_DAY, (True, True, False, False),
                 (False, True, True, True), id="card's day"),
    pytest.param(UNDATED, (True, True, False, False),
                 (True, True, True, True), id="undated card"),
    # rc15's form has no R: the whole day counts.
    pytest.param(RC15_DAY, (True, True, True, False),
                 (False, True, True, True), id="rc15 day"),
]


@pytest.mark.parametrize(("made", "follows", "precedes"), MATRIX)
def test_the_matrix(
    zone: SetZone, made: SplitDate, follows: tuple[bool, ...],
    precedes: tuple[bool, ...],
) -> None:
    assert tuple(made.may_follow(t) for t in WHEN) == follows
    assert tuple(made.may_precede(t) for t in WHEN) == precedes


def test_an_unreadable_time_is_true_for_both(zone: SetZone) -> None:
    for made in (INSTANT, CARD_DAY, UNDATED, RC15_DAY):
        assert made.may_follow("not a time")
        assert made.may_precede("not a time")


def test_an_unreadable_split_at_counts_for_nothing(zone: SetZone) -> None:
    """As ``julianday()`` read it before: NULL, never after or before."""
    made = SplitDate("garbage")
    assert str(made) == "garbage"
    assert not any(made.may_follow(t) or made.may_precede(t) for t in WHEN)


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    c = get_memory_connection()
    create_all(c)
    register_repo(c, "repo-family", "family", "/mnt/mirror/family")
    yield c
    c.close()


def _record(conn: sqlite3.Connection, made: SplitDate) -> None:
    set_split(conn, "repo-family", Split(2, 3, 4242, made))


@pytest.mark.parametrize(("made", "follows", "_precedes"), MATRIX)
@pytest.mark.parametrize(("staged", "i"),
                         [(t, i) for i, t in enumerate(WHEN)], ids=WHEN_IDS)
def test_split_since_a_stage(
    zone: SetZone, conn: sqlite3.Connection, made: SplitDate,
    follows: tuple[bool, ...], _precedes: tuple[bool, ...], staged: str,
    i: int,
) -> None:
    """Without *burned_at*: the splits that may follow the stage.  The
    record is stored as written, and read back the same."""
    _record(conn, made)
    assert conn.execute("SELECT split_at FROM key_escrow").fetchone()[0] \
        == made.stored
    since = password_states(conn).split_since(staged)
    assert (since is not None) is follows[i]
    if since is not None:
        assert since.names == ["family"] and since.newest == made


@pytest.mark.parametrize(("made", "_follows", "precedes"), MATRIX)
@pytest.mark.parametrize(("burned", "i"),
                         [(t, i) for i, t in enumerate(WHEN)], ids=WHEN_IDS)
def test_split_since_a_stage_before_a_burn(
    zone: SetZone, conn: sqlite3.Connection, made: SplitDate,
    _follows: tuple[bool, ...], precedes: tuple[bool, ...], burned: str,
    i: int,
) -> None:
    """Staged long before; with *burned_at*: the splits that may also
    precede the burn (#1152)."""
    _record(conn, made)
    since = password_states(conn).split_since(
        "2021-05-01T00:00:00.000+00:00", burned_at=burned)
    assert (since is not None) is precedes[i]


# ---------------------------------------------------------------------------
# The owner's time zone: the card was dated by date.today()
# ---------------------------------------------------------------------------

KIRITIMATI = "Pacific/Kiritimati"  # UTC+14
ADAK = "America/Adak"              # UTC-9 in June


def test_kiritimati(zone: SetZone) -> None:
    """UTC+14: the local day starts ten hours before the UTC day."""
    zone(KIRITIMATI)
    made = SplitDate.from_card(DAY, recorded_at="2030-01-01T00:00:00.000+00:00")
    # 05:00 on the card's day there is 15:00 on 31 May UTC: that day.
    assert made.may_follow(_utc("2021-06-01 05:00", KIRITIMATI))
    # 03:00 the next day there is 13:00 on 1 June UTC: not that day.
    assert not made.may_follow(_utc("2021-06-02 03:00", KIRITIMATI))
    # A disc burned at 09:00 on the card's day (19:00 on 31 May UTC).
    assert made.may_precede(_utc("2021-06-01 09:00", KIRITIMATI))
    assert not made.may_precede(_utc("2021-05-31 23:00", KIRITIMATI))


def test_adak(zone: SetZone) -> None:
    """UTC-9: the local day ends nine hours after the UTC day."""
    zone(ADAK)
    made = SplitDate.from_card(DAY, recorded_at="2030-01-01T00:00:00.000+00:00")
    # 23:00 on the card's day there is 08:00 on 2 June UTC: that day.
    assert made.may_follow(_utc("2021-06-01 23:00", ADAK))
    assert not made.may_follow(_utc("2021-06-02 01:00", ADAK))
    # 20:00 on 31 May there is 05:00 on 1 June UTC: the day before.
    assert not made.may_precede(_utc("2021-05-31 20:00", ADAK))
    assert made.may_precede(_utc("2021-06-01 00:30", ADAK))


def test_a_disc_burned_after_the_record_is_after_the_split(
    zone: SetZone,
) -> None:
    """Cards dated in a zone ahead of the one lcsas runs in: the record
    is written before the card's day starts here.  A disc burned after
    the record is burned after the split, whatever the local day says;
    a stage after the record read it."""
    zone("America/New_York")
    made = SplitDate("2021-06-01/2021-05-31T20:00:00.000+00:00")
    assert made.may_precede("2021-05-31T22:00:00.000+00:00")
    assert not made.may_follow("2021-05-31T22:00:00.000+00:00")
    # Before the record, and before the card's day here: neither bound.
    assert not made.may_precede("2021-05-31T19:00:00.000+00:00")
    assert made.may_follow("2021-05-31T19:00:00.000+00:00")


def test_the_calendars_edge_raises_nothing(zone: SetZone) -> None:
    """A hand-made card date on the calendar's last day, and a time on
    its first: no OverflowError (``julianday()`` tolerated them)."""
    zone(ADAK)
    made = SplitDate("9999-12-31/2026-12-01T10:00:00.000+00:00")
    assert max(made, made).day_text == "9999-12-31"
    assert made.may_follow("0001-01-01 00:00:00")
    assert not made.may_precede("0001-01-01 00:00:00")
    late = SplitAfterStage(WaitingSession("s", "Home", ["L"]), ["photos"],
                           made)
    assert [e["split_on"] for e in _staged_before_split([late])] == [
        "9999-12-31"]


# ---------------------------------------------------------------------------
# The newest split: by the latest instant each may have been made
# ---------------------------------------------------------------------------


def test_ordering_by_the_latest_possible_instant(zone: SetZone) -> None:
    # The latest each may be: INSTANT 06:00; CARD_DAY and UNDATED R
    # (12:00); RC15_DAY the end of the day.
    assert max(INSTANT, CARD_DAY) == CARD_DAY
    assert max(INSTANT, UNDATED) == UNDATED
    assert max(CARD_DAY, RC15_DAY) == RC15_DAY
    later = SplitDate("2021-06-01T13:00:00.000+00:00")
    assert max(later, CARD_DAY, UNDATED) == later
    assert sorted([RC15_DAY, UNDATED, INSTANT]) == [INSTANT, UNDATED, RC15_DAY]
    # Same latest instant, other text: ordered, and not equal.
    assert CARD_DAY != UNDATED and (CARD_DAY < UNDATED) != (UNDATED < CARD_DAY)
    assert SplitDate("garbage") < INSTANT


def test_the_newest_of_two_splits_since_a_stage(
    zone: SetZone, conn: sqlite3.Connection,
) -> None:
    register_repo(conn, "repo-papers", "papers", "/mnt/mirror/papers")
    set_split(conn, "repo-family", Split(2, 3, 1, UNDATED))
    set_split(conn, "repo-papers", Split(2, 3, 2, INSTANT))
    since = password_states(conn).split_since(EARLIER_DAY)
    assert since is not None
    assert since.names == ["family", "papers"] and since.newest == UNDATED


# ---------------------------------------------------------------------------
# What the owner reads
# ---------------------------------------------------------------------------


def _late(made: SplitDate, session: str = "s1") -> SplitAfterStage:
    return SplitAfterStage(WaitingSession(session, "Home", ["LCSAS_0001"]),
                           ["family"], made)


def test_the_staged_before_split_text() -> None:
    assert "was split (2021-06-01): " in split_after_stage_text(_late(INSTANT))
    assert "was split (2021-06-01): " in split_after_stage_text(
        _late(CARD_DAY))
    assert "was split (date unknown): " in split_after_stage_text(
        _late(UNDATED))


def test_status_json_split_on(zone: SetZone) -> None:
    """``unknown`` for an undated card; the newest split of a session's
    two warnings."""
    assert _staged_before_split([_late(UNDATED)])[0]["split_on"] == "unknown"
    assert _staged_before_split([_late(CARD_DAY)])[0]["split_on"] == DAY
    later = SplitDate("2021-06-03T06:00:00.000+00:00")
    (entry,) = _staged_before_split([_late(later), _late(UNDATED)])
    assert entry["split_on"] == "2021-06-03"
    (entry,) = _staged_before_split([_late(INSTANT), _late(UNDATED)])
    assert entry["split_on"] == "unknown"


def test_a_password_change_after_a_split() -> None:
    def text(made: SplitDate) -> str:
        return PasswordChange("r1", "family", made, "k2").split_text()

    assert "after it was split on 2021-06-01: " in text(INSTANT)
    assert "after it was split on 2021-06-01: " in text(CARD_DAY)
    assert "after it was split on an unknown date: " in text(UNDATED)
