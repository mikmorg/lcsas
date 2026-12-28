"""#1018: the disc a retired backup set starts from, at each location.

#959 names one disc for a retired set: the highest-numbered burned volume
holding a pack of it.  When that volume's discs are kept at one location
only (a volume staged with ``stage --for-location``), the estate card and
later discs sent the heir at every other location to a disc their box
does not hold.  The rule now: an heir starts from the newest disc THEY
hold, so when the locations hold different start discs, the sentence
names each location's own.
"""
from __future__ import annotations

import sqlite3

import pytest

from lcsas.db.locations import create_location
from lcsas.db.packs import register_pack
from lcsas.db.repos import (
    REPO_STATUS_RETIRED,
    RetiredSet,
    register_repo,
    retired_backup_sets,
    set_repo_status,
)
from lcsas.db.volume_copies import add_volume_copy
from lcsas.db.volume_packs import bulk_link_packs
from lcsas.db.volumes import create_volume
from lcsas.utils.labels import generate_uuid

L1 = "LCSAS_BD25_2026_0001"
L2 = "LCSAS_BD25_2026_0002"
L3 = "LCSAS_BD25_2026_0003"

#: #959's sentence, unchanged when every location starts from one disc.
ONE_DISC = ('alpha: retired after {date}.  Its backups are on the discs up '
            'to {label}.  To restore it, use that disc as the "newest data '
            'disc".')


@pytest.fixture
def cat(conn: sqlite3.Connection) -> sqlite3.Connection:
    register_repo(conn, "a-id", "alpha", "/mnt/mirror/alpha")
    register_repo(conn, "b-id", "beta", "/mnt/mirror/beta")
    for loc in ("Home_Shelf", "Offsite_A", "Offsite_B"):
        create_location(conn, loc)
    return conn


def _volume(conn: sqlite3.Connection, label: str, packs: list[str],
            *locations: str, status: str = "VERIFIED") -> int:
    vol = create_volume(conn, label, generate_uuid(), "BD25", 25_000_000_000,
                        status=status)
    ids = []
    for name in packs:
        row = conn.execute("SELECT pack_id FROM packs WHERE sha256 = ?",
                           (name,)).fetchone()
        if row is None:
            repo = "a-id" if name.startswith("a") else "b-id"
            ids.append(register_pack(conn, name, 100, repo).pack_id)
        else:
            ids.append(int(row[0]))
    bulk_link_packs(conn, vol.volume_id, ids)
    for loc in locations:
        add_volume_copy(conn, vol.volume_id, loc)
    return vol.volume_id


def _retire(conn: sqlite3.Connection) -> RetiredSet:
    set_repo_status(conn, "a-id", REPO_STATUS_RETIRED)
    (rs,) = retired_backup_sets(conn)
    return rs


def _date(conn: sqlite3.Connection, label: str) -> str:
    row = conn.execute("SELECT created_at FROM volumes WHERE label = ?",
                       (label,)).fetchone()
    return str(row[0])[:10]


def test_a_volume_kept_at_one_location_names_each_locations_disc(
    cat: sqlite3.Connection,
) -> None:
    """The reported case: 0001 is at Home_Shelf and Offsite_A, 0002 (staged
    for Offsite_B, every pack again) only at Offsite_B."""
    _volume(cat, L1, ["a1", "b1"], "Home_Shelf", "Offsite_A")
    _volume(cat, L2, ["a1", "b1"], "Offsite_B")
    rs = _retire(cat)
    assert rs.last_label == L2  # RETIRED_SETS.txt keeps the highest overall
    assert rs.sentence() == (
        f"alpha: retired after {_date(cat, L2)}.  Its backups are on the "
        f"discs up to {L2} at Offsite_B, and up to {L1} at Home_Shelf and "
        "Offsite_A.  To restore it, use the highest-numbered of those discs "
        'that you have as the "newest data disc".')


