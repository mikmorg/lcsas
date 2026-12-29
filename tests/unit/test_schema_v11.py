"""Schema v11 (#969): a disc has its own row and its own number.

v10 kept one ``volume_copies`` row per (volume, location), so a second
disc of a volume at one location overwrote the first, and a destroyed
or lost disc's row was overwritten when a new disc of that volume came
to its location.  v11 drops that UNIQUE, gives each disc a ``uuid`` and
a ``lost`` flag, and adds ``meta_discs``.

The migration is tested on the real v1.0 catalogs (made by a scratch
install, ``tests/fixtures/catalogs/make_catalogs.py``): every row of
every table comes through as it was, but for what v13 moved
(test_schema_v13.py).
"""

from __future__ import annotations

import gzip
import sqlite3
from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.schema import CURRENT_SCHEMA_VERSION, ensure_schema
from lcsas.db.volume_copies import (
    add_volume_copy,
    destroy_copy,
    disc_status_word,
    discs_of_volume_at,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "catalogs"
#: The schema v10 disc catalog kept for good: v1.0's catalog is made again
#: at its tag, by an LCSAS that writes v11 (test_catalogs_across_releases).
V10_CATALOG = "schema-v10/catalog.db.gz"
#: The disc columns of v10 that every later schema has too.
V10_COPY_COLUMNS = (
    "id", "volume_id", "location", "status", "burn_date", "notes",
    "last_verified_at", "media_serial",
)


def _unpack(name: str, dst: Path) -> Path:
    with gzip.open(FIXTURES / name, "rb") as f:
        dst.write_bytes(f.read())
    return dst


def _rows(db: Path) -> dict[str, list[dict[str, object]]]:
    """Every row of every table but schema_version, volume_copies and
    sqlite_sequence, in rowid order."""
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT IN ('schema_version', 'volume_copies', "
            "'sqlite_sequence', 'meta_discs') ORDER BY name")]
        return {t: [dict(r) for r in conn.execute(
            f"SELECT * FROM {t} ORDER BY rowid")] for t in tables}
    finally:
        conn.close()


