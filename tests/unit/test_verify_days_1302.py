"""#1302: how long a disc may go unread, per location.

``status`` warned of every disc not read for 365 days, so offsite discs on
the documented three-year schedule were always listed.  A collection's
``verify_days`` sets the time for its location.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.config.restage import use_collections
from lcsas.config.settings import load_config, verify_days_at
from lcsas.db.connection import get_connection
from lcsas.db.volume_copies import add_volume_copy
from lcsas.db.volumes import create_volume
from tests.unit.test_collections import _setup

_TWO = """
    [collections.home]
    location = "Home_Shelf"
    media_type = "TEST_TINY"
    repos = ["fam", "work"]

    [collections.bank]
    location = "Bank_Box"
    media_type = "TEST_TINY"
    repos = ["fam", "work"]
    verify_days = 1095
    """


@pytest.fixture(autouse=True)
def _none_after():
    yield
    use_collections(None)


def _archive(tmp_path: Path, collections: str = _TWO) -> Path:
    """Two discs read 400 days ago, one at each place, and one at
    Bank_Box that was never read."""
    cfg, db = _setup(tmp_path, collections,
                     locations=("Bank_Box", "Home_Shelf"))
    read = (datetime.now(UTC) - timedelta(days=400)).isoformat()
    conn = get_connection(db)
    for label, place, when in (("AT_HOME", "Home_Shelf", read),
                               ("AT_BANK", "Bank_Box", read),
                               ("NEVER", "Bank_Box", None)):
        vol = create_volume(conn, label, f"u-{label}", "BD25",
                            25_000_000_000, place, "VERIFIED")
        add_volume_copy(conn, vol.volume_id, place)
        conn.execute("UPDATE volume_copies SET last_verified_at = ? "
                     "WHERE volume_id = ?", (when, vol.volume_id))
    conn.commit()
    conn.close()
    return cfg


def _stale(cfg: Path, capsys: pytest.CaptureFixture[str],
           *flags: str) -> str:
    capsys.readouterr()
    assert main(["--config", str(cfg), "status", "--stale-discs",
                 *flags]) == 0
    return capsys.readouterr().out


def test_each_location_has_its_own_time(tmp_path, capsys) -> None:
    out = _stale(_archive(tmp_path), capsys)
    assert ("2 disc(s) not verified in the last 365 days (1095 days at "
            "Bank_Box):") in out
    assert "AT_HOME" in out
    assert "AT_BANK" not in out
    assert "NEVER" in out  # whatever the time


def test_the_flag_holds_for_every_location(tmp_path, capsys) -> None:
    cfg = _archive(tmp_path)
    out = _stale(cfg, capsys, "--older-than-days", "365")
    assert "3 disc(s) not verified in the last 365 days:" in out
    assert "AT_BANK" in out
    out = _stale(cfg, capsys, "--older-than-days", "500")
    assert "1 disc(s) not verified in the last 500 days:" in out


def test_the_summary_and_the_json_count_the_same(tmp_path, capsys) -> None:
    cfg = _archive(tmp_path)
    capsys.readouterr()
    assert main(["--config", str(cfg), "status"]) == 0
    assert ("WARNING: 2 disc(s) not verified in the last 365 days (1095 "
            "days at Bank_Box) — run") in capsys.readouterr().err
    assert main(["--config", str(cfg), "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["stale_discs"] == {
        "count": 2, "older_than_days": 365,
        "older_than_days_at": {"Bank_Box": 1095, "Home_Shelf": 365}}
    assert main(["--config", str(cfg), "status", "--json",
                 "--older-than-days", "365"]) == 0
    assert json.loads(capsys.readouterr().out)["stale_discs"] == {
        "count": 3, "older_than_days": 365, "older_than_days_at": {}}


def test_without_collections_it_is_a_year(tmp_path, capsys) -> None:
    out = _stale(_archive(tmp_path, ""), capsys)
    assert "3 disc(s) not verified in the last 365 days:" in out


@pytest.mark.parametrize(("other", "days"), [
    ("verify_days = 700", 700), ("verify_days = 2000", 1095), ("", 365)])
def test_the_shorter_of_two_at_one_location_counts(
        tmp_path, other, days) -> None:
    cfg, _db = _setup(tmp_path, _TWO + f"""
    [collections.bank2]
    location = "Bank_Box"
    media_type = "TEST_TINY"
    repos = ["fam"]
    {other}
    """)
    assert verify_days_at(load_config(cfg))["Bank_Box"] == days