def test_three_locations_three_discs(cat: sqlite3.Connection) -> None:
    _volume(cat, L1, ["a1"], "Home_Shelf")
    _volume(cat, L2, ["a1"], "Offsite_A")
    _volume(cat, L3, ["a1"], "Offsite_B")
    said = _retire(cat).sentence()
    assert (f"up to {L3} at Offsite_B, up to {L2} at Offsite_A, and up to "
            f"{L1} at Home_Shelf.") in said, said


def test_every_location_holds_the_same_disc_is_unchanged(
    cat: sqlite3.Connection,
) -> None:
    _volume(cat, L1, ["a1"], "Home_Shelf", "Offsite_A")
    _volume(cat, L2, ["a2"], "Home_Shelf", "Offsite_A", "Offsite_B")
    rs = _retire(cat)
    assert rs.last_label == L2
    assert rs.sentence() == ONE_DISC.format(date=_date(cat, L2), label=L2)


def test_one_location_is_unchanged(cat: sqlite3.Connection) -> None:
    _volume(cat, L1, ["a1"], "Home_Shelf")
    _volume(cat, L2, ["a2", "b1"], "Home_Shelf")
    assert _retire(cat).sentence() == ONE_DISC.format(
        date=_date(cat, L2), label=L2)


def test_a_later_volume_without_the_set_does_not_count(
    cat: sqlite3.Connection,
) -> None:
    """Only volumes that carry the set count: 0002 at Offsite_B holds beta
    alone, so every location starts alpha from 0001."""
    _volume(cat, L1, ["a1", "b1"], "Home_Shelf", "Offsite_B")
    _volume(cat, L2, ["b2"], "Offsite_B")
    assert _retire(cat).sentence() == ONE_DISC.format(
        date=_date(cat, L1), label=L1)


@pytest.mark.parametrize("disc_status", ["DEPRECATED", "DESTROYED"])
def test_a_disc_out_of_service_is_not_held(
    cat: sqlite3.Connection, disc_status: str,
) -> None:
    """Offsite_B's disc of 0002 is out of service: Offsite_B starts from
    its disc of 0001, like the other locations."""
    _volume(cat, L1, ["a1"], "Home_Shelf", "Offsite_B")
    v2 = _volume(cat, L2, ["a1"], "Home_Shelf", "Offsite_B")
    cat.execute("UPDATE volume_copies SET status = ? WHERE volume_id = ? "
                "AND location = 'Offsite_B'", (disc_status, v2))
    said = _retire(cat).sentence()
    assert said == (
        f"alpha: retired after {_date(cat, L2)}.  Its backups are on the "
        f"discs up to {L2} at Home_Shelf, and up to {L1} at Offsite_B.  To "
        "restore it, use the highest-numbered of those discs that you have "
        'as the "newest data disc".'), said


def test_the_highest_volume_kept_nowhere_is_not_named(
    cat: sqlite3.Connection,
) -> None:
    """0002's only disc (at Offsite_B) was destroyed: every location now
    starts from 0001, and so does the text and RETIRED_SETS.txt's label."""
    _volume(cat, L1, ["a1"], "Home_Shelf", "Offsite_A")
    v2 = _volume(cat, L2, ["a1"], "Offsite_B")
    cat.execute("UPDATE volume_copies SET status = 'DESTROYED' "
                "WHERE volume_id = ?", (v2,))
    rs = _retire(cat)
    assert rs.last_label == L1
    assert rs.sentence() == ONE_DISC.format(date=_date(cat, L1), label=L1)


