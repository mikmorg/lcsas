"""#1318 item 5: a lost disc that held a retired set's packs.

A stage never burns a retired repository again (#1020).  With a
collection, the check for retired sets ran after the collection's filter
of repositories and so saw nothing: after the lost disc was deprecated
and the location staged again, the stage said nothing of the retired
set, ``status`` kept asking for a re-burn, the next stage answered "No
packs need staging.", ``location list`` said "2 packs behind", and the
estate card marked the location as not holding every backup, for good,
though it restores every live set.

The retired set's missing packs are now counted apart: the stage says
it, ``location list`` and ``status`` stop calling the location behind,
and the card says "X lacks N packs of the retired set S: restore it from
Y."
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from lcsas.cli.commands.estate import DiscLocation, card_disc_locations
from lcsas.cli.commands.repo import _warn_retired_lacking
from lcsas.cli.commands.status import _reburn_needs
from lcsas.cli.main import _estate_card_text, main
from lcsas.config.restage import use_collections
from lcsas.config.settings import load_config
from lcsas.db.connection import get_connection
from lcsas.db.packs import list_packs
from lcsas.db.queries import (
    RetiredMissing,
    retired_packs_missing,
    volume_packs_missing_at,
)
from lcsas.db.repos import set_repo_status
from lcsas.db.volume_copies import add_volume_copy
from lcsas.db.volume_events import add_event
from lcsas.db.volume_packs import bulk_link_packs
from lcsas.db.volumes import create_volume, list_volumes
from tests.unit.test_collections import _BANK, _setup, _stage, _volumes
from tests.unit.volume_status import force_status

_PLACES = ("Bank_Box", "Home_Shelf")
_DAY = "2026-12-0{}T10:00:00.000+00:00"


@pytest.fixture(autouse=True)
def _none_after():
    yield
    use_collections(None)


def _volume(db: Path, label: str, location: str, repos: tuple[str, ...],
            day: int) -> int:
    """A VERIFIED volume with one disc at *location* holding every pack
    of *repos*.  Returns the disc's number."""
    conn = get_connection(db)
    try:
        vol = create_volume(
            conn, label=label, uuid=f"u-{label}", media_type="TEST_TINY",
            capacity_bytes=2_097_152, location=location, status="VERIFIED")
        bulk_link_packs(conn, vol.volume_id, [
            p.pack_id for p in list_packs(conn) if p.repo_id in repos])
        disc = add_volume_copy(conn, vol.volume_id, location,
                               burn_date=_DAY.format(day))
        conn.commit()
        return disc.id
    finally:
        conn.close()


def _retire_work(cfg: Path, db: Path) -> None:
    """Retire 'work' and take its table out of the config, as 'repo
    retire' says to."""
    conn = get_connection(db)
    try:
        set_repo_status(conn, "work", "retired")
    finally:
        conn.close()
    text = cfg.read_text()
    cfg.write_text(text[:text.index("[repos.work]")]
                   + text[text.index("[collections.bank]"):])


def _lost_disc_of_a_retired_set(tmp_path: Path) -> tuple[Path, Path, int]:
    """Both locations held 'fam' (2 packs) and 'work' (1 pack); 'work'
    is retired.  The bank's disc failed its check and was deprecated,
    and the bank was staged again: its new disc holds 'fam' only.
    Returns (config, catalog, the failed disc's number)."""
    cfg, db = _setup(tmp_path, _BANK, locations=_PLACES)
    _volume(db, "T_HOME_0001", "Home_Shelf", ("fam", "work"), 1)
    failed = _volume(db, "T_BANK_0002", "Bank_Box", ("fam", "work"), 2)
    _retire_work(cfg, db)
    conn = get_connection(db)
    try:
        [vid] = [v.volume_id for v in list_volumes(conn)
                 if v.label == "T_BANK_0002"]
        add_event(conn, vid, "VERIFY_FAIL", location="Bank_Box",
                  detail="disc check failed", disc_id=failed,
                  event_date=_DAY.format(3))
        conn.execute("UPDATE volume_copies SET status = 'DEPRECATED' "
                     "WHERE id = ?", (failed,))
        conn.commit()
    finally:
        conn.close()
    return cfg, db, failed