def _copies(db: Path, cols: tuple[str, ...] = V10_COPY_COLUMNS,
            ) -> list[tuple[object, ...]]:
    conn = sqlite3.connect(db)
    try:
        return conn.execute(
            f"SELECT {', '.join(cols)} FROM volume_copies ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


def _version(db: Path) -> int:
    conn = sqlite3.connect(db)
    try:
        return int(conn.execute("SELECT MAX(version) FROM schema_version")
                   .fetchone()[0])
    finally:
        conn.close()


def _migrate(db: Path) -> None:
    conn = get_connection(db)
    try:
        assert ensure_schema(conn) == CURRENT_SCHEMA_VERSION
    finally:
        conn.close()


def _add_v10_discs(db: Path) -> None:
    """Disc rows a v10 LCSAS wrote: volume 2 lost at Home_Shelf (its
    fate NOTE), volume 1 destroyed at Bank, then found again there
    (a newer fate note says destroyed, not lost)."""
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO locations (name) VALUES ('Bank')")
    conn.execute(
        "INSERT INTO volume_copies (volume_id, location, status, burn_date) "
        "VALUES (2, 'Home_Shelf', 'DESTROYED', '2026-11-24T00:00:00+00:00')")
    conn.execute(
        "INSERT INTO volume_copies (volume_id, location, status, burn_date) "
        "VALUES (1, 'Bank', 'DESTROYED', '2026-11-24T00:00:00+00:00')")
    for vid, loc, when, fate in (
        (2, "Home_Shelf", "2026-11-25 00:00:00",
         "lost (whereabouts unknown)"),
        (1, "Bank", "2026-11-25 00:00:00", "lost (whereabouts unknown)"),
        (1, "Bank", "2026-11-26 00:00:00", "destroyed"),
    ):
        conn.execute(
            "INSERT INTO volume_events (volume_id, event_type, event_date, "
            "location, detail) VALUES (?, 'NOTE', ?, ?, ?)",
            (vid, when, loc, f"disc at {loc} recorded as {fate}"))
    conn.commit()
    conn.close()


@pytest.mark.parametrize("name", [V10_CATALOG, "v1.0-migrated.db.gz"])
def test_migration_keeps_every_row(tmp_path: Path, name: str) -> None:
    db = _unpack(name, tmp_path / "catalog.db")
    _add_v10_discs(db)
    assert _version(db) == 10
    before, copies = _rows(db), _copies(db)
    conn = sqlite3.connect(db)
    seq = conn.execute("SELECT seq FROM sqlite_sequence "
                       "WHERE name = 'volume_copies'").fetchone()[0]
    conn.close()

    _migrate(db)

    assert _version(db) == CURRENT_SCHEMA_VERSION
    after = _rows(db)
    # The old events name no disc (v12).
    assert {row["disc_id"] for row in after["volume_events"]} == {None}
    # v13 keeps a volume's ISO on the volume and no session's progress.
    isos = {v["volume_id"]: (v["iso_sha256"], v["iso_size_bytes"])
            for v in after["volumes"]}
    for row in before["session_volumes"]:
        assert (row.pop("iso_sha256") or None,
                row.pop("iso_size_bytes")) == isos[row["volume_id"]]
    for row in before["burn_sessions"]:
        if row["status"] in ("PARTIAL", "COMPLETE"):
            row["status"] = "STAGED"
    assert set(after) == set(before)
    for table, rows in before.items():
        assert [{c: new[c] for c in old} for old, new in zip(
            rows, after[table], strict=True)] == rows, table
    assert _copies(db) == copies  # ids included
    conn = sqlite3.connect(db)
    try:
        uuids = [r[0] for r in conn.execute("SELECT uuid FROM volume_copies")]
        assert all(len(u) == 32 for u in uuids), uuids
        assert len(set(uuids)) == len(uuids)
        # Only the disc whose newest fate note says lost is lost.
        assert conn.execute(
            "SELECT volume_id, location, lost FROM volume_copies ORDER BY id"
        ).fetchall() == [(1, "Home_Shelf", 0), (2, "Home_Shelf", 1),
                         (1, "Bank", 0)]
        assert conn.execute("SELECT seq FROM sqlite_sequence "
                            "WHERE name = 'volume_copies'").fetchone()[0] == seq
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT COUNT(*) FROM meta_discs").fetchone()[0] == 0
        # The UNIQUE(volume_id, location) is gone.
        ddl = conn.execute("SELECT sql FROM sqlite_master "
                           "WHERE name = 'volume_copies'").fetchone()[0]
        assert "UNIQUE" not in ddl
    finally:
        conn.close()


def test_migrating_twice_changes_nothing(tmp_path: Path) -> None:
    db = _unpack(V10_CATALOG, tmp_path / "catalog.db")
    _migrate(db)
    first = _copies(db, (*V10_COPY_COLUMNS, "uuid", "lost"))
    _migrate(db)
    assert _copies(db, (*V10_COPY_COLUMNS, "uuid", "lost")) == first
    conn = sqlite3.connect(db)
    assert [r[0] for r in conn.execute(
        "SELECT version FROM schema_version WHERE version >= 10")] == list(
            range(10, CURRENT_SCHEMA_VERSION + 1))
    conn.close()


def test_status_words_of_migrated_discs(tmp_path: Path) -> None:
    db = _unpack(V10_CATALOG, tmp_path / "catalog.db")
    _add_v10_discs(db)
    _migrate(db)
    conn = get_connection(db)
    try:
        words = {(d.volume_id, d.location): disc_status_word(conn, d)
                 for vid in (1, 2) for loc in ("Home_Shelf", "Bank")
                 for d in discs_of_volume_at(conn, vid, loc)}
    finally:
        conn.close()
    assert words == {(1, "Home_Shelf"): "in service",
                     (2, "Home_Shelf"): "lost",
                     (1, "Bank"): "destroyed"}


def _rename_as_v10_did(db: Path, old: str, new: str) -> None:
    """``lcsas location rename`` of a v10 LCSAS: every location column
    moves, a note's text keeps the old name."""
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO locations (name) VALUES (?)", (new,))
    for table in ("volumes", "volume_copies", "volume_events"):
        conn.execute(f"UPDATE {table} SET location = ? WHERE location = ?",
                     (new, old))
    conn.execute("DELETE FROM locations WHERE name = ?", (old,))
    conn.commit()
    conn.close()


@pytest.mark.parametrize("how", ["migrated", "rebuilt"])
def test_a_lost_disc_stays_lost_when_its_location_was_renamed(
    tmp_path: Path, how: str,
) -> None:
    """#1216: the step looked for the disc's present location in the
    text of the note, which keeps the name from before a rename: the lost
    disc came out destroyed, and nobody was told a stranger may hold it."""
    from lcsas.db.rebuild import rebuild_catalog

    db = _unpack(V10_CATALOG, tmp_path / "catalog.db")
    _add_v10_discs(db)
    _rename_as_v10_did(db, "Home_Shelf", "Study")
    _rename_as_v10_did(db, "Bank", "Vault")
    if how == "migrated":
        _migrate(db)
    else:
        disc = _disc_dir(tmp_path, "v10disc", db)
        db = tmp_path / "rebuilt.db"
        assert rebuild_catalog([disc], db).ok
    assert _copies(db, ("volume_id", "location", "status", "lost")) == [
        (1, "Study", "ACTIVE", 0),
        (2, "Study", "DESTROYED", 1),
        (1, "Vault", "DESTROYED", 0)]


def test_a_new_disc_never_overwrites_an_old_one(tmp_path: Path) -> None:
    """The v10 bug: re-burning a volume to a location where its disc was
    lost overwrote the lost disc's row.  Now each disc keeps its row:
    the lost one, the one in service, and a re-burn of it, which marks
    the one it replaces deprecated."""
    db = _unpack(V10_CATALOG, tmp_path / "catalog.db")
    _migrate(db)
    conn = get_connection(db)
    try:
        first = discs_of_volume_at(conn, 1, "Home_Shelf")
        assert [d.id for d in first] == [1]
        destroy_copy(conn, 1, "Home_Shelf", lost=True)
        second = add_volume_copy(conn, 1, "Home_Shelf",
                                 burn_date="2026-12-01T00:00:00+00:00")
        third = add_volume_copy(conn, 1, "Home_Shelf",
                                burn_date="2026-12-02T00:00:00+00:00")
        conn.commit()
        discs = {d.id: d for d in discs_of_volume_at(conn, 1, "Home_Shelf")}
        assert set(discs) == {1, second.id, third.id}
        assert discs[1].status == "DESTROYED" and discs[1].lost
        assert discs[second.id].status == "DEPRECATED"
        notes = [r[0] for r in conn.execute(
            "SELECT detail FROM volume_events WHERE volume_id = 1 "
            "AND event_type = 'NOTE' ORDER BY event_id")]
        assert any(f"replaced by disc number {third.id}" in n
                   and f"disc number {second.id}" in n for n in notes), notes
        assert discs[third.id].status == "ACTIVE"
        assert len({d.uuid for d in discs.values()}) == 3
    finally:
        conn.close()


def test_owner_reads_an_unmigrated_v10_catalog(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """``location discs`` and ``status`` read a v10 catalog without
    migrating it (reads take no lock, #1096); after the first write
    migrates it they list the same discs, and status asks for the META
    discs to be recorded."""
    db = _unpack(V10_CATALOG, tmp_path / "catalog.db")
    _add_v10_discs(db)
    for _ in range(2):
        caplog.clear()
        assert main(["--catalog", str(db), "location", "discs",
                     "Home_Shelf"]) == 0
        text = caplog.text
        assert "Discs kept at Home_Shelf: 1 in service" in text, text
        assert ("1 more disc record(s) at Home_Shelf are destroyed or lost"
                in text)
        caplog.clear()
        assert main(["--catalog", str(db), "status"]) == 0, caplog.text
        if _version(db) == 10:
            assert "META discs" not in caplog.text
            _migrate(db)  # what the first write does
        else:
            assert "META discs: none recorded." in caplog.text
    assert _version(db) == CURRENT_SCHEMA_VERSION


# ---------------------------------------------------------------------
# catalog rebuild: a disc is merged once, by its uuid
# ---------------------------------------------------------------------


def _disc_dir(base: Path, name: str, db: Path) -> Path:
    disc = base / name
    disc.mkdir()
    disc.joinpath("catalog.db").write_bytes(db.read_bytes())
    return disc


def _merged(out: Path) -> list[tuple[object, ...]]:
    conn = sqlite3.connect(out)
    try:
        return conn.execute(
            "SELECT id, volume_id, location, status, lost, uuid "
            "FROM volume_copies ORDER BY id").fetchall()
    finally:
        conn.close()


def test_rebuild_keeps_two_discs_at_one_place_and_the_lost_one(
    tmp_path: Path,
) -> None:
    """An older disc catalog knows disc 1 in service; a newer one knows
    it lost, its replacement (disc 2) and a META disc.  The rebuilt
    catalog has each disc once, with its newest status and its number."""
    from lcsas.db.meta_discs import list_meta_discs, record_meta_disc
    from lcsas.db.rebuild import rebuild_catalog

    db = _unpack(V10_CATALOG, tmp_path / "catalog.db")
    _migrate(db)
    older = _disc_dir(tmp_path, "older", db)
    conn = get_connection(db)
    try:
        destroy_copy(conn, 1, "Home_Shelf", lost=True)
        add_volume_copy(conn, 1, "Home_Shelf",
                        burn_date="2026-12-01T00:00:00+00:00")
        record_meta_disc(conn, "Home_Shelf")
        conn.commit()
    finally:
        conn.close()
    newer = _disc_dir(tmp_path, "newer", db)
    want = _merged(db)

    for order in ([older, newer], [newer, older]):
        out = tmp_path / f"rebuilt-{order[0].name}.db"
        result = rebuild_catalog(order, out)
        assert result.discs_processed == 2, result.errors
        assert _merged(out) == want
        assert [r[3:5] for r in want] == [("DESTROYED", 1), ("ACTIVE", 0)]
        conn = get_connection(out)
        try:
            assert [m.location for m in list_meta_discs(conn)] == [
                "Home_Shelf"]
        finally:
            conn.close()


def test_rebuild_of_a_v10_disc_catalog_reads_lost_from_its_notes(
    tmp_path: Path,
) -> None:
    from lcsas.db.rebuild import rebuild_catalog

    db = _unpack(V10_CATALOG, tmp_path / "catalog.db")
    _add_v10_discs(db)
    disc = _disc_dir(tmp_path, "v10disc", db)
    out = tmp_path / "rebuilt.db"
    result = rebuild_catalog([disc], out)
    assert result.discs_processed == 1, result.errors
    assert [(r[1], r[2], r[3], r[4]) for r in _merged(out)] == [
        (1, "Home_Shelf", "ACTIVE", 0),
        (2, "Home_Shelf", "DESTROYED", 1),
        (1, "Bank", "DESTROYED", 0),
    ]
    uuids = [r[5] for r in _merged(out)]
    assert len(set(uuids)) == 3 and all(uuids)


def test_a_rebuild_never_changes_an_older_disc_catalog(
    tmp_path: Path,
) -> None:
    """#1334: an older disc catalog is merged from a migrated copy. The
    disc stays as burned, nothing appears beside it, and the copy is gone
    afterwards, also when the merge failed."""
    from lcsas.db.rebuild import rebuild_catalog

    db = _unpack(V10_CATALOG, tmp_path / "catalog.db")
    _add_v10_discs(db)
    good = _disc_dir(tmp_path, "good", db)
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO volume_copies (volume_id, location, burn_date) "
                 "VALUES (1, 'Nowhere', '2026-11-24T00:00:00+00:00')")
    conn.commit()
    conn.close()
    bad = _disc_dir(tmp_path, "bad", db)
    for disc in (good, bad):
        (disc / "catalog.db").chmod(0o444)
    before = {d: (d / "catalog.db").read_bytes() for d in (good, bad)}
    out = tmp_path / "rebuilt"
    out.mkdir()
    result = rebuild_catalog([good, bad], out / "catalog.db")
    assert (result.discs_processed, result.discs_skipped) == (1, 1)
    assert "FOREIGN KEY constraint failed" in result.errors[0]
    for disc, was in before.items():
        assert [p.name for p in disc.iterdir()] == ["catalog.db"]
        assert (disc / "catalog.db").read_bytes() == was
    assert not [p.name for p in out.iterdir() if "rebuild" in p.name]


def test_the_first_write_says_the_catalog_was_upgraded(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """#969: one line when a write migrates the catalog, naming both
    versions and that an older LCSAS can no longer open it; a read and
    a later write say nothing of it.  #1203: the line comes before the
    upgrade and names the copy saved first."""
    db = _unpack(V10_CATALOG, tmp_path / "catalog.db")
    saved = tmp_path / "catalog.db.v10-before-upgrade"
    line = (f"Upgrading the catalog from schema v10 to "
            f"v{CURRENT_SCHEMA_VERSION}. An LCSAS older "
            "than this build cannot open it afterwards. A copy of it as it "
            f"is now is saved at {saved}; an older LCSAS can still open "
            "that copy.")
    assert main(["--catalog", str(db), "status"]) == 0
    assert "Upgrading the catalog" not in caplog.text
    caplog.clear()
    assert main(["--catalog", str(db), "meta", "record", "--location",
                 "Home_Shelf"]) == 0
    assert caplog.text.count(line) == 1, caplog.text
    caplog.clear()
    assert main(["--catalog", str(db), "meta", "record", "--location",
                 "Home_Shelf"]) == 0
    assert "Upgrading the catalog" not in caplog.text
    assert _version(db) == CURRENT_SCHEMA_VERSION
    assert _version(saved) == 10
