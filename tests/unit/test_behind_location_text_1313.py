"""#1313: what the cards and the pages say while a location is behind.

An archive can keep its discs at two locations, each meant to be a
complete copy.  Since #1292 a stage for one location lists on its discs
only the backups that location's discs restore alone, so a location
that is behind (a last volume left out for its fill, a ``max_volumes``
round, a lost disc) has discs that list an older backup than the other
location's, or none.  Label numbers run across both locations, so the
highest-numbered disc of the archive can be one of those.

Up to rc16 the estate card, every data disc and the META disc said,
with no condition, that a location's discs "are enough on their own"
and that the highest-numbered disc "knows the newest backups".  Each
sentence is tested here in the state where it is true and the state
where it was false:

* the estate card says "enough on their own" only while every location
  it lists holds every backup set, and otherwise names each location
  that does not, with the discs to use and the disc to start with;
* a data disc cannot know what is burned later: VOLUME_INFO.txt says
  what a location's discs are made for and what to do when the disc
  lists no backup or an older one (its test is in
  ``test_estate_card_locations_1294.py``), and START_HERE.txt no longer
  says that ALL of the discs are needed;
* the META disc's START_HERE.txt adds the two-location case to "the
  highest-numbered disc";
* the META disc's DISC_CARE.txt says "none of these discs" only when
  every media type of the archive is 100 GB media;
* the estate card's share-card heading says SOME only when a backup
  set is not split.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.cli.commands.estate import DiscLocation
from lcsas.cli.main import _estate_card_text
from lcsas.config.media import MediaType
from lcsas.config.settings import CollectionConfig, LCSASConfig
from lcsas.meta.builder import MetaVolumeBuilder
from lcsas.staging.metadata import HolographicInjector
from tests.unit.test_estate_card_locations_1294 import (
    EITHER,
    _archive,
    _block,
    _card,
)

#: The sentence that is true only while every location is complete.
ENOUGH = ("(discs with the same label hold the same data; discs with other "
          "labels may be another location's discs: they hold the same "
          "backups packed differently, and that location's discs are enough "
          "on their own for the backup sets kept there)")
#: What the card says in its place.
POINTER = ("(discs with the same label hold the same data; discs with other "
           "labels may be another location's discs: see WHERE THE DISCS ARE)")

HOME = "home shelf"


def _text(locations: tuple[DiscLocation, ...] = (), **kw: object) -> str:
    args: dict[str, object] = dict(
        owner="", description="", technical_contact="",
        repositories=["photos"], key_storage_hints="", key_split=False,
        key_threshold=2, key_shares=3, label_prefix="FAM", disc_count=3,
        card_date="2026-01-01", locations=locations)
    args.update(kw)
    card = _estate_card_text(**args)  # type: ignore[arg-type]
    assert max(len(line) for line in card.splitlines()) <= 66, card
    return card


def _flat(text: str) -> str:
    return " ".join(text.split())


def _loc(name: str, complete: bool) -> DiscLocation:
    return DiscLocation(name, 2, ("BD25",), complete=complete)


# -- the estate card ---------------------------------------------------------


def test_every_location_complete_keeps_the_sentence() -> None:
    flat = _flat(_text((_loc(HOME, True), _loc("offsite", True))))
    assert ENOUGH in flat
    assert _flat(EITHER) in flat
    assert "do not hold every backup" not in flat


def test_one_complete_location_keeps_the_sentence() -> None:
    flat = _flat(_text((_loc(HOME, True),)))
    assert ENOUGH in flat
    assert "alone are enough" not in flat
    assert "do not hold every backup" not in flat


def test_a_location_behind_is_named_with_the_discs_to_use() -> None:
    """offsite is behind: the card no longer says its discs are enough,
    names it, and says which discs to use and to start with."""
    flat = _flat(_text((_loc(HOME, True), _loc("offsite", False))))
    assert "enough on their own" not in flat
    assert "alone are enough" not in flat
    assert POINTER in flat
    assert ("The data discs at offsite do not hold every backup: use the "
            "discs at home shelf, or both locations' discs together. Start "
            "with the highest-numbered disc kept at home shelf.") in flat


def test_no_complete_location_asks_for_every_locations_discs() -> None:
    flat = _flat(_text((_loc(HOME, False), _loc("offsite", False))))
    assert "enough on their own" not in flat
    assert POINTER in flat
    assert ("No location's discs hold every backup on their own: use every "
            "location's discs together.") in flat
    assert "Start with the highest-numbered disc kept at" not in flat


def test_the_one_location_listed_is_not_complete() -> None:
    """Its discs lack packs that only a disc no location lists holds."""
    flat = _flat(_text((_loc(HOME, False),)))
    assert POINTER in flat
    assert ("The data discs at home shelf do not hold every backup: use "
            "every data disc you have.") in flat


def test_three_locations_one_behind() -> None:
    flat = _flat(_text((_loc("garage", True), _loc(HOME, True),
                        _loc("offsite", False))))
    assert POINTER in flat
    assert ("The data discs at garage and at home shelf each hold every "
            "backup set: either location's discs alone are enough.") in flat
    assert ("The data discs at offsite do not hold every backup: use the "
            "discs at garage or at home shelf, or every location's discs "
            "together. Start with the highest-numbered disc kept at garage "
            "or at home shelf.") in flat


def test_three_locations_two_behind() -> None:
    flat = _flat(_text((_loc("garage", False), _loc(HOME, True),
                        _loc("offsite", False))))
    assert "alone are enough" not in flat
    assert ("The data discs at garage and at offsite do not hold every "
            "backup: use the discs at home shelf, or every location's discs "
            "together. Start with the highest-numbered disc kept at home "
            "shelf.") in flat


def test_no_location_listed_points_at_the_blank() -> None:
    """Before the first burn, or with no catalog: the card cannot say
    that a location's discs are enough, so it points at the block the
    owner fills in."""
    card = _text(())
    assert POINTER in _flat(card)
    assert "enough on their own" not in card
    assert "WHERE THE DISCS ARE\n  ______________________________\n" in card


def test_the_card_from_the_catalog_names_the_location_behind(
    tmp_path: Path,
) -> None:
    """Through ``lcsas estate card``: offsite lacks pack 1."""
    cfg = _archive(tmp_path, [
        ("SMITH_BD25_2026_0001", "BD25", HOME, (0, 1)),
        ("SMITH_MDISC25_2026_0002", "MDISC25", "offsite", (0,)),
    ])
    card = _card(cfg, tmp_path)
    assert POINTER in _flat(card)
    assert _block(card).endswith(
        "  The data discs at offsite do not hold every backup: use the\n"
        "  discs at home shelf, or both locations' discs together.  Start\n"
        "  with the highest-numbered disc kept at home shelf.")


def test_the_card_from_the_catalog_with_both_complete(tmp_path: Path) -> None:
    cfg = _archive(tmp_path, [
        ("SMITH_BD25_2026_0001", "BD25", HOME, (0, 1)),
        ("SMITH_MDISC25_2026_0002", "MDISC25", "offsite", (0, 1)),
    ])
    card = _card(cfg, tmp_path)
    assert ENOUGH in _flat(card)
    assert _block(card).endswith(EITHER.rstrip("\n"))


@pytest.mark.parametrize(("unsplit", "heading"), [
    ((), "EVERY PASSWORD IS SPLIT INTO SHARE CARDS"),
    (("videos",), "SOME PASSWORDS ARE SPLIT INTO SHARE CARDS"),
])
def test_the_share_card_heading_says_some_only_when_a_set_is_not_split(
    unsplit: tuple[str, ...], heading: str,
) -> None:
    card = _text(repositories=["documents", "photos", *unsplit],
                 split_repos={"documents": (2, 3), "photos": (2, 3)},
                 unsplit_repos=unsplit)
    assert f"\n{heading}\n" in card
    other = ({"EVERY PASSWORD IS SPLIT INTO SHARE CARDS",
              "SOME PASSWORDS ARE SPLIT INTO SHARE CARDS"} - {heading}).pop()
    assert other not in card


# -- the data disc's START_HERE.txt -----------------------------------------


def test_start_here_asks_for_one_locations_discs(tmp_path: Path) -> None:
    """It said "You need ALL of the discs", beside VOLUME_INFO.txt's
    sentence that one location's discs are made to be enough."""
    root = tmp_path / "disc"
    root.mkdir()
    HolographicInjector(root).write_start_here(LCSASConfig(
        mirror_base_path=tmp_path / "mirror", staging_path=root,
        db_path=tmp_path / "db.db"))
    text = (root / "START_HERE.txt").read_text(encoding="utf-8")
    flat = _flat(text)
    assert "You need ALL of the discs" not in flat
    assert ("2. You need all the data discs kept at one location (or at "
            "least the ones containing the files you want). VOLUME_INFO.txt "
            "on this disc says more about locations. If a disc is missing, "
            "the restore can skip it: see A DISC IS MISSING in RESTORE.txt "
            "on the META disc.") in flat


