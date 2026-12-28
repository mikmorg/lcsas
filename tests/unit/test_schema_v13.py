"""Schema v13 (#1334, #1226, #1224, #1220, #1302): what the code read from
the text of a note, or assumed, is stored and checked.

Tested on the kept catalogs of schema v10 and v12
(``tests/fixtures/catalogs/``): ``answers.json`` beside each is what the
last LCSAS of that schema answered for every volume.  The same questions
get the same answers from the catalog as it is, migrated, and rebuilt from
a disc.  Then each row the step repairs, each row that stops it, and a
failure in the middle.
"""

from __future__ import annotations

import gzip
import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from lcsas.db import migrate_v13, schema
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
    UnusableRowsError,
    create_all,
    ensure_schema,
    get_schema_version,
    migrate,
)
from lcsas.db.volume_iso import volume_iso
from tests.unit.catalog_answers import catalog_answers
from tests.unit.older_catalog import as_older

CATALOGS = Path(__file__).parent.parent / "fixtures" / "catalogs"
KEPT = ("schema-v10", "schema-v12")
LABEL = "LCSAS_TEST_TINY_2026_"

#: A volume that was STAGING when its catalog was burned may have been
#: burned since: a rebuild says so (#758).  By design, not a change.
UNKNOWN_AFTER_REBUILD = {
    "schema-v10": [f"{LABEL}0002"],
    "schema-v12": [f"{LABEL}{n}" for n in ("0002", "0008", "0010", "0015")],
}


def _kept(name: str, to: Path, *sql: str) -> Path:
    """The kept catalog *name* at *to*, with *sql* run on it."""
    to.write_bytes(gzip.decompress(
        (CATALOGS / name / "catalog.db.gz").read_bytes()))
    if sql:
        conn = sqlite3.connect(to)
        for statement in sql:
            conn.execute(statement)
        conn.commit()
        conn.close()
    return to


def _wanted(name: str) -> dict[str, object]:
    found: dict[str, object] = json.loads(
        (CATALOGS / name / "answers.json").read_text(encoding="utf-8"))
    return found


def _answers(conn: sqlite3.Connection) -> dict[str, object]:
    found: dict[str, object] = json.loads(json.dumps(catalog_answers(conn)))
    return found


def _upgraded(db: Path) -> sqlite3.Connection:
    conn = get_connection(db)
    assert ensure_schema(conn) == CURRENT_SCHEMA_VERSION
    return conn


def _v13_disc(name: str, folder: Path) -> Path:
    """A disc of a v13 catalog: *name* migrated, as one plain file."""
    folder.mkdir()
    db = _kept(name, folder / "catalog.db")
    conn = _upgraded(db)
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.close()
    for beside in folder.iterdir():
        if beside != db:
            beside.unlink()
    return folder


def _disc(name: str, folder: Path, *sql: str) -> Path:
    folder.mkdir()
    _kept(name, folder / "catalog.db", *sql)
    return folder


def _shape(conn: sqlite3.Connection) -> dict[str, object]:
    """Tables with their columns, foreign keys, indexes and checks."""
    found: dict[str, object] = {}
    for name, text in conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'table' "
        "AND name NOT LIKE 'sqlite_%'").fetchall():
        found[name] = (
            [tuple(r) for r in conn.execute(f"PRAGMA table_xinfo({name})")],
            sorted(tuple(r)[2:] for r in conn.execute(
                f"PRAGMA foreign_key_list({name})")),
            sorted(tuple(r)[1:] for r in conn.execute(
                f"PRAGMA index_list({name})")),
            text.upper().count("CHECK"),
        )
    return found


# ---------------------------------------------------------------------
# The same answers before and after
# ---------------------------------------------------------------------

@pytest.mark.parametrize("name", KEPT)
def test_the_kept_catalog_answers_as_it_is(name, tmp_path):
    """A disc's catalog is never migrated: the readers know the notes."""
    db = _kept(name, tmp_path / "catalog.db")
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        assert _answers(conn) == _wanted(name)
    finally:
        conn.close()


