"""#1294: the estate card says where the discs are.

The card described one set of discs: ``Data discs: N`` counted every
location's discs together, named no location or media type, and said
"(discs with the same label hold the same data)", as if different labels
meant different data.  Label numbers run across the whole archive, so
an heir holding one location's discs sees a count that does not match
and gaps in the numbers, and may think discs are lost.

Decided fix (owner, 2026-12-21):

1. a WHERE THE DISCS ARE block: one line per location that keeps an
   in-service data disc, with its name, the media types there, the drive
   they need (BDXL for 100 GB media) and how many discs are kept there;
   when more than one location holds every backup set, a line saying
   either location's discs alone are enough;
2. a line saying each backup set has its own password, whenever the
   archive has more than one backup set;
3. the same-label sentence also says that discs with other labels may be
   another location's discs, which hold the same backups packed
   differently.

#1313 changed two things here: the card says that a location's discs
are enough on their own only while every location listed holds every
backup set, and names each location that does not; and a location that
falls behind, or catches up, makes the printed card out of date (up to
rc16 a location the card had called complete counted as complete
still).  The tests of the new sentences are in
``test_behind_location_text_1313.py``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.cli.main import _estate_card_text, main
from lcsas.db.connection import get_connection
from lcsas.db.locations import create_location
from lcsas.db.packs import register_pack
from lcsas.db.repos import register_repo
from lcsas.db.schema import ensure_schema
from lcsas.db.volume_copies import add_volume_copy, destroy_copy
from lcsas.db.volume_packs import bulk_link_packs
from lcsas.db.volumes import create_volume
from tests.unit.test_recovery_card import _write_config

PER_SET = ("  Each backup set has its own password: one password card for "
           "each\n  backup set.\n")
# A split set adds its share cards; an archive with none split names none.
PER_SET_SPLIT = ("  Each backup set has its own password: one password card "
                 "for each\n  backup set, or its share cards if it is "
                 "split.\n")
EITHER = ("  The data discs at home shelf and at offsite each hold every\n"
          "  backup set: either location's discs alone are enough.\n")


def _archive(
    tmp_path: Path,
    discs: list[tuple[str, str, str, tuple[int, ...]]],
    *,
    packs: int = 2,
    repos: tuple[str, ...] = ("alpha",),
    locations: tuple[str, ...] = ("home shelf", "offsite"),
    split: bool = False,
) -> Path:
    """A config and a catalog: *packs* packs of the first repository and,
    for each (label, media type, location, pack numbers) of *discs*, a
    VERIFIED volume holding those packs with one disc at the location.
    *split* splits every set's password 2-of-5 with ``password split``:
    the card follows the catalog's record, not lcsas.toml alone."""
    cfg = _write_config(tmp_path, split=split, repos=repos)
    conn = get_connection(tmp_path / "catalog.db")
    ensure_schema(conn)
    for loc in locations:
        create_location(conn, loc)
    for name in repos:
        register_repo(conn, f"repo-{name}", name,
                      str(tmp_path / f"mirror-{name}"))
    pack_ids = [register_pack(conn, sha256=f"{i:064x}", size_bytes=64,
                              repo_id=f"repo-{repos[0]}").pack_id
                for i in range(packs)]
    for n, (label, media, location, held) in enumerate(discs):
        vol = create_volume(conn, label, f"uuid-{n}", media, 25_000_000_000,
                            status="VERIFIED")
        bulk_link_packs(conn, vol.volume_id, [pack_ids[i] for i in held],
                        commit=False)
        add_volume_copy(conn, vol.volume_id, location)
    conn.commit()
    conn.close()
    for name in repos if split else ():
        assert main(["--config", str(cfg), "password", "split", "--repo",
                     name, "--output", str(tmp_path / f"cards-{name}"),
                     "--allow-unchecked-password"]) == 0
    return cfg


def _card(cfg: Path, tmp_path: Path) -> str:
    out = tmp_path / "card.txt"
    assert main(["--config", str(cfg), "estate", "card", "--output",
                 str(out)]) == 0
    return out.read_text(encoding="utf-8")