def test_restore_instructions_point_at_volume_info(tmp_path: Path) -> None:
    """The by-hand steps start from the newest data disc too: with discs
    from two locations they point at VOLUME_INFO.txt, which says what to
    do when that disc is behind."""
    root = tmp_path / "disc"
    root.mkdir()
    HolographicInjector(root).write_restore_instructions()
    flat = _flat((root / "RESTORE_INSTRUCTIONS.txt").read_text(
        encoding="utf-8"))
    assert flat.count("(With discs from two locations, read VOLUME_INFO.txt "
                      "on this disc first.)") == 2


# -- the META disc's START_HERE.txt -----------------------------------------


def test_meta_start_here_has_the_two_location_case(tmp_path: Path) -> None:
    text = MetaVolumeBuilder(tmp_path / "meta")._render_meta_start_here(None)
    flat = _flat(text)
    assert ("1. Your NEWEST data disc: take this disc out and put that one "
            "in (the latest year in its label, then the highest number). "
            'Discs from two locations: read "WHICH DISC DO I START WITH?" '
            'in recovery/docs/RESTORE.txt first (on Windows, "THE NEWEST '
            'DATA DISC FIRST" in recovery/docs/RESTORE_WINDOWS.txt).') in flat
    # The page cannot tell the heir which disc lists the newer backup:
    # it sends them to the section that says how to find out.
    assert "use the one with the newer backup" not in flat
    # "It knows the newest backups." had no condition.
    assert "It knows the newest backups." not in flat
    assert ("It knows the newest backups, unless the discs kept at its "
            "location were behind when it was made: with discs from two "
            "locations, take the highest-numbered disc of each (see item 1 "
            "of WHAT THE RESTORE WILL ASK YOU).") in flat


