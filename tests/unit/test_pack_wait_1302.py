"""#1302: how long a pack may wait for a disc at a location.

``status`` and ``scan`` showed how old the oldest pack is that a location
lacks, and said nothing about it whatever the age; a stage that held its
last volume back always offered to wait for more data.  Past 180 days all
three say to stage it now.  A warning, never a refusal.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lcsas.burn.orchestrator import _tail_left_out_text
from lcsas.cli.main import main
from lcsas.config.restage import use_collections
from lcsas.constants import PACK_WAIT_DAYS
from lcsas.db.connection import get_connection
from lcsas.utils.timestamps import days_since_oldest
from tests.unit.test_collections import _BANK, _setup, _stage, _volumes
from tests.unit.unverified_stage import with_password_files

_FILL = _BANK + "min_fill_pct = 50\n"


@pytest.fixture(autouse=True)
def _none_after():
    yield
    use_collections(None)


def _recorded(db: Path, days: int) -> None:
    """One pack of 'fam' was recorded *days* ago, the others today."""
    when = (datetime.now(UTC) - timedelta(days=days, hours=1)).isoformat()
    conn = get_connection(db)
    conn.execute("UPDATE packs SET created_at = ? WHERE pack_id = "
                 "(SELECT MIN(pack_id) FROM packs WHERE repo_id = 'fam')",
                 (when,))
    conn.commit()
    conn.close()


def _run(cfg: Path, capsys: pytest.CaptureFixture[str],
         *argv: str) -> tuple[str, str]:
    """What it said on stdout and on stderr."""
    capsys.readouterr()
    assert main(["--config", str(cfg), *argv]) == 0
    got = capsys.readouterr()
    return got.out, got.err


def test_the_limit() -> None:
    assert PACK_WAIT_DAYS == 180


@pytest.mark.parametrize("command", [
    ("status",), ("scan", "--no-snapshots")])
def test_status_and_scan_warn_past_the_limit(
        tmp_path, capsys, command) -> None:
    cfg, db = _setup(tmp_path, _FILL)
    with_password_files(cfg, tmp_path)
    _recorded(db, 179)
    out, err = _run(cfg, capsys, *command)
    assert "Next: Bank_Box is behind: 2 pack(s)" in out
    assert ("Stage them with 'lcsas stage --collection bank', then burn. "
            "With its minimum fill") in out
    assert "days old" not in out + err

    _recorded(db, 181)
    out, err = _run(cfg, capsys, *command)
    assert "WARNING: Bank_Box is behind: 2 pack(s)" in err
    assert ", 181 days ago. Until they are" in err
    assert (
        "Stage them with 'lcsas stage --collection bank --partial', then "
        "burn. The oldest is more than 180 days old, so do not wait for "
        "more data: --partial stages the last disc however full it is."
    ) in err
    assert "Next: Bank_Box" not in out + err


def test_without_a_minimum_fill_no_partial_is_named(
        tmp_path, capsys) -> None:
    cfg, db = _setup(tmp_path, _BANK)
    _recorded(db, 181)
    out, err = _run(cfg, capsys, "status")
    assert "WARNING: Bank_Box is behind" in err
    assert ("Stage them with 'lcsas stage --collection bank', then burn. "
            "The oldest is more than 180 days old, so do not wait for more "
            "data: stage and burn them now.") in err
    assert "--partial" not in out + err


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_stage_that_holds_it_back_says_so(
        tmp_path, capsys, dry_run) -> None:
    cfg, db = _setup(tmp_path, _FILL)
    flags = ["--dry-run"] if dry_run else []
    _recorded(db, 179)
    capsys.readouterr()
    assert _stage(cfg, "--collection", "bank", *flags) == 0
    out = capsys.readouterr().out
    assert "Nothing staged: the only volume would hold 2 pack(s)" in out
    assert "Either wait for more data" in out

    _recorded(db, 181)
    assert _stage(cfg, "--collection", "bank", *flags) == 0
    err = capsys.readouterr().err
    # The words lcsas-stage-all looks for stay.
    assert "Nothing staged: the only volume would hold 2 pack(s)" in err
    assert (
        "the discs at Bank_Box do not restore the newest backup. Its "
        "oldest pack was recorded 181 days ago, more than the 180 days a "
        "pack should wait for a disc: do not wait for more data. Stage it "
        "now: lcsas stage --collection bank --partial"
    ) in err
    assert "Either wait" not in err
    assert _volumes(db) == []  # a warning: still held back


def test_the_message_of_a_stage_with_no_location() -> None:
    assert "days ago" not in _tail_left_out_text(None, "lcsas stage", 180)
    assert _tail_left_out_text(None, "lcsas stage --min-fill 60", 200) == (
        "Its oldest pack was recorded 200 days ago, more than the 180 days "
        "a pack should wait for a disc: do not wait for more data. Stage "
        "it now: lcsas stage --min-fill 60 --partial")


def test_days_since_oldest() -> None:
    now = datetime(2026, 12, 28, tzinfo=UTC)
    assert days_since_oldest([], now) is None
    assert days_since_oldest(["no date"], now) is None
    assert days_since_oldest(
        ["2026-12-27 00:00:00", "2026-12-18T00:00:00+00:00", ""], now) == 10
    assert days_since_oldest(["2027-02-01 00:00:00"], now) == 0
