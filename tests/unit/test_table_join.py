"""The config join (:class:`lcsas.config.table_join.TableJoin`).

One ordered rule places each ``[repos.<name>]`` table on its catalog
repository: mirror path (lexical, then resolved), name (active rows),
catalog ID, name ignoring case (active rows), key file.  These tests
drive it through its interface only: ``of``, ``repository``,
``evidence``, ``table``, ``config_names``, ``find``, ``ref`` and
``refused``.  The #982 key-file cases moved here from
``test_config_join.py``, with their message asserts; the #1156 probes
are in ``test_config_join_1156.py``; the property test (I1, I2, I4, I7,
I8) is ``test_property_table_join.py``.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from lcsas.config.settings import LCSASConfig, RepositoryConfig
from lcsas.config.table_join import (
    Reads,
    RefusedTablesError,
    TableJoin,
    TableRefusedError,
)
from lcsas.db.connection import get_memory_connection
from lcsas.db.repos import register_repo, set_repo_status
from lcsas.db.schema import create_all

KEY_A = "a" * 64
KEY_B = "b" * 64


def mirror_with_keys(root: Path, name: str, *keys: str) -> Path:
    """A mirror folder whose ``keys/`` holds *keys*."""
    mirror = root / name
    (mirror / "keys").mkdir(parents=True)
    for key in keys:
        (mirror / "keys" / key).write_text("{}")
    return mirror


def catalog(*rows: tuple[str, str, str, str]) -> sqlite3.Connection:
    """Rows (repo_id, name, mirror path, key id), all active."""
    conn = get_memory_connection()
    create_all(conn)
    for repo_id, name, path, key_id in rows:
        register_repo(conn, repo_id, name, path, encryption_key_id=key_id)
    return conn


def config(root: Path, **tables: Path | str) -> LCSASConfig:
    return LCSASConfig(
        mirror_base_path=root / "mb", staging_path=root / "st",
        db_path=root / "catalog.db",
        repositories={k: RepositoryConfig(name=k, mirror_path=Path(v))
                      for k, v in tables.items()},
    )


def placed(join: TableJoin) -> dict[str, str]:
    """Table name -> catalog ID, from the reverse side (I2)."""
    return {t: rid for rid, t in join.config_names().items()}


#: What every refused line's reader is told below the lines.
_HINT = "Do what each line above says, then run the command again."

#: The end of a clash's sentence: its ways out.
_OTHER = (" If it is another catalog repository, give it that one's "
          "mirror_path, or its catalog ID as the table name ('lcsas repo "
          "list'); if the tables are one repository, keep only one of them")


def _other_or_new(mirror: Path | str) -> str:
    """:data:`_OTHER` of a table that clashes by its name, at *mirror*:
    it may also be a repository not registered yet."""
    return (f"{_OTHER}; if it is a repository the catalog does not have yet, "
            "rename the table to [repos.<new name>], a name no catalog "
            "repository has, and register it with 'lcsas repo add <new name> "
            f"{mirror}'.")


def _ways(
    mirror: Path | str, when: str = "that retired repository",
    then: str = "run 'lcsas repo activate id-r' to back it up again",
    *, scan: bool = False, keep: str = "it",
) -> str:
    """The numbered ways out of [repos.photos], refused for a retired
    repository's name (#1160 decision 13, #1217)."""
    ways = [f"if [repos.photos] is {when}, {then}",
            "if [repos.photos] is a repository the catalog does not have "
            "yet, rename the table to [repos.<new name>], a name no catalog "
            "repository has, and register it with 'lcsas repo add <new "
            f"name> {mirror}'",
            f"to keep {keep} retired, remove the [repos.photos] table"]
    if scan:
        ways.insert(0, f"if its mirror {mirror} holds the key files of a "
                       "catalog repository no other table is joined to, run "
                       "'lcsas scan', which joins the table to it by them")
    return "Do the first of these that fits: " + "; ".join(
        f"({n}) {way}" for n, way in enumerate(ways, 1)) + "."


# ---------------------------------------------------------------------------
# The rule, step by step
# ---------------------------------------------------------------------------


def test_mirror_path_then_name_then_catalog_id_then_case(
    tmp_path: Path,
) -> None:
    conn = catalog(("id-a", "photos", "/m/photos", ""),
                   ("id-b", "pics", "/m/other", ""),
                   ("id-c", "Docs", "/m/docs", ""),
                   ("id-d", "music", "/m/music", ""))
    join = TableJoin.of(conn, config(
        tmp_path,
        # By path, though the table is named like another row (#687).
        pics="/m/photos/",
        # By the catalog ID.
        **{"id-b": "/elsewhere/b"},
        # By the name ignoring case.
        docs="/elsewhere/docs",
        # By the name.
        music="/elsewhere/music",
    ), reads=Reads.NONE)
    assert placed(join) == {"pics": "id-a", "id-b": "id-b",
                            "docs": "id-c", "music": "id-d"}
    assert [join.evidence(t) for t in ("pics", "id-b", "docs", "music")] == [
        "mirror path", "catalog ID", "name", "name"]
    assert join.refused == {}


def test_blank_catalog_path_joins_by_name_never_the_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#958: a rebuilt catalog has no mirror paths; ``Path('')`` is the
    current folder, and run from inside a configured mirror it must not
    join that mirror's table."""
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.chdir(other)
    assert os.getcwd() == str(other)
    conn = catalog(("r1", "family", "", ""))
    for reads in Reads:
        join = TableJoin.of(conn, config(
            tmp_path, family=tmp_path / "family", other=other), reads=reads)
        assert placed(join) == {"family": "r1"}


def test_a_symlinked_mirror_joins_by_path_only_when_paths_are_read(
    tmp_path: Path,
) -> None:
    """I6: NONE and PATHS differ only through the resolved step."""
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    conn = catalog(("r1", "Family Photos", str(real), ""))
    cfg = config(tmp_path, alpha=tmp_path / "link")
    assert placed(TableJoin.of(conn, cfg, reads=Reads.NONE)) == {}
    join = TableJoin.of(conn, cfg, reads=Reads.PATHS)
    assert placed(join) == {"alpha": "r1"}
    assert join.evidence("alpha") == "mirror path"