# -- DISC_CARE.txt ----------------------------------------------------------

ALL_BDXL = ("THIS ARCHIVE USES 100 GB BDXL MEDIA.  The binder drive MUST\n"
            "  list BDXL support, or it will read none of these discs.\n")
SOME_BDXL = ("SOME DISCS OF THIS ARCHIVE ARE 100 GB BDXL DISCS.  A drive\n"
             "  without BDXL support cannot read those, and reads the "
             "others.\n"
             "  The binder drive should list BDXL support.\n")
THIS_DISC = ("THIS ARCHIVE USES 100 GB BDXL MEDIA.  The binder drive MUST\n"
             "  list BDXL support, or it will not read this disc.\n")


def _care(tmp_path: Path, default: MediaType,
          *offsite: MediaType, disc: MediaType | None = None) -> str:
    """DISC_CARE.txt of the META disc of an archive whose ``[defaults]``
    type is *default*, with an offsite collection that lists *offsite*
    (none: no collection); with *disc*, of a data disc of that type."""
    collections = {}
    if offsite:
        collections["offsite"] = CollectionConfig(
            name="offsite", location="offsite", repos=("photos",),
            media_types=offsite)
    config = LCSASConfig(
        mirror_base_path=tmp_path / "mirror", staging_path=tmp_path / "s",
        db_path=tmp_path / "catalog.db", default_media_type=default,
        collections=collections)
    root = tmp_path / "disc"
    root.mkdir()
    injector = HolographicInjector(root)
    if disc is None:
        injector.write_disc_care(config)
    else:
        injector.write_disc_care(media_type=disc)
    return (root / "DISC_CARE.txt").read_text(encoding="utf-8")


def test_meta_disc_care_of_an_archive_all_on_100_gb_media(
    tmp_path: Path,
) -> None:
    care = _care(tmp_path, MediaType.MDISC100, MediaType.BDXL100)
    assert ALL_BDXL in care
    assert "SOME DISCS" not in care


def test_meta_disc_care_of_a_mixed_archive(tmp_path: Path) -> None:
    """One collection on 100 GB media beside a 25 GB default: a drive
    without BDXL support reads the 25 GB discs."""
    care = _care(tmp_path, MediaType.BD25, MediaType.MDISC100)
    assert SOME_BDXL in care
    assert "none of these discs" not in care
    assert "THIS ARCHIVE USES" not in care


def test_a_media_types_list_counts_as_mixed(tmp_path: Path) -> None:
    """A 100 GB default and a collection whose last disc may be a 25 GB
    one (``media_types``): mixed."""
    care = _care(tmp_path, MediaType.MDISC100,
                 MediaType.MDISC100, MediaType.MDISC25)
    assert SOME_BDXL in care
    assert "none of these discs" not in care


def test_meta_disc_care_of_an_archive_with_no_100_gb_media(
    tmp_path: Path,
) -> None:
    care = _care(tmp_path, MediaType.BD25, MediaType.MDISC50, MediaType.BD25)
    assert "THIS ARCHIVE USES" not in care
    assert "SOME DISCS" not in care
    assert "require a BDXL-capable" in care


def test_a_100_gb_data_disc_speaks_of_itself(tmp_path: Path) -> None:
    """A data disc knows its own media type only: it cannot say that a
    drive without BDXL support reads none of the archive's discs."""
    care = _care(tmp_path, MediaType.BD25, disc=MediaType.MDISC100)
    assert THIS_DISC in care
    assert "none of these discs" not in care


def test_a_25_gb_data_disc_has_no_warning(tmp_path: Path) -> None:
    care = _care(tmp_path, MediaType.MDISC100, disc=MediaType.MDISC25)
    assert "THIS ARCHIVE USES" not in care
    assert "SOME DISCS" not in care