@pytest.mark.parametrize("name", KEPT)
def test_the_migrated_catalog_gives_the_same_answers(name, tmp_path):
    conn = _upgraded(_kept(name, tmp_path / "catalog.db"))
    try:
        assert _answers(conn) == _wanted(name)
        assert conn.execute("PRAGMA integrity_check").fetchall()[0][0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()


@pytest.mark.parametrize("kind", ["older", "v13"])
@pytest.mark.parametrize("name", KEPT)
def test_a_catalog_rebuilt_from_one_disc_gives_the_same_answers(
        name, kind, tmp_path):
    disc = (_disc if kind == "older" else _v13_disc)(name, tmp_path / "disc")
    before = (disc / "catalog.db").read_bytes()
    out = tmp_path / "out.db"
    result = rebuild_catalog([disc], out)
    assert result.errors == []
    conn = get_connection(out)
    try:
        assert get_schema_version(conn) == CURRENT_SCHEMA_VERSION
        assert _answers(conn) == {
            **_wanted(name), "burn_unknown": UNKNOWN_AFTER_REBUILD[name]}
    finally:
        conn.close()
    assert (disc / "catalog.db").read_bytes() == before
    assert not list(tmp_path.glob(".lcsas-rebuild-*"))


@pytest.mark.parametrize("order", ["old first", "new first"])
def test_a_rebuild_from_discs_of_mixed_versions(order, tmp_path):
    """v10, v12 and v13 discs of one archive: each fact comes through,
    whatever order the discs are read in."""
    discs = [_disc("schema-v10", tmp_path / "a"),
             _disc("schema-v12", tmp_path / "b"),
             _v13_disc("schema-v12", tmp_path / "c")]
    if order == "new first":
        discs.reverse()
    out = tmp_path / "out.db"
    result = rebuild_catalog(discs, out)
    assert result.errors == [] and result.discs_processed == 3
    conn = get_connection(out)
    try:
        assert _answers(conn) == {
            **_wanted("schema-v12"),
            "burn_unknown": UNKNOWN_AFTER_REBUILD["schema-v12"]}
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()


def test_a_rebuild_numbers_the_events_by_date(tmp_path):
    """#1334: the newest disc is merged first, so an event only an older
    disc still has came after every newer one."""
    old = _disc(
        "schema-v10", tmp_path / "a",
        "INSERT INTO volume_events (volume_id, event_type, event_date, "
        "detail) VALUES (1, 'NOTE', '2026-01-01T00:00:00.000+00:00', "
        "'only here')")
    new = _v13_disc("schema-v12", tmp_path / "b")
    out = tmp_path / "out.db"
    assert rebuild_catalog([old, new], out).errors == []
    conn = get_connection(out)
    try:
        rows = conn.execute(
            "SELECT julianday(event_date), detail FROM volume_events "
            "ORDER BY event_id").fetchall()
        dates = [r[0] for r in rows]
        assert dates == sorted(dates)
        assert "only here" in {r[1] for r in rows}
    finally:
        conn.close()


@pytest.mark.parametrize("name", KEPT)
def test_renaming_every_location_changes_no_answer(name, tmp_path):
    """#1216: the old readers matched a note's text with the location's
    name of today, so a rename could take a lost volume back."""
    conn = _upgraded(_kept(name, tmp_path / "catalog.db"))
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
    conn = _upgraded(_kept("schema-v12", tmp_path / "catalog.db"))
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


# ---------------------------------------------------------------------
# The shape
# ---------------------------------------------------------------------

@pytest.mark.parametrize("version", [8, 9, 10, 11, 12])
def test_a_migrated_catalog_has_the_shape_of_a_new_one(version):
    new = sqlite3.connect(":memory:")
    create_all(new)
    old = sqlite3.connect(":memory:")
    create_all(old)
    as_older(old, version)
    assert get_schema_version(old) == version
    migrate(old)
    assert _shape(old) == _shape(new)
    old.close()
    new.close()


@pytest.mark.parametrize("name", KEPT)
def test_a_kept_catalog_migrates_to_the_shape_of_a_new_one(name, tmp_path):
    new = sqlite3.connect(":memory:")
    create_all(new)
    conn = _upgraded(_kept(name, tmp_path / "catalog.db"))
    assert _shape(conn) == _shape(new)
    conn.close()
    new.close()


def test_the_new_volume_columns_are_last():
    """The restore tiers read the volumes table by the names v5 had."""
    conn = sqlite3.connect(":memory:")
    create_all(conn)
    names = [r[1] for r in conn.execute("PRAGMA table_info(volumes)")]
    added = [name for name, _text in schema.V13_VOLUME_COLUMNS]
    assert names[-len(added):] == added
    conn.close()


def test_the_step_keeps_every_row_and_its_number(tmp_path):
    db = _kept("schema-v12", tmp_path / "catalog.db")

    def numbers(conn):
        return {t: [r[0] for r in conn.execute(
            f"SELECT rowid FROM {t} ORDER BY rowid")]
            for (t,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND "
                "name NOT LIKE 'sqlite_%' AND name != 'schema_version'"
            ).fetchall()}

    old = sqlite3.connect(db)
    before = numbers(old)
    counters = dict(old.execute("SELECT name, seq FROM sqlite_sequence"))
    old.close()
    conn = _upgraded(db)
    assert numbers(conn) == before
    assert {r[0]: r[1] for r in conn.execute(
        "SELECT name, seq FROM sqlite_sequence")} == counters
    conn.close()


def test_the_facts_of_the_notes_are_in_columns(tmp_path):
    conn = _upgraded(_kept("schema-v12", tmp_path / "catalog.db"))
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
        # v13 stores no progress: a burn session is STAGED or CLEANED.
        assert {r[0] for r in conn.execute(
            "SELECT DISTINCT status FROM burn_sessions")} <= {
                "STAGED", "CLEANED"}
    finally:
        conn.close()


# ---------------------------------------------------------------------
# Rows the step repairs, each said with its table and row
# ---------------------------------------------------------------------

@pytest.mark.parametrize(("sql", "said", "query", "left"), [
    pytest.param(
        "UPDATE packs SET is_pruned = 2 WHERE rowid = 1",
        "Table packs, row 1: is_pruned was 2",
        "SELECT is_pruned FROM packs WHERE rowid = 1", 1,
        id="is_pruned a number"),
    pytest.param(
        "UPDATE packs SET is_pruned = 'x' WHERE rowid = 2",
        "Table packs, row 2: is_pruned was 'x'",
        "SELECT is_pruned FROM packs WHERE rowid = 2", 1,
        id="is_pruned a text"),
    pytest.param(
        "UPDATE volume_copies SET lost = 1 WHERE id = 1",
        "Table volume_copies, row 1 (disc number 1): lost was 1",
        "SELECT lost FROM volume_copies WHERE id = 1", 0,
        id="lost but in service"),
    pytest.param(
        "UPDATE volume_copies SET lost = 7 WHERE id = (SELECT MIN(id) "
        "FROM volume_copies WHERE status = 'DESTROYED')",
        "Table volume_copies, row 2 (disc number 2): lost was 7",
        "SELECT lost FROM volume_copies WHERE id = 2", 1,
        id="lost no 0 or 1"),
    pytest.param(
        "INSERT INTO meta_discs (uuid, location, burn_date, lost) "
        "VALUES ('u-1', 'Home_Shelf', '2026-12-01', 1)",
        "Table meta_discs, row ",
        "SELECT lost FROM meta_discs WHERE uuid = 'u-1'", 0,
        id="a META disc lost but in service"),
    pytest.param(
        "INSERT INTO snapshots (snapshot_id, repo_id) "
        "SELECT '', repo_id FROM repositories LIMIT 1",
        "it had an empty snapshot_id",
        "SELECT COUNT(*) FROM snapshots WHERE snapshot_id = ''", 0,
        id="empty snapshot id"),
    pytest.param(
        "UPDATE session_volumes SET iso_sha256 = printf('%064x', 14) "
        "WHERE volume_id = 1",
        "Table volumes, row 1 (LCSAS_TEST_TINY_2026_0001): the catalog held "
        "more than one ISO hash",
        "SELECT iso_sha256 = printf('%064x', 14) FROM volumes "
        "WHERE volume_id = 1", 1,
        id="two ISO hashes: the newest session decides"),
    pytest.param(
        "UPDATE volume_copies SET status = 'ACTIVE', lost = 0 "
        "WHERE volume_id = 3",
        "a disc of it is recorded in service. It stays out of service",
        "SELECT status || ' ' || deprecated_cause FROM volumes "
        "WHERE volume_id = 3", "DEPRECATED last-disc-lost",
        id="notes and disc disagree: out of service"),
])
def test_a_row_is_repaired_and_said(sql, said, query, left, tmp_path, caplog):
    conn = _upgraded(_kept("schema-v12", tmp_path / "catalog.db", sql))
    try:
        assert conn.execute(query).fetchone()[0] == left
    finally:
        conn.close()
    lines = [r.getMessage() for r in caplog.records if said in r.getMessage()]
    assert len(lines) == 1, caplog.text


def test_a_null_note_becomes_an_empty_one(tmp_path):
    conn = _upgraded(_kept(
        "schema-v12", tmp_path / "catalog.db",
        "UPDATE volume_copies SET notes = NULL WHERE id = 1"))
    assert conn.execute(
        "SELECT notes FROM volume_copies WHERE id = 1").fetchone()[0] == ""
    conn.close()


def test_a_sound_catalog_is_upgraded_without_a_word_about_its_rows(
        tmp_path, caplog):
    _upgraded(_kept("schema-v10", tmp_path / "catalog.db")).close()
    assert [r.getMessage() for r in caplog.records
            if r.getMessage().startswith("Table ")] == []


# ---------------------------------------------------------------------
# Rows that stop the upgrade, and a failure in the middle
# ---------------------------------------------------------------------

STOPS = [
    pytest.param(
        "INSERT INTO repositories (repo_id, name, mirror_path) "
        "VALUES (NULL, 'x', '/x')", "repositories", "no repo_id",
        id="repository without id"),
    pytest.param(
        "UPDATE repositories SET status = 'frozen' WHERE rowid = 1",
        "repositories, row 1", "neither 'active' nor 'retired'",
        id="unknown repository status"),
    pytest.param(
        "INSERT INTO snapshots (snapshot_id, repo_id) "
        "SELECT NULL, repo_id FROM repositories LIMIT 1",
        "snapshots", "no snapshot_id", id="snapshot without id"),
    pytest.param(
        "INSERT INTO locations (name) VALUES (NULL)",
        "locations", "no name", id="location without name"),
    pytest.param(
        "INSERT INTO burn_sessions (session_id, media_type, staging_dir) "
        "VALUES (NULL, 'BD25', '')",
        "burn_sessions", "no session_id", id="session without id"),
    pytest.param(
        "INSERT INTO key_escrow VALUES (NULL, 2, 3, 1, '2026-12-01')",
        "key_escrow", "no repo_id", id="split without repository"),
    pytest.param(
        "INSERT INTO key_escrow VALUES ('q', 4, 3, 1, '2026-12-01')",
        "key_escrow", "it says 4 of 3 cards", id="split 4 of 3"),
    pytest.param(
        "INSERT INTO key_escrow VALUES ('q', 'two', 3, 1, '2026-12-01')",
        "key_escrow", "it says 'two' of 3 cards", id="split not a number"),
]


def test_every_stop_has_a_case():
    named = {p.values[1].split(",")[0] for p in STOPS}
    assert named == {table for table, _bad, _why in migrate_v13._UNUSABLE}


@pytest.mark.parametrize(("sql", "row", "why"), STOPS)
def test_a_row_that_stops_the_upgrade(sql, row, why, tmp_path):
    """The message names the table and the row; the catalog is as it was,
    and no copy of it is made for an upgrade that does not happen."""
    db = _kept("schema-v12", tmp_path / "catalog.db", sql)
    before = db.read_bytes()
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    with pytest.raises(UnusableRowsError) as stopped:
        ensure_schema(conn)
    conn.close()
    text = str(stopped.value)
    assert f"table {row}" in text and "row " in text and why in text
    assert "Nothing was changed" in text
    assert "SELECT rowid" in str(stopped.value.recovery_hint)
    assert db.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir()] == ["catalog.db"]