def _block(card: str) -> str:
    """The WHERE THE DISCS ARE block, up to the next heading."""
    start = card.index("WHERE THE DISCS ARE\n")
    return card[start:card.index("\n\nWHERE THE PASSWORD IS KEPT")]


def test_each_location_with_its_count_media_and_drive(tmp_path: Path) -> None:
    cfg = _archive(tmp_path, [
        ("SMITH_BD25_2026_0001", "BD25", "home shelf", (0,)),
        ("SMITH_BD25_2026_0002", "BD25", "home shelf", (1,)),
        ("SMITH_MDISC100_2026_0003", "MDISC100", "offsite", (0, 1)),
    ])
    card = _card(cfg, tmp_path)
    assert _block(card) == (
        "WHERE THE DISCS ARE\n"
        "  home shelf: 2 data discs\n"
        "    BD25 (25.0 GB BD-R); needs a Blu-ray drive\n"
        "  offsite: 1 data disc\n"
        "    MDISC100 (100.1 GB M-DISC XL); needs a BDXL drive\n"
        + EITHER.rstrip("\n")
    )
    assert "  Data discs  : 3, labeled SMITH_*\n" in card
    assert max(len(line) for line in card.splitlines()) <= 66


def test_a_location_holding_only_part_is_not_called_enough(
    tmp_path: Path,
) -> None:
    """offsite lacks pack 1: no line says its discs alone are enough."""
    cfg = _archive(tmp_path, [
        ("SMITH_BD25_2026_0001", "BD25", "home shelf", (0, 1)),
        ("SMITH_BD25_2026_0002", "BD25", "offsite", (0,)),
    ])
    card = _card(cfg, tmp_path)
    block = _block(card)
    assert "  offsite: 1 data disc\n" in block
    assert "alone are enough" not in block
    # #1313: nor does the same-label sentence.
    assert "enough on their own" not in card


def test_a_location_with_no_disc_in_service_is_left_out(
    tmp_path: Path,
) -> None:
    cfg = _archive(tmp_path, [
        ("SMITH_BD25_2026_0001", "BD25", "home shelf", (0, 1)),
        ("SMITH_BD25_2026_0002", "BD25", "offsite", (0, 1)),
    ], locations=("home shelf", "offsite", "garage"))
    conn = get_connection(tmp_path / "catalog.db")
    vol = conn.execute("SELECT volume_id FROM volumes WHERE label = ?",
                       ("SMITH_BD25_2026_0002",)).fetchone()[0]
    destroy_copy(conn, vol, "offsite")
    conn.commit()
    conn.close()
    block = _block(_card(cfg, tmp_path))
    assert "home shelf" in block
    assert "offsite" not in block
    assert "garage" not in block


def test_mixed_media_at_one_location_needs_the_bdxl_drive(
    tmp_path: Path,
) -> None:
    cfg = _archive(tmp_path, [
        ("SMITH_BD25_2026_0001", "BD25", "home shelf", (0,)),
        ("SMITH_BDXL100_2026_0002", "BDXL100", "home shelf", (1,)),
    ])
    block = _block(_card(cfg, tmp_path))
    assert ("    BD25 (25.0 GB BD-R), BDXL100 (100.1 GB BD-R XL); needs a "
            "BDXL\n    drive") in block


def test_before_the_first_burn_the_block_is_a_fill_in_blank(
    tmp_path: Path,
) -> None:
    cfg = _archive(tmp_path, [])
    assert _block(_card(cfg, tmp_path)) == (
        "WHERE THE DISCS ARE\n  ______________________________")


@pytest.mark.parametrize(("repos", "split", "line"), [
    (("alpha",), False, None), (("alpha",), True, None),
    (("alpha", "beta"), False, PER_SET),
    (("alpha", "beta"), True, PER_SET_SPLIT)])
def test_one_password_per_backup_set(
    tmp_path: Path, repos: tuple[str, ...], split: bool, line: str | None,
) -> None:
    cfg = _archive(tmp_path, [], repos=repos, split=split)
    card = _card(cfg, tmp_path)
    assert "own password" in card if line else "own password" not in card
    # Under its heading, before the owner's hint.
    if line:
        assert ("WHERE THE PASSWORD IS KEPT\n" + line
                + "  Safe deposit box #1234; home safe\n") in card
    if not split:
        assert "share card" not in card.lower()


