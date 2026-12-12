"""Characterization tests for #1156: a config table reused by name.

Each xfail test asserts the CORRECT behaviour and is marked
``xfail(strict=True, raises=AssertionError)``: it fails today on its own
assert, and turns into an XPASS failure when the fix lands.  The fixing
PR removes the mark.  Any other exception (a setup slip, a changed
signature) is a hard failure, never a quiet xfail.

(a) The owner retires ``photos`` (``id-old``, mirror ``photos``), removes
its table, adds ``photos-2`` (``id-new``, mirror ``photos-new``) and keeps
the config key: ``[repos.photos] mirror_path = photos-new``.  The table
places on ``id-new`` by path (right); the retired row must not then take
the same table by name.

(b) ``join_config_tables`` places two tables on one repository when one
matches by path and the other by name.

The probes these come from are quoted in the issue.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

import pytest

from lcsas.burn.orchestrator import password_changes
from lcsas.config.mirrors import (
    config_for_repo,
    mirror_path,
    mirror_paths,
    retired_mirror_line,
)
from lcsas.config.settings import LCSASConfig, RepositoryConfig
from lcsas.db.connection import get_memory_connection
from lcsas.db.key_escrow import (
    config_names_by_repo_id,
    record_split,
    recorded_splits_by_name,
)
from lcsas.db.models import Repository
from lcsas.db.repos import (
    ConfigJoin,
    get_repo,
    join_config_tables,
    register_repo,
    set_repo_status,
)
from lcsas.db.schema import create_all
from tests.unit.test_config_join import KEY_A, KEY_B, _mirror

XFAIL_1156 = pytest.mark.xfail(
    strict=True, raises=AssertionError,
    reason="#1156: a retired repository joins a reused config table by name",
)
XFAIL_1156_TWO_TABLES = pytest.mark.xfail(
    strict=True, raises=AssertionError,
    reason="#1156: join_config_tables places two tables on one repository",
)


@dataclass
class Reused:
    conn: sqlite3.Connection
    config: LCSASConfig
    old_mirror: Path
    new_mirror: Path
    old: Repository


@pytest.fixture
def reused(tmp_path: Path) -> Reused:
    """The issue's four steps, as the catalog and config are after them."""
    old_mirror = _mirror(tmp_path, "photos", KEY_A)
    new_mirror = _mirror(tmp_path, "photos-new", KEY_B)
    for m in (old_mirror, new_mirror):
        (m / "data").mkdir()
    conn = get_memory_connection()
    create_all(conn)
    register_repo(conn, "id-old", "photos", str(old_mirror), KEY_A)
    set_repo_status(conn, "id-old", "retired")
    register_repo(conn, "id-new", "photos-2", str(new_mirror), KEY_B)
    config = LCSASConfig(
        mirror_base_path=tmp_path, staging_path=tmp_path / "staging",
        db_path=tmp_path / "catalog.db",
        repositories={"photos": RepositoryConfig(
            name="photos", mirror_path=new_mirror,
            password_file=tmp_path / "pw",
        )},
    )
    return Reused(conn, config, old_mirror, new_mirror,
                  get_repo(conn, "id-old"))


def _mirrors(r: Reused) -> dict[str, Path]:
    return {k: c.mirror_path for k, c in r.config.repositories.items()}


# ---------------------------------------------------------------------------
# (a) A retired repository joined by name only
# ---------------------------------------------------------------------------


def test_the_table_joins_the_new_set(reused: Reused) -> None:
    """Control, right today: the reused key places on the new set."""
    join = join_config_tables(reused.conn, _mirrors(reused))
    assert {k: r.repo_id for k, r in join.placed.items()} == {
        "photos": "id-new"}
    assert join.refused == {}
    assert config_names_by_repo_id(reused.conn, _mirrors(reused)).get(
        "id-new") == "photos"


