"""#1156: a config table reused by name.

These were characterization tests (``xfail(strict=True)``) of the bug;
the config join (:class:`lcsas.config.table_join.TableJoin`) fixed it,
so the marks are gone and each test drives the join's interface.  The
fixture and every assert are as they were.

(a) The owner retires ``photos`` (``id-old``, mirror ``photos``), removes
its table, adds ``photos-2`` (``id-new``, mirror ``photos-new``) and keeps
the config key: ``[repos.photos] mirror_path = photos-new``.  The table
places on ``id-new`` by path (right); the retired row must not then take
the same table by name.

(b) The old ``join_config_tables`` placed two tables on one repository
when one matched by path and the other by name.

The probes these come from are quoted in the issue.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

import pytest

from lcsas.config.mirrors import (
    mirror_path,
    mirror_paths,
    retired_mirror_line,
)
from lcsas.config.settings import LCSASConfig, RepositoryConfig
from lcsas.config.table_join import Reads, TableJoin
from lcsas.db.connection import get_memory_connection
from lcsas.db.models import Repository
from lcsas.db.password_state import password_states
from lcsas.db.repos import (
    get_repo,
    register_repo,
    set_repo_status,
)
from lcsas.db.schema import create_all
from tests.unit.split_rows import write_split_row

KEY_A = "a" * 64
KEY_B = "b" * 64


def _mirror(root: Path, name: str, *keys: str) -> Path:
    mirror = root / name
    (mirror / "keys").mkdir(parents=True)
    for key in keys:
        (mirror / "keys" / key).write_text("{}")
    return mirror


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


def _join(r: Reused, reads: Reads = Reads.PATHS) -> TableJoin:
    """The join the burn makes (``Reads.PATHS``)."""
    return TableJoin.of(r.conn, r.config, reads=reads)


# ---------------------------------------------------------------------------
# (a) A retired repository joined by name only
# ---------------------------------------------------------------------------


def test_the_table_joins_the_new_set(reused: Reused) -> None:
    """Control, right today: the reused key places on the new set."""
    join = _join(reused, Reads.KEY_FILES)
    assert {t: rid for rid, t in join.config_names().items()} == {
        "photos": "id-new"}
    assert join.refused == {}
    assert _join(reused, Reads.NONE).config_names().get(
        "id-new") == "photos"


def test_the_join_gives_the_retired_set_no_table(
    reused: Reused,
) -> None:
    cfg = _join(reused).table("id-old")
    # Before the fix: the [repos.photos] table, whose mirror is photos-new.
    assert cfg is None or cfg.mirror_path != reused.new_mirror


def test_mirror_path_of_the_retired_set_is_not_the_new_mirror(
    reused: Reused,
) -> None:
    assert mirror_path(_join(reused), reused.old) != reused.new_mirror


def test_mirror_paths_give_the_retired_set_not_the_new_mirror(
    reused: Reused,
) -> None:
    """Every stage hands these to ``inject_metadata``: before the fix
    ``metadata/id-old/`` on each new disc would hold photos-2's files."""
    paths = mirror_paths(_join(reused))
    assert paths.get("id-new") == reused.new_mirror
    # The fix may fall back to the catalog's old path, or leave it out.
    assert paths.get("id-old") != reused.new_mirror


def test_config_names_do_not_map_the_retired_set_to_the_table(
    reused: Reused,
) -> None:
    names = _join(reused, Reads.NONE).config_names()
    assert names.get("id-old") != "photos"


def test_stage_preflight_reports_no_password_change_for_the_retired_set(
    reused: Reused,
) -> None:
    """``_password_change_preflight``'s call: before the fix it reported
    id-old with photos-2's key, which a stage would then write into
    id-old's row."""
    changes = password_states(
        reused.conn, None, _join(reused), keys="carried",
    ).password_changes()
    assert [c for c in changes if c.repo_id == "id-old"] == []


def test_the_retired_sets_split_is_not_handed_to_the_new_table(
    reused: Reused,
) -> None:
    """Read by the estate card and the meta disc: before the fix the new,
    unsplit 'photos' would be called split 2-of-3."""
    write_split_row(reused.conn, "id-old", 2, 3, 1)
    assert "photos" not in password_states(
        reused.conn, None, _join(reused, Reads.NONE)).card_recorded_kn()


def test_retired_mirror_line_does_not_name_the_new_mirror(
    reused: Reused,
) -> None:
    line = retired_mirror_line(_join(reused), reused.old)
    assert str(reused.new_mirror) not in line


def test_retired_mirror_line_does_not_advise_activating_by_the_reused_key(
    reused: Reused,
) -> None:
    """``repo activate photos`` means the [repos.photos] table's
    repository (#1160 decision 5), so it finds id-new, "already active":
    the line names the retired set by its catalog ID."""
    line = retired_mirror_line(_join(reused), reused.old)
    assert "repo activate photos'" not in line


# ---------------------------------------------------------------------------
# (b) Two tables on one repository, one by path and one by name
# ---------------------------------------------------------------------------


def _path_and_name(tmp_path: Path) -> TableJoin:
    conn = get_memory_connection()
    create_all(conn)
    register_repo(conn, "id-p", "photos", str(tmp_path / "photos"), "kold")
    tables = {"family": tmp_path / "photos",  # by path
              "photos": tmp_path / "x"}       # by name
    return TableJoin.of(conn, LCSASConfig(
        mirror_base_path=tmp_path, staging_path=tmp_path / "staging",
        db_path=tmp_path / "catalog.db",
        repositories={k: RepositoryConfig(name=k, mirror_path=m)
                      for k, m in tables.items()},
    ), reads=Reads.KEY_FILES)


def test_join_places_no_two_tables_on_one_repository(tmp_path: Path) -> None:
    """Before the fix both landed on id-p: scan would register x's packs
    under it."""
    join = _path_and_name(tmp_path)
    placed = {t: join.repository(t) for t in ("family", "photos")
              if t not in join.refused}
    placed_ids = [r.repo_id for r in placed.values() if r is not None]
    assert len(placed_ids) == len(set(placed_ids)), placed


def test_join_refuses_one_of_two_tables_on_one_repository(
    tmp_path: Path,
) -> None:
    """Which table is refused (or both) is the fix's to say."""
    join = _path_and_name(tmp_path)
    assert join.refused
