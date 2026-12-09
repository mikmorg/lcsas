"""Tier 3 opens a disc catalog whose path holds '?' or '#' (#1113 item 2).

``_DiscFs._connect`` built ``file:<path>?mode=ro&immutable=1`` without
quoting the path.  SQLite's URI parser ends the file name at an unquoted
'?' or '#', so a disc mounted under such a folder opened another file:
a new empty one (``no such table``), or whatever file the cut-short name
named.  #1093 fixed the other ``file:`` URIs with ``sqlite_file_uri()``;
this module ships in the stdlib-only tier-3 reader, so it quotes inline.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from lcsas.restore import _disc_search as ds

#: A folder name SQLite's URI parser would cut short unquoted.
ODD = "a#b?c%d e"


def _catalog(path: Path, label: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE volumes (label TEXT)")
    conn.execute("INSERT INTO volumes VALUES (?)", (label,))
    conn.commit()
    conn.close()
    return path


def test_a_disc_path_with_hash_and_question_mark_opens_its_own_catalog(
    tmp_path: Path,
) -> None:
    db = _catalog(tmp_path / ODD / "catalog.db", "THE_RIGHT_DISC")
    # What the unquoted URI opened: the name cut at '#'.
    decoy = _catalog(tmp_path / "a", "THE_WRONG_FILE")

    conn = ds._DiscFs().open_catalog(db)
    assert conn is not None
    try:
        assert conn.execute("SELECT label FROM volumes").fetchall() == [
            ("THE_RIGHT_DISC",)]
        # Still read-only: the disc is ISO 9660.
        try:
            conn.execute("INSERT INTO volumes VALUES ('x')")
        except sqlite3.OperationalError as exc:
            assert "readonly" in str(exc)
        else:
            raise AssertionError("the catalog was opened writable")
    finally:
        conn.close()
    assert decoy.read_bytes()  # untouched, and no new file beside it
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([ODD, "a"])


def test_the_uri_matches_the_owner_side_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The inline quoting is ``sqlite_file_uri()``'s, character for
    character, so the two sides read the same paths."""
    from lcsas.db.disc_catalog import disc_catalog_uri

    db = _catalog(tmp_path / ODD / "catalog.db", "x")
    seen: list[str] = []
    real_connect = sqlite3.connect

    def spy(database: str, *args: object, **kwargs: object) -> sqlite3.Connection:
        seen.append(database)
        return real_connect(database, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(sqlite3, "connect", spy)
    conn = ds._DiscFs().open_catalog(db)
    assert conn is not None
    conn.close()
    assert seen == [disc_catalog_uri(db)]


def test_the_tier3_reader_carries_the_quoting() -> None:
    """python_reader.py is built from this module; it must carry the
    quoted form and import nothing from lcsas.db."""
    from lcsas.restore.standalone_builder import build_standalone

    text = build_standalone()
    assert 'uri = "file:" + urllib.parse.quote(str(path))' in text
    assert 'f"file:{path}?' not in text
    assert "from lcsas.db" not in text and "import lcsas.db" not in text
