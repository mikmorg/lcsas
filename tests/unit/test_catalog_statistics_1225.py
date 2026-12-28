"""#1225 (g-scale-4): the catalog has SQLite's planner statistics.

Without them SQLite guesses how large each table is.  A scan, a stage and
a catalog rebuild refresh them; a disc catalog is written without them.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from lcsas.cli.main import main
from lcsas.db.connection import (
    get_connection,
    get_memory_connection,
    refresh_statistics,
)
from lcsas.db.packs import register_pack
from lcsas.db.rebuild import rebuild_catalog
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all
from lcsas.staging.metadata import HolographicInjector
from tests.unit.test_cli_scan import _make_mirror, _write_config
from tests.unit.test_stage_twice import env  # noqa: F401


def _statistics(conn: sqlite3.Connection) -> set[str]:
    """The tables SQLite has statistics of; empty without any."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = "
                        "'sqlite_stat1'").fetchone():
        return set()
    return {str(r[0]) for r in conn.execute("SELECT tbl FROM sqlite_stat1")}


def _of(db: Path) -> set[str]:
    conn = sqlite3.connect(db)
    try:
        return _statistics(conn)
    finally:
        conn.close()


def _master(db: Path) -> None:
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = get_connection(db)
    try:
        create_all(conn)
        register_repo(conn, "fam", "fam", "/mirror/fam")
        for i in range(5):
            register_pack(conn, f"{i:064x}", 100, "fam")
        conn.commit()
        refresh_statistics(conn)
    finally:
        conn.close()


def test_a_scan_refreshes_them(tmp_path: Path) -> None:
    mirror = _make_mirror(tmp_path, "family", ["aa" * 32, "bb" * 32])
    db = tmp_path / "catalog.db"
    cfg = _write_config(tmp_path, db, {"family": mirror})
    conn = get_connection(db)
    create_all(conn)
    register_repo(conn, "family", "family", str(mirror))
    conn.commit()
    conn.close()
    assert _of(db) == set()
    main(["--config", str(cfg), "scan"])
    assert "packs" in _of(db)


def test_a_stage_refreshes_them(env) -> None:  # noqa: F811
    assert _statistics(env["conn"]) == set()
    env["orch"].stage()
    assert {"packs", "volume_packs"} <= _statistics(env["conn"])


def test_a_disc_catalog_has_none_and_a_rebuild_makes_them(
    tmp_path: Path,
) -> None:
    master = tmp_path / "master" / "catalog.db"
    _master(master)
    assert "packs" in _of(master)
    disc = tmp_path / "disc"
    disc.mkdir()
    HolographicInjector(disc).inject_catalog(master)
    conn = sqlite3.connect(f"file:{disc / 'catalog.db'}?mode=ro", uri=True)
    try:
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE "
            "'sqlite_stat%'").fetchall() == []
        assert conn.execute("SELECT COUNT(*) FROM packs").fetchone()[0] == 5
    finally:
        conn.close()

    # An empty catalog that has statistics is still empty.
    output = tmp_path / "rebuilt.db"
    conn = get_connection(output)
    create_all(conn)
    refresh_statistics(conn)
    assert _statistics(conn)
    conn.close()
    result = rebuild_catalog([disc], output)
    assert not result.errors
    assert "packs" in _of(output)


def test_not_in_someone_elses_transaction() -> None:
    conn = get_memory_connection()
    try:
        create_all(conn)
        conn.execute("BEGIN")
        refresh_statistics(conn)
        assert conn.in_transaction
        assert _statistics(conn) == set()
    finally:
        conn.close()