@pytest.mark.parametrize("sql", [p.values[0] for p in STOPS])
def test_a_rebuild_leaves_such_a_row_out(sql, tmp_path):
    """A disc cannot be corrected: the rest of its catalog is read."""
    disc = _disc("schema-v12", tmp_path / "disc", sql)
    out = tmp_path / "out.db"
    result = rebuild_catalog([disc], out)
    if "frozen" in sql:
        # A value this LCSAS does not know: the whole disc is refused.
        assert "repositories.status holds 'frozen'" in result.errors[0]
        return
    assert result.errors == []
    assert [w for w in result.warnings if "was left out" in w
            and "table " in w and ", row " in w], result.warnings
    conn = get_connection(out)
    try:
        assert _answers(conn)["burn_evidence"] == _wanted(
            "schema-v12")["burn_evidence"]
    finally:
        conn.close()


@pytest.mark.parametrize("at", ["repositories", "key_escrow"])
def test_a_failure_in_the_middle_leaves_the_v12_catalog(
        at, tmp_path, monkeypatch):
    """At the first and at the last table built again."""
    db = _kept("schema-v12", tmp_path / "catalog.db")
    dump = sqlite3.connect(db)
    before = list(dump.iterdump())
    dump.close()
    real = migrate_v13._build_again

    def failing(conn, table, text):
        real(conn, table, text)
        if table == at:
            raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(migrate_v13, "_build_again", failing)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
        ensure_schema(conn)
    assert not conn.in_transaction
    assert get_schema_version(conn) == 12
    conn.close()
    after = sqlite3.connect(db)
    assert list(after.iterdump()) == before
    after.close()
    # The copy made before the upgrade is there, and the next try works.
    saved = tmp_path / "catalog.db.v12-before-upgrade"
    assert saved.is_file()
    monkeypatch.setattr(migrate_v13, "_build_again", real)
    conn = _upgraded(db)
    assert _answers(conn) == _wanted("schema-v12")
    conn.close()


