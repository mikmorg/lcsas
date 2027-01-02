"""Schema v13, the schema of LCSAS v1.0.0-rc18 (#1334, #1226, #1224,
#1302, #969): what a catalog keeps, and that it comes back from a disc.

Tested on the v13 catalog kept for good (``tests/fixtures/catalogs/
schema-v13/``): ``answers.json`` beside it is what LCSAS answers for every
volume.  The same questions get the same answers from the catalog as it is
and rebuilt from a disc.  Then the discs a rebuild refuses or merges from a
copy, what the tables refuse, and the pages that describe the catalog.
"""

from __future__ import annotations

import gzip
import json
import sqlite3
from pathlib import Path

import pytest

from lcsas.db.connection import get_connection
from lcsas.db.lifecycle import VolumeLifecycle
from lcsas.db.locations import (
    list_locations,
    merge_location,
    rename_location,
)
from lcsas.db.queries import get_lost_volume_ids
from lcsas.db.rebuild import rebuild_catalog
from lcsas.db.schema import (
    CURRENT_SCHEMA_VERSION,
    OLDEST_SUPPORTED_RELEASE,
    create_all,
    get_schema_version,
)
from lcsas.db.volume_copies import (
    add_volume_copy,
    destroy_copy,
    discs_of_volume_at,
    reinstate_copy,
)
from lcsas.db.volume_iso import volume_iso
from tests.unit.catalog_answers import catalog_answers
from tests.unit.next_schema import NEXT, use_next_schema

KEPT = (Path(__file__).parent.parent / "fixtures" / "catalogs"
        / "schema-v13")
LABEL = "LCSAS_TEST_TINY_2026_"

#: A volume that was STAGING when its catalog was burned may have been
#: burned since: a rebuild says so (#758).  By design, not a change.
UNKNOWN_AFTER_REBUILD = [
    f"{LABEL}{n}" for n in ("0002", "0008", "0010", "0015")]


def _kept(to: Path, *sql: str) -> Path:
    """The kept catalog at *to*, with *sql* run on it."""
    to.write_bytes(gzip.decompress((KEPT / "catalog.db.gz").read_bytes()))
    if sql:
        conn = sqlite3.connect(to)
        for statement in sql:
            conn.execute(statement)
        conn.commit()
        conn.close()
    return to


def _wanted() -> dict[str, object]:
    found: dict[str, object] = json.loads(
        (KEPT / "answers.json").read_text(encoding="utf-8"))
    return found


def _answers(conn: sqlite3.Connection) -> dict[str, object]:
    found: dict[str, object] = json.loads(json.dumps(catalog_answers(conn)))
    return found


def _disc(folder: Path, *sql: str) -> Path:
    folder.mkdir()
    _kept(folder / "catalog.db", *sql)
    return folder


def _disc_of(folder: Path, db: Path) -> Path:
    folder.mkdir()
    conn = sqlite3.connect(db)
    out = sqlite3.connect(folder / "catalog.db")
    conn.backup(out)
    out.execute("PRAGMA journal_mode=DELETE")
    out.close()
    conn.close()
    return folder


# ---------------------------------------------------------------------
# The same answers from the catalog and from a disc
# ---------------------------------------------------------------------

def test_the_kept_catalog_answers_as_it_is(tmp_path):
    db = _kept(tmp_path / "catalog.db")
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        assert _answers(conn) == _wanted()
    finally:
        conn.close()


def test_a_catalog_rebuilt_from_one_disc_gives_the_same_answers(tmp_path):
    disc = _disc(tmp_path / "disc")
    before = (disc / "catalog.db").read_bytes()
    out = tmp_path / "out.db"
    result = rebuild_catalog([disc], out)
    assert result.errors == []
    conn = get_connection(out)
    try:
        assert get_schema_version(conn) == CURRENT_SCHEMA_VERSION
        assert _answers(conn) == {
            **_wanted(), "burn_unknown": UNKNOWN_AFTER_REBUILD}
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()
    assert (disc / "catalog.db").read_bytes() == before
    assert not list(tmp_path.glob(".lcsas-rebuild-*"))


def test_a_rebuild_numbers_the_events_by_date(tmp_path):
    """#1334: the newest disc is merged first, so an event only an older
    disc still has came after every newer one."""
    note = ("INSERT INTO volume_events (volume_id, event_type, event_date, "
            "detail) VALUES (1, 'NOTE', '{}T00:00:00.000+00:00', '{}')")
    old = _disc(tmp_path / "a", note.format("2026-01-01", "only here"))
    new = _disc(tmp_path / "b", note.format("2026-12-31", "the newest"))
    out = tmp_path / "out.db"
    assert rebuild_catalog([old, new], out).errors == []
    conn = get_connection(out)
    try:
        rows = conn.execute(
            "SELECT julianday(event_date), detail FROM volume_events "
            "ORDER BY event_id").fetchall()
        dates = [r[0] for r in rows]
        assert dates == sorted(dates)
        assert (rows[0][1], rows[-1][1]) == ("only here", "the newest")
    finally:
        conn.close()


