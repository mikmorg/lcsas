"""#1096 item 4: exit codes and read-only commands.

* ``catalog reconcile --fix`` cancelled at its prompt exits 0, as every
  other cancel does (it exited 1).
* ``location list``, ``location status`` and ``session list`` run with
  ``--catalog`` and no config (they refused without a config).
* ``location list`` and ``location status`` only read: they take no
  catalog lock and do not migrate the catalog.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection, locked_connection
from lcsas.db.locations import create_location
from lcsas.db.schema import create_all
from tests.unit.test_reconcile_keeps_burned import _catalog


def _out(capsys: pytest.CaptureFixture[str]) -> str:
    got = capsys.readouterr()
    return got.out + got.err


def _locations_catalog(tmp_path: Path) -> Path:
    db = tmp_path / "catalog.db"
    conn = get_connection(db)
    try:
        create_all(conn)
        create_location(conn, "Shelf")
        conn.commit()
    finally:
        conn.close()
    return db


def test_reconcile_fix_cancelled_exits_0(tmp_path, capsys, monkeypatch):
    db = _catalog(tmp_path, None, isos=False)
    monkeypatch.setattr("builtins.input", lambda _p="": "no")
    assert main(["--catalog", str(db), "catalog", "reconcile", "--fix"]) == 0
    assert "Reconcile canceled — no changes made." in _out(capsys)
    conn = get_connection(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM volumes").fetchone()[0] == 2
    finally:
        conn.close()


@pytest.mark.parametrize("argv,expect", [
    (["location", "list"], "Shelf"),
    (["location", "status", "Shelf"], "Location: Shelf"),
    (["location", "copies", "Shelf"], "No disc in service at Shelf"),
    (["session", "list"], "No sessions found."),
])
def test_reads_run_with_catalog_and_no_config(tmp_path, capsys, argv, expect):
    db = _locations_catalog(tmp_path)
    assert main(["--catalog", str(db), *argv]) == 0
    assert expect in _out(capsys)


def test_location_writes_still_need_a_config(tmp_path, capsys):
    db = _locations_catalog(tmp_path)
    assert main(["--catalog", str(db), "location", "add", "Bank"]) == 1
    assert "A config is required for location" in _out(capsys)


@pytest.mark.parametrize("argv", [
    ["location", "list"], ["location", "status", "Shelf"],
    ["location", "copies", "Shelf"],
])
def test_location_reads_take_no_lock(tmp_path, capsys, argv):
    """With the catalog lock held (a burn running, say), the read does
    not wait: it used to take the write lock and time out with 75."""
    db = _locations_catalog(tmp_path)
    with locked_connection(db):
        assert main(["--lock-timeout", "0.2", "--catalog", str(db),
                     *argv]) == 0
    assert "Shelf" in _out(capsys)


@pytest.mark.parametrize("argv", [
    ["location", "list"], ["location", "status", "Shelf"],
    ["location", "copies", "Shelf"],
])
def test_location_reads_do_not_migrate(tmp_path, monkeypatch, argv):
    import lcsas.db.schema as schema

    def _no_migration(conn: object) -> int:
        raise AssertionError("a read must not migrate the catalog")

    monkeypatch.setattr(schema, "ensure_schema", _no_migration)
    db = _locations_catalog(tmp_path)
    assert main(["--catalog", str(db), *argv]) == 0