def _said(capsys: pytest.CaptureFixture[str]) -> tuple[str, str]:
    """What the command said on stdout and on stderr, each on one line."""
    got = capsys.readouterr()
    return " ".join(got.out.split()), " ".join(got.err.split())


# -- the facts ----------------------------------------------------------------

def test_a_retired_set_s_missing_packs_are_found_apart(tmp_path) -> None:
    cfg, db, _failed = _lost_disc_of_a_retired_set(tmp_path)
    conn = get_connection(db)
    try:
        assert retired_packs_missing(conn) == [RetiredMissing(
            "Bank_Box", "work", "work", missing=1, held=0,
            complete_at=("Home_Shelf",))]
        [gap] = retired_packs_missing(conn)
        assert gap.sentence() == (
            "Bank_Box lacks 1 pack of the retired set 'work': restore it "
            "from Home_Shelf.")
        [vid] = [v.volume_id for v in list_volumes(conn)
                 if v.label == "T_BANK_0002"]
        # What a new volume gives back: 'fam', not the retired 'work'.
        assert volume_packs_missing_at(conn, [vid], "Bank_Box") == 3
        assert volume_packs_missing_at(conn, [vid], "Bank_Box",
                                       live_only=True) == 2
    finally:
        conn.close()


def test_no_retired_set_no_gap(tmp_path) -> None:
    _cfg, db = _setup(tmp_path, _BANK, locations=_PLACES)
    _volume(db, "T_HOME_0001", "Home_Shelf", ("fam", "work"), 1)
    conn = get_connection(db)
    try:
        assert retired_packs_missing(conn) == []
    finally:
        conn.close()


@pytest.mark.parametrize(("complete_at", "where"), [
    ((), "every location's discs together"),
    (("Home",), "Home"),
    (("Attic", "Home"), "Attic or Home"),
    (("Attic", "Cellar", "Home"), "Attic, Cellar or Home"),
])
def test_where_to_restore_it_from(complete_at, where) -> None:
    gap = RetiredMissing("Bank", "old photos", "r9", 2, 3, complete_at)
    assert gap.sentence() == (
        f"Bank lacks 2 packs of the retired set 'old photos': restore it "
        f"from {where}.")
    assert gap.sentence(quote="") == (
        f"Bank lacks 2 packs of the retired set old photos: restore it "
        f"from {where}.")


# -- status, location list ----------------------------------------------------

def test_status_stops_asking_for_the_re_burn_once_the_live_sets_are_back(
        tmp_path, capsys) -> None:
    cfg, db, _failed = _lost_disc_of_a_retired_set(tmp_path)
    conn = get_connection(db)
    try:
        # The live packs are not back yet: the re-burn is asked for.
        [need] = _reburn_needs(conn)
        assert (need.label, need.location, need.has_disc) == (
            "T_BANK_0002", "Bank_Box", False)
    finally:
        conn.close()
    _volume(db, "T_BANK_0003", "Bank_Box", ("fam",), 4)
    conn = get_connection(db)
    try:
        # 'work' is still missing there, and no stage brings it back.
        assert _reburn_needs(conn) == []
    finally:
        conn.close()
    capsys.readouterr()
    assert main(["--config", str(cfg), "status"]) == 0
    out, err = _said(capsys)
    assert "needs re-burn" not in err
    assert (
        "Bank_Box lacks 1 pack of the retired set 'work': restore it from "
        "Home_Shelf. A stage never burns a retired repository again, so no "
        "new volume gives them back; the estate card says the same."
    ) in out
    assert "WARNING: Bank_Box lacks" not in out + err
    assert "Bank_Box is behind" not in out + err


