"""Tests for db/password_state.py — the recorded split, split drift and the
other password state of each repository (KEY-08, #1160 C2)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from lcsas.config.settings import LCSASConfig
from lcsas.db.connection import get_memory_connection
from lcsas.db.password_state import (
    Split,
    SplitDate,
    SplitDriftError,
    password_states,
    set_split,
)
from lcsas.db.repos import register_repo
from lcsas.db.schema import (
    CURRENT_SCHEMA_VERSION,
    create_all,
    get_schema_version,
    migrate,
)

AT = "2024-05-06T07:08:09.123+00:00"


def _split(k: int, n: int, split_id: int, at: str = AT) -> Split:
    return Split(k, n, split_id, SplitDate(at))


def _raw_row(conn: sqlite3.Connection, key: str, k: int, n: int,
             split_id: int, at: str = AT) -> None:
    """A ``key_escrow`` row under *key*, as the catalog stores it (a
    name-keyed one is what builds before #571 wrote)."""
    conn.execute(
        "INSERT INTO key_escrow (repo_id, threshold, shares, slip39_id, "
        "split_at) VALUES (?, ?, ?, ?, ?)", (key, k, n, split_id, at))
    conn.commit()


def _raw(conn: sqlite3.Connection, key: str) -> tuple[object, ...] | None:
    row = conn.execute(
        "SELECT threshold, shares, slip39_id, split_at FROM key_escrow "
        "WHERE repo_id = ?", (key,)).fetchone()
    return None if row is None else tuple(row)


def _config(tmp_path: Path, *, split: bool, k: int = 2, n: int = 5
            ) -> LCSASConfig:
    return LCSASConfig(
        mirror_base_path=tmp_path, staging_path=tmp_path,
        db_path=tmp_path / "catalog.db",
        key_split=split, key_threshold=k, key_shares=n,
    )


@pytest.fixture
def conn():
    c = get_memory_connection()
    create_all(c)
    register_repo(c, "family", "family", "/mnt/mirror/family")
    yield c
    c.close()


# ---------------------------------------------------------------------------
# set_split and the record
# ---------------------------------------------------------------------------


def test_record_and_read(conn):
    assert set_split(conn, "family", _split(3, 5, 4242)) is None
    rec = password_states(conn).record_for("family")
    assert rec == _split(3, 5, 4242)
    assert str(rec.made) == AT


def test_split_date_now_is_an_instant():
    made = SplitDate.now()
    assert made.precision == "instant"
    assert str(made) == made.stored and made.day_text == made.stored[:10]


def test_a_card_day_prints_as_stored():
    made = SplitDate("2022-02-02T00:00:00.000+00:00")
    assert made.precision == "day"
    assert str(made) == "2022-02-02T00:00:00.000+00:00"
    assert made.day_text == "2022-02-02"


def test_missing_returns_none(conn):
    assert password_states(conn).record_for("ghost") is None
    assert password_states(conn).get("family").record is None


def test_record_replace_on_rotation(conn):
    set_split(conn, "family", _split(2, 5, 111))
    old = set_split(conn, "family", _split(3, 7, 222))  # re-split (rotation)
    assert old == _split(2, 5, 111)
    got = password_states(conn).record_for("family")
    assert (got.k, got.n, got.split_id) == (3, 7, 222)
    # Still a single row for the repo.
    rows = conn.execute(
        "SELECT COUNT(*) FROM key_escrow WHERE repo_id = 'family'"
    ).fetchone()[0]
    assert rows == 1


def test_clear_split(conn):
    set_split(conn, "family", _split(2, 5, 111))
    assert set_split(conn, "family", None) == _split(2, 5, 111)
    assert password_states(conn).record_for("family") is None
    assert set_split(conn, "family", None) is None  # idempotent / no-op


def test_set_split_refuses_what_it_cannot_record(conn):
    with pytest.raises(ValueError, match="not in the catalog"):
        set_split(conn, "ghost", _split(2, 3, 1))
    with pytest.raises(ValueError, match="not a recordable split"):
        set_split(conn, "family", Split(2, 3))  # the config's: no ID, no date
    with pytest.raises(ValueError, match="not a recordable split"):
        set_split(conn, "family", _split(4, 3, 1))


def test_read_tolerates_missing_table():
    """v≤8 / pre-migration catalogs lack the table → no record."""
    c = get_memory_connection()
    create_all(c)
    register_repo(c, "family", "family", "/mnt/mirror/family")
    c.execute("DROP TABLE key_escrow")
    states = password_states(c)
    assert states.record_for("family") is None
    assert not states.can_record
    assert set_split(c, "family", None) is None  # also a no-op, no crash
    c.close()


# ---------------------------------------------------------------------------
# Drift detection
# ---------------------------------------------------------------------------


def _drift(conn, tmp_path, repo_id, **config):
    states = password_states(conn, _config(tmp_path, **config))
    return states.first_drift(within=[repo_id])


def test_no_drift_single_key(conn, tmp_path):
    # No record, config says no split → consistent.
    assert _drift(conn, tmp_path, "family", split=False) is None


def test_no_drift_matching_split(conn, tmp_path):
    set_split(conn, "family", _split(3, 5, 1))
    assert _drift(conn, tmp_path, "family", split=True, k=3, n=5) is None


def test_drift_config_true_no_record(conn, tmp_path):
    drift = _drift(conn, tmp_path, "family", split=True)
    assert drift is not None and drift.kind == "unrecorded"
    assert "split=true" in drift.text and "no split" in drift.text


def test_drift_kn_mismatch(conn, tmp_path):
    set_split(conn, "family", _split(3, 5, 1))
    drift = _drift(conn, tmp_path, "family", split=True)
    assert drift is not None and drift.kind == "mismatch"
    assert "2-of-5" in drift.text and "3-of-5" in drift.text
    assert f"split on {AT}." in drift.text


def test_drift_record_but_config_false(conn, tmp_path):
    set_split(conn, "family", _split(3, 5, 1))
    drift = _drift(conn, tmp_path, "family", split=False)
    assert drift is not None and drift.kind == "unconfigured"
    assert "split=false" in drift.text and "3-of-5" in drift.text


def test_the_state_carries_the_drift_of_an_active_repository(conn, tmp_path):
    states = password_states(conn, _config(tmp_path, split=True))
    state = states.get("family")
    assert state is not None and state.active
    assert state.drift == states.first_drift()
    assert password_states(conn).get("family").drift is None  # no config


# ---------------------------------------------------------------------------
# #571: splits keyed by the catalog repo_id (a UUID), legacy name-keyed rows
# ---------------------------------------------------------------------------

# A repo_id the way `lcsas repo add` makes one: a UUID, not the name.
FAMILY_ID = "0b6e2d44-9c1f-4a7e-8d35-61f0c2a9b7e4"


@pytest.fixture
def uuid_conn():
    c = get_memory_connection()
    create_all(c)
    register_repo(c, FAMILY_ID, "family", "/mnt/mirror/family")
    yield c
    c.close()


def test_record_found_under_repo_id(uuid_conn):
    set_split(uuid_conn, FAMILY_ID, _split(3, 5, 1))
    rec = password_states(uuid_conn).record_for(FAMILY_ID)
    assert rec is not None
    assert (rec.k, rec.n) == (3, 5)
    assert _raw(uuid_conn, FAMILY_ID) == (3, 5, 1, AT)


def test_record_honours_legacy_name_keyed_record(uuid_conn):
    """Builds before #571 recorded the split under the repository's name."""
    _raw_row(uuid_conn, "family", 2, 4, 9)
    rec = password_states(uuid_conn).record_for(FAMILY_ID)
    assert rec is not None
    assert (rec.k, rec.n) == (2, 4)


def test_record_prefers_repo_id_over_legacy_name(uuid_conn):
    _raw_row(uuid_conn, "family", 2, 4, 9)
    _raw_row(uuid_conn, FAMILY_ID, 3, 5, 1)
    rec = password_states(uuid_conn).record_for(FAMILY_ID)
    assert rec is not None
    assert (rec.k, rec.n) == (3, 5)


def test_set_split_drops_the_legacy_name_keyed_record(uuid_conn):
    _raw_row(uuid_conn, "family", 2, 4, 9)
    set_split(uuid_conn, FAMILY_ID, _split(3, 5, 1))
    assert _raw(uuid_conn, "family") is None
    _raw_row(uuid_conn, "family", 2, 4, 9)
    set_split(uuid_conn, FAMILY_ID, None)
    assert uuid_conn.execute("SELECT COUNT(*) FROM key_escrow").fetchone()[0] == 0


def test_set_split_with_a_legacy_key_drops_that_row_only(uuid_conn):
    """``password split``: the row under the word typed after --repo goes,
    unless that word is a repository's ID; the catalog name's row stays."""
    _raw_row(uuid_conn, "family", 2, 4, 9)
    _raw_row(uuid_conn, "fam", 2, 4, 9)
    set_split(uuid_conn, FAMILY_ID, _split(3, 5, 1), legacy_key="fam")
    assert _raw(uuid_conn, "fam") is None
    assert _raw(uuid_conn, "family") == (2, 4, 9, AT)
    set_split(uuid_conn, FAMILY_ID, _split(3, 5, 1), legacy_key=FAMILY_ID)
    assert _raw(uuid_conn, FAMILY_ID) == (3, 5, 1, AT)


def test_set_split_keeps_a_name_that_is_another_repositorys_id(uuid_conn):
    register_repo(uuid_conn, "family-old", "family-old", "/mnt/old")
    uuid_conn.execute("UPDATE repositories SET name = 'family-old' "
                      "WHERE repo_id = ?", (FAMILY_ID,))
    _raw_row(uuid_conn, "family-old", 2, 4, 9)
    set_split(uuid_conn, FAMILY_ID, None)
    assert _raw(uuid_conn, "family-old") == (2, 4, 9, AT)


def test_record_none_when_nothing_recorded(uuid_conn):
    assert password_states(uuid_conn).record_for(FAMILY_ID) is None
    # An unregistered repo_id has no name to fall back to.
    assert password_states(uuid_conn).record_for("not-registered") is None


def test_read_tolerates_missing_tables():
    c = get_memory_connection()  # no schema at all
    states = password_states(c)
    assert states.record_for(FAMILY_ID) is None
    assert list(states) == []
    c.close()


def test_drift_honours_legacy_name_keyed_record(uuid_conn, tmp_path):
    _raw_row(uuid_conn, "family", 3, 5, 1)
    assert _drift(uuid_conn, tmp_path, FAMILY_ID, split=True, k=3, n=5) is None
    drift = _drift(uuid_conn, tmp_path, FAMILY_ID, split=False)
    assert drift is not None
    assert "split=false" in drift.text and "3-of-5" in drift.text


def test_drift_names_repository_by_name_not_uuid(uuid_conn, tmp_path):
    drift = _drift(uuid_conn, tmp_path, FAMILY_ID, split=True)
    assert drift is not None
    msg = drift.text
    assert msg.startswith("password split drift for repository 'family':")
    assert "'lcsas --config ... password split --repo family'" in msg
    assert FAMILY_ID not in msg

    set_split(uuid_conn, FAMILY_ID, _split(3, 5, 1))
    for split in (True, False):
        drift = _drift(uuid_conn, tmp_path, FAMILY_ID, split=split)
        assert drift is not None
        assert drift.text.startswith(
            "password split drift for repository 'family':")
        assert FAMILY_ID not in drift.text


def test_drift_with_the_typed_globals_prints_commands_that_run(
    uuid_conn, tmp_path,
):
    """PR #1244 review: the estate card passes the owner's --config, and
    every command in the sentence then runs as printed, --repo included;
    without it (stage) the text is unchanged."""
    typed = " --config /home/me/lcsas.toml"
    drift = _drift(uuid_conn, tmp_path, FAMILY_ID, split=True)
    assert drift is not None
    msg = drift.message(typed)
    assert ("'lcsas --config /home/me/lcsas.toml password split --repo "
            "family --record-existing --share-file <card>'") in msg
    assert "lcsas --config ..." not in msg

    set_split(uuid_conn, FAMILY_ID, _split(3, 5, 1))
    drift = _drift(uuid_conn, tmp_path, FAMILY_ID, split=True)
    assert drift is not None
    assert ("Re-run 'lcsas --config /home/me/lcsas.toml password split "
            "--repo family' or fix") in drift.message(typed)
    assert "Re-run 'lcsas password split' or fix" in drift.text
    drift = _drift(uuid_conn, tmp_path, FAMILY_ID, split=False)
    assert drift is not None
    assert "run 'lcsas password unsplit --repo family'" in drift.message("")


def test_drift_names_unregistered_repo_by_its_id(conn, tmp_path):
    drift = _drift(conn, tmp_path, "orphan-id", split=True)
    assert drift is not None
    assert drift.text.startswith(
        "password split drift for repository 'orphan-id':")


def test_split_drift_error_is_runtime_error():
    assert issubclass(SplitDriftError, RuntimeError)


# ---------------------------------------------------------------------------
# Migration v8 → v9
# ---------------------------------------------------------------------------


def _v8_catalog():
    """A v8 catalog: the current schema minus key_escrow, version pinned to 8."""
    c = get_memory_connection()
    create_all(c)  # builds the current schema
    # Roll back to a v8 shape: drop the v9-only table and rewrite the version.
    c.execute("DROP TABLE key_escrow")
    c.execute("DELETE FROM schema_version")
    c.execute("INSERT INTO schema_version (version) VALUES (8)")
    c.commit()
    return c


def test_migrate_v8_to_v9_adds_table():
    c = _v8_catalog()
    assert get_schema_version(c) == 8
    tables = {
        r["name"] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert "key_escrow" not in tables

    migrate(c)

    # migrate() always runs through to the latest version; what this test
    # pins is that the v8 → v9 step creates key_escrow on the way.
    assert get_schema_version(c) == CURRENT_SCHEMA_VERSION
    tables = {
        r["name"] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert "key_escrow" in tables
    # Usable after migration.
    register_repo(c, "family", "family", "/mnt/mirror/family")
    set_split(c, "family", _split(2, 5, 7))
    assert password_states(c).record_for("family").n == 5
    c.close()


def test_migrate_v8_to_v9_preserves_existing_data():
    c = _v8_catalog()
    c.execute(
        "INSERT INTO repositories (repo_id, name, mirror_path) "
        "VALUES ('family', 'Family', '/mnt/mirror/family')"
    )
    c.commit()
    migrate(c)
    row = c.execute(
        "SELECT name FROM repositories WHERE repo_id = 'family'"
    ).fetchone()
    assert row["name"] == "Family"
    c.close()


# ---------------------------------------------------------------------------
# Rebuild from a disc catalog lacking key_escrow (KEY-08 compat note)
# ---------------------------------------------------------------------------


def test_rebuild_from_disc_catalog_without_key_escrow(tmp_path: Path):
    """A v≤8 disc catalog (no key_escrow) merges without error; the rebuilt
    catalog still gains the table from its own fresh schema."""
    from lcsas.db.connection import get_connection, locked_connection
    from lcsas.db.rebuild import rebuild_catalog

    # Build a mounted "disc" directory with a v8 catalog.db (no key_escrow).
    disc_dir = tmp_path / "disc1"
    disc_dir.mkdir()
    disc_db = disc_dir / "catalog.db"
    dc = get_connection(disc_db)
    create_all(dc)
    dc.execute("DROP TABLE key_escrow")
    dc.execute("DELETE FROM schema_version")
    dc.execute("INSERT INTO schema_version (version) VALUES (8)")
    dc.execute(
        "INSERT INTO repositories (repo_id, name, mirror_path) "
        "VALUES ('family', 'Family', '/mnt/mirror/family')"
    )
    dc.commit()
    dc.close()

    target_db = tmp_path / "rebuilt.db"
    result = rebuild_catalog([disc_dir], target_db)
    assert result.ok, result.errors
    assert result.repositories_merged == 1

    with locked_connection(target_db) as tc:
        tables = {
            r["name"] for r in tc.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "key_escrow" in tables  # rebuilt catalog has fresh v9 schema
        repo = tc.execute(
            "SELECT name FROM repositories WHERE repo_id = 'family'"
        ).fetchone()
        assert repo["name"] == "Family"