def test_rebuild_keeps_two_discs_at_one_place_and_the_lost_one(tmp_path):
    """#969: an older disc catalog knows disc 1 in service; a newer one
    knows it lost, its replacement and a META disc.  The rebuilt catalog
    has each disc once, with its newest status and its number."""
    from lcsas.db.meta_discs import list_meta_discs, record_meta_disc

    def discs(db):
        conn = sqlite3.connect(db)
        try:
            return conn.execute(
                "SELECT id, volume_id, location, status, lost, uuid "
                "FROM volume_copies ORDER BY id").fetchall()
        finally:
            conn.close()

    db = _kept(tmp_path / "catalog.db")
    older = _disc_of(tmp_path / "older", db)
    conn = get_connection(db)
    try:
        destroy_copy(conn, 1, "Home_Shelf", lost=True)
        second = add_volume_copy(conn, 1, "Home_Shelf",
                                 burn_date="2026-12-01T00:00:00+00:00").id
        record_meta_disc(conn, "Home_Shelf")
        meta = [m.id for m in list_meta_discs(conn)]
        conn.commit()
    finally:
        conn.close()
    newer = _disc_of(tmp_path / "newer", db)
    want = discs(db)
    assert {r[0]: r[3:5] for r in want if r[1] == 1} == {
        1: ("DESTROYED", 1), second: ("ACTIVE", 0)}

    for order in ([older, newer], [newer, older]):
        out = tmp_path / f"rebuilt-{order[0].name}.db"
        result = rebuild_catalog(order, out)
        assert result.discs_processed == 2, result.errors
        assert discs(out) == want
        conn = get_connection(out)
        try:
            assert [m.id for m in list_meta_discs(conn)] == meta
        finally:
            conn.close()


# ---------------------------------------------------------------------
# A disc of another schema version
# ---------------------------------------------------------------------

def test_a_disc_too_old_is_refused_and_the_others_are_read(tmp_path):
    """#1356: the message names the disc, the oldest supported release and
    what to do."""
    old = _disc(tmp_path / "old", "UPDATE schema_version SET version = 12")
    (old / "volume_info.json").write_text(json.dumps(
        {"label": f"{LABEL}0001", "uuid": "u"}))
    before = (old / "catalog.db").read_bytes()
    new = _disc(tmp_path / "new")
    out = tmp_path / "out.db"
    result = rebuild_catalog([old, new], out)
    assert (result.discs_processed, result.discs_skipped) == (1, 1)
    (error,) = result.errors
    assert error.startswith(f"disc {LABEL}0001 ({old}): its catalog is "
                            f"schema v12.")
    assert f"LCSAS {OLDEST_SUPPORTED_RELEASE} or newer" in error
    assert "Nothing from it was merged. Read a newer disc" in error
    assert (old / "catalog.db").read_bytes() == before
    conn = get_connection(out)
    try:
        assert conn.execute("SELECT COUNT(*) FROM volumes").fetchone()[0] == 15
    finally:
        conn.close()


def test_a_rebuild_never_changes_an_older_disc_catalog(tmp_path, monkeypatch):
    """#1334: with a v14 LCSAS, a v13 disc catalog is merged from a
    migrated copy.  The disc stays as burned, nothing appears beside it,
    and the copy is gone afterwards, also when the merge failed."""
    good = _disc(tmp_path / "good")
    bad = _disc(
        tmp_path / "bad",
        "INSERT INTO volume_copies (volume_id, location, burn_date) "
        "VALUES (1, 'Nowhere', '2026-11-24T00:00:00+00:00')")
    for disc in (good, bad):
        (disc / "catalog.db").chmod(0o444)
    before = {d: (d / "catalog.db").read_bytes() for d in (good, bad)}
    out = tmp_path / "rebuilt"
    out.mkdir()
    migrated = []

    def step(conn):
        migrated.append(conn.execute("PRAGMA database_list").fetchone()[2])
        conn.execute("ALTER TABLE volumes ADD COLUMN shelf TEXT")

    use_next_schema(monkeypatch, step)
    result = rebuild_catalog([good, bad], out / "catalog.db")
    assert (result.discs_processed, result.discs_skipped) == (1, 1)
    assert "FOREIGN KEY constraint failed" in result.errors[0]
    assert len(migrated) == 2
    for disc, was in before.items():
        assert [p.name for p in disc.iterdir()] == ["catalog.db"]
        assert (disc / "catalog.db").read_bytes() == was
    assert not [p.name for p in out.iterdir() if "rebuild" in p.name]
    conn = get_connection(out / "catalog.db")
    try:
        assert get_schema_version(conn) == NEXT
        assert _answers(conn) == {
            **_wanted(), "burn_unknown": UNKNOWN_AFTER_REBUILD}
    finally:
        conn.close()


