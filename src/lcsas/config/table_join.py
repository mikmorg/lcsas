"""The config join: which catalog repository each repository table is.

A repository is in two places: a ``[repos.<name>]`` table in lcsas.toml
(the *repository table*: its mirror path, password file and split on
this computer) and a row in the catalog (its *catalog name* and *catalog
ID*).  The table name may differ from the catalog name (#687), a catalog
rebuilt from discs has no mirror paths (#958), and a retired repository
keeps its catalog name after its table is gone (#1020, #1156).

:class:`TableJoin` decides once which row each table is, by one ordered
rule, and answers every question about it from that one decision:

1. **mirror path**, compared lexically; then (reads ``PATHS`` and up)
   resolved.  Rows of any status.
2. **name**: the catalog name of an *active* row, then a catalog ID of
   any status, then the catalog name of an active row ignoring case.
3. **key file** (reads ``KEY_FILES``): the catalog's recorded key id
   among the file names in the mirror's ``keys/`` (#982).

Each step looks only at the tables the steps before it left open.  A
table that would be a guess is *refused*, with a sentence naming every
candidate: two rows at one step, a row an earlier step gave another
table, two tables reaching one row at one step, or a retired row reached
by its name alone (a retired repository is joined only by its mirror
path, its catalog ID or its key files).  One repository has at most one
table, and :meth:`TableJoin.table` is the exact inverse of
:meth:`TableJoin.repository`.

A table refused only because its name is the name of one retired row
still *names* that row (:attr:`TableJoin.retired_names`): ``--repo``
with its name finds that row, and the retired-set advice and the
recorded splits read its table, as they did before the join (#1160
decisions 6 and 7).  Nothing writes through it: ``stage`` and ``meta
build`` still refuse it.

What a join may read besides the catalog and lcsas.toml is the caller's
to say (:class:`Reads`): ``status`` and the ``--repo`` words read nothing
(#427, #1003); the burn resolves mirror paths; ``scan`` and ``volume
impact`` also list ``keys/`` (#982, #997).
"""
from __future__ import annotations

import enum
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from lcsas.db.models import Repository
from lcsas.db.repos import (
    REPO_STATUS_ACTIVE,
    REPO_STATUS_RETIRED,
    holds_recorded_key,
    same_mirror_path,
)
from lcsas.exceptions import ConfigError

if TYPE_CHECKING:
    from lcsas.config.settings import LCSASConfig, RepositoryConfig


class Reads(enum.IntEnum):
    """What a join may read besides the catalog and lcsas.toml.  Each
    level includes the ones below it."""

    #: Strings only: no stat, resolve, listdir or open (#427).
    NONE = 0
    #: Also ``Path.resolve()`` of mirror paths the lexical step did not
    #: match; :func:`lcsas.config.mirrors.mirror_path` may call
    #: ``exists()``.
    PATHS = 1
    #: Also one listing of ``keys/`` for each table still open after
    #: the name step (#982).
    KEY_FILES = 2


class TableRefusedError(ValueError):
    """Joining a repository table would be a guess.  ``str()`` is the
    whole owner sentence; it names every candidate."""


class RefusedTablesError(ConfigError):
    """A command that writes every repository's metadata onto discs
    (``stage``, ``meta build``) met a refused table (owner decision 4,
    #1160): it stops before any side effect, naming every one."""


#: Which step of the rule placed a table.
Evidence = Literal["mirror path", "name", "catalog ID", "key file"]

#: The clause of the clash sentence for each step: "[repos.X]: <clause>
#: catalog repository ..." (the key-file one is #982's).
_CLAUSE: dict[str, str] = {
    "mirror path": "its mirror {mirror} is the mirror path the catalog "
                   "records for",
    "name": "its name is the name of",
    "catalog ID": "its name is the catalog ID of",
    "name ignoring case": "its name, ignoring case, is the name of",
    "key file": "its mirror {mirror} holds the key file of",
}


def _read_rows(conn: sqlite3.Connection | None) -> list[Repository]:
    """Every catalog row, of any vintage (I10): only ``repo_id`` is
    needed.  No name column: the name is the ID; no status: active."""
    if conn is None:
        return []
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(repositories)")}
    if "repo_id" not in cols:
        return []

    def col(name: str, default: str) -> str:
        return name if name in cols else default

    rows = conn.execute(
        "SELECT repo_id, "
        f"{col('name', 'repo_id')}, {col('mirror_path', chr(39) * 2)}, "
        f"{col('encryption_key_id', chr(39) * 2)}, "
        f"{col('created_at', chr(39) * 2)}, "
        f"{col('status', chr(39) * 2)} FROM repositories"
    ).fetchall()
    out = [
        Repository(
            repo_id=str(r[0]),
            name=str(r[1] if r[1] is not None else r[0]),
            mirror_path=str(r[2] or ""),
            encryption_key_id=str(r[3] or ""),
            created_at=str(r[4] or ""),
            status=str(r[5] or REPO_STATUS_ACTIVE),
        )
        for r in rows
    ]
    return sorted(out, key=lambda r: (r.name, r.repo_id))