def test_a_symlinked_table_is_unplaced_only_below_paths(
    tmp_path: Path,
) -> None:
    """#1184: a table at a symlink of the mirror path 'repo add' recorded
    (resolved), under another name, is unplaced at NONE as a table never
    registered is; only a join that resolves mirror paths tells them
    apart, so only such a join may say a table is not registered."""
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    conn = catalog(("r1", "Family Photos", str(real), ""))
    cfg = config(tmp_path, alpha=tmp_path / "link", newset=tmp_path / "new")
    none = TableJoin.of(conn, cfg, reads=Reads.NONE)
    assert none.unplaced_tables() == ("alpha", "newset")
    for reads in (Reads.PATHS, Reads.KEY_FILES):
        assert TableJoin.of(conn, cfg, reads=reads).unplaced_tables() == (
            "newset",)
    bounded = TableJoin.of(conn, cfg, reads=Reads.PATHS, probe_timeout=5.0)
    assert bounded.unplaced_tables() == ("newset",)
    assert bounded.unanswered == frozenset()


def test_a_probe_timeout_bounds_the_resolved_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#427, #1184: with ``probe_timeout``, a mirror path whose bounded
    probe does not answer is never resolved, and its table is in
    ``unanswered``, not in ``unplaced_tables``: whether it is registered
    is not known.  A catalog row whose mirror does not answer leaves every
    table the resolved step could not place undecided."""
    from lcsas.utils import fs

    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    stale = tmp_path / "stale"
    resolved: list[Path] = []
    real_resolve = Path.resolve

    def spy(self: Path, strict: bool = False) -> Path:
        resolved.append(self)
        return real_resolve(self, strict)

    def probe(path: Path, timeout: float) -> bool | None:
        assert 0 < timeout <= 5.0  # what is left of one bound
        return None if path == stale else path.is_dir()

    monkeypatch.setattr(Path, "resolve", spy)
    monkeypatch.setattr(fs, "is_dir_bounded", probe)

    # The table's own mirror does not answer.
    conn = catalog(("r1", "Family Photos", str(real), ""))
    cfg = config(tmp_path, alpha=tmp_path / "link", gone=stale,
                 newset=tmp_path / "new")
    join = TableJoin.of(conn, cfg, reads=Reads.PATHS, probe_timeout=5.0)
    assert placed(join) == {"alpha": "r1"}
    assert join.unanswered == frozenset({"gone"})
    assert dict(join.undecided) == {}
    assert join.unplaced_tables() == ("newset",)
    assert stale not in resolved

    # A catalog row's mirror does not answer: the table (a mirror that is
    # there) might be it.
    (tmp_path / "new").mkdir()
    resolved.clear()
    conn = catalog(("r1", "Family Photos", str(real), ""),
                   ("r2", "Old", str(stale), ""))
    cfg = config(tmp_path, alpha=tmp_path / "link", newset=tmp_path / "new")
    join = TableJoin.of(conn, cfg, reads=Reads.PATHS, probe_timeout=5.0)
    assert placed(join) == {"alpha": "r1"}
    assert join.unanswered == frozenset()
    assert dict(join.undecided) == {"newset": (str(stale),)}
    assert join.unplaced_tables() == ()
    assert stale not in resolved
    # Without a time bound nothing is unanswered.
    assert TableJoin.of(conn, cfg, reads=Reads.PATHS).unplaced_tables() == (
        "newset",)


def test_a_bounded_join_never_touches_a_retired_mirror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-tag D4-2, #1184: with ``probe_timeout`` a retired repository's
    mirror path is neither probed nor resolved, so a stale mount of a
    retired set leaves no table undecided."""
    from lcsas.utils import fs

    old = tmp_path / "old"
    resolved: list[Path] = []
    real_resolve = Path.resolve

    def spy(self: Path, strict: bool = False) -> Path:
        resolved.append(self)
        return real_resolve(self, strict)

    def probe(path: Path, timeout: float) -> bool | None:
        assert path != old, "a retired mirror was probed"
        return path.is_dir()

    monkeypatch.setattr(Path, "resolve", spy)
    monkeypatch.setattr(fs, "is_dir_bounded", probe)
    conn = catalog(("r1", "Family Photos", str(tmp_path / "fam"), ""),
                   ("r2", "Old", str(old), ""))
    set_repo_status(conn, "r2", "retired")
    cfg = config(tmp_path, newset=tmp_path / "new")
    join = TableJoin.of(conn, cfg, reads=Reads.PATHS, probe_timeout=5.0)
    assert join.unplaced_tables() == ("newset",)
    assert dict(join.undecided) == {}
    assert old not in resolved


