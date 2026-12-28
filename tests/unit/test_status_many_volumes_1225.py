"""#1225: ``lcsas status`` of an archive with many volumes.

It printed one line for every volume on every run: 500 lines at the size
LCSAS is made for, with the warnings below them.  Up to 30 volumes it
still does.  With more it prints the counts, and a line only for a volume
that needs something; ``--volumes`` lists them all.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.locations import create_location
from lcsas.db.packs import register_pack
from lcsas.db.repos import register_repo, set_repo_status
from lcsas.db.schema import create_all
from lcsas.db.volume_copies import add_volume_copy, deprecate_copy
from lcsas.db.volume_events import add_event
from lcsas.db.volume_packs import bulk_link_packs
from lcsas.db.volumes import create_volume


def _archive(tmp_path: Path, good: int) -> Path:
    """*good* verified volumes with a disc, the first ten at Bank_Box."""
    db = tmp_path / "catalog.db"
    conn = get_connection(db)
    create_all(conn)
    for place in ("Bank_Box", "Home_Shelf"):
        create_location(conn, place)
    for i in range(good):
        _volume(conn, f"GOOD_{i:03d}", "VERIFIED",
                "Bank_Box" if i < 10 else "Home_Shelf")
    conn.commit()
    conn.close()
    return db


def _volume(conn, label: str, status: str, place: str | None) -> int:
    vol = create_volume(conn, label, f"u-{label}", "BD25", 25_000_000_000,
                        "Home_Shelf", status)
    if place is not None:
        add_volume_copy(conn, vol.volume_id, place,
                        burn_date="2026-12-01T10:00:00.000+00:00")
    return vol.volume_id


def _table(db: Path, capsys: pytest.CaptureFixture[str], *flags: str) -> str:
    """The text of ``status`` up to its first WARNING."""
    capsys.readouterr()
    assert main(["--catalog", str(db), "status", *flags]) == 0
    return capsys.readouterr().out.split("WARNING")[0]


def test_thirty_volumes_have_a_line_each(tmp_path, capsys) -> None:
    db = _archive(tmp_path, 30)
    out = _table(db, capsys)
    assert "Volumes: 30 total" in out
    assert out.count("GOOD_") == 30
    assert "By status" not in out


def test_more_print_counts_and_what_needs_something(tmp_path, capsys) -> None:
    db = _archive(tmp_path, 31)
    conn = get_connection(db)
    _volume(conn, "ONLY_BURNED", "BURNED", "Home_Shelf")
    _volume(conn, "NO_DISC", "VERIFIED", None)
    _volume(conn, "DONE_WITH", "DEPRECATED", None)
    failed = _volume(conn, "FAILED_CHECK", "VERIFIED", "Bank_Box")
    add_event(conn, failed, "VERIFY_FAIL", "Bank_Box", "read error")
    conn.commit()
    conn.close()

    out = _table(db, capsys)
    assert "Volumes: 35 total" in out
    assert "  By status: 1 BURNED, 1 DEPRECATED, 33 VERIFIED\n" in out
    assert "  Discs in service: 11 at Bank_Box, 22 at Home_Shelf\n" in out
    assert "GOOD_" not in out
    assert "  Volumes that need something (3):\n" in out
    for label in ("ONLY_BURNED", "NO_DISC", "FAILED_CHECK"):
        assert f"  {label} " in out
    # Its packs are on newer volumes: counted, and nothing to do.
    assert "DONE_WITH" not in out
    assert (f"  To list every volume: lcsas --catalog {db} status --volumes\n"
            ) in out


def test_thirty_one_good_volumes_name_none(tmp_path, capsys) -> None:
    out = _table(_archive(tmp_path, 31), capsys)
    assert "31 VERIFIED" in out
    assert "need something" not in out
    assert "GOOD_" not in out


def test_volumes_lists_them_all(tmp_path, capsys) -> None:
    out = _table(_archive(tmp_path, 31), capsys, "--volumes")
    assert out.count("GOOD_") == 31
    assert "By status" not in out


def test_the_json_document_lists_them_all(tmp_path, capsys) -> None:
    db = _archive(tmp_path, 31)
    capsys.readouterr()
    assert main(["--catalog", str(db), "status", "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)["volumes"]) == 31


@pytest.mark.parametrize("ended_by", ["burned again", "pruned", "retired"])
def test_a_lost_volume_is_listed_until_its_packs_are_burned_again(
    tmp_path, capsys, ended_by,
) -> None:
    """It stays LOST for good, so a line for each replaced disc would
    stay for good too."""
    db = _archive(tmp_path, 31)
    conn = get_connection(db)
    register_repo(conn, "fam", "Family", str(tmp_path / "mirror"))
    pack = register_pack(conn, sha256="a" * 64, size_bytes=64, repo_id="fam")
    lost = _volume(conn, "LOST_ONE", "VERIFIED", "Bank_Box")
    bulk_link_packs(conn, lost, [pack.pack_id])
    # A disc of another volume at another place is no replacement.
    home = _volume(conn, "AT_HOME", "VERIFIED", "Home_Shelf")
    bulk_link_packs(conn, home, [pack.pack_id])
    assert deprecate_copy(conn, lost, "Bank_Box")
    conn.commit()

    out = _table(db, capsys)
    assert "1 LOST" in out
    assert "  Volumes that need something (1):\n  LOST_ONE " in out

    if ended_by == "burned again":
        new = _volume(conn, "NEW_ONE", "VERIFIED", "Bank_Box")
        bulk_link_packs(conn, new, [pack.pack_id])
    elif ended_by == "pruned":
        conn.execute("UPDATE packs SET is_pruned = 1")
    else:
        set_repo_status(conn, "fam", "retired")
    conn.commit()
    conn.close()

    out = _table(db, capsys)
    assert "1 LOST" in out
    assert "LOST_ONE" not in out
    assert "need something" not in out