def _named(rows: Iterable[Repository], name: str) -> str:
    """``get_repo_by_name``'s sentence for two rows of one name."""
    ids = ", ".join(sorted(r.repo_id for r in rows))
    return (f"More than one repository in the catalog is named '{name}' "
            f"(IDs: {ids}).")


def _listed(rows: Iterable[Repository]) -> str:
    return ", ".join(f"'{r.name}' ({r.repo_id})" for r in rows)


def _listed_and(rows: Iterable[Repository]) -> str:
    """``'a' (id-1), 'b' (id-2) and 'c' (id-3)``."""
    each = [f"'{r.name}' ({r.repo_id})" for r in rows]
    return (", ".join(each[:-1]) + " and " + each[-1]
            if len(each) > 1 else "".join(each))


@dataclass(frozen=True)
class _Candidate:
    repo: Repository
    step: str  # a key of _CLAUSE


class TableJoin:
    """Which catalog repository each repository table is (see the module).

    Answers are fixed when the join is made (:meth:`of`): make a new one
    after ``repo add``, ``repo retire``/``activate``, a catalog import or
    a mirror path refresh.
    """

    def __init__(
        self,
        reads: Reads,
        repositories: tuple[Repository, ...],
        tables: Mapping[str, RepositoryConfig],
        placed: Mapping[str, tuple[Repository, Evidence]],
        refused: Mapping[str, str],
        retired_names: Mapping[str, Repository] | None = None,
        retired_refused: Iterable[str] = (),
    ) -> None:
        self.reads = reads
        #: Every catalog row, any status, sorted by name.
        self.repositories = repositories
        #: Table name -> the sentence that refuses it.
        self.refused: Mapping[str, str] = MappingProxyType(dict(refused))
        #: Table name -> the one retired row its name is the name of, for
        #: each table refused only for that (a subset of :attr:`refused`).
        #: The table names that row: :meth:`find` maps its name to it, and
        #: readers of retired-set advice and recorded splits read it.
        self.retired_names: Mapping[str, Repository] = MappingProxyType(
            dict(retired_names or {}))
        self._tables = dict(tables)
        self._placed = dict(placed)
        self._by_id = {r.repo_id: r for r in repositories}
        self._table_of = {repo.repo_id: t for t, (repo, _e) in placed.items()}
        #: Tables refused for a retired name, of one row or several.
        self._retired_tables = frozenset(retired_refused)

    # -- making one -----------------------------------------------------

    @classmethod
    def of(
        cls,
        conn: sqlite3.Connection | None,
        config: LCSASConfig | None,
        *,
        reads: Reads,
        key_timeout: float | None = None,
    ) -> TableJoin:
        """Join *config*'s repository tables to *conn*'s catalog rows.

        *conn* None is no catalog; *config* None is no tables.  Raises
        only the sqlite3 errors of a catalog that cannot be read.

        *key_timeout* (``Reads.KEY_FILES`` only): first probe each
        ``keys/`` with that time bound (:func:`lcsas.utils.fs.is_dir_bounded`);
        one that does not answer in time places nothing, so a stale mount
        cannot hang the join (#427).  For a command that reads no mirror
        itself (the ``--repo`` warning).
        """
        rows = _read_rows(conn)
        tables: dict[str, RepositoryConfig] = (
            dict(config.repositories) if config is not None else {})
        return cls(reads, tuple(rows), tables,
                   *_Placement(rows, tables, reads, key_timeout).run())

    def refuse_any(self, nothing: str) -> None:
        """Raise :class:`RefusedTablesError` naming every refused table,
        when there is one; *nothing* ends it ("Nothing was staged.")."""
        if not self.refused:
            return
        lines = "\n".join(f"  {self.refused[t]}" for t in sorted(self.refused))
        raise RefusedTablesError(
            f"lcsas.toml has {len(self.refused)} repository table(s) that "
            f"cannot be joined to one catalog repository, and every disc "
            f"carries every repository's metadata:\n{lines}\n{nothing}",
            recovery_hint=self._refused_hint(),
        )

    def _refused_hint(self) -> str:
        """What to do about :attr:`refused`: for a table named after a
        retired repository, remove it or activate that repository; for
        any other, give it its own repository's mirror path."""
        retired = sorted(t for t in self.refused if t in self._retired_tables)
        clash = len(self.refused) > len(retired)
        steps = []
        if clash:
            steps.append("Give each [repos.<name>] table its own repository's "
                         "mirror_path (or its catalog ID as its name).")
        if retired:
            steps.append(
                "Remove each table named after a retired repository, or "
                "run 'lcsas repo activate <catalog ID>' with the ID named "
                "above to back that repository up again.")
        return " ".join(steps) + " Then run the command again."

    # -- repository table -> catalog repository -------------------------

    def repository(self, table: str) -> Repository | None:
        """The catalog repository *table* is, or None when no step
        places it.  Raises :class:`TableRefusedError` for a refused table."""
        if table in self.refused:
            raise TableRefusedError(self.refused[table])
        hit = self._placed.get(table)
        return hit[0] if hit is not None else None

    def evidence(self, table: str) -> Evidence | None:
        """Which step placed *table*; None when it is not placed."""
        hit = self._placed.get(table)
        return hit[1] if hit is not None else None

    # -- catalog repository -> repository table -------------------------

    def table(self, repo_id: str) -> RepositoryConfig | None:
        """The repository table of the catalog repository *repo_id*, or
        None when no table is placed on it (refused ones included)."""
        name = self._table_of.get(repo_id)
        return self._tables[name] if name is not None else None

    def config_names(self) -> dict[str, str]:
        """Catalog ID -> table name, for exactly the placed tables."""
        return dict(self._table_of)

    def retired_table(self, repo_id: str) -> RepositoryConfig | None:
        """The table that names the retired repository *repo_id*
        (:attr:`retired_names`), or None when no table or two do.  Only
        for what is said or read about a retired set, never to stage it."""
        named = [t for t, r in self.retired_names.items()
                 if r.repo_id == repo_id]
        return self._tables[named[0]] if len(named) == 1 else None

    def unplaced_tables(self) -> tuple[str, ...]:
        """The table names neither placed nor refused, sorted."""
        return tuple(sorted(t for t in self._tables
                            if t not in self._placed and t not in self.refused))

    # -- the words typed after --repo ----------------------------------

    def find(self, ref: str) -> Repository | None:
        """The catalog repository *ref* means.

        A table name means its table's repository (:meth:`repository`,
        a refusal included), never anything else; a table refused only
        for the name of one retired row means that row
        (:attr:`retired_names`).  Any other word is a catalog name (any
        status), then a catalog ID, then a catalog name ignoring case.
        Raises ValueError when a name matches two rows.
        """
        if ref in self.retired_names:
            return self.retired_names[ref]
        if ref in self._tables:
            return self.repository(ref)
        named = [r for r in self.repositories if r.name == ref]
        if len(named) > 1:
            raise ValueError(_named(named, ref))
        if named:
            return named[0]
        if ref in self._by_id:
            return self._by_id[ref]
        folded = [r for r in self.repositories
                  if r.name.lower() == ref.lower()]
        if len(folded) > 1:
            raise ValueError(
                f"'{ref}' matches {len(folded)} repositories; use its "
                "catalog ID (`lcsas repo list`)."
            )
        return folded[0] if folded else None

    def ref(self, repo_id: str) -> str:
        """The word for ``--repo`` that :meth:`find` maps back to
        *repo_id*: its catalog name when that finds it, else its table
        name, else the catalog ID."""
        repo = self._by_id.get(repo_id)
        if repo is None:
            return repo_id
        try:
            if self.find(repo.name) is repo:
                return repo.name
        except ValueError:
            pass
        table = self._table_of.get(repo_id)
        return table if table is not None else repo_id