@XFAIL_1156
def test_config_for_repo_gives_the_retired_set_no_table(
    reused: Reused,
) -> None:
    cfg = config_for_repo(reused.config, "photos", str(reused.old_mirror))
    # Today: the [repos.photos] table, whose mirror is photos-new.
    assert cfg is None or cfg.mirror_path != reused.new_mirror


@XFAIL_1156
def test_mirror_path_of_the_retired_set_is_not_the_new_mirror(
    reused: Reused,
) -> None:
    assert mirror_path(reused.config, reused.old) != reused.new_mirror


@XFAIL_1156
def test_mirror_paths_give_the_retired_set_not_the_new_mirror(
    reused: Reused,
) -> None:
    """Every stage hands these to ``inject_metadata``: today
    ``metadata/id-old/`` on each new disc would hold photos-2's files."""
    paths = mirror_paths(reused.conn, reused.config)
    assert paths.get("id-new") == reused.new_mirror
    # The fix may fall back to the catalog's old path, or leave it out.
    assert paths.get("id-old") != reused.new_mirror


@XFAIL_1156
def test_config_names_do_not_map_the_retired_set_to_the_table(
    reused: Reused,
) -> None:
    names = config_names_by_repo_id(reused.conn, _mirrors(reused))
    assert names.get("id-old") != "photos"


@XFAIL_1156
def test_stage_preflight_reports_no_password_change_for_the_retired_set(
    reused: Reused,
) -> None:
    """``_password_change_preflight``'s call: today it reports id-old with
    photos-2's key, which a stage would then write into id-old's row."""
    changes = password_changes(
        reused.conn, mirror_paths(reused.conn, reused.config), {})
    assert [c for c in changes if c.repo_id == "id-old"] == []


@XFAIL_1156
def test_the_retired_sets_split_is_not_handed_to_the_new_table(
    reused: Reused,
) -> None:
    """Read by the estate card and the meta disc: today the new, unsplit
    'photos' would be called split 2-of-3."""
    record_split(reused.conn, "id-old", 2, 3, 1)
    assert "photos" not in recorded_splits_by_name(
        reused.conn, _mirrors(reused))


@XFAIL_1156
def test_retired_mirror_line_does_not_name_the_new_mirror(
    reused: Reused,
) -> None:
    line = retired_mirror_line(reused.config, reused.old)
    assert str(reused.new_mirror) not in line


@XFAIL_1156
def test_retired_mirror_line_does_not_advise_activating_by_the_reused_key(
    reused: Reused,
) -> None:
    """``repo activate photos`` resolves with [repos.photos]'s mirror
    first (``_cmd_repo_set_status``), so it finds id-new, "already
    active".  A fix that only corrects the path keeps this one xfail."""
    line = retired_mirror_line(reused.config, reused.old)
    assert "repo activate photos'" not in line


# ---------------------------------------------------------------------------
# (b) Two tables on one repository, one by path and one by name
# ---------------------------------------------------------------------------


def _path_and_name(tmp_path: Path) -> ConfigJoin:
    conn = get_memory_connection()
    create_all(conn)
    register_repo(conn, "id-p", "photos", str(tmp_path / "photos"), "kold")
    return join_config_tables(conn, {
        "family": tmp_path / "photos",  # by path
        "photos": tmp_path / "x",       # by name
    })


@XFAIL_1156_TWO_TABLES
def test_join_places_no_two_tables_on_one_repository(tmp_path: Path) -> None:
    """Today both land on id-p: scan would register x's packs under it."""
    join = _path_and_name(tmp_path)
    placed_ids = [r.repo_id for r in join.placed.values()]
    assert len(placed_ids) == len(set(placed_ids)), join.placed


@XFAIL_1156_TWO_TABLES
def test_join_refuses_one_of_two_tables_on_one_repository(
    tmp_path: Path,
) -> None:
    """Which table is refused (or both) is the fix's to say."""
    join = _path_and_name(tmp_path)
    assert join.refused