def test_no_lost_volume_is_named(cat: sqlite3.Connection) -> None:
    """#1217: every disc of the set is lost, so no location holds one.
    The sentence named the highest lost volume as the disc to start from;
    it says none is in service, and RETIRED_SETS.txt has "-"."""
    from lcsas.db.volume_copies import get_copies_for_volume
    from lcsas.staging.metadata import render_retired_sets_file

    for label in (L1, L2):
        vid = _volume(cat, label, ["a1"], "Home_Shelf", status="DEPRECATED")
        cat.execute("UPDATE volume_copies SET status = 'DESTROYED' "
                    "WHERE volume_id = ?", (vid,))
        assert get_copies_for_volume(cat, vid, active_only=False)
    rs = _retire(cat)
    assert rs.last_label is None and rs.last_date is None
    said = "alpha: retired.  None of its discs is in service."
    assert rs.sentence() == rs.sentence(card=True) == said
    assert render_retired_sets_file([rs]).endswith("\na-id|-|-|alpha\n")
    # The status still says a disc is there, the discs say it is lost.
    cat.execute("UPDATE volumes SET status = 'VERIFIED'")
    (rs,) = retired_backup_sets(cat)
    assert rs.sentence() == said


def test_a_set_never_burned_says_so(cat: sqlite3.Connection) -> None:
    _volume(cat, L1, ["a1"], status="STAGING")
    assert _retire(cat).sentence() == (
        "alpha: retired.  None of its backups is on a disc.")


def test_a_lost_volume_beside_one_with_no_disc_records_is_not_named(
    cat: sqlite3.Connection,
) -> None:
    """#1217: 0001, burned before discs were recorded, is in service;
    0002 is deprecated.  The one-disc sentence named 0002."""
    _volume(cat, L1, ["a1"])
    _volume(cat, L2, ["a1"], status="DEPRECATED")
    rs = _retire(cat)
    assert rs.last_label == L1
    assert rs.sentence() == ONE_DISC.format(date=_date(cat, L1), label=L1)


def test_a_volume_with_no_disc_records_keeps_one_disc(
    cat: sqlite3.Connection,
) -> None:
    """A catalog that records no disc for a volume of the set (burned
    before discs were recorded) cannot say where each disc is: the one
    highest-numbered disc, as before."""
    _volume(cat, L1, ["a1"], "Home_Shelf")
    _volume(cat, L2, ["a1"])
    assert _retire(cat).sentence() == ONE_DISC.format(
        date=_date(cat, L2), label=L2)


def test_a_catalog_without_disc_records_keeps_one_disc(
    cat: sqlite3.Connection,
) -> None:
    """A catalog older than the volume_copies table (or a hand-rolled one)
    still names the set: the location query must not raise (the META
    disc build turns an exception into "no retired set", #992)."""
    _volume(cat, L1, ["a1"], "Home_Shelf")
    _volume(cat, L2, ["a1"], "Offsite_B")
    cat.execute("DROP TABLE volume_copies")
    assert _retire(cat).sentence() == ONE_DISC.format(
        date=_date(cat, L2), label=L2)


def test_retiredset_without_locations_is_959s_sentence() -> None:
    """The four-argument RetiredSet (as the journey table builds it)."""
    said = RetiredSet("alpha", L2, "2026-03-02", "a-id").sentence()
    assert said == ONE_DISC.format(date="2026-03-02", label=L2)


# -- #1020: a location that keeps discs but none of the set -----------------

def test_a_location_with_no_disc_of_the_set_names_the_others(
    cat: sqlite3.Connection,
) -> None:
    """0001 (alpha and beta) at Home_Shelf and Offsite_A; 0002 (beta only,
    a stage after the retirement) at Offsite_B.  The one-disc sentence
    names where the disc is; only the estate card says where it is not.
    #1029 item 6: the disc text does not presume its reader holds that
    disc (Offsite_B's own disc 0002 says it too): "get that disc"."""
    _volume(cat, L1, ["a1", "b1"], "Home_Shelf", "Offsite_A")
    _volume(cat, L2, ["b1"], "Offsite_B")
    rs = _retire(cat)
    assert rs.absent == ("Offsite_B",)
    date = _date(cat, L1)
    assert rs.sentence() == (
        f"alpha: retired after {date}.  Its backups are on the discs up to "
        f"{L1} at Home_Shelf and Offsite_A.  To restore it, get that disc and "
        'use it as the "newest data disc".')
    assert rs.sentence(card=True) == (
        f"alpha: retired after {date}.  Its backups are on the discs up to "
        f"{L1} at Home_Shelf and Offsite_A.  To restore it, use that disc as "
        'the "newest data disc".  There is no disc of it at Offsite_B.')