def test_the_same_label_sentence_speaks_of_other_locations() -> None:
    """While every location listed holds every backup set (#1313)."""
    from lcsas.cli.commands.estate import DiscLocation

    card = _estate_card_text(
        owner="", description="", technical_contact="",
        repositories=["photos"], key_storage_hints="", key_split=False,
        key_threshold=2, key_shares=3, label_prefix="FAM", disc_count=None,
        card_date="2026-01-01",
        locations=(DiscLocation("home shelf", 2, ("BD25",), complete=True),))
    flat = " ".join(card.split())
    assert ("(discs with the same label hold the same data; discs with "
            "other labels may be another location's discs: they hold the "
            "same backups packed differently, and that location's discs are "
            "enough on their own for the backup sets kept there)") in flat


def test_the_disc_page_says_it_too() -> None:
    """VOLUME_INFO.txt, on every data disc.  #1313: a disc cannot know
    whether its location's discs are complete later, so it says what
    they are made for, and what to do when they are behind."""
    from lcsas.db.models import Volume
    from lcsas.staging.metadata import render_volume_info_txt

    text = render_volume_info_txt(Volume(
        volume_id=1, label="FAM_BD25_2026_0001", uuid="u", media_type="BD25",
        capacity_bytes=1, used_bytes=0, location="home shelf",
        status="STAGING", created_at="2026-01-01T00:00:00+00:00",
        closed_at=None, verified_at=None))
    flat = " ".join(text.split())
    assert ("so any one of them will do. Discs with other labels may be "
            "another location's discs. Each location's discs are made to "
            "hold the same backups, packed differently, and to be enough on "
            "their own for the backup sets kept there. A location's discs "
            "can be behind for a time: if the disc you start with lists no "
            "backup of your backup set, or an older backup than you expect, "
            "start again with the highest-numbered disc kept at another "
            "location, or a lower-numbered disc kept at the same location. "
            "Labels are numbered in order.") in flat
    assert "that location's discs are enough on their own" not in flat
    assert max(len(line) for line in text.splitlines()) <= 72