def test_one_bound_for_every_probe_of_a_join(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``probe_timeout`` bounds the join, not each probe: once it is
    spent, no mirror is probed or resolved.  A table whose mirror was
    probed and did not answer is in ``unanswered``; one never probed is
    ``out_of_time``, undecided on the mirror that did not answer, and
    never said not to answer itself."""
    from types import SimpleNamespace

    from lcsas.config import table_join
    from lcsas.utils import fs

    clock = [100.0]
    probed: list[Path] = []

    def probe(path: Path, timeout: float) -> bool | None:
        probed.append(path)
        clock[0] += timeout  # each probe uses all that is left
        return None

    monkeypatch.setattr(table_join, "time",
                        SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(fs, "is_dir_bounded", probe)
    conn = catalog(("r1", "Family Photos", str(tmp_path / "fam"), ""))
    cfg = config(tmp_path, a=tmp_path / "a", b=tmp_path / "b")
    join = TableJoin.of(conn, cfg, reads=Reads.PATHS, probe_timeout=5.0)
    a = tmp_path / "a"
    assert probed == [a]
    assert join.unanswered == frozenset({"a"})
    assert join.out_of_time == frozenset({"b"})
    assert dict(join.undecided) == {"b": (str(a),)}
    assert join.unplaced_tables() == ()
    assert join.unknown_reason("a") == f"its mirror {a} did not answer"
    assert join.unknown_reason("b") == (
        f"it was not checked: the mirror checks ran out of time after {a} "
        "did not answer")


def test_no_probe_is_started_on_a_sliver_of_the_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe started with less than 50 ms left would give up before a
    healthy mirror's child exited, and look like a hang: none is started,
    and the tables that needed one are not checked, not silent."""
    from types import SimpleNamespace

    from lcsas.config import table_join
    from lcsas.utils import fs

    clock = [100.0]
    probed: list[Path] = []

    def probe(path: Path, timeout: float) -> bool | None:
        probed.append(path)
        clock[0] += 4.97  # it answers, but leaves 30 ms
        return path.is_dir()

    monkeypatch.setattr(table_join, "time",
                        SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(fs, "is_dir_bounded", probe)
    (tmp_path / "a").mkdir()
    conn = catalog(("r1", "Family Photos", str(tmp_path / "fam"), ""))
    cfg = config(tmp_path, a=tmp_path / "a", b=tmp_path / "b")
    join = TableJoin.of(conn, cfg, reads=Reads.PATHS, probe_timeout=5.0)
    assert probed == [tmp_path / "a"]
    assert join.unanswered == frozenset()
    assert join.out_of_time == frozenset({"a", "b"})
    assert dict(join.undecided) == {"a": (), "b": ()}
    assert join.unknown_reason("b") == (
        "it was not checked: the mirror checks ran out of time")


def test_a_bounded_join_never_stats_a_mirror_its_probe_did_not_find(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#427 (test_config_lazy_mirror_probe): a stale mount whose stat
    fails at once makes the probe answer "not a directory"; the path is
    then never resolved, nor its ``keys/`` listed, outside the probe.
    Such a table is placed nowhere by it: unplaced."""
    from lcsas.utils import fs

    stale = tmp_path / "stale"
    touched: list[Path] = []
    real_resolve = Path.resolve

    def spy(self: Path, strict: bool = False) -> Path:
        touched.append(self)
        return real_resolve(self, strict)

    def listed(path: Path) -> list[str]:
        touched.append(path)
        return []

    monkeypatch.setattr(Path, "resolve", spy)
    monkeypatch.setattr(fs, "read_repo_key_ids", listed)
    monkeypatch.setattr(fs, "is_dir_bounded",
                        lambda path, _t: False if stale in (path, *path.parents)
                        else path.is_dir())
    conn = catalog()
    cfg = config(tmp_path, family=stale)
    for reads in (Reads.PATHS, Reads.KEY_FILES):
        join = TableJoin.of(conn, cfg, reads=reads, probe_timeout=5.0)
        assert join.unplaced_tables() == ("family",)
        assert join.unanswered == frozenset()
    assert [p for p in touched if stale in (p, *p.parents)] == []


def test_a_bounded_join_places_a_table_at_a_symlink_of_a_retired_mirror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The retired repository's mirror is not touched, but the path the
    catalog records for it ('repo add' resolved it) is compared with the
    table's resolved path as it is: the usual symlinked table is placed."""
    from lcsas.utils import fs

    real = tmp_path / "real"
    real.mkdir()
    real = real.resolve()
    (tmp_path / "link").symlink_to(real)
    resolved: list[Path] = []
    real_resolve = Path.resolve

    def spy(self: Path, strict: bool = False) -> Path:
        resolved.append(self)
        return real_resolve(self, strict)

    def probe(path: Path, timeout: float) -> bool | None:
        assert path != real, "probed the retired mirror"
        return path.is_dir()

    monkeypatch.setattr(Path, "resolve", spy)
    monkeypatch.setattr(fs, "is_dir_bounded", probe)
    conn = catalog(("r2", "Old Photos", str(real), ""))
    set_repo_status(conn, "r2", "retired")
    cfg = config(tmp_path, pics=tmp_path / "link")
    join = TableJoin.of(conn, cfg, reads=Reads.PATHS, probe_timeout=5.0)
    assert placed(join) == {"pics": "r2"}
    assert join.evidence("pics") == "mirror path"
    assert real not in resolved


def test_a_relative_mirror_joins_by_its_resolved_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "photos").mkdir()
    monkeypatch.chdir(tmp_path)
    conn = catalog(("r1", "Family Photos", str(tmp_path / "photos"), ""))
    join = TableJoin.of(conn, config(tmp_path, alpha="photos"),
                        reads=Reads.PATHS)
    assert placed(join) == {"alpha": "r1"}


#: The ways out of a table at a mirror path two catalog rows have.
_WHICH_ROW = (" Name the table [repos.<catalog ID>], with the ID of the one "
              "it is. If they are one repository that was registered twice, "
              "remove the one with no packs with 'lcsas repo remove <catalog "
              "ID>'.")


def test_two_rows_on_one_path_are_told_apart_by_the_table_name(
    tmp_path: Path,
) -> None:
    """Only a catalog from before #685 holds two rows on one path."""
    conn = catalog(("id-1", "photos", "/m/p", ""), ("id-2", "old", "/m/p", ""))
    join = TableJoin.of(conn, config(tmp_path, photos="/m/p"),
                        reads=Reads.NONE)
    assert placed(join) == {"photos": "id-1"}
    join = TableJoin.of(conn, config(tmp_path, other="/m/p"),
                        reads=Reads.NONE)
    assert join.refused == {"other": (
        "More than one repository in the catalog has the mirror path /m/p: "
        "'old' (id-2), 'photos' (id-1)." + _WHICH_ROW)}
    for table, row in (("old", "id-2"), ("id-1", "id-1"), ("id-2", "id-2")):
        join = TableJoin.of(conn, config(tmp_path, **{table: "/m/p"}),
                            reads=Reads.NONE)
        assert placed(join) == {table: row}


def test_two_rows_of_one_name_on_one_path_are_told_apart_by_the_id(
    tmp_path: Path,
) -> None:
    """#1217: one repository registered twice before #685.  The way out,
    the catalog ID as the table name, was refused at the same step, with
    advice that led back to the first refusal."""
    conn = catalog(("id-1", "photos", "/m/p", ""),
                   ("id-2", "photos", "/m/p", ""))
    for reads in Reads:
        for table in ("photos", "other"):
            join = TableJoin.of(conn, config(tmp_path, **{table: "/m/p"}),
                                reads=reads)
            assert join.refused == {table: (
                "More than one repository in the catalog has the mirror "
                "path /m/p: 'photos' (id-1), 'photos' (id-2)." + _WHICH_ROW)}
        join = TableJoin.of(conn, config(tmp_path, **{"id-1": "/m/p"}),
                            reads=reads)
        assert placed(join) == {"id-1": "id-1"} and join.refused == {}
    # The other way out: the duplicate row removed.
    conn.execute("DELETE FROM repositories WHERE repo_id = 'id-2'")
    join = TableJoin.of(conn, config(tmp_path, photos="/m/p"),
                        reads=Reads.NONE)
    assert placed(join) == {"photos": "id-1"} and join.refused == {}


def test_two_rows_of_one_name_refuse_the_table(tmp_path: Path) -> None:
    conn = catalog(("id-1", "photos", "/m/1", ""), ("id-2", "photos", "/m/2", ""))
    join = TableJoin.of(conn, config(tmp_path, photos="/m/x"),
                        reads=Reads.NONE)
    assert join.refused == {"photos": (
        "More than one repository in the catalog is named 'photos' "
        "(IDs: id-1, id-2). Name the table [repos.<catalog ID>], with the ID "
        "of the one it is.")}
    with pytest.raises(TableRefusedError, match="More than one repository"):
        join.repository("photos")
    # Not a table name: the same sentence, from find's own name step.
    with pytest.raises(ValueError, match="More than one repository"):
        TableJoin.of(conn, None, reads=Reads.NONE).find("photos")


def test_two_rows_of_one_name_ignoring_case_refuse_the_table(
    tmp_path: Path,
) -> None:
    conn = catalog(("id-1", "Photos", "", ""), ("id-2", "PHOTOS", "", ""))
    join = TableJoin.of(conn, config(tmp_path, photos="/m/x"),
                        reads=Reads.NONE)
    assert join.refused == {"photos": (
        "'photos' matches 2 repositories; use its catalog ID "
        "(`lcsas repo list`).")}


# ---------------------------------------------------------------------------
# I1, I3: one table per repository; precedence
# ---------------------------------------------------------------------------


def test_a_name_never_takes_a_row_a_path_placed(tmp_path: Path) -> None:
    """#1156 (b): [repos.family] keeps id-p by its path; [repos.photos]
    is refused, naming it."""
    conn = catalog(("id-p", "photos", str(tmp_path / "photos"), "kold"))
    join = TableJoin.of(conn, config(
        tmp_path, family=tmp_path / "photos", photos=tmp_path / "x",
    ), reads=Reads.NONE)
    assert placed(join) == {"family": "id-p"}
    assert join.refused == {"photos": (
        "[repos.photos]: its name is the name of catalog repository "
        "'photos' (id-p), which [repos.family] also joins. Which table is "
        "that repository is not guessed; nothing was done for "
        "[repos.photos]." + _other_or_new(tmp_path / "x"))}


def test_two_tables_on_one_path_are_both_refused(tmp_path: Path) -> None:
    conn = catalog(("id-p", "photos", "/m/p", ""))
    join = TableJoin.of(conn, config(tmp_path, a="/m/p", b="/m/p/"),
                        reads=Reads.NONE)
    assert placed(join) == {}
    assert join.refused["a"] == (
        "[repos.a]: its mirror /m/p is the mirror path the catalog records "
        "for catalog repository 'photos' (id-p), which [repos.b] also "
        "joins. Which table is that repository is not guessed; nothing was "
        "done for [repos.a]." + _OTHER + ".")
    assert "[repos.a] also joins" in join.refused["b"]
    assert join.table("id-p") is None


def test_a_clash_that_differs_only_by_case(tmp_path: Path) -> None:
    """#1217: [repos.photos] is 'photos' by its exact name; only
    [repos.Photos], which reaches the same row by name ignoring case, a
    later step, is refused."""
    conn = catalog(("id-p", "photos", "", ""))
    join = TableJoin.of(conn, config(tmp_path, photos="/m/a", Photos="/m/b"),
                        reads=Reads.NONE)
    assert placed(join) == {"photos": "id-p"}
    assert set(join.refused) == {"Photos"}
    assert join.refused["Photos"] == (
        "[repos.Photos]: its name, ignoring case, is the name of catalog "
        "repository 'photos' (id-p), which [repos.photos] also joins. Which "
        "table is that repository is not guessed; nothing was done for "
        "[repos.Photos]." + _other_or_new("/m/b"))


def test_a_catalog_id_goes_before_a_name_in_another_case(
    tmp_path: Path,
) -> None:
    """#1217: [repos.id-p] is the row by its catalog ID, a step before
    [repos.PHOTOS] by its name ignoring case."""
    conn = catalog(("id-p", "photos", "", ""))
    join = TableJoin.of(conn, config(
        tmp_path, PHOTOS="/m/a", **{"id-p": "/m/b"}), reads=Reads.NONE)
    assert placed(join) == {"id-p": "id-p"}
    assert join.evidence("id-p") == "catalog ID"
    assert set(join.refused) == {"PHOTOS"}
    assert "which [repos.id-p] also joins" in join.refused["PHOTOS"]


# ---------------------------------------------------------------------------
# I4: a retired repository is never joined by its name alone
# ---------------------------------------------------------------------------


def test_a_retired_repository_joins_by_path_or_catalog_id(
    tmp_path: Path,
) -> None:
    conn = catalog(("id-r", "photos", "/m/photos", ""), ("id-s", "old", "", ""))
    set_repo_status(conn, "id-r", "retired")
    set_repo_status(conn, "id-s", "retired")
    join = TableJoin.of(conn, config(
        tmp_path, photos="/m/photos", **{"id-s": "/m/old"}),
        reads=Reads.NONE)
    assert placed(join) == {"photos": "id-r", "id-s": "id-s"}


def test_a_table_naming_only_a_retired_repository(tmp_path: Path) -> None:
    """Refused at NONE and PATHS (scan is one way out: the row records a
    key file); joined by its key file at KEY_FILES, which is what scan
    reads."""
    conn = catalog(("id-r", "photos", "", KEY_A))
    set_repo_status(conn, "id-r", "retired")
    mirror = mirror_with_keys(tmp_path, "photos", KEY_A)
    cfg = config(tmp_path, photos=mirror)
    for reads in (Reads.NONE, Reads.PATHS):
        join = TableJoin.of(conn, cfg, reads=reads)
        assert placed(join) == {}
        assert join.refused == {"photos": (
            "[repos.photos]: its name is the name of retired catalog "
            "repository 'photos' (id-r), but a retired repository is "
            "joined to a table only by its mirror path, its catalog ID or "
            "its key files, never by its name alone, and the catalog "
            "records no mirror path for it. "
            f"{_ways(mirror, scan=True)} "
            "Nothing was done for [repos.photos].")}
    join = TableJoin.of(conn, cfg, reads=Reads.KEY_FILES)
    assert placed(join) == {"photos": "id-r"}
    assert join.evidence("photos") == "key file"


def test_a_retired_name_with_no_key_match_is_refused_at_key_files(
    tmp_path: Path,
) -> None:
    """The catalog records another mirror and the table's mirror holds
    other key files: a moved and re-keyed mirror of the retired set
    looks just like a new set's, so both 'repo activate' and 'repo add'
    are offered, each as a condition.  Its key files were read: if it is
    that set, it moved and its password changed (a mirror that only
    moved would hold its key file)."""
    conn = catalog(("id-r", "photos", "/m/photos", KEY_A))
    set_repo_status(conn, "id-r", "retired")
    mirror = mirror_with_keys(tmp_path, "new", KEY_B)
    join = TableJoin.of(conn, config(tmp_path, photos=mirror),
                        reads=Reads.KEY_FILES)
    assert join.refused["photos"] == (
        "[repos.photos]: its name is the name of retired catalog "
        "repository 'photos' (id-r), but a retired repository is joined "
        "to a table only by its mirror path, its catalog ID or its key "
        "files, never by its name alone, and the catalog records its "
        f"mirror at /m/photos, not {mirror}. Its mirror {mirror} holds "
        "none of its key files either. "
        + _ways(mirror, "that retired repository (its mirror moved and its "
                "password changed)")
        + " Nothing was done for [repos.photos].")


def test_a_retired_name_whose_mirror_holds_no_key_file_says_no_change(
    tmp_path: Path,
) -> None:
    """An empty ``keys/``, read: no rustic repository's key file is
    there, so no "(its password changed)" is said."""
    conn = catalog(("id-r", "photos", "", KEY_A))
    set_repo_status(conn, "id-r", "retired")
    mirror = mirror_with_keys(tmp_path, "empty")
    join = TableJoin.of(conn, config(tmp_path, photos=mirror),
                        reads=Reads.KEY_FILES)
    assert join.refused["photos"] == (
        "[repos.photos]: its name is the name of retired catalog "
        "repository 'photos' (id-r), but a retired repository is joined "
        "to a table only by its mirror path, its catalog ID or its key "
        "files, never by its name alone, and the catalog records no "
        f"mirror path for it. Its mirror {mirror} holds none of its key "
        f"files either. {_ways(mirror)} "
        "Nothing was done for [repos.photos].")
    assert join.named_change("photos") == ""


def test_the_scan_is_offered_first_when_another_row_records_a_key_file(
    tmp_path: Path,
) -> None:
    """State pA's shape (#1166, sixth review): the retired row records no
    key file, an active one does.  The scan joins the table to whichever
    row's key file its mirror holds, so it is offered first, before the
    key files are read; at KEY_FILES it places the table on that row."""
    conn = catalog(("id-r", "photos", "", ""), ("id-n", "photos-2", "", KEY_B))
    set_repo_status(conn, "id-r", "retired")
    mirror = mirror_with_keys(tmp_path, "new", KEY_B)
    cfg = config(tmp_path, photos=mirror)
    join = TableJoin.of(conn, cfg, reads=Reads.PATHS)
    assert join.named_scan("photos")
    assert _ways(mirror, scan=True) in join.refused["photos"]
    assert placed(TableJoin.of(conn, cfg, reads=Reads.KEY_FILES)) == {
        "photos": "id-n"}


def test_a_retired_row_with_no_key_file_gets_no_scan_advice(
    tmp_path: Path,
) -> None:
    """A scan cannot join a table by key files no row records."""
    conn = catalog(("id-r", "photos", "", ""))
    set_repo_status(conn, "id-r", "retired")
    join = TableJoin.of(conn, config(tmp_path, photos="/m/p"),
                        reads=Reads.NONE)
    assert join.refused["photos"] == (
        "[repos.photos]: its name is the name of retired catalog "
        "repository 'photos' (id-r), but a retired repository is joined "
        "to a table only by its mirror path, its catalog ID or its key "
        "files, never by its name alone, and the catalog records no "
        f"mirror path for it. {_ways('/m/p')} Nothing was "
        "done for [repos.photos].")


def test_a_table_named_after_a_retired_repository_names_nothing(
    tmp_path: Path,
) -> None:
    """#1160 decision 13: refused, and ``--repo photos`` is refused with
    its sentence; the retired row is reached by its catalog ID, and
    ``named_table`` gives the table for what is said about the row."""
    conn = catalog(("id-r", "photos", "", ""))
    set_repo_status(conn, "id-r", "retired")
    join = TableJoin.of(conn, config(tmp_path, photos="/m/p"),
                        reads=Reads.NONE)
    assert list(join.refused) == ["photos"]
    with pytest.raises(TableRefusedError):
        join.repository("photos")
    with pytest.raises(TableRefusedError) as exc:
        join.find("photos")
    assert str(exc.value) == join.refused["photos"]
    assert join.table("id-r") is None
    assert join.config_names() == {}
    found = join.find("id-r")
    assert found is not None and found.repo_id == "id-r"
    assert join.ref("id-r") == "id-r"
    cfg = join.named_table("id-r")
    assert cfg is not None and cfg.name == "photos"
    assert [r.repo_id for r in join.named_rows("photos")] == ["id-r"]
    assert not join.named_scan("photos")  # no row records a key file


def test_two_retired_rows_of_one_name_refuse_the_table(
    tmp_path: Path,
) -> None:
    """A catalog from before #685: the name names neither row."""
    conn = catalog(("id-1", "photos", "", ""), ("id-2", "photos", "", ""))
    set_repo_status(conn, "id-1", "retired")
    set_repo_status(conn, "id-2", "retired")
    join = TableJoin.of(conn, config(tmp_path, photos="/m/p"),
                        reads=Reads.NONE)
    assert join.refused == {"photos": (
        "[repos.photos]: its name is the name of the retired catalog "
        "repositories 'photos' (id-1 and id-2), but a retired "
        "repository is joined to a table only by its mirror path, its "
        "catalog ID or its key files, never by its name alone. "
        + _ways("/m/p", "one of them", "run 'lcsas repo activate' with its "
                "catalog ID to back it up again", keep="them")
        + " Nothing was done for [repos.photos].")}
    # Its name is two rows': it names neither, even for advice.
    assert join.named_table("id-1") is None
    assert join.named_table("id-2") is None
    with pytest.raises(TableRefusedError):
        join.find("photos")


def test_a_retired_name_another_table_joins_is_a_clash(
    tmp_path: Path,
) -> None:
    """[repos.old] is the retired 'photos' by its mirror path, so
    [repos.photos] names a repository another table already is."""
    conn = catalog(("id-r", "photos", "/m/photos", ""))
    set_repo_status(conn, "id-r", "retired")
    join = TableJoin.of(conn, config(tmp_path, old="/m/photos",
                                     photos="/m/x"), reads=Reads.NONE)
    assert placed(join) == {"old": "id-r"}
    assert join.refused == {"photos": (
        "[repos.photos]: its name is the name of catalog repository "
        "'photos' (id-r), which [repos.old] also joins. Which table is "
        "that repository is not guessed; nothing was done for "
        "[repos.photos]." + _other_or_new("/m/x"))}
    assert join.named_table("id-r") is None


def test_an_active_row_of_the_name_wins_over_a_retired_one(
    tmp_path: Path,
) -> None:
    conn = catalog(("id-r", "photos", "", ""), ("id-n", "Photos", "", ""))
    set_repo_status(conn, "id-r", "retired")
    join = TableJoin.of(conn, config(tmp_path, photos="/m/p"),
                        reads=Reads.NONE)
    assert placed(join) == {"photos": "id-n"}
    assert join.refused == {}


# ---------------------------------------------------------------------------
# #982: the key-file step (moved from test_config_join.py)
# ---------------------------------------------------------------------------


def _rebuilt(*rows: tuple[str, str, str]) -> sqlite3.Connection:
    """Rows (repo_id, name, key id), with no mirror path: rebuilt from discs."""
    return catalog(*((rid, name, "", key) for rid, name, key in rows))


def test_name_first_then_key_id(tmp_path: Path) -> None:
    conn = _rebuilt(("r1", "Family Photos", KEY_A), ("r2", "docs", KEY_B))
    join = TableJoin.of(conn, config(
        tmp_path,
        alpha=mirror_with_keys(tmp_path, "alpha", KEY_A),
        docs=mirror_with_keys(tmp_path, "docs", KEY_B),
    ), reads=Reads.KEY_FILES)
    assert placed(join) == {"alpha": "r1", "docs": "r2"}
    assert join.evidence("alpha") == "key file"
    assert join.evidence("docs") == "name"
    assert join.refused == {}


def test_a_name_never_outweighs_the_key_files(tmp_path: Path) -> None:
    """#1156 review: [repos.docs] is r2 by its name, but its mirror
    holds r1's key file and no other: refused, not placed on r2 (nor on
    r1: the key-file step comes after the name step)."""
    conn = _rebuilt(("r1", "Family Photos", KEY_A), ("r2", "docs", KEY_B))
    docs = mirror_with_keys(tmp_path, "docs", KEY_A)
    join = TableJoin.of(conn, config(
        tmp_path, alpha=mirror_with_keys(tmp_path, "alpha", KEY_A),
        docs=docs,
    ), reads=Reads.KEY_FILES)
    assert placed(join) == {"alpha": "r1"}
    assert join.refused == {"docs": (
        "[repos.docs]: its name is the name of catalog repository 'docs' "
        f"(r2), but its mirror {docs} holds the key file of catalog "
        "repository 'Family Photos' (r1). Which repository it is is not "
        "guessed; nothing was done for [repos.docs]. If it is 'docs', "
        "point its mirror_path at the mirror of 'docs'.")}
    # Before the key files are read, the name places it.
    assert placed(TableJoin.of(conn, config(tmp_path, docs=docs),
                               reads=Reads.PATHS)) == {"docs": "r2"}


def test_key_id_of_a_repository_another_table_names_is_refused(
    tmp_path: Path,
) -> None:
    conn = _rebuilt(("r1", "photos", KEY_A))
    copy = mirror_with_keys(tmp_path, "copy", KEY_A)
    join = TableJoin.of(conn, config(
        tmp_path, photos=mirror_with_keys(tmp_path, "photos", KEY_A),
        copy=copy,
    ), reads=Reads.KEY_FILES)
    assert placed(join) == {"photos": "r1"}
    assert join.refused == {"copy": (
        f"[repos.copy]: its mirror {copy} holds the key file of catalog "
        "repository 'photos' (r1), which [repos.photos] also joins. Which "
        "table is that repository is not guessed; nothing was done for "
        "[repos.copy]." + _OTHER + ".")}


def test_two_tables_joined_by_one_key_id_are_both_refused(
    tmp_path: Path,
) -> None:
    conn = _rebuilt(("r1", "Family Photos", KEY_A))
    join = TableJoin.of(conn, config(
        tmp_path, alpha=mirror_with_keys(tmp_path, "alpha", KEY_A),
        beta=mirror_with_keys(tmp_path, "beta", KEY_A),
    ), reads=Reads.KEY_FILES)
    assert placed(join) == {}
    assert set(join.refused) == {"alpha", "beta"}
    assert "[repos.beta]" in join.refused["alpha"]
    assert "[repos.alpha]" in join.refused["beta"]


def test_key_files_of_two_repositories_are_refused(tmp_path: Path) -> None:
    conn = _rebuilt(("r1", "Family Photos", KEY_A), ("r2", "Old", KEY_B))
    alpha = mirror_with_keys(tmp_path, "alpha", KEY_A, KEY_B)
    join = TableJoin.of(conn, config(tmp_path, alpha=alpha),
                        reads=Reads.KEY_FILES)
    assert placed(join) == {}
    assert join.refused == {"alpha": (
        f"[repos.alpha]: its mirror {alpha} holds the key files of more "
        "than one catalog repository: 'Family Photos' (r1), 'Old' (r2). "
        "Which one it is is not guessed; nothing was done for it. Set its "
        "mirror_path to its own repository's mirror, or name the table "
        "[repos.<catalog ID>].")}


def test_no_key_id_places_nothing(tmp_path: Path) -> None:
    conn = _rebuilt(("r1", "Family Photos", ""))
    join = TableJoin.of(conn, config(
        tmp_path, alpha=mirror_with_keys(tmp_path, "alpha", KEY_A),
        gone=tmp_path / "not-mounted",
    ), reads=Reads.KEY_FILES)
    assert placed(join) == {} and join.refused == {}


# ---------------------------------------------------------------------------
# I5: the read ceiling
# ---------------------------------------------------------------------------


def _forbid(monkeypatch: pytest.MonkeyPatch, *what: str) -> None:
    def boom(*_a: object, **_k: object) -> object:
        raise AssertionError("a read above the join's ceiling")

    targets = {
        "resolve": (Path, "resolve"),
        "exists": (Path, "exists"),
        "is_dir": (Path, "is_dir"),
        "iterdir": (Path, "iterdir"),
        "keys": ("lcsas.utils.fs.read_repo_key_ids", None),
    }
    for name in what:
        obj, attr = targets[name]
        if attr is None:
            monkeypatch.setattr(str(obj), boom)
        else:
            monkeypatch.setattr(obj, attr, boom)


def _ceiling_case(tmp_path: Path) -> tuple[sqlite3.Connection, LCSASConfig]:
    conn = catalog(("r1", "photos", str(tmp_path / "p"), KEY_A),
                   ("r2", "Old", "", KEY_B))
    return conn, config(tmp_path, photos=tmp_path / "p",
                        alpha=tmp_path / "alpha", beta=tmp_path / "gone")


def test_none_reads_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lcsas.config.mirrors import mirror_paths

    _conn, cfg = _ceiling_case(tmp_path)
    # The catalog records another path than the table's: mirror_path
    # would stat the table's at PATHS and up.
    conn = catalog(("r1", "photos", str(tmp_path / "old-p"), KEY_A),
                   ("r2", "Old", "", KEY_B))
    _forbid(monkeypatch, "resolve", "exists", "is_dir", "iterdir", "keys")
    join = TableJoin.of(conn, cfg, reads=Reads.NONE)
    assert placed(join) == {"photos": "r1"}
    # mirror_path at NONE never stats, even for a path the catalog
    # records differently.
    assert mirror_paths(join) == {"r1": tmp_path / "p"}


def test_paths_reads_no_key_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, cfg = _ceiling_case(tmp_path)
    _forbid(monkeypatch, "is_dir", "iterdir", "keys")
    assert placed(TableJoin.of(conn, cfg, reads=Reads.PATHS)) == {
        "photos": "r1"}


def test_key_files_lists_keys_only_of_tables_left_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, cfg = _ceiling_case(tmp_path)
    mirror_with_keys(tmp_path, "alpha", KEY_B)
    listed: list[Path] = []
    from lcsas.utils import fs

    real = fs.read_repo_key_ids

    def spy(path: Path) -> list[str]:
        listed.append(path)
        return real(path)

    monkeypatch.setattr(fs, "read_repo_key_ids", spy)
    join = TableJoin.of(conn, cfg, reads=Reads.KEY_FILES)
    assert placed(join) == {"photos": "r1", "alpha": "r2"}
    assert sorted(listed) == [tmp_path / "alpha", tmp_path / "gone"]


def test_a_probe_timeout_skips_a_keys_folder_that_does_not_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#427: with ``probe_timeout``, a ``keys/`` whose bounded probe does
    not answer (a stale mount) is never listed; one that answers is."""
    from lcsas.utils import fs

    conn, cfg = _ceiling_case(tmp_path)
    mirror_with_keys(tmp_path, "alpha", KEY_B)
    listed: list[Path] = []
    real = fs.read_repo_key_ids

    def spy(path: Path) -> list[str]:
        listed.append(path)
        return real(path)

    def probe(path: Path, timeout: float) -> bool | None:
        assert 0 < timeout <= 5.0  # what is left of one bound
        return None if path.parent == tmp_path / "gone" else path.is_dir()

    monkeypatch.setattr(fs, "read_repo_key_ids", spy)
    monkeypatch.setattr(fs, "is_dir_bounded", probe)
    join = TableJoin.of(conn, cfg, reads=Reads.KEY_FILES, probe_timeout=5.0)
    assert placed(join) == {"photos": "r1", "alpha": "r2"}
    assert listed == [tmp_path / "alpha"]


def test_more_reads_only_add_placements(tmp_path: Path) -> None:
    """I6: PATHS -> KEY_FILES places or refuses more, and changes
    nothing else, except a table refused for a retired name (the
    key-file step may place it, and its sentence changes:
    test_a_table_naming_only_a_retired_repository) and a table placed by
    its name whose mirror holds another row's key file (refused:
    test_a_name_never_outweighs_the_key_files)."""
    conn, cfg = _ceiling_case(tmp_path)
    mirror_with_keys(tmp_path, "alpha", KEY_B)
    paths = TableJoin.of(conn, cfg, reads=Reads.PATHS)
    keys = TableJoin.of(conn, cfg, reads=Reads.KEY_FILES)
    assert placed(paths).items() <= placed(keys).items()
    assert dict(paths.refused).items() <= dict(keys.refused).items()


# ---------------------------------------------------------------------------
# I7, I8, I9, I10
# ---------------------------------------------------------------------------


def test_order_of_tables_and_rows_changes_nothing(tmp_path: Path) -> None:
    rows = [("id-a", "photos", "/m/photos", ""), ("id-b", "pics", "/m/o", ""),
            ("id-c", "docs", "", "")]
    tables = {"pics": "/m/photos", "photos": "/m/x", "docs": "/m/d",
              "a": "/m/o", "b": "/m/o"}
    seen = []
    for rows_order, tables_order in ((rows, list(tables)),
                                     (rows[::-1], list(tables)[::-1])):
        join = TableJoin.of(
            catalog(*rows_order),
            config(tmp_path, **{t: tables[t] for t in tables_order}),
            reads=Reads.NONE)
        seen.append((join.config_names(), dict(join.refused)))
    assert seen[0] == seen[1]


def test_find_and_ref_round_trip(tmp_path: Path) -> None:
    """The #1156 state: [repos.photos] is photos-2; the retired 'photos'
    is reached by its catalog ID, and ref() says so."""
    conn = catalog(("id-old", "photos", "/m/photos", ""),
                   ("id-new", "photos-2", "/m/photos-new", ""),
                   ("id-x", "Family Photos", "/m/family", ""))
    set_repo_status(conn, "id-old", "retired")
    join = TableJoin.of(conn, config(
        tmp_path, photos="/m/photos-new", alpha="/m/family"),
        reads=Reads.NONE)
    found = join.find("photos")
    assert found is not None and found.repo_id == "id-new"
    assert join.ref("id-old") == "id-old"
    assert join.ref("id-new") == "photos-2"
    assert join.ref("id-x") == "Family Photos"
    for repo in join.repositories:
        assert join.find(join.ref(repo.repo_id)) is repo
    # Any status, by catalog name, when no table has the name.
    assert join.find("FAMILY PHOTOS") is join.find("alpha")
    assert join.find("nothing") is None


def test_find_of_a_refused_table_raises_its_sentence(tmp_path: Path) -> None:
    conn = catalog(("id-p", "photos", "/m/photos", ""))
    join = TableJoin.of(conn, config(tmp_path, family="/m/photos",
                                     photos="/m/x"), reads=Reads.NONE)
    with pytest.raises(TableRefusedError) as exc:
        join.find("photos")
    assert str(exc.value) == join.refused["photos"]


def test_answers_are_fixed_when_made(tmp_path: Path) -> None:
    conn = catalog(("r1", "photos", "/m/p", ""))
    join = TableJoin.of(conn, config(tmp_path, photos="/m/p"),
                        reads=Reads.NONE)
    register_repo(conn, "r2", "docs", "/m/d")
    assert join.find("docs") is None
    assert TableJoin.of(conn, None, reads=Reads.NONE).find("docs") is not None


def test_any_catalog_vintage(tmp_path: Path) -> None:
    """I10: only repo_id is needed."""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE repositories (repo_id TEXT)")
    conn.execute("INSERT INTO repositories VALUES ('r1')")
    join = TableJoin.of(conn, config(tmp_path, r1="/m/x"), reads=Reads.NONE)
    (repo,) = join.repositories
    assert (repo.name, repo.status, repo.mirror_path) == ("r1", "active", "")
    assert placed(join) == {"r1": "r1"}

    bare = sqlite3.connect(":memory:")
    assert TableJoin.of(bare, config(tmp_path, a="/m"),
                        reads=Reads.NONE).repositories == ()
    assert TableJoin.of(None, None, reads=Reads.NONE).config_names() == {}


def test_unplaced_tables_are_neither_placed_nor_refused(tmp_path: Path) -> None:
    """The #571 name lookup of PasswordStates.card_recorded_kn reads these."""
    conn = catalog(("id-p", "photos", "/m/photos", ""))
    join = TableJoin.of(conn, config(
        tmp_path, family="/m/photos", photos="/m/x", legacy="/m/legacy"),
        reads=Reads.NONE)
    assert join.unplaced_tables() == ("legacy",)


# ---------------------------------------------------------------------------
# #1160 decision 4: a refused table stops stage and meta build
# ---------------------------------------------------------------------------


def _clash(tmp_path: Path) -> tuple[sqlite3.Connection, LCSASConfig]:
    conn = catalog(("id-p", "photos", str(tmp_path / "photos"), ""))
    return conn, config(tmp_path, family=tmp_path / "photos",
                        photos=tmp_path / "x")


def test_refuse_any_names_every_refused_table(tmp_path: Path) -> None:
    conn, cfg = _clash(tmp_path)
    join = TableJoin.of(conn, cfg, reads=Reads.PATHS)
    with pytest.raises(RefusedTablesError) as exc:
        join.refuse_any("Nothing was staged.")
    assert str(exc.value) == (
        "lcsas.toml has 1 repository table(s) that cannot be joined to one "
        "catalog repository, and every disc carries every repository's "
        "metadata:\n  " + join.refused["photos"] + "\nNothing was staged.")
    # The way out is in the line; the hint adds no second one (#1217).
    assert "give it that one's mirror_path" in join.refused["photos"]
    assert exc.value.recovery_hint == _HINT
    # Nothing refused: nothing raised.
    TableJoin.of(conn, None, reads=Reads.PATHS).refuse_any("x")


def test_no_way_out_is_printed_twice(tmp_path: Path) -> None:
    """#1217: the refusal of two tables printed each way out in its line,
    and all of them again in the hint.  Each is there once per table: a
    numbered list for the one named after a retired repository (the scan
    first, while a row no table holds records a key file)."""
    def printed(join: TableJoin) -> str:
        with pytest.raises(RefusedTablesError) as exc:
            join.refuse_any("Nothing was staged.")
        assert exc.value.recovery_hint == _HINT
        return f"{exc.value}\nHint: {exc.value.recovery_hint}"

    conn = catalog(("id-r", "photos", "/m/photos", KEY_A),
                   ("id-p", "pics", "/m/pics", ""))
    set_repo_status(conn, "id-r", "retired")
    empty = mirror_with_keys(tmp_path, "empty")
    cfg = config(tmp_path, photos=empty, family="/m/pics", pics="/m/x")
    for reads, scans in ((Reads.PATHS, 1), (Reads.KEY_FILES, 0)):
        join = TableJoin.of(conn, cfg, reads=reads)
        assert sorted(join.refused) == ["photos", "pics"]
        text = printed(join)
        assert text.count("run 'lcsas scan'") == scans
        for way in ("run 'lcsas repo activate id-r'",
                    f"'lcsas repo add <new name> {empty}'",
                    "'lcsas repo add <new name> /m/x'",
                    "remove the [repos.photos] table",
                    "give it that one's mirror_path",
                    "keep only one of them"):
            assert text.count(way) == 1, way


def test_stage_refuses_a_refused_table_before_reading_a_mirror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import MagicMock

    from lcsas.burn import orchestrator as orch_mod

    conn, cfg = _clash(tmp_path)

    def no_mirror_read(*_a: object, **_k: object) -> object:
        raise AssertionError("a mirror was read before the refusal")

    monkeypatch.setattr(orch_mod, "mirror_metadata_problem", no_mirror_read)
    orch = orch_mod.BurnOrchestrator(cfg, conn, MagicMock(), MagicMock())
    with pytest.raises(RefusedTablesError, match="Nothing was staged.$"):
        orch.check_active_mirrors()


def test_meta_build_refuses_a_refused_table_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``build()`` stops before any side effect: no output folder is
    made, and an earlier build's files are left as they were (#1113)."""
    from lcsas.db.connection import get_connection
    from lcsas.meta.builder import MetaBuildError, MetaVolumeBuilder

    db = tmp_path / "catalog.db"
    conn = get_connection(db)
    create_all(conn)
    register_repo(conn, "id-p", "photos", str(tmp_path / "photos"))
    conn.close()
    cfg = config(tmp_path, family=tmp_path / "photos", photos=tmp_path / "x")
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(cache))

    def builder(out: Path) -> MetaVolumeBuilder:
        meta = MetaVolumeBuilder(out, catalog_db_path=db, config=cfg,
                                 allow_no_dvdisaster_source=True)
        if not (meta.project_root / "recovery" / "scripts"
                / "restore.sh").is_file():
            pytest.skip("no recovery/ tree in this checkout")
        return meta

    fresh = tmp_path / "fresh"
    with pytest.raises(MetaBuildError, match="Nothing was built."):
        builder(fresh).build()
    assert not fresh.exists()

    earlier = tmp_path / "earlier"
    earlier.mkdir()
    (earlier / "START_HERE.txt").write_text("the earlier build\n")
    with pytest.raises(MetaBuildError, match="Nothing was built."):
        builder(earlier).build()
    assert [p.name for p in earlier.iterdir()] == ["START_HERE.txt"]
    assert (earlier / "START_HERE.txt").read_text() == "the earlier build\n"