def test_the_lost_disc_line_does_not_speak_for_the_retired_set(
        tmp_path, capsys) -> None:
    """The bank's disc is lost, not failed.  Once 'fam' is burned again
    the line said "Every pack on them is on another disc in service at
    the same location", or else asked for a stage that stages nothing."""
    cfg, db = _setup(tmp_path, _BANK, locations=_PLACES)
    _volume(db, "T_HOME_0001", "Home_Shelf", ("fam", "work"), 1)
    _volume(db, "T_BANK_0002", "Bank_Box", ("fam", "work"), 2)
    _retire_work(cfg, db)
    assert main(["--config", str(cfg), "disc", "destroy", "--lost", "--yes",
                 "T_BANK_0002", "Bank_Box"]) == 0
    capsys.readouterr()
    assert main(["--config", str(cfg), "status"]) == 0
    # 'fam' (2 packs) is what a stage gives back; 'work' is not counted.
    assert "Bank_Box lacks 2 of their pack(s): run 'lcsas stage " \
           "--collection bank' and burn the new volume" in _said(capsys)[1]

    _volume(db, "T_BANK_0003", "Bank_Box", ("fam",), 4)
    assert main(["--config", str(cfg), "status"]) == 0
    out, err = _said(capsys)
    assert ("Discs recorded as lost (whereabouts unknown): T_BANK_0002 at "
            "Bank_Box. Every pack on them that a stage can burn again is on "
            "another disc in service at the same location.") in out
    assert "of their pack(s)" not in err
    assert "Bank_Box lacks 1 pack of the retired set 'work'" in out
    # The pack of 'work' is on one disc only, and the stage that line
    # names does not take it.
    assert "WARNING: 1 pack(s) (64 bytes) exist on only one disc." in err
    assert ("1 of them are of a retired repository, which no stage burns "
            "again.") in err


def test_location_list_counts_the_retired_set_apart(tmp_path, capsys) -> None:
    cfg, db, _failed = _lost_disc_of_a_retired_set(tmp_path)
    _volume(db, "T_BANK_0003", "Bank_Box", ("fam",), 4)
    capsys.readouterr()
    assert main(["--config", str(cfg), "location", "list"]) == 0
    out, _err = _said(capsys)
    assert "Bank_Box 1 volumes, 2 packs, all current, lacks 1 of a " \
           "retired set" in out
    assert "packs behind" not in out
    assert "Home_Shelf 1 volumes, 3 packs, all current" in out
    # No disc of the set is left there: the line of #1020 says where.
    assert ("Retired repository 'work' has no disc at Bank_Box; its discs "
            "are at Home_Shelf.") in out


def test_location_list_names_a_set_held_in_part(tmp_path, capsys) -> None:
    """Two packs of the retired set were at the bank on two discs; one
    disc is gone."""
    cfg, db = _setup(tmp_path, _BANK, locations=_PLACES,
                     sizes={"fam": [64], "work": [64, 64]})
    _volume(db, "T_HOME_0001", "Home_Shelf", ("fam", "work"), 1)
    conn = get_connection(db)
    try:
        packs = {p.repo_id: [] for p in list_packs(conn)}
        for p in list_packs(conn):
            packs[p.repo_id].append(p.pack_id)
        for n, ids in enumerate(
                ([*packs["fam"], packs["work"][0]], [packs["work"][1]])):
            vol = create_volume(
                conn, label=f"T_BANK_000{n + 2}", uuid=f"u-bank-{n}",
                media_type="TEST_TINY", capacity_bytes=2_097_152,
                location="Bank_Box", status="VERIFIED")
            bulk_link_packs(conn, vol.volume_id, ids)
            disc = add_volume_copy(conn, vol.volume_id, "Bank_Box",
                                   burn_date=_DAY.format(n + 2))
        conn.execute("UPDATE volume_copies SET status = 'DEPRECATED' "
                     "WHERE id = ?", (disc.id,))
        conn.commit()
    finally:
        conn.close()
    _retire_work(cfg, db)
    capsys.readouterr()
    assert main(["--config", str(cfg), "location", "list"]) == 0
    out, _err = _said(capsys)
    assert "all current, lacks 1 of a retired set" in out
    assert (
        "Bank_Box lacks 1 pack of the retired set 'work': restore it from "
        "Home_Shelf. A stage never burns a retired repository again."
    ) in out
    assert "has no disc at Bank_Box" not in out