def test_counts_do_not_date_the_card(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """#1044: another burn at a location already on the card does not
    make ``status`` call the printed card out of date while every
    location stays as the card says; discs at a new location do.
    #1313: a burn that leaves a location behind the other does."""
    cfg = _archive(tmp_path, [
        ("SMITH_BD25_2026_0001", "BD25", "home shelf", (0, 1)),
        ("SMITH_BD25_2026_0002", "BD25", "offsite", (0, 1)),
    ], locations=("home shelf", "offsite", "garage"))
    assert EITHER in _card(cfg, tmp_path)

    def status() -> str:
        capsys.readouterr()
        assert main(["--config", str(cfg), "status"]) == 0
        got = capsys.readouterr()
        return got.out + got.err

    assert "estate card" not in status()
    # Another volume at home with a pack both locations hold already:
    # a count goes up, and nothing the card says changes.
    _burn(tmp_path, "SMITH_BD25_2026_0003", "home shelf",
          _pack_ids(tmp_path)[:1])
    assert "estate card" not in status()

    # A new pack burned at home only: offsite no longer holds every
    # backup, and the card says its discs alone are enough.
    conn = get_connection(tmp_path / "catalog.db")
    pack = register_pack(conn, sha256="f" * 64, size_bytes=64,
                         repo_id="repo-alpha")
    vol = create_volume(conn, "SMITH_BD25_2026_0004", "uuid-4", "BD25",
                        25_000_000_000, status="VERIFIED")
    bulk_link_packs(conn, vol.volume_id, [pack.pack_id], commit=False)
    add_volume_copy(conn, vol.volume_id, "home shelf")
    conn.commit()
    conn.close()
    assert "is out of date" in status()
    # offsite catches up: the locations are as the card says again.
    conn = get_connection(tmp_path / "catalog.db")
    add_volume_copy(conn, vol.volume_id, "offsite")
    conn.commit()
    conn.close()
    assert "estate card" not in status()

    conn = get_connection(tmp_path / "catalog.db")
    add_volume_copy(conn, vol.volume_id, "garage")
    conn.commit()
    conn.close()
    assert "is out of date" in status()


def _status(cfg: Path, capsys: pytest.CaptureFixture[str]) -> str:
    capsys.readouterr()
    assert main(["--config", str(cfg), "status"]) == 0
    got = capsys.readouterr()
    return got.out + got.err


def _burn(tmp_path: Path, label: str, location: str, packs: list[int]) -> None:
    """A VERIFIED volume at *location* holding the packs with those ids."""
    conn = get_connection(tmp_path / "catalog.db")
    n = conn.execute("SELECT COUNT(*) FROM volumes").fetchone()[0]
    vol = create_volume(conn, label, f"uuid-{n}", "BD25", 25_000_000_000,
                        status="VERIFIED")
    bulk_link_packs(conn, vol.volume_id, packs, commit=False)
    add_volume_copy(conn, vol.volume_id, location)
    conn.commit()
    conn.close()


def _pack_ids(tmp_path: Path) -> list[int]:
    conn = get_connection(tmp_path / "catalog.db")
    ids = [int(r[0]) for r in conn.execute(
        "SELECT pack_id FROM packs ORDER BY pack_id").fetchall()]
    conn.close()
    return ids


def test_a_location_that_catches_up_dates_a_card_without_the_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Review of #1294: the card is printed while offsite is still behind,
    so it has no "either ... alone are enough" line.  When offsite catches
    up, ``status`` must say the card is out of date, or the line never
    reaches a printed card.  #1313: once reprinted, a later burn at home
    that leaves offsite behind again dates it too: the card says that
    either location's discs alone are enough, and that is no longer so."""
    cfg = _archive(tmp_path, [
        ("SMITH_BD25_2026_0001", "BD25", "home shelf", (0, 1)),
        ("SMITH_BD25_2026_0002", "BD25", "offsite", (0,)),
    ])
    assert "alone are enough" not in _card(cfg, tmp_path)
    assert "estate card" not in _status(cfg, capsys)

    # offsite catches up: both locations now hold every pack.
    _burn(tmp_path, "SMITH_BD25_2026_0003", "offsite",
          [_pack_ids(tmp_path)[1]])
    assert "is out of date" in _status(cfg, capsys)

    assert EITHER in _card(cfg, tmp_path)
    assert "estate card" not in _status(cfg, capsys)

    # home burns a new pack first: offsite is behind again, for a while.
    conn = get_connection(tmp_path / "catalog.db")
    pack = register_pack(conn, sha256="e" * 64, size_bytes=64,
                         repo_id="repo-alpha")
    conn.commit()
    conn.close()
    _burn(tmp_path, "SMITH_BD25_2026_0004", "home shelf", [pack.pack_id])
    assert "is out of date" in _status(cfg, capsys)
    # The card printed now names offsite; printing it settles status.
    assert "The data discs at offsite do not hold every" in _card(
        cfg, tmp_path)
    assert "estate card" not in _status(cfg, capsys)


def test_a_record_from_before_the_review_still_matches(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """A record with no ``complete`` key, of a card with no "either" line,
    matches while the locations stay as that card says.  #1313: a
    ``complete`` key (rc16 wrote one) is read without it."""
    import json

    from lcsas.cli.commands.estate import card_record_path

    cfg = _archive(tmp_path, [
        ("SMITH_BD25_2026_0001", "BD25", "home shelf", (0, 1)),
        ("SMITH_BD25_2026_0002", "BD25", "offsite", (0,)),
    ])
    _card(cfg, tmp_path)
    path = card_record_path(tmp_path / "catalog.db")
    record = json.loads(path.read_text(encoding="utf-8"))
    assert "complete" not in record
    assert "estate card" not in _status(cfg, capsys)
    record["complete"] = ["home shelf", "offsite"]
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    assert "estate card" not in _status(cfg, capsys)
    # offsite counted as complete under rc16's rule would make the card
    # differ from this record: it is counted as it is.
    _burn(tmp_path, "SMITH_BD25_2026_0003", "offsite",
          [_pack_ids(tmp_path)[1]])
    assert "is out of date" in _status(cfg, capsys)
