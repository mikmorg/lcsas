"""``lcsas status`` names packs whose every disc is at one location.

Since #1322 the last disc of a stage is filled with extra copies of packs
its location already has.  A pack then has two discs at home and none
offsite, and "exist on only one disc" no longer counted it, though one
fire takes both.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.config.restage import use_collections
from lcsas.db.connection import get_connection
from lcsas.db.queries import get_one_location_packs
from tests.unit.test_collections import _BANK, _setup
from tests.unit.test_retired_gap_1318 import _retire_work, _volume

_PLACES = ("Bank_Box", "Home_Shelf")
_HOME = """
    [collections.home]
    location = "Home_Shelf"
    media_type = "TEST_TINY"
    repos = ["fam", "work"]
    """
_LINE = "have two or more discs, but all at one location"


@pytest.fixture(autouse=True)
def _none_after():
    yield
    use_collections(None)


def _status(cfg: Path, capsys: pytest.CaptureFixture[str]) -> str:
    capsys.readouterr()
    assert main(["--config", str(cfg), "status"]) == 0
    return " ".join(capsys.readouterr().err.split())


def _found(db: Path) -> list[str]:
    conn = get_connection(db)
    try:
        return sorted(p.repo_id for p in get_one_location_packs(conn))
    finally:
        conn.close()


def test_two_discs_at_home_and_none_at_the_bank(tmp_path, capsys) -> None:
    """'fam' belongs at both places and is named; 'work' is kept at home
    only on purpose and is not."""
    cfg, db = _setup(tmp_path, _BANK + _HOME, locations=_PLACES)
    for n in (1, 2):
        _volume(db, f"T_HOME_000{n}", "Home_Shelf", ("fam", "work"), n)
    assert _found(db) == ["fam", "fam", "work"]
    said = _status(cfg, capsys)
    assert f"WARNING: 2 pack(s) (128 bytes) {_LINE}" in said
    assert "exist on only one disc" not in said

    _volume(db, "T_BANK_0003", "Bank_Box", ("fam",), 3)
    assert _found(db) == ["work"]
    assert _LINE not in _status(cfg, capsys)


def test_one_disc_is_left_to_the_other_warning(tmp_path, capsys) -> None:
    cfg, db = _setup(tmp_path, _BANK + _HOME, locations=_PLACES)
    _volume(db, "T_HOME_0001", "Home_Shelf", ("fam", "work"), 1)
    said = _status(cfg, capsys)
    assert _LINE not in said
    assert "exist on only one disc" in said


def test_without_collections_only_with_discs_at_two_places(
        tmp_path, capsys) -> None:
    cfg, db = _setup(tmp_path, locations=_PLACES)
    for n in (1, 2):
        _volume(db, f"T_HOME_000{n}", "Home_Shelf", ("fam", "work"), n)
    assert _LINE not in _status(cfg, capsys)
    _volume(db, "T_BANK_0003", "Bank_Box", ("work",), 3)
    assert f"WARNING: 2 pack(s) (128 bytes) {_LINE}" in _status(cfg, capsys)


def test_a_retired_repository_is_left_out(tmp_path) -> None:
    cfg, db = _setup(tmp_path, _BANK, locations=_PLACES)
    for n in (1, 2):
        _volume(db, f"T_HOME_000{n}", "Home_Shelf", ("fam", "work"), n)
    _retire_work(cfg, db)
    assert _found(db) == ["fam", "fam"]


def test_a_volume_with_no_disc_record_is_at_no_known_place(tmp_path) -> None:
    _cfg, db = _setup(tmp_path, locations=_PLACES)
    for n in (1, 2, 3):
        _volume(db, f"T_HOME_000{n}", "Home_Shelf", ("fam",), n)
    conn = get_connection(db)
    try:
        conn.execute("DELETE FROM volume_copies WHERE volume_id = "
                     "(SELECT volume_id FROM volumes "
                     "WHERE label = 'T_HOME_0003')")
        conn.commit()
    finally:
        conn.close()
    assert _found(db) == []