class _Placement:
    """The one ordered rule, run once over every table and row."""

    def __init__(
        self,
        rows: list[Repository],
        tables: Mapping[str, RepositoryConfig],
        reads: Reads,
        key_timeout: float | None = None,
    ) -> None:
        self.rows = rows
        self.tables = tables
        self.reads = reads
        self.key_timeout = key_timeout
        self.placed: dict[str, tuple[Repository, Evidence]] = {}
        self.refused: dict[str, str] = {}
        #: Table -> the retired rows its name reached (placed nothing).
        self.retired_by_name: dict[str, tuple[Repository, ...]] = {}
        self._resolved_rows: dict[str, Path | None] = {}

    def run(self) -> tuple[dict[str, tuple[Repository, Evidence]],
                           dict[str, str], dict[str, Repository], set[str]]:
        self._round(self._lexical_path)
        if self.reads >= Reads.PATHS:
            self._round(self._resolved_path)
        self._round(self._name)
        if self.reads >= Reads.KEY_FILES:
            self._round(self._key_file)
        # After the key-file step, which may still place such a table.
        retired_names: dict[str, Repository] = {}
        retired_refused: set[str] = set()
        holder = {repo.repo_id: t for t, (repo, _e) in self.placed.items()}
        for table, repos in sorted(self.retired_by_name.items()):
            if table in self.placed or table in self.refused:
                continue
            if len(repos) == 1 and repos[0].repo_id in holder:
                # Another table is that repository: a clash, not a name.
                self.refused[table] = self._clash(
                    table, _Candidate(repos[0], "name"),
                    [holder[repos[0].repo_id]])
                continue
            retired_refused.add(table)
            if len(repos) == 1:
                retired_names[table] = repos[0]
                self.refused[table] = self._retired_sentence(table, repos[0])
            else:
                self.refused[table] = self._retired_rows_sentence(table, repos)
        return self.placed, self.refused, retired_names, retired_refused

    def _open(self) -> list[str]:
        return sorted(t for t in self.tables
                      if t not in self.placed and t not in self.refused)

    def _round(
        self, step: Callable[[str], _Candidate | None],
    ) -> None:
        """One step for every open table; then place, or refuse the
        tables whose row is taken or shared (I1, I3)."""
        found: dict[str, _Candidate] = {}
        for table in self._open():
            try:
                hit = step(table)
            except TableRefusedError as exc:
                self.refused[table] = str(exc)
                continue
            if hit is not None:
                found[table] = hit
        holder = {repo.repo_id: t for t, (repo, _e) in self.placed.items()}
        for table, hit in sorted(found.items()):
            rid = hit.repo.repo_id
            others = sorted(
                ([holder[rid]] if rid in holder else [])
                + [t for t, h in found.items()
                   if h.repo.repo_id == rid and t != table])
            if others:
                self.refused[table] = self._clash(table, hit, others)
        for table, hit in found.items():
            if table not in self.refused:
                self.placed[table] = (hit.repo, _evidence(hit.step))

    def _clash(self, table: str, hit: _Candidate, others: list[str]) -> str:
        mirror = self.tables[table].mirror_path
        clause = _CLAUSE[hit.step].format(mirror=mirror)
        tables = ", ".join(f"[repos.{t}]" for t in others)
        return (
            f"[repos.{table}]: {clause} catalog repository "
            f"'{hit.repo.name}' ({hit.repo.repo_id}), which {tables} also "
            f"joins. Which table is that repository is not guessed; "
            f"nothing was done for [repos.{table}]."
        )

    def _by_path(
        self, table: str, same: Callable[[Repository], bool],
    ) -> _Candidate | None:
        """The row at *table*'s mirror path; a path two rows share is
        told apart by the table name (pre-#685 catalogs), else refused."""
        by_path = [r for r in self.rows if r.mirror_path and same(r)]
        if len(by_path) > 1:
            named = [r for r in by_path if r.name == table]
            if len(named) == 1:
                return _Candidate(named[0], "mirror path")
            if named:
                raise TableRefusedError(_named(named, table))
            raise TableRefusedError(
                f"More than one repository in the catalog has the mirror "
                f"path {self.tables[table].mirror_path}: {_listed(by_path)}."
            )
        return _Candidate(by_path[0], "mirror path") if by_path else None

    def _lexical_path(self, table: str) -> _Candidate | None:
        mirror = self.tables[table].mirror_path
        return self._by_path(
            table, lambda r: same_mirror_path(r.mirror_path, mirror))

    def _resolved_path(self, table: str) -> _Candidate | None:
        mine = _resolved(self.tables[table].mirror_path)
        if mine is None:
            return None
        return self._by_path(table, lambda r: self._row_resolved(r) == mine)

    def _row_resolved(self, repo: Repository) -> Path | None:
        if repo.repo_id not in self._resolved_rows:
            self._resolved_rows[repo.repo_id] = _resolved(
                Path(repo.mirror_path))
        return self._resolved_rows[repo.repo_id]

    def _name(self, table: str) -> _Candidate | None:
        active = [r for r in self.rows if r.status != REPO_STATUS_RETIRED]
        named = [r for r in active if r.name == table]
        if len(named) > 1:
            raise TableRefusedError(_named(named, table))
        if named:
            return _Candidate(named[0], "name")
        by_id = [r for r in self.rows if r.repo_id == table]
        if by_id:
            return _Candidate(by_id[0], "catalog ID")
        folded = [r for r in active if r.name.lower() == table.lower()]
        if len(folded) > 1:
            raise TableRefusedError(
                f"'{table}' matches {len(folded)} repositories; use its "
                "catalog ID (`lcsas repo list`)."
            )
        if folded:
            return _Candidate(folded[0], "name ignoring case")
        retired = ([r for r in self.rows if r.name == table]
                   or [r for r in self.rows
                       if r.name.lower() == table.lower()])
        if retired:
            self.retired_by_name[table] = tuple(retired)
        return None

    def _key_file(self, table: str) -> _Candidate | None:
        from lcsas.utils.fs import read_repo_key_ids

        mirror = self.tables[table].mirror_path
        if self.key_timeout is not None:
            from lcsas.utils.fs import is_dir_bounded

            if is_dir_bounded(Path(mirror) / "keys",
                              self.key_timeout) is None:
                return None  # a stale mount places nothing (#427)
        try:
            key_ids = read_repo_key_ids(Path(mirror))
        except OSError:
            return None  # an unreadable keys/ places nothing
        matches = [r for r in self.rows if holds_recorded_key(r, key_ids)]
        if len(matches) > 1:
            raise TableRefusedError(
                f"[repos.{table}]: its mirror {mirror} holds the key files "
                f"of more than one catalog repository: {_listed(matches)}. "
                f"Which one it is is not guessed; nothing was done for it."
            )
        return _Candidate(matches[0], "key file") if matches else None

    def _retired_sentence(self, table: str, repo: Repository) -> str:
        """A table whose name reaches only one retired row (#1156).

        Its ways out: a scan, when its mirror may hold the row's key
        files (never said once the key files were read); removing the
        table; or activating the row by its catalog ID.  Never ``repo
        add``: the table may well be that repository (#958).
        """
        mirror = self.tables[table].mirror_path
        recorded = (f"the catalog records its mirror at {repo.mirror_path}, "
                    f"not {mirror}" if repo.mirror_path else
                    "the catalog records no mirror path for it")
        if self.reads >= Reads.KEY_FILES:
            check = f" Its mirror {mirror} holds none of its key files either."
        elif repo.encryption_key_id:
            check = (f" If its mirror {mirror} holds that repository's key "
                     f"files, 'lcsas scan' joins the table to it by them.")
        else:
            check = ""
        return (
            f"[repos.{table}]: its name is the name of retired catalog "
            f"repository '{repo.name}' ({repo.repo_id}), but a retired "
            f"repository is joined to a table only by its mirror path, its "
            f"catalog ID or its key files, never by its name alone, and "
            f"{recorded}.{check} To keep it retired, remove the "
            f"[repos.{table}] table. To back it up again, run 'lcsas repo "
            f"activate {repo.repo_id}'. Nothing was done for "
            f"[repos.{table}]."
        )

    def _retired_rows_sentence(
        self, table: str, repos: tuple[Repository, ...],
    ) -> str:
        """A table whose name reaches two retired rows of one name (a
        catalog from before #685): the same ways out, for one of them."""
        return (
            f"[repos.{table}]: its name is the name of the retired catalog "
            f"repositories {_listed_and(repos)}, but a retired "
            f"repository is joined to a table only by its mirror path, its "
            f"catalog ID or its key files, never by its name alone. To keep "
            f"them retired, remove the [repos.{table}] table. To back one "
            f"of them up again, run 'lcsas repo activate' with its catalog "
            f"ID. Nothing was done for [repos.{table}]."
        )


def _evidence(step: str) -> Evidence:
    if step in ("name", "name ignoring case"):
        return "name"
    if step == "catalog ID":
        return "catalog ID"
    if step == "key file":
        return "key file"
    return "mirror path"


def _resolved(path: Path) -> Path | None:
    """``path.resolve()``, None when it cannot be (an OSError) or the
    path is blank (``Path('')`` is the current folder, never a mirror)."""
    if not str(path) or str(path) == ".":
        return None
    try:
        return path.resolve()
    except OSError:
        return None


__all__ = [
    "Evidence",
    "Reads",
    "RefusedTablesError",
    "TableJoin",
    "TableRefusedError",
]