# -- the estate card ----------------------------------------------------------

def _card(locations: tuple[DiscLocation, ...]) -> str:
    card = _estate_card_text(
        owner="", description="", technical_contact="",
        repositories=["photos"], key_storage_hints="", key_split=False,
        key_threshold=2, key_shares=3, label_prefix="FAM", disc_count=3,
        card_date="2026-01-01", locations=locations)
    assert max(len(line) for line in card.splitlines()) <= 66, card
    return card


def test_the_card_names_the_retired_set_and_not_the_location_as_behind(
) -> None:
    sentence = ("offsite deposit box lacks 12 packs of the retired set old "
                "photographs: restore it from home shelf.")
    card = _card((
        DiscLocation("home shelf", 2, ("BD25",), complete=True),
        DiscLocation("offsite deposit box", 2, ("BD25",),
                     lacks_retired=(sentence,)),
    ))
    flat = " ".join(card.split())
    assert sentence in flat
    assert "do not hold every backup" not in flat
    # It is not called complete either: one location's discs are.
    assert "alone are enough" not in flat
    # The fingerprint of the card keeps the sentence.
    loc = DiscLocation("offsite", 2, ("BD25",), lacks_retired=(sentence,))
    assert loc.unburned().lacks_retired == (sentence,)


def test_the_card_from_the_catalog(tmp_path) -> None:
    _cfg, db, _failed = _lost_disc_of_a_retired_set(tmp_path)
    _volume(db, "T_BANK_0003", "Bank_Box", ("fam",), 4)
    conn = get_connection(db)
    try:
        bank, home = card_disc_locations(conn)
    finally:
        conn.close()
    assert (home.name, home.complete, home.lacks_retired) == (
        "Home_Shelf", True, ())
    assert (bank.name, bank.complete) == ("Bank_Box", False)
    assert bank.lacks_retired == (
        "Bank_Box lacks 1 pack of the retired set work: restore it from "
        "Home_Shelf.",)


def test_a_location_behind_for_a_live_set_stays_behind(tmp_path) -> None:
    """Before the bank is staged again it lacks 'fam' too: behind, as
    #1313 says it, with no sentence of its own for the retired set."""
    _cfg, db, _failed = _lost_disc_of_a_retired_set(tmp_path)
    conn = get_connection(db)
    try:
        # The bank keeps no disc in service now, so the card lists it not.
        assert [loc.name for loc in card_disc_locations(conn)] == [
            "Home_Shelf"]
    finally:
        conn.close()
    (tmp_path / "two").mkdir()
    cfg2, db2 = _setup(tmp_path / "two", _BANK, locations=_PLACES,
                       sizes={"fam": [64, 64, 64], "work": [64]})
    _volume(db2, "T_HOME_0001", "Home_Shelf", ("fam", "work"), 1)
    _retire_work(cfg2, db2)
    conn = get_connection(db2)
    try:
        [fam_pack] = [p.pack_id for p in list_packs(conn)
                      if p.repo_id == "fam"][:1]
        vol = create_volume(
            conn, label="T_BANK_0002", uuid="u-bank", media_type="TEST_TINY",
            capacity_bytes=2_097_152, location="Bank_Box", status="VERIFIED")
        bulk_link_packs(conn, vol.volume_id, [fam_pack])
        add_volume_copy(conn, vol.volume_id, "Bank_Box",
                        burn_date=_DAY.format(2))
        conn.commit()
        bank, _home = card_disc_locations(conn)
    finally:
        conn.close()
    assert (bank.complete, bank.lacks_retired) == (False, ())


# -- the stage of a collection ------------------------------------------------

