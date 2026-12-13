"""Reproductions for #1159: when a split recorded from a card was made.

``password split --record-existing`` knows the split's date only to the
day (the date printed on the card), or not at all (a card with no
date).  Today it stores midnight UTC of that date, or the time of the
recording, and every check compares instants.  So a burn session staged
on the card's day, a disc burned before an undated card was recorded,
and a day that differs between the owner's time zone and UTC are all
missed: ``burn`` does not refuse and ``catalog import-receipts`` does
not warn.

Owner decisions (2026-12-12, #1160): a split recorded with day precision
is compared day against day, in the owner's time zone; the card's day
counts as **after** the split (``burn`` refuses, the import warns); a
card with no date is unknown, which also warns or refuses; and (decision
9) a session staged on the card's day but after the record was written
counts as staged after the split.

The xfail tests assert those decisions and are marked
``xfail(strict=True, raises=AssertionError)``: they fail today on their
own assert, and turn into an XPASS failure when the fix lands; the
fixing PR removes the mark.  The archive and the cards are made by
helpers that raise ``RuntimeError``, never ``AssertionError``, so a
broken setup is a hard failure and not a quiet xfail.  The tests with no
mark pass today and must keep passing: they are what the fix must not
overdo (a session staged the day after the card's day, in the owner's
time zone, is not refused).

Everything runs through ``main([...])``; the time zone is the process's
(``TZ`` and ``time.tzset()``), as it is for the owner.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from lcsas.burn.receipt import BurnReceipt
from tests.unit.password_state_archive import (
    SPLIT_2_OF_3,
    Archive,
    Repo,
    archive,
    said,
    share_card,
)

XFAIL_1159 = pytest.mark.xfail(
    strict=True, raises=AssertionError,
    reason="#1159: a split recorded from a card is compared as midnight "
           "UTC of its date, or as the time it was recorded",
)

#: The date the dated card prints.
CARD_DAY = "2021-06-01"
LATE = "was staged before the password of 'photos' was split"

SetZone = Callable[[str], None]


@pytest.fixture
def zone() -> Iterator[SetZone]:
    """Sets the process's time zone; the one before is put back."""
    before = os.environ.get("TZ")

    def use(name: str) -> None:
        os.environ["TZ"] = name
        time.tzset()

    yield use
    if before is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = before
    time.tzset()


def _utc(local: str, zone_name: str) -> str:
    """The wall-clock time *local* (``YYYY-MM-DD HH:MM``) in *zone_name*,
    in the catalog's form (UTC, milliseconds)."""
    there = datetime.strptime(local, "%Y-%m-%d %H:%M").replace(
        tzinfo=ZoneInfo(zone_name))
    return there.astimezone(UTC).isoformat(timespec="milliseconds")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _must(rc: int, what: str) -> None:
    if rc != 0:
        raise RuntimeError(f"setup: {what} ended as {rc}")