# ---------------------------------------------------------------------
# What changes no answer, and what the catalog keeps
# ---------------------------------------------------------------------

def test_renaming_every_location_changes_no_answer(tmp_path):
    """#1216: a reader that matched a note's text with the location's name
    of today could take a lost volume back after a rename."""
    conn = get_connection(_kept(tmp_path / "catalog.db"))
    try:
        before = _answers(conn)
        for place in [loc.name for loc in list_locations(conn)]:
            rename_location(conn, place, f"{place}_renamed")
        assert all(loc.name.endswith("_renamed")
                   for loc in list_locations(conn))
        after = json.dumps(_answers(conn))
        assert json.loads(after.replace("_renamed", "")) == before
    finally:
        conn.close()


def test_merging_a_location_away_keeps_a_lost_volume_lost(tmp_path):
    conn = get_connection(_kept(tmp_path / "catalog.db"))
    try:
        lost = get_lost_volume_ids(conn)
        assert 3 in lost
        (where,) = conn.execute(
            "SELECT location FROM volume_copies WHERE volume_id = 3"
        ).fetchone()
        free = next(
            loc.name for loc in list_locations(conn)
            if loc.name != where and not conn.execute(
                "SELECT 1 FROM volume_copies a JOIN volume_copies b "
                "ON a.volume_id = b.volume_id "
                "WHERE a.location = ? AND b.location = ?",
                (where, loc.name)).fetchone())
        merge_location(conn, where, free)
        assert get_lost_volume_ids(conn) == lost
    finally:
        conn.close()


def test_what_the_notes_say_is_in_columns(tmp_path):
    conn = get_connection(_kept(tmp_path / "catalog.db"))
    try:
        rows = {r["label"][-4:]: r for r in conn.execute(
            "SELECT * FROM volumes")}
        assert rows["0003"]["deprecated_cause"] == "last-disc-lost"
        assert rows["0004"]["deprecated_cause"] == "consolidated"
        assert rows["0011"]["deprecated_cause"] == "consolidated"
        assert {n for n, r in rows.items() if r["deprecated_cause"]} == {
            "0003", "0004", "0011"}
        assert rows["0007"]["consolidation_session"]
        assert {n for n, r in rows.items() if r["burn_unknown"]} == {"0010"}
        # Staged, burned nowhere, its newest session without a hash.
        assert volume_iso(conn, rows["0002"]["volume_id"]) is None
        # No progress is stored: a burn session is STAGED or CLEANED.
        assert {r[0] for r in conn.execute(
            "SELECT DISTINCT status FROM burn_sessions")} <= {
                "STAGED", "CLEANED"}
    finally:
        conn.close()


def test_a_new_disc_never_overwrites_an_old_one(tmp_path):
    """#969: re-burning a volume to a location where its disc was lost
    once overwrote the lost disc's row.  Each disc keeps its row: the lost
    one, the one in service, and a re-burn of it, which marks the one it
    replaces deprecated."""
    conn = get_connection(_kept(tmp_path / "catalog.db"))
    try:
        assert [d.id for d in discs_of_volume_at(conn, 1, "Home_Shelf")] == [1]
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


#: The columns v13 put after those of the older schemas.
NEW_VOLUME_COLUMNS = ["iso_sha256", "iso_size_bytes", "deprecated_cause",
                      "burn_unknown", "consolidation_session"]
NEW_EVENT_COLUMNS = ["from_status", "to_status", "from_location"]


def test_the_new_volume_columns_are_last():
    """The restore tiers read the volumes table by the names v5 had."""
    conn = sqlite3.connect(":memory:")
    create_all(conn)
    names = [r[1] for r in conn.execute("PRAGMA table_info(volumes)")]
    assert names[-len(NEW_VOLUME_COLUMNS):] == NEW_VOLUME_COLUMNS
    conn.close()