def test_the_collection_stage_says_what_it_leaves_out(tmp_path, capsys) -> None:
    """The check ran after the collection's filter and saw nothing."""
    cfg, db = _setup(tmp_path, _BANK, locations=_PLACES)
    _volume(db, "T_HOME_0001", "Home_Shelf", ("fam", "work"), 1)
    _retire_work(cfg, db)
    capsys.readouterr()
    assert _stage(cfg, "--collection", "bank") == 0
    out, _err = _said(capsys)
    assert (
        "Not staging 1 pack(s) of retired repository 'work' for Bank_Box: "
        "a stage never burns a retired repository again. Its packs stay on "
        "the discs up to T_HOME_0001 at Home_Shelf."
    ) in out
    # Not "run this stage again": a collection's stage never takes them.
    assert ("run 'lcsas stage --for-location Bank_Box --repo work --media-type "
            "<media type>' and burn it") in out
    [new] = [v for v in _volumes(db) if v[0] != "T_HOME_0001"]
    assert new[3] == {"fam"}

    # Burned at the bank: the next stage says why it has nothing to do.
    conn = get_connection(db)
    try:
        [vol] = [v for v in list_volumes(conn) if v.label == new[0]]
        add_volume_copy(conn, vol.volume_id, "Bank_Box",
                        burn_date=_DAY.format(5))
        force_status(conn, vol.volume_id, "VERIFIED")
        conn.commit()
    finally:
        conn.close()
    assert _stage(cfg, "--collection", "bank") == 0
    out, _err = _said(capsys)
    assert (
        "No packs need staging for Bank_Box: the only packs it lacks are "
        "those of retired repository 'work', which a stage never burns "
        "again."
    ) in out


def test_the_collection_stage_is_not_refused_over_a_retired_set(
        tmp_path, capsys) -> None:
    """'work' is retired with a pack on no disc and its mirror still
    there.  A plain stage refuses (the owner can still burn it); a
    collection's stage has no way round that refusal, so it warns, names
    the stage that burns them, and stages its own repositories."""
    cfg, db = _setup(tmp_path, _BANK, locations=_PLACES)
    _retire_work(cfg, db)
    capsys.readouterr()
    assert _stage(cfg, "--for-location", "Bank_Box") == 1
    assert ("Repository 'work' is retired, and 1 of its pack(s) are on no "
            "disc in service.") in _said(capsys)[1]
    assert _volumes(db) == []

    assert _stage(cfg, "--collection", "bank") == 0
    _out, err = _said(capsys)
    assert (
        "WARNING: 1 pack(s) of retired repository 'work' are on no disc in "
        "service, and a stage of collection 'bank' does not take them: a "
        "stage never burns a retired repository. Its mirror is still at "
    ) in err
    assert ("run 'lcsas repo activate work', run 'lcsas stage "
            "--for-location Bank_Box --repo work --media-type <media type>' and "
            "burn, then run 'lcsas repo retire work' and remove the "
            "table.") in err
    assert "its mirror is gone" not in err
    [(_label, _media, location, repos)] = _volumes(db)
    assert (location, repos) == ("Bank_Box", {"fam"})


# -- repo retire --------------------------------------------------------------

def test_the_retire_warning_names_the_collection_s_stage(
        tmp_path, caplog) -> None:
    """'repo retire' named 'lcsas stage --for-location LOC' for a
    location that lacks packs of the set: with a collection that stage
    uses the [defaults] media type, not the collection's."""
    cfg, db = _setup(tmp_path, _BANK, locations=_PLACES)
    _volume(db, "T_HOME_0001", "Home_Shelf", ("fam", "work"), 1)
    _volume(db, "T_BANK_0002", "Bank_Box", ("work",), 2)
    use_collections(load_config(cfg))
    conn = get_connection(db)
    try:
        with caplog.at_level(logging.WARNING):
            _warn_retired_lacking(conn, "fam", "fam")
    finally:
        conn.close()
    flat = " ".join(caplog.text.split())
    assert "Before you delete its mirror: Bank_Box lacks 2 of its pack(s)." \
        in flat
    assert ("run 'lcsas repo activate fam', then 'lcsas stage --collection "
            "bank', burn, then 'lcsas repo retire fam' again.") in flat
    assert "--for-location" not in flat
