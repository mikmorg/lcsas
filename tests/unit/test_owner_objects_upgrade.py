"""#1334, c: what an owner added to the catalog with sqlite3 survives the
upgrade.

The v13 step builds nine tables again.  A view on one of them stopped the
upgrade with SQLite's own words, on every try, and an index or a trigger of
the owner's went with its table and nothing said so.
"""

from __future__ import annotations

import gzip
import sqlite3
from pathlib import Path

import pytest

from lcsas.db import migrate_v13
from lcsas.db.rebuild import rebuild_catalog
from lcsas.db.schema import CURRENT_SCHEMA_VERSION, migrate
from tests.unit.older_catalog import FIXTURES

VIEW = "CREATE VIEW big AS SELECT * FROM packs WHERE size_bytes > 1"
VIEW_ON_VIEW = "CREATE VIEW big_too AS SELECT sha256 FROM big"
INDEX = "CREATE INDEX mine ON packs (created_at)"
KEPT_INDEX = "CREATE INDEX mine_too ON volumes (created_at)"
LOG = "CREATE TABLE my_log (what TEXT)"
TRIGGER = ("CREATE TRIGGER seen AFTER UPDATE ON packs "
           "BEGIN INSERT INTO my_log VALUES ('pack'); END")
DISC_TRIGGER = ("CREATE TRIGGER seen_disc AFTER UPDATE ON volume_copies "
                "BEGIN INSERT INTO my_log VALUES (OLD.location); END")
VIEW_TRIGGER = ("CREATE TRIGGER into_view INSTEAD OF INSERT ON big "
                "BEGIN INSERT INTO my_log VALUES (NEW.sha256); END")
VIA_VIEW = ("CREATE TRIGGER a_via_view AFTER DELETE ON packs BEGIN "
            "INSERT INTO big (sha256) VALUES (OLD.sha256); END")
FITS = (VIEW_ON_VIEW, VIEW, INDEX, KEPT_INDEX, LOG, VIA_VIEW, VIEW_TRIGGER,
        TRIGGER, DISC_TRIGGER)

# The ISO hash moved from the disc's row to the volume's in v13.
OLD_VIEW = "CREATE VIEW hashes AS SELECT iso_sha256 FROM volume_copies"
OLD_INDEX = "CREATE INDEX by_hash ON volume_copies (iso_sha256)"
OLD_TRIGGER = ("CREATE TRIGGER old_hash AFTER INSERT ON volume_copies "
               "BEGIN INSERT INTO my_log VALUES (NEW.iso_sha256); END")


def _catalog(version: int, at: Path, *added: str) -> sqlite3.Connection:
    at.write_bytes(gzip.decompress(
        (FIXTURES / f"schema-v{version}" / "catalog.db.gz").read_bytes()))
    conn = sqlite3.connect(at)
    for sql in added:
        conn.execute(sql)
    conn.commit()
    return conn


def _made(conn: sqlite3.Connection) -> set[str]:
    return {str(r[0]) for r in conn.execute(
        "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL")}


@pytest.mark.parametrize("version", [10, 12])
def test_what_the_owner_added_is_there_after_the_upgrade(
    version: int, tmp_path: Path,
) -> None:
    conn = _catalog(version, tmp_path / "catalog.db", *FITS)
    said: list[str] = []
    assert migrate(conn, said.append) == CURRENT_SCHEMA_VERSION
    assert said == []
    assert set(FITS) <= _made(conn)
    # The step's own changes set none of the triggers off.
    assert conn.execute("SELECT COUNT(*) FROM my_log").fetchone()[0] == 0
    packs = conn.execute("SELECT COUNT(*) FROM packs").fetchone()[0]
    assert packs > 0
    conn.execute("UPDATE packs SET size_bytes = 2")
    assert conn.execute("SELECT COUNT(*) FROM big_too").fetchone()[0] == packs
    assert conn.execute(
        "SELECT COUNT(*) FROM my_log").fetchone()[0] == packs
    conn.close()


@pytest.mark.parametrize("version", [10, 12])
def test_what_no_longer_fits_is_said_with_its_statement(
    version: int, tmp_path: Path,
) -> None:
    """A view that cannot be read stops nothing and stays.  A trigger that
    cannot run would stop every record of a disc: it is left out."""
    conn = _catalog(version, tmp_path / "catalog.db", LOG, DISC_TRIGGER,
                    OLD_VIEW, OLD_INDEX, OLD_TRIGGER)
    said: list[str] = []
    assert migrate(conn, said.append) == CURRENT_SCHEMA_VERSION
    made = _made(conn)
    assert {LOG, DISC_TRIGGER, OLD_VIEW} <= made
    assert not {OLD_INDEX, OLD_TRIGGER} & made
    assert len(said) == 3
    for start, sql in (("The index by_hash", OLD_INDEX),
                       ("The trigger old_hash", OLD_TRIGGER),
                       ("The view hashes", OLD_VIEW)):
        [line] = [s for s in said if s.startswith(start)]
        assert "LCSAS did not make" in line and line.endswith(sql)
    conn.execute(
        "INSERT INTO volume_copies (volume_id, location, burn_date) "
        "SELECT volume_id, location, burn_date FROM volume_copies LIMIT 1")
    conn.close()


def test_an_index_an_older_lcsas_made_goes_without_a_word(
    tmp_path: Path,
) -> None:
    conn = _catalog(12, tmp_path / "catalog.db",
                    "CREATE INDEX idx_packs_sha256 ON packs (sha256)")
    said: list[str] = []
    migrate(conn, said.append)
    assert said == []
    assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = "
                        "'idx_packs_sha256'").fetchone() is None
    conn.close()


def test_a_failed_upgrade_leaves_what_the_owner_added(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _catalog(12, tmp_path / "catalog.db", *FITS)
    before = list(conn.iterdump())

    def full(*_: object) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(migrate_v13, "_build_again", full)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
        migrate(conn)
    assert list(conn.iterdump()) == before
    conn.close()


def test_a_rebuild_reads_a_disc_with_such_objects(tmp_path: Path) -> None:
    """They are the owner's, not the archive's: none is merged or said."""
    disc = tmp_path / "disc"
    disc.mkdir()
    _catalog(12, disc / "catalog.db", *FITS, OLD_VIEW, OLD_INDEX,
             OLD_TRIGGER).close()
    out = tmp_path / "out.db"
    result = rebuild_catalog([disc], out)
    assert result.errors == []
    assert not [w for w in result.warnings if "LCSAS did not make" in w]
    conn = sqlite3.connect(out)
    assert not _made(conn) & {*FITS, OLD_VIEW}
    conn.close()
