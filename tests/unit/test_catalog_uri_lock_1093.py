"""Catalog: quoted SQLite URIs, a busy catalog is not read-only, and
``catalog rebuild --output`` holds the catalog lock (#1093).

* ``read_catalog`` (meta build) and ``inject_catalog`` (stage) opened the
  master catalog as ``file:<path>?mode=ro`` without quoting the path: a
  folder name with '#' or '?' ended the file name early, SQLite opened
  another, empty file and the reader failed with "no such table".
* ``_is_readonly`` took any ``BEGIN IMMEDIATE`` failure for read-only,
  so "database is locked" (another writer past the busy timeout) made
  ``ensure_schema`` skip the migration of a writable catalog.
* ``rebuild_catalog`` merged into its output with no catalog lock, so a
  cron ``scan``/``stage`` could write the same master catalog meanwhile.
"""

from __future__ import annotations

import fcntl
import sqlite3
from pathlib import Path

import pytest

from lcsas.db import schema
from lcsas.db.connection import get_connection, locked_connection
from lcsas.db.disc_catalog import disc_catalog_uri, sqlite_file_uri
from lcsas.exceptions import CatalogLockTimeout

#: A folder name SQLite's URI parser would cut short unquoted.
ODD = "a#b?c%d e"


def _catalog(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = get_connection(path)
    schema.create_all(conn)
    conn.execute(
        "INSERT INTO repositories (repo_id, name, mirror_path, created_at) "
        "VALUES ('r1', 'Family', '', '2026-01-01 00:00:00')"
    )
    conn.commit()
    conn.close()
    return path


# ── the shared URI helper ────────────────────────────────────────────


def test_the_uri_helper_quotes_the_path_and_keeps_the_query(
    tmp_path: Path,
) -> None:
    db = _catalog(tmp_path / ODD / "catalog.db")
    uri = sqlite_file_uri(db, "mode=ro")
    assert uri.endswith("?mode=ro")
    assert "#" not in uri and uri.count("?") == 1
    conn = sqlite3.connect(uri, uri=True)
    try:
        assert conn.execute("SELECT name FROM repositories").fetchone() == (
            "Family",)
    finally:
        conn.close()
    assert disc_catalog_uri(db) == sqlite_file_uri(db, "mode=ro&immutable=1")
    assert sqlite_file_uri(db) == uri.removesuffix("?mode=ro")


def test_meta_read_catalog_reads_a_path_with_hash_and_question_mark(
    tmp_path: Path,
) -> None:
    from lcsas.meta.builder import read_catalog

    db = _catalog(tmp_path / ODD / "catalog.db")
    with read_catalog(db) as conn:
        rows = conn.execute("SELECT repo_id FROM repositories").fetchall()
    assert [r[0] for r in rows] == ["r1"]


def test_inject_catalog_copies_a_path_with_hash_and_question_mark(
    tmp_path: Path,
) -> None:
    from lcsas.staging.metadata import HolographicInjector

    db = _catalog(tmp_path / ODD / "catalog.db")
    root = tmp_path / "staging"
    root.mkdir()
    HolographicInjector(root).inject_catalog(db)
    conn = sqlite3.connect(root / "catalog.db")
    try:
        assert conn.execute("SELECT repo_id FROM repositories").fetchall() == [
            ("r1",)]
    finally:
        conn.close()


# ── _is_readonly ─────────────────────────────────────────────────────


def test_a_locked_catalog_is_not_taken_for_read_only(tmp_path: Path) -> None:
    db = _catalog(tmp_path / "catalog.db")
    holder = sqlite3.connect(db, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    other = sqlite3.connect(db, timeout=0)
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            schema._is_readonly(other)
    finally:
        other.close()
        holder.execute("ROLLBACK")
        holder.close()


@pytest.mark.parametrize("how", ["mode=ro", "0444", "query_only"])
def test_read_only_catalogs_are_still_read_only(
    tmp_path: Path, how: str,
) -> None:
    db = _catalog(tmp_path / "catalog.db")
    if how == "mode=ro":
        conn = sqlite3.connect(sqlite_file_uri(db, "mode=ro"), uri=True)
    elif how == "0444":
        db.chmod(0o444)
        conn = sqlite3.connect(db)
    else:
        conn = sqlite3.connect(db)
        conn.execute("PRAGMA query_only=1")
    try:
        assert schema._is_readonly(conn) is True
    finally:
        conn.close()
        db.chmod(0o644)


def test_a_writable_catalog_is_writable(tmp_path: Path) -> None:
    conn = sqlite3.connect(_catalog(tmp_path / "catalog.db"))
    try:
        assert schema._is_readonly(conn) is False
    finally:
        conn.close()


# ── catalog rebuild --output takes the catalog lock ──────────────────


def _disc(base: Path) -> Path:
    disc = base / "disc1"
    _catalog(disc / "catalog.db")
    return disc


def test_rebuild_waits_for_the_catalog_lock(tmp_path: Path) -> None:
    from lcsas.db.rebuild import rebuild_catalog

    disc = _disc(tmp_path)
    # #1181: a rebuild writes a new catalog (one with records is refused).
    output = tmp_path / "master" / "catalog.db"
    output.parent.mkdir()
    lock = open(str(output) + ".lock", "a+")  # noqa: SIM115
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(CatalogLockTimeout):
            rebuild_catalog([disc], output, lock_timeout=0.2)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    result = rebuild_catalog([disc], output, lock_timeout=0.2)
    assert result.ok, result.errors


def test_rebuild_holds_the_lock_while_it_merges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another writer cannot take the lock while the merge writes."""
    from lcsas.db import rebuild

    disc = _disc(tmp_path)
    output = tmp_path / "new" / "catalog.db"
    seen: list[bool] = []
    real_open = rebuild._open_output

    def _open_output(db: Path) -> sqlite3.Connection:
        with pytest.raises(CatalogLockTimeout), locked_connection(
                db, timeout=0.1):
            pass
        seen.append(True)
        return real_open(db)

    monkeypatch.setattr(rebuild, "_open_output", _open_output)
    assert rebuild.rebuild_catalog([disc], output).ok
    assert seen == [True]


def test_the_cli_passes_lock_timeout_to_the_rebuild(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    from lcsas.cli.main import main

    disc = _disc(tmp_path)
    output = _catalog(tmp_path / "master" / "catalog.db")
    lock = open(str(output) + ".lock", "a+")  # noqa: SIM115
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rc = main(["--lock-timeout", "0.2", "catalog", "rebuild",
                   "--output", str(output), str(disc)])
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    assert rc == 75
    assert "catalog lock" in caplog.text