def test_the_new_checks_refuse_what_the_code_never_writes(tmp_path):
    conn = _upgraded(_kept("schema-v12", tmp_path / "catalog.db"))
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


# ---------------------------------------------------------------------
# What v13 stores comes back from a disc
# ---------------------------------------------------------------------

def test_a_rebuild_keeps_the_date_of_a_password_change(tmp_path):
    disc = _v13_disc("schema-v12", tmp_path / "disc")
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
    from lcsas.db.volume_copies import destroy_copy, reinstate_copy

    conn = _upgraded(_kept("schema-v12", tmp_path / "catalog.db"))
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


def test_the_copy_before_the_upgrade_opens_with_the_older_shape(tmp_path):
    db = _kept("schema-v12", tmp_path / "catalog.db")
    shutil.copy(db, tmp_path / "as-it-was.db")
    _upgraded(db).close()
    saved = sqlite3.connect(tmp_path / "catalog.db.v12-before-upgrade")
    was = sqlite3.connect(tmp_path / "as-it-was.db")
    assert list(saved.iterdump()) == list(was.iterdump())
    saved.close()
    was.close()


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
    added = [name for name, _text in (
        *schema.V13_VOLUME_COLUMNS, *schema.V13_EVENT_COLUMNS)]
    assert [c for c in added if c not in section] == []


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
