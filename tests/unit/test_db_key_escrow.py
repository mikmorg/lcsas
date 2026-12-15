"""Tests for db/key_escrow.py — the durable split record (KEY-08)."""

from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.db.connection import get_memory_connection
from lcsas.db.key_escrow import (
    EscrowDriftError,
    clear_split,
    detect_escrow_drift,
    get_split,
    get_split_for_repo,
    record_split,
)
from lcsas.db.repos import register_repo
from lcsas.db.schema import (
    CURRENT_SCHEMA_VERSION,
    create_all,
    get_schema_version,
    migrate,
)


@pytest.fixture
def conn():
    c = get_memory_connection()
    create_all(c)
    yield c
    c.close()


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------


def test_record_and_get(conn):
    rec = record_split(conn, "family", 3, 5, 4242)
    assert rec.repo_id == "family"
    assert (rec.threshold, rec.shares, rec.slip39_id) == (3, 5, 4242)
    assert rec.split_at  # ISO timestamp set

    got = get_split(conn, "family")
    assert got == rec


def test_get_missing_returns_none(conn):
    assert get_split(conn, "ghost") is None


def test_record_replace_on_rotation(conn):
    record_split(conn, "family", 2, 5, 111)
    record_split(conn, "family", 3, 7, 222)  # re-split (rotation)
    got = get_split(conn, "family")
    assert (got.threshold, got.shares, got.slip39_id) == (3, 7, 222)
    # Still a single row for the repo.
    rows = conn.execute(
        "SELECT COUNT(*) FROM key_escrow WHERE repo_id = 'family'"
    ).fetchone()[0]
    assert rows == 1


def test_clear_split(conn):
    record_split(conn, "family", 2, 5, 111)
    clear_split(conn, "family")
    assert get_split(conn, "family") is None
    clear_split(conn, "family")  # idempotent / no-op


def test_get_split_tolerates_missing_table():
    """v≤8 / pre-migration catalogs lack the table → get_split returns None."""
    c = get_memory_connection()
    # No create_all: the key_escrow table does not exist.
    assert get_split(c, "family") is None
    clear_split(c, "family")  # also a no-op, no crash
    c.close()


# ---------------------------------------------------------------------------
# Drift detection
# ---------------------------------------------------------------------------


def test_no_drift_single_key(conn):
    # No record, config says no split → consistent.
    assert detect_escrow_drift(
        conn, ["family"], config_split=False,
        config_threshold=2, config_shares=5,
    ) is None


def test_no_drift_matching_split(conn):
    record_split(conn, "family", 3, 5, 1)
    assert detect_escrow_drift(
        conn, ["family"], config_split=True,
        config_threshold=3, config_shares=5,
    ) is None


def test_drift_config_true_no_record(conn):
    msg = detect_escrow_drift(
        conn, ["family"], config_split=True,
        config_threshold=2, config_shares=5,
    )
    assert msg is not None
    assert "split=true" in msg and "no split" in msg


def test_drift_kn_mismatch(conn):
    record_split(conn, "family", 3, 5, 1)
    msg = detect_escrow_drift(
        conn, ["family"], config_split=True,
        config_threshold=2, config_shares=5,
    )
    assert msg is not None
    assert "2-of-5" in msg and "3-of-5" in msg


def test_drift_record_but_config_false(conn):
    record_split(conn, "family", 3, 5, 1)
    msg = detect_escrow_drift(
        conn, ["family"], config_split=False,
        config_threshold=2, config_shares=5,
    )
    assert msg is not None
    assert "split=false" in msg and "3-of-5" in msg


# ---------------------------------------------------------------------------
# #571: splits keyed by the catalog repo_id (a UUID), legacy name-keyed rows
# ---------------------------------------------------------------------------

# A repo_id the way `lcsas repo add` makes one: a UUID, not the name.
FAMILY_ID = "0b6e2d44-9c1f-4a7e-8d35-61f0c2a9b7e4"


@pytest.fixture
def uuid_conn(conn):
    register_repo(conn, FAMILY_ID, "family", "/mnt/mirror/family")
    return conn


def test_get_split_for_repo_finds_record_under_repo_id(uuid_conn):
    record_split(uuid_conn, FAMILY_ID, 3, 5, 1)
    rec = get_split_for_repo(uuid_conn, FAMILY_ID)
    assert rec is not None
    assert (rec.repo_id, rec.threshold, rec.shares) == (FAMILY_ID, 3, 5)


def test_get_split_for_repo_honours_legacy_name_keyed_record(uuid_conn):
    """Builds before #571 recorded the split under the repository's name."""
    record_split(uuid_conn, "family", 2, 4, 9)
    rec = get_split_for_repo(uuid_conn, FAMILY_ID)
    assert rec is not None
    assert (rec.repo_id, rec.threshold, rec.shares) == ("family", 2, 4)