def test_a_split_of_a_refused_table_says_no_second_candidate(
    tmp_path: Path,
) -> None:
    """``password split --repo photos``: a refused table prints its own
    sentence; "cannot tell which one" only follows two candidates."""
    import argparse

    from lcsas.cli.commands.key import _check_split_repo_registered
    from lcsas.db.connection import get_connection

    db = tmp_path / "catalog.db"
    conn = get_connection(db)
    create_all(conn)
    register_repo(conn, "id-p", "photos", "/m/photos")
    register_repo(conn, "id-a", "Pics", "")
    register_repo(conn, "id-b", "pics", "")
    conn.close()
    cfg = config(tmp_path, family="/m/photos", photos="/m/x")
    cfg = LCSASConfig(mirror_base_path=cfg.mirror_base_path,
                      staging_path=cfg.staging_path, db_path=db,
                      repositories=cfg.repositories)

    def refusal(word: str) -> str:
        with pytest.raises(ValueError) as exc:
            _check_split_repo_registered(
                argparse.Namespace(repo=word, db=str(db)), cfg)
        return str(exc.value)

    assert refusal("photos") == (
        "[repos.photos]: its name is the name of catalog repository "
        "'photos' (id-p), which [repos.family] also joins. Which table is "
        "that repository is not guessed; nothing was done for "
        "[repos.photos]." + _other_or_new("/m/x") + " No shares were written.")
    assert refusal("PICS") == (
        "'PICS' matches 2 repositories; use its catalog ID (`lcsas repo "
        "list`). The split cannot tell which one to record. No shares were "
        "written.")