def test_the_checks_refuse_what_the_code_never_writes(tmp_path):
    conn = get_connection(_kept(tmp_path / "catalog.db"))
    for bad in (
        "UPDATE packs SET is_pruned = 2 WHERE rowid = 1",
        "UPDATE volume_copies SET lost = 1 WHERE status = 'ACTIVE'",
        "UPDATE volume_copies SET notes = NULL",
        "UPDATE volumes SET deprecated_cause = 'other' WHERE volume_id = 3",
        "UPDATE volumes SET burn_unknown = 2 WHERE volume_id = 1",
        "UPDATE repositories SET status = 'frozen'",
        "UPDATE burn_sessions SET status = 'COMPLETE'",
        "UPDATE key_escrow SET threshold = 0",
        "UPDATE snapshots SET snapshot_id = ''",
        "UPDATE locations SET name = NULL",
    ):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(bad)
    conn.close()


def test_a_rebuild_keeps_the_date_of_a_password_change(tmp_path):
    disc = _disc(tmp_path / "disc")
    when = "2026-12-20T10:00:00.000+00:00"
    conn = sqlite3.connect(disc / "catalog.db")
    conn.execute("UPDATE repositories SET key_changed_at = ?", (when,))
    conn.commit()
    conn.close()
    out = tmp_path / "out.db"
    assert rebuild_catalog([disc], out).errors == []
    conn = get_connection(out)
    assert {r[0] for r in conn.execute(
        "SELECT key_changed_at FROM repositories")} == {when}
    conn.close()


def test_a_lost_volume_put_back_forgets_why_it_was_retired(tmp_path):
    """The cause goes with the status: a volume in service has none."""
    conn = get_connection(_kept(tmp_path / "catalog.db"))
    try:
        [(vid, where)] = [tuple(r) for r in conn.execute(
            "SELECT volume_id, location FROM volume_copies "
            "WHERE volume_id = 12")]
        destroy_copy(conn, vid, where, lost=True)

        def told():
            return tuple(conn.execute(
                "SELECT status, deprecated_cause FROM volumes "
                "WHERE volume_id = ?", (vid,)).fetchone())

        assert told() == ("DEPRECATED", "last-disc-lost")
        assert vid in get_lost_volume_ids(conn)
        reinstate_copy(conn, vid, where)
        assert told() == ("BURNED", None)
        assert vid not in get_lost_volume_ids(conn)
        assert VolumeLifecycle(conn).burn_evidence(vid)
    finally:
        conn.close()


# ---------------------------------------------------------------------
# The pages that describe the catalog (#1224)
# ---------------------------------------------------------------------

DOCS = Path(__file__).resolve().parents[2]


def _tables() -> dict[str, list[str]]:
    conn = sqlite3.connect(":memory:")
    create_all(conn)
    try:
        return {t: [r[1] for r in conn.execute(f"PRAGMA table_info({t})")]
                for (t,) in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name NOT LIKE 'sqlite_%'").fetchall()}
    finally:
        conn.close()


def _format_txt() -> str:
    text = (DOCS / "recovery" / "docs" / "FORMAT.txt").read_text()
    start = text.index("\nLCSAS CATALOG\n")
    return " ".join(text[start:text.index("\nVOLUME LAYOUT", start)].split())


def test_format_txt_states_the_schema_version_and_every_table():
    section = _format_txt()
    assert f"It is {CURRENT_SCHEMA_VERSION} on discs from LCSAS 1.0" in section
    missing = [t for t in _tables() if t not in section]
    assert not missing, f"FORMAT.txt does not name {missing}"
    assert [c for c in (*NEW_VOLUME_COLUMNS, *NEW_EVENT_COLUMNS)
            if c not in section] == []


def test_architecture_md_states_the_schema_version_and_every_table():
    text = (DOCS / "docs" / "architecture.md").read_text(encoding="utf-8")
    assert f"**schema version {CURRENT_SCHEMA_VERSION}**" in text
    tables = _tables()
    assert f"defines **{len(tables)} tables**" in text
    missing = [t for t in tables if f"\n| `{t}` | " not in text]
    assert not missing, f"docs/architecture.md does not list {missing}"


def test_the_threat_model_names_the_date_of_a_password_change():
    """#1302: every disc catalog carries it, readable without a password."""
    text = (DOCS / "docs" / "DISC_CONFIDENTIALITY.md").read_text(
        encoding="utf-8")
    on_a_disc = text[text.index("\n## 1. "):text.index("\n## 2. ")]
    assert "key_changed_at" in _tables()["repositories"]
    assert "`key_changed_at`" in on_a_disc
    no_rotation = text[text.index("\n## 4. "):text.index("\n## 5. ")]
    assert "when the change was recorded" in no_rotation


def test_the_upgrade_table_names_the_format_of_this_release():
    text = (DOCS / "docs" / "guides" / "docker-install.md").read_text(
        encoding="utf-8")
    rows = [line.split("|")[2].strip(" *") for line in text.splitlines()
            if line.startswith("| v1.0.0")]
    assert rows[-1] == f"v{CURRENT_SCHEMA_VERSION}"