def test_get_split_for_repo_prefers_repo_id_over_legacy_name(uuid_conn):
    record_split(uuid_conn, "family", 2, 4, 9)
    record_split(uuid_conn, FAMILY_ID, 3, 5, 1)
    rec = get_split_for_repo(uuid_conn, FAMILY_ID)
    assert rec is not None
    assert (rec.repo_id, rec.threshold, rec.shares) == (FAMILY_ID, 3, 5)


def test_get_split_for_repo_none_when_nothing_recorded(uuid_conn):
    assert get_split_for_repo(uuid_conn, FAMILY_ID) is None
    # An unregistered repo_id has no name to fall back to.
    assert get_split_for_repo(uuid_conn, "not-registered") is None


def test_get_split_for_repo_tolerates_missing_tables():
    c = get_memory_connection()  # no schema at all
    assert get_split_for_repo(c, FAMILY_ID) is None
    c.close()


def test_drift_honours_legacy_name_keyed_record(uuid_conn):
    record_split(uuid_conn, "family", 3, 5, 1)
    assert detect_escrow_drift(
        uuid_conn, [FAMILY_ID], config_split=True,
        config_threshold=3, config_shares=5,
    ) is None
    msg = detect_escrow_drift(
        uuid_conn, [FAMILY_ID], config_split=False,
        config_threshold=2, config_shares=5,
    )
    assert msg is not None
    assert "split=false" in msg and "3-of-5" in msg


def test_drift_names_repository_by_name_not_uuid(uuid_conn):
    msg = detect_escrow_drift(
        uuid_conn, [FAMILY_ID], config_split=True,
        config_threshold=2, config_shares=5,
    )
    assert msg is not None
    assert msg.startswith("password split drift for repository 'family':")
    assert "'lcsas --config ... password split --repo family'" in msg
    assert FAMILY_ID not in msg

    record_split(uuid_conn, FAMILY_ID, 3, 5, 1)
    for split, k in ((True, 2), (False, 2)):
        msg = detect_escrow_drift(
            uuid_conn, [FAMILY_ID], config_split=split,
            config_threshold=k, config_shares=5,
        )
        assert msg is not None
        assert msg.startswith("password split drift for repository 'family':")
        assert FAMILY_ID not in msg


def test_drift_with_the_typed_globals_prints_commands_that_run(uuid_conn):
    """PR #1244 review: the estate card passes the owner's --config, and
    every command in the sentence then runs as printed, --repo included;
    without it (stage) the text is unchanged."""
    typed = " --config /home/me/lcsas.toml"
    msg = detect_escrow_drift(
        uuid_conn, [FAMILY_ID], config_split=True,
        config_threshold=2, config_shares=5, commands=typed,
    )
    assert msg is not None
    assert ("'lcsas --config /home/me/lcsas.toml password split --repo "
            "family --record-existing --share-file <card>'") in msg
    assert "lcsas --config ..." not in msg

    record_split(uuid_conn, FAMILY_ID, 3, 5, 1)
    msg = detect_escrow_drift(
        uuid_conn, [FAMILY_ID], config_split=True,
        config_threshold=2, config_shares=5, commands=typed,
    )
    assert msg is not None
    assert ("Re-run 'lcsas --config /home/me/lcsas.toml password split "
            "--repo family' or fix") in msg
    msg = detect_escrow_drift(
        uuid_conn, [FAMILY_ID], config_split=False,
        config_threshold=2, config_shares=5, commands="",
    )
    assert msg is not None
    assert "run 'lcsas password unsplit --repo family'" in msg
    msg = detect_escrow_drift(
        uuid_conn, [FAMILY_ID], config_split=True,
        config_threshold=2, config_shares=5,
    )
    assert msg is not None
    assert "Re-run 'lcsas password split' or fix" in msg


def test_drift_names_unregistered_repo_by_its_id(conn):
    msg = detect_escrow_drift(
        conn, ["orphan-id"], config_split=True,
        config_threshold=2, config_shares=5,
    )
    assert msg is not None
    assert msg.startswith("password split drift for repository 'orphan-id':")


def test_escrow_drift_error_is_runtime_error():
    assert issubclass(EscrowDriftError, RuntimeError)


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
    record_split(c, "family", 2, 5, 7)
    assert get_split(c, "family").shares == 5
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


def test_drift_check_refuses_split_for_without_config_names(conn):
    """A per-table resolver with no join to read it by would be ignored
    in silence; the call is refused instead."""
    with pytest.raises(TypeError, match="split_for needs config_names"):
        detect_escrow_drift(conn, [], config_split=False, config_threshold=2,
                            config_shares=3,
                            split_for=lambda _key: (False, 2, 3))