def test_card_clause_in_the_several_discs_sentence(
    cat: sqlite3.Connection,
) -> None:
    _volume(cat, L1, ["a1"], "Home_Shelf")
    _volume(cat, L2, ["a1"], "Offsite_A")
    _volume(cat, L3, ["b1"], "Offsite_B")
    rs = _retire(cat)
    # #1029 item 6: Offsite_B "has" none of those discs.
    assert rs.sentence() == (
        f"alpha: retired after {_date(cat, L2)}.  Its backups are on the "
        f"discs up to {L2} at Offsite_A, and up to {L1} at Home_Shelf.  To "
        "restore it, get the highest-numbered of those discs that you can, "
        'and use it as the "newest data disc".')
    # Last, so that "those discs" and "that disc" follow the discs meant.
    assert rs.sentence(card=True).endswith(
        'as the "newest data disc".  There is no disc of it at Offsite_B.')


def test_no_absent_location_card_is_the_same_text(
    cat: sqlite3.Connection,
) -> None:
    _volume(cat, L1, ["a1"], "Home_Shelf", "Offsite_A")
    rs = _retire(cat)
    assert rs.absent == ()
    assert rs.sentence(card=True) == rs.sentence() == ONE_DISC.format(
        date=_date(cat, L1), label=L1)


def test_a_registered_location_with_nothing_burned_is_not_named(
    cat: sqlite3.Connection,
) -> None:
    """Offsite_B is registered (the fixture) but keeps no disc."""
    _volume(cat, L1, ["a1"], "Home_Shelf")
    rs = _retire(cat)
    assert rs.absent == ()
    assert rs.sentence(card=True) == ONE_DISC.format(
        date=_date(cat, L1), label=L1)


def test_no_disc_records_means_no_absent_location(
    cat: sqlite3.Connection,
) -> None:
    _volume(cat, L1, ["a1"])
    _volume(cat, L2, ["b1"], "Offsite_B")
    rs = _retire(cat)
    assert rs.starts == () and rs.absent == ()
    assert rs.sentence(card=True) == ONE_DISC.format(
        date=_date(cat, L1), label=L1)


def test_the_location_of_a_volume_being_staged_counts(
    cat: sqlite3.Connection,
) -> None:
    """The volume being staged for Offsite_B is still STAGING, so no disc
    of anything is at Offsite_B yet: ``also_locations`` counts it."""
    _volume(cat, L1, ["a1", "b1"], "Home_Shelf", "Offsite_A")
    _volume(cat, L2, ["b1"], status="STAGING")
    set_repo_status(cat, "a-id", REPO_STATUS_RETIRED)
    (plain,) = retired_backup_sets(cat)
    assert plain.absent == ()
    (staging,) = retired_backup_sets(cat, also_locations=("Offsite_B",))
    assert staging.absent == ("Offsite_B",)
    assert f"up to {L1} at Home_Shelf and Offsite_A.  To" in staging.sentence()
    # A location that does hold the set is not absent.
    (held,) = retired_backup_sets(cat, also_locations=("Home_Shelf",))
    assert held.absent == ()


def test_where_names_the_locations(cat: sqlite3.Connection) -> None:
    _volume(cat, L1, ["a1"], "Home_Shelf", "Offsite_A")
    assert _retire(cat).where() == f"up to {L1} at Home_Shelf and Offsite_A"
    assert RetiredSet("alpha", L2, "2026-03-02", "a-id").where() == (
        f"up to {L2}")