class Staged:
    """One burn session of an archive whose owner then split photos'
    password: lcsas.toml says so, and the catalog does not yet."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.a: Archive = archive(root, [Repo("photos"), Repo("documents")])
        _must(self.a.stage(), "stage")
        ((self.sid,),) = self.a.sql("SELECT session_id FROM burn_sessions")
        ((self.label,),) = self.a.sql("SELECT label FROM volumes")
        head = f'[repos.photos]\nmirror_path = "{self.a.mirror("photos")}"\n'
        text = self.a.cfg.read_text()
        if head not in text:
            raise RuntimeError("setup: no [repos.photos] table to edit")
        self.a.cfg.write_text(text.replace(head, head + SPLIT_2_OF_3))

    def staged_at(self, when: str) -> None:
        self.a.sql("UPDATE burn_sessions SET created_at = ?", (when,))

    def record_card(self, split_on: str | None) -> None:
        """``password split --record-existing`` with one card that prints
        *split_on* (None: no date)."""
        card, _split_id = share_card(self.root, split_on)
        _must(self.a.run("password", "split", "--repo", "photos",
                         "--record-existing", "--share-file", str(card)),
              "password split --record-existing")

    def status_lists_it(self, capsys: pytest.CaptureFixture[str]) -> bool:
        """Whether ``status --json`` lists the session as staged before
        a password split."""
        capsys.readouterr()
        _must(self.a.run("status", "--json"), "status --json")
        entries = json.loads(capsys.readouterr().out)["staged_before_split"]
        return [e["session_id"] for e in entries] == [self.sid]

    def burn_refuses_it(self, caplog: pytest.LogCaptureFixture) -> bool:
        """Whether ``burn`` refuses the session as staged before the
        split.  (A burn that does not would go on to the drive, and stop
        there: there is none.)"""
        with said(caplog) as logged:
            rc = self.a.run("burn", "--session", self.sid, "--location",
                            "Home", "--device", str(self.root / "no-drive"),
                            "--no-prompt")
        return rc == 1 and [text for level, text in logged
                            if level == "ERROR" and LATE in text] != []

    def import_warns(
        self, caplog: pytest.LogCaptureFixture, burned_at: str,
    ) -> bool:
        """Whether ``catalog import-receipts`` warns that the disc
        burned at *burned_at* was staged before the split.  The disc is
        recorded either way."""
        ((sha, size),) = self.a.sql(
            "SELECT iso_sha256, iso_size_bytes FROM session_volumes")
        receipt = self.root / "incoming" / f"{self.label}_Home.json"
        BurnReceipt(
            volume_label=self.label, session_id=self.sid, location="Home",
            device="/dev/sr0", burn_date=burned_at, iso_sha256=sha,
            iso_size_bytes=size, verify_passed=True,
        ).write(receipt)
        with said(caplog) as logged:
            _must(self.a.run("catalog", "import-receipts", str(receipt)),
                  "catalog import-receipts")
        if self.a.sql("SELECT status FROM volumes") != [("VERIFIED",)]:
            raise RuntimeError("setup: the receipt was not imported")
        return [text for level, text in logged
                if level == "WARNING" and LATE in text] != []


# ---------------------------------------------------------------------------
# A dated card: the day, in the owner's time zone
# ---------------------------------------------------------------------------

#: (time zone, when the session was staged there, why).  The card's day
#: is 2021-06-01 in that zone; the session counts as staged before the
#: split, and today it does not.
MISSED = [
    pytest.param(
        "UTC", "2021-06-01 15:00", id="UTC: the card's day, afternoon"),
    # 23:00 on 1 June in Adak (UTC-9 in June) is 08:00 on 2 June UTC: a
    # check by the UTC date would miss it too.
    pytest.param(
        "America/Adak", "2021-06-01 23:00",
        id="Adak: the card's day, late evening (2 June in UTC)"),
    pytest.param(
        "Pacific/Kiritimati", "2021-06-01 20:00",
        id="Kiritimati: the card's day, evening"),
]

#: Seen today, and still seen after the fix.
SEEN = [
    pytest.param("UTC", "2021-05-31 15:00", id="UTC: the day before"),
    pytest.param("America/Adak", "2021-05-31 12:00",
                 id="Adak: the day before"),
    # 05:00 on 1 June in Kiritimati (UTC+14) is 15:00 on 31 May UTC.
    pytest.param("Pacific/Kiritimati", "2021-06-01 05:00",
                 id="Kiritimati: the card's day, early (31 May in UTC)"),
]

#: Staged after the card's day in the owner's time zone: never refused.
NOT_LATE = [
    pytest.param("UTC", "2021-06-02 00:30", id="UTC: the day after"),
    pytest.param("America/Adak", "2021-06-02 01:00",
                 id="Adak: the day after"),
    # 03:00 on 2 June in Kiritimati is 13:00 on 1 June UTC: a check by
    # the UTC date would refuse it.
    pytest.param(
        "Pacific/Kiritimati", "2021-06-02 03:00",
        id="Kiritimati: the day after (1 June in UTC)"),
]


def _dated(
    tmp_path: Path, zone: SetZone, zone_name: str, staged_local: str,
) -> Staged:
    zone(zone_name)
    s = Staged(tmp_path)
    s.staged_at(_utc(staged_local, zone_name))
    s.record_card(CARD_DAY)
    return s


@XFAIL_1159
@pytest.mark.parametrize(("zone_name", "staged_local"), MISSED)
def test_a_session_staged_on_the_cards_day_is_refused(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str], zone: SetZone, zone_name: str,
    staged_local: str,
) -> None:
    s = _dated(tmp_path, zone, zone_name, staged_local)
    assert s.status_lists_it(capsys), "status does not warn"
    assert s.burn_refuses_it(caplog), "burn does not refuse"


@pytest.mark.parametrize(("zone_name", "staged_local"), SEEN)
def test_a_session_staged_before_the_cards_day_is_refused(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str], zone: SetZone, zone_name: str,
    staged_local: str,
) -> None:
    s = _dated(tmp_path, zone, zone_name, staged_local)
    assert s.status_lists_it(capsys)
    assert s.burn_refuses_it(caplog)


@pytest.mark.parametrize(("zone_name", "staged_local"), NOT_LATE)
def test_a_session_staged_after_the_cards_day_is_not_refused(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str], zone: SetZone, zone_name: str,
    staged_local: str,
) -> None:
    s = _dated(tmp_path, zone, zone_name, staged_local)
    assert not s.status_lists_it(capsys)
    assert not s.burn_refuses_it(caplog)


def test_a_session_staged_on_the_cards_day_after_the_record_is_not_refused(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str], zone: SetZone,
) -> None:
    """Decision 9: the card's day is today, and the session was staged
    after ``--record-existing`` wrote the record.  That stage read the
    record, so its discs state the split."""
    zone("UTC")
    s = Staged(tmp_path)
    today = _now()[:10]
    s.record_card(today)
    after = _now()
    if after[:10] != today:
        pytest.skip("midnight UTC passed during the test")
    s.staged_at(after)
    assert not s.status_lists_it(capsys)
    assert not s.burn_refuses_it(caplog)


# ---------------------------------------------------------------------------
# A dated card: a disc burned with burn-iso, its receipt imported later
# ---------------------------------------------------------------------------


@XFAIL_1159
def test_a_disc_burned_on_the_cards_day_is_warned_of_at_import(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, zone: SetZone,
) -> None:
    """Kiritimati: staged on 30 May, burned at 09:00 on 1 June, the
    card's day.  09:00 there is 19:00 on 31 May UTC, before the midnight
    UTC that is stored, so today the disc counts as burned before the
    split (in UTC a disc burned that morning is warned of)."""
    kiritimati = "Pacific/Kiritimati"
    zone(kiritimati)
    s = Staged(tmp_path)
    s.staged_at(_utc("2021-05-30 12:00", kiritimati))
    s.record_card(CARD_DAY)
    assert s.import_warns(caplog, _utc("2021-06-01 09:00", kiritimati))


@pytest.mark.parametrize(
    ("burned_at", "warns"),
    [("2021-05-31T10:00:00.000+00:00", False),
     ("2021-06-01T09:00:00.000+00:00", True),
     ("2021-06-02T10:00:00.000+00:00", True)],
    ids=["burned the day before", "burned on the card's day",
         "burned the day after"],
)
def test_a_disc_is_warned_of_at_import_from_the_cards_day_on(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, zone: SetZone,
    burned_at: str, warns: bool,
) -> None:
    """UTC, staged on 20 May.  #1152: a disc burned before the split is
    like any disc burned before it."""
    zone("UTC")
    s = Staged(tmp_path)
    s.staged_at("2021-05-20T10:00:00.000+00:00")
    s.record_card(CARD_DAY)
    assert s.import_warns(caplog, burned_at) is warns


# ---------------------------------------------------------------------------
# A card with no date
# ---------------------------------------------------------------------------


@XFAIL_1159
def test_a_disc_burned_before_an_undated_card_was_recorded_is_warned_of(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, zone: SetZone,
) -> None:
    """Staged in May 2021, burned in June 2021; the undated card is
    recorded now.  When the split was made is unknown, so it may lie
    between the stage and the burn.  Today the split is stored as made
    now, after the burn, and nothing is said."""
    zone("UTC")
    s = Staged(tmp_path)
    s.staged_at("2021-05-20T10:00:00.000+00:00")
    s.record_card(None)
    assert s.import_warns(caplog, "2021-06-10T10:00:00.000+00:00")


def test_a_session_staged_before_an_undated_card_was_recorded_is_refused(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str], zone: SetZone,
) -> None:
    zone("UTC")
    s = Staged(tmp_path)
    s.staged_at("2021-05-20T10:00:00.000+00:00")
    s.record_card(None)
    assert s.status_lists_it(capsys)
    assert s.burn_refuses_it(caplog)


def test_a_session_staged_after_an_undated_card_was_recorded_is_not_refused(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str], zone: SetZone,
) -> None:
    """Without this bound every later session would be refused for ever."""
    zone("UTC")
    s = Staged(tmp_path)
    s.record_card(None)
    s.staged_at(_now())
    assert not s.status_lists_it(capsys)
    assert not s.burn_refuses_it(caplog)
