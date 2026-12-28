"""Properties of the config join (``TableJoin``) on random archives.

Catalog rows and repository tables are drawn from small pools of names
and mirror paths, so that paths, names, catalog IDs and case collide
often.  Every archive must keep the join's invariants:

- I1: at most one table per repository, one repository per table;
- I2: ``table`` and ``config_names`` are the exact inverse of
  ``repository``, and a refused table is on neither side;
- I4: a retired repository is placed only by its mirror path or its
  catalog ID (no key files here: reads stop at PATHS);
- #1217: a table whose exact name is one active row's, and which no
  mirror path placed, is that row, unless a mirror path gave the row
  another table: no name in another case and no catalog ID takes it;
- rule (b), #1217: once key files are read, no table is placed by its
  name while its mirror holds another row's key file and not its own;
- I7: the order of the tables and of the rows changes nothing;
- I8: ``find(t)`` is ``repository(t)`` for a table name, and
  ``find(ref(r))`` is ``r`` for every row whose catalog ID is not
  itself the name of a table placed elsewhere;
- #1160 decision 13: a table no step places whose name is a retired
  row's (and no active row's or catalog ID) is refused, and
  ``find`` of it raises; only ``named_table`` (advice text) reads it.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from hypothesis import given
from hypothesis import strategies as st

from lcsas.config.settings import LCSASConfig, RepositoryConfig
from lcsas.config.table_join import Reads, TableJoin, TableRefusedError
from lcsas.db.connection import get_memory_connection
from lcsas.db.repos import register_repo, set_repo_status
from lcsas.db.schema import create_all

from .hypothesis_profile import examples

NAMES = ["photos", "Photos", "docs", "pics"]
PATHS = ["", "/m/a", "/m/b", "/m/c"]
IDS = ["id-0", "id-1", "id-2", "id-3"]

_row = st.tuples(st.sampled_from(NAMES), st.sampled_from(PATHS),
                 st.booleans())
_rows = st.lists(_row, max_size=4)
_tables = st.dictionaries(
    st.sampled_from(NAMES + IDS[:2] + ["alpha"]),
    st.sampled_from(PATHS[1:] + ["/m/x"]), max_size=4)


def _catalog(rows: list[tuple[str, str, bool]], order: list[int]
             ) -> sqlite3.Connection:
    conn = get_memory_connection()
    create_all(conn)
    for i in order:
        name, path, retired = rows[i]
        register_repo(conn, IDS[i], name, path)
        if retired:
            set_repo_status(conn, IDS[i], "retired")
    return conn


def _config(tables: dict[str, str], order: list[str]) -> LCSASConfig:
    return LCSASConfig(
        mirror_base_path=Path("/mb"), staging_path=Path("/st"),
        db_path=Path("/c.db"),
        repositories={t: RepositoryConfig(name=t, mirror_path=Path(tables[t]))
                      for t in order},
    )


def _join(rows: list[tuple[str, str, bool]], tables: dict[str, str],
          reverse: bool = False) -> TableJoin:
    row_order = list(range(len(rows)))
    table_order = sorted(tables)
    if reverse:
        row_order.reverse()
        table_order.reverse()
    return TableJoin.of(_catalog(rows, row_order),
                        _config(tables, table_order), reads=Reads.PATHS)


@examples(100)
@given(_rows, _tables)
def test_the_join_is_one_to_one_and_its_own_inverse(
    rows: list[tuple[str, str, bool]], tables: dict[str, str],
) -> None:
    join = _join(rows, tables)
    names = join.config_names()
    assert len(set(names.values())) == len(names)  # I1
    for table in tables:
        if table in join.refused:
            assert table not in names.values()  # I2
            continue
        repo = join.repository(table)
        if repo is None:
            assert table not in names.values()
            continue
        cfg = join.table(repo.repo_id)
        assert cfg is not None and cfg.name == table  # I2
        assert names[repo.repo_id] == table
        if repo.status == "retired":  # I4
            assert join.evidence(table) in ("mirror path", "catalog ID")


@examples(100)
@given(_rows, _tables)
def test_an_exact_name_is_never_refused_for_a_later_step(
    rows: list[tuple[str, str, bool]], tables: dict[str, str],
) -> None:
    join = _join(rows, tables)
    by_path = {join.repository(t) for t in join.config_names().values()
               if join.evidence(t) == "mirror path"}
    paths = {r.mirror_path for r in join.repositories}
    for table, mirror in tables.items():
        named = [r for r in join.repositories
                 if r.name == table and r.status == "active"]
        if mirror in paths or len(named) != 1 or named[0] in by_path:
            continue
        assert join.repository(table) == named[0]


@examples(100)
@given(_rows, _tables, st.dictionaries(
    st.sampled_from([*PATHS[1:], "/m/x"]),
    st.lists(st.sampled_from(IDS), unique=True)))
def test_a_name_never_outweighs_the_key_files(
    rows: list[tuple[str, str, bool]], tables: dict[str, str],
    keys: dict[str, list[str]],
) -> None:
    """Row *id-N* records the key file ``key-id-N``; *keys* says whose
    each mirror holds.  No file is read."""
    conn = _catalog(rows, list(range(len(rows))))
    conn.execute("UPDATE repositories SET encryption_key_id = "
                 "'key-' || repo_id")
    with patch("lcsas.utils.fs.read_repo_key_ids",
               lambda m: [f"key-{i}" for i in keys.get(str(m), [])]):
        join = TableJoin.of(conn, _config(tables, sorted(tables)),
                            reads=Reads.KEY_FILES)
    known = {r.repo_id for r in join.repositories}
    for table, mirror in tables.items():
        if join.evidence(table) != "name":
            continue
        repo = join.repository(table)
        assert repo is not None
        held = known & set(keys.get(mirror, []))
        assert not held or repo.repo_id in held


@examples(100)
@given(_rows, _tables)
def test_order_changes_nothing(
    rows: list[tuple[str, str, bool]], tables: dict[str, str],
) -> None:
    one, two = _join(rows, tables), _join(rows, tables, reverse=True)
    assert one.config_names() == two.config_names()  # I7
    assert dict(one.refused) == dict(two.refused)


@examples(100)
@given(_rows, _tables)
def test_find_and_ref_round_trip(
    rows: list[tuple[str, str, bool]], tables: dict[str, str],
) -> None:
    join = _join(rows, tables)
    for table in tables:  # I8, first half
        try:
            want = join.repository(table)
        except TableRefusedError as exc:
            try:
                join.find(table)
            except TableRefusedError as again:
                assert str(again) == str(exc)
            else:
                raise AssertionError(f"find({table!r}) did not refuse")
            continue
        assert join.find(table) is want
    names = join.config_names()
    for repo in join.repositories:  # I8, second half
        rid = repo.repo_id
        if rid in tables and names.get(rid) != rid:
            continue  # its ID is a table placed elsewhere: no word left
        assert join.find(join.ref(rid)) is repo


@examples(100)
@given(_rows, _tables)
def test_a_table_named_after_a_retired_row_is_refused(
    rows: list[tuple[str, str, bool]], tables: dict[str, str],
) -> None:
    join = _join(rows, tables)
    placed = set(join.config_names().values())
    ids = {r.repo_id for r in join.repositories}
    active = {r.name.lower() for r in join.repositories
              if r.status == "active"}
    for table in tables:
        if table in placed or table in ids or table.lower() in active:
            continue
        if any(r.status == "retired" and r.name.lower() == table.lower()
               for r in join.repositories):
            assert table in join.refused
            with pytest.raises(TableRefusedError):
                join.find(table)
    for repo in join.repositories:
        named = join.named_table(repo.repo_id)
        if named is not None:
            assert repo.status == "retired"
            assert named.name in join.refused
            assert join.table(repo.repo_id) is None
