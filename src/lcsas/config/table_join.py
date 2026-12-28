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
2. **name**, three steps: the catalog name of an *active* row; then a
   catalog ID of any status; then the catalog name of an active row
   ignoring case.  So ``[repos.photos]`` is 'photos', and only a
   ``[repos.Photos]`` beside it is refused (#1217).
3. **key file** (reads ``KEY_FILES``): the catalog's recorded key id
   among the file names in the mirror's ``keys/`` (#982).  Before it, a
   table placed by its name is refused when its mirror holds the key
   file of another row (or of several) and not its own row's: a name
   never outweighs the key files.

Each step looks only at the tables the steps before it left open.  A
table that would be a guess is *refused*, with a sentence naming every
candidate: two rows at one step, a row an earlier step gave another
table, two tables reaching one row at one step, or a retired row reached
by its name alone (a retired repository is joined only by its mirror
path, its catalog ID or its key files).  The sentence also says what to
do; what prints it adds no second way out.  One repository has at most
one table, and :meth:`TableJoin.table` is the exact inverse of
:meth:`TableJoin.repository`.

A table named after a retired repository, and placed by no mirror path,
catalog ID or key file, is always refused (#1160 decision 13): it names
nothing, and ``--repo`` with its name is refused with its sentence.  The
sentence offers every way out once, in one numbered list
(:func:`retired_ways_out`), each as a condition, as a moved or re-keyed
mirror of the retired repository looks just like a new repository's:
first ``lcsas scan``, while the key files are unread and
a catalog row no table is joined to records one (it joins the table by
them to whichever repository they are, of any status); ``lcsas repo activate <catalog
ID>`` if the table is that retired repository; renaming the table and
``lcsas repo add <new name> <mirror>`` if it is a repository the catalog
does not have yet (:func:`new_set_step`); removing the table to keep it
retired.  Only what is *said* about a retired
set may look up that table (:meth:`TableJoin.named_table`), never what
is placed or written.

What a join may read besides the catalog and lcsas.toml is the caller's
to say (:class:`Reads`): ``status`` and the ``--repo`` words read nothing
(#427, #1003); the burn resolves mirror paths; ``scan`` and ``volume
impact`` also list ``keys/`` (#982, #997).  ``stage`` and ``meta
build`` resolve mirror paths and, with a time bound, list ``keys/`` of
each table placed by its name (a catalog name, never a catalog ID), for
rule (b) only (*name_key_files*, #1167): a table at another set's
mirror is refused before they write that set's packs, key id or
metadata as the table's, and no table is placed by its key files there.  Only when its join leaves a
table unplaced does ``status`` resolve mirror paths, each probed first
within one time bound and never a retired repository's, to tell a table
never registered from one at a symlink of a registered mirror (#1184,
:meth:`TableJoin.unplaced_tables`).
"""
from __future__ import annotations

import enum
import sqlite3
import time
from collections.abc import Callable, Collection, Iterable, Mapping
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
from lcsas.exceptions import ConfigError, InputError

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
    #: the name step (#982), and for each table it placed by its name.
    KEY_FILES = 2


class TableRefusedError(InputError):
    """Joining a repository table would be a guess.  ``str()`` is the
    whole owner sentence; it names every candidate."""


class RefusedTablesError(ConfigError):
    """A command that writes every repository's metadata onto discs
    (``stage``, ``meta build``) met a refused table (owner decision 4,
    #1160), or a table whose name is another catalog repository's
    (#1186, #1287): it stops before any side effect, naming every one."""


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


#: The way out for a table that may be any of several rows.
_NAME_BY_ID = ("Name the table [repos.<catalog ID>], with the ID of the one "
               "it is.")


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


@dataclass(frozen=True)
class _Named:
    """A table refused because its name is only retired rows' names."""

    rows: tuple[Repository, ...]
    #: Its sentence offers a scan first: the key files were not read,
    #: and some catalog row no table holds records a key file the scan
    #: may find.
    scan: bool
    #: How it may still be its one retired row (a key of :data:`_CHANGE`).
    change: str = ""


#: How a table named after a retired row may still be that row, by what
#: was read (decision 13).
_CHANGE: dict[str, str] = {
    "": "",
    # Its key files were not read.
    "moved or rekeyed": "its mirror moved, or its password changed",
    # Read: none is the one the row records (a mirror that only moved
    # would still hold it).
    "rekeyed": "its password changed",
    "moved and rekeyed": "its mirror moved and its password changed",
}


def change_note(kind: str) -> str:
    """``" (its mirror moved, or its password changed)"``: the note for
    :attr:`_Named.change` *kind*; empty for none."""
    words = _CHANGE[kind]
    return f" ({words})" if words else ""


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
        named: Mapping[str, _Named] | None = None,
        unanswered: Iterable[str] = (),
        undecided: Mapping[str, tuple[str, ...]] | None = None,
        out_of_time: Iterable[str] = (),
        probe_timeout: float | None = None,
        name_key_files: float | None = None,
    ) -> None:
        self.reads = reads
        #: Every catalog row, any status, sorted by name.
        self.repositories = repositories
        #: Table name -> the sentence that refuses it.
        self.refused: Mapping[str, str] = MappingProxyType(dict(refused))
        self._tables = dict(tables)
        self._placed = dict(placed)
        self._by_id = {r.repo_id: r for r in repositories}
        self._table_of = {repo.repo_id: t for t, (repo, _e) in placed.items()}
        #: Refused table -> the retired rows its name is the name of, and
        #: whether its sentence offers a scan (a subset of :attr:`refused`).
        self._named = dict(named or {})
        #: Tables whose own mirror path or ``keys/`` was probed and did
        #: not answer within ``probe_timeout``.
        self.unanswered: frozenset[str] = frozenset(unanswered)
        #: Table -> the mirror paths that were probed and did not answer,
        #: for each table left open because of them: the resolved step
        #: placed it nowhere while an active catalog repository's mirror
        #: did not answer (one of them may be its repository), or it was
        #: in :attr:`out_of_time`.  With :attr:`unanswered`, neither
        #: placed nor known to be unplaced.
        self.undecided: Mapping[str, tuple[str, ...]] = MappingProxyType(
            dict(undecided or {}))
        #: Tables left unchecked because the time bound was spent (or
        #: nearly) before a probe they needed was started: never asked,
        #: so never said not to answer (a subset of :attr:`undecided`).
        self.out_of_time: frozenset[str] = frozenset(out_of_time)
        self._probe_timeout = probe_timeout
        self._name_key_files = name_key_files

    # -- making one -----------------------------------------------------

    @classmethod
    def of(
        cls,
        conn: sqlite3.Connection | None,
        config: LCSASConfig | None,
        *,
        reads: Reads,
        probe_timeout: float | None = None,
        name_key_files: float | None = None,
    ) -> TableJoin:
        """Join *config*'s repository tables to *conn*'s catalog rows.

        *conn* None is no catalog; *config* None is no tables.  Raises
        only the sqlite3 errors of a catalog that cannot be read.

        *probe_timeout* (``Reads.PATHS`` and up): one time bound, in
        seconds, for every probe the join makes: each mirror path is
        probed (:func:`lcsas.utils.fs.is_dir_bounded`) before it is
        resolved, and each ``keys/`` before it is listed, with what is
        left of it; one that does not answer in time places nothing and
        leaves its table in :attr:`unanswered` (an active catalog
        repository's mirror path: the tables then left open in
        :attr:`undecided`), so a stale mount cannot hang the join
        (#427).  Once too little is left to start a probe, the tables
        that needed one are :attr:`out_of_time`: not checked, never said
        not to answer.  The mirror path of a retired repository is then
        never touched (pre-tag D4-2): a table's resolved path is compared
        with the path the catalog records for it, as it is ('repo add'
        records it resolved).  For a command that reads no mirror itself
        (the ``--repo`` warning, ``status``).

        *name_key_files* (``Reads.PATHS``; #1167): also apply rule (b)
        of the key-file step, and only it: list ``keys/`` of each table
        placed by its name (a catalog name, exactly or ignoring case;
        never one placed by its catalog ID), all within this one time
        bound in seconds (with *probe_timeout*, within that one), and
        refuse a table whose mirror holds the key file of another row and
        not its own row's, with the sentence a join at ``Reads.KEY_FILES`` gives
        it.  Whether that sentence offers the other row's catalog ID as
        the table name is decided as that join would: when no placed
        table holds that row, the ``keys/`` of the tables left unplaced
        are listed too, within the same bound, only to tell whether the
        key-file step would join one of them to it (never to place it);
        one that cannot be read or does not answer may, so the offer is
        left out.  A ``keys/`` that cannot be read, or does not answer
        in time, leaves its table placed by its name, as without it.  No
        table is placed by its key files, and every wording that tells
        whether the key files were read is that of ``Reads.PATHS``.  For the
        commands that write every repository's metadata onto discs
        (``stage``, its pack sync, ``meta build``).
        """
        rows = _read_rows(conn)
        tables: dict[str, RepositoryConfig] = (
            dict(config.repositories) if config is not None else {})
        return cls._made(rows, tables, reads, probe_timeout, name_key_files)

    @classmethod
    def _made(
        cls, rows: list[Repository], tables: dict[str, RepositoryConfig],
        reads: Reads, probe_timeout: float | None,
        name_key_files: float | None = None,
    ) -> TableJoin:
        return cls(reads, tuple(rows), tables,
                   *_Placement(rows, tables, reads, probe_timeout,
                               name_key_files).run(),
                   probe_timeout=probe_timeout,
                   name_key_files=name_key_files)

    def with_status(self, repo_id: str, status: str) -> TableJoin:
        """This join as it will be once the catalog repository *repo_id*
        has *status* (``repo retire``/``activate``): the same tables and
        reads, the rule run again.  At ``Reads.NONE`` it reads nothing."""
        from dataclasses import replace

        rows = [replace(r, status=status) if r.repo_id == repo_id else r
                for r in self.repositories]
        return self._made(rows, dict(self._tables), self.reads,
                          self._probe_timeout, self._name_key_files)

    def refuse_any(self, nothing: str) -> None:
        """Raise :class:`RefusedTablesError` naming every refused table,
        when there is one; *nothing* ends it ("Nothing was staged.").

        Else raise it naming every table whose name is another catalog
        repository's (:meth:`name_clashes`, #1186), when there is one:
        the discs and the estate card would name two backup sets alike
        (owner decision on #1287: the commands that write every
        repository's metadata onto discs refuse what ``config check``
        reports)."""
        if not self.refused:
            self._refuse_name_clashes(nothing)
            return
        lines = "\n".join(f"  {self.refused[t]}" for t in sorted(self.refused))
        raise RefusedTablesError(
            f"lcsas.toml has {len(self.refused)} repository table(s) that "
            f"cannot be joined to one catalog repository, and every disc "
            f"carries every repository's metadata:\n{lines}\n{nothing}",
            recovery_hint=("Do what each line above says, then run the "
                           "command again."),
        )

    def _refuse_name_clashes(self, nothing: str) -> None:
        """:meth:`refuse_any` for the tables of :meth:`name_clashes`."""
        clashes = self.name_clashes()
        if not clashes:
            return
        lines = "\n".join(f"  {sentence}" for _t, sentence in clashes)
        raise RefusedTablesError(
            f"lcsas.toml has {len(clashes)} repository table(s) whose name "
            f"is the name of another catalog repository, and new discs and "
            f"the estate card name each backup set by its table name:\n"
            f"{lines}\n{nothing}",
            recovery_hint=("Rename each table as its line above says. Then "
                           "run the command again."),
        )

    def name_clash(self, table: str) -> Repository | None:
        """Another catalog repository whose catalog name is *table*, the
        name of the table joined to its repository by its mirror path;
        None when there is none, or *table* is not placed (#1186).  (The
        key-file step runs only in ``scan``, which then records the
        table's mirror path.)  The discs and the estate card name a
        backup set by its table name, so the two would share one name:
        the table kept after a retired repository's name, its mirror now
        a new repository's, is the way in.  A retired repository is
        named by its catalog name (RETIRED_SETS.txt, the retired lists);
        an active one with a table of its own by that table's name, so
        it is no clash."""
        hit = self._placed.get(table)
        if hit is None or hit[1] != "mirror path":
            return None
        repo = hit[0]
        if repo.name == table:
            return None
        others = [r for r in self.repositories
                  if r.name == table and r.repo_id != repo.repo_id
                  and (r.status == REPO_STATUS_RETIRED
                       or self.table(r.repo_id) is None)]
        return others[0] if others else None

    def name_clashes(self) -> list[tuple[str, str]]:
        """``(table, sentence)`` for each table of :meth:`name_clash`,
        sorted by table: what ``config check`` reports, and ``stage``,
        ``consolidate --execute`` and ``meta build`` refuse
        (:meth:`refuse_any`, #1287)."""
        out: list[tuple[str, str]] = []
        for table in sorted(self._tables):
            other = self.name_clash(table)
            if other is None:
                continue
            repo = self._placed[table][0]
            out.append((table, (
                f"[repos.{table}] is catalog repository '{repo.name}' "
                f"({repo.repo_id}), joined by its {self.evidence(table)}, "
                f"but its name is the name of {other.status} catalog "
                f"repository '{other.name}' ({other.repo_id}): new discs "
                f"and the estate card would name two backup sets "
                f"'{table}'. Rename the table to [repos.{repo.name}].")))
        return out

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

    def named_table(self, repo_id: str) -> RepositoryConfig | None:
        """The table refused because its name is the name of the retired
        repository *repo_id* and of no other row (decision 13), or None.
        For what is *said* about a retired set only (its advice, its
        recorded split on the estate card): never to place, stage or
        write anything."""
        for table, named in self._named.items():
            if len(named.rows) == 1 and named.rows[0].repo_id == repo_id:
                return self._tables[table]
        return None

    def named_scan(self, table: str) -> bool:
        """The refusal of *table*, a table named after a retired
        repository, offers a scan first: its key files were not read,
        and some catalog row (of any status) that no table is joined to
        records a key file, so the scan may join it to that repository
        (False for any other table)."""
        named = self._named.get(table)
        return named is not None and named.scan

    def named_change(self, table: str) -> str:
        """How *table*, refused for its one retired row's name, may still
        be that row (a key for :func:`change_note`); "" for any other."""
        named = self._named.get(table)
        return named.change if named is not None else ""

    def named_rows(self, table: str) -> tuple[Repository, ...]:
        """The retired rows whose name refused *table* (decision 13);
        empty for any other table.  For what is *said* only."""
        named = self._named.get(table)
        return named.rows if named is not None else ()

    def unplaced_tables(self) -> tuple[str, ...]:
        """The table names neither placed nor refused, sorted.  A table
        in :attr:`unanswered` or :attr:`undecided` is left out: a mirror
        did not answer, so whether a step would place it is not known.

        Only a join at ``Reads.PATHS`` or up can tell a table never
        registered with ``repo add`` from one at a symlink of the mirror
        path ``repo add`` recorded (it ``resolve()``s it) under another
        name: at ``Reads.NONE`` the second is unplaced too (#1184).  A
        command that says a table is not registered asks a join at
        ``Reads.PATHS`` or up (``config check``, ``scan``, ``stage``;
        ``status`` makes one, with a time bound, only when its join at
        ``Reads.NONE`` leaves a table unplaced)."""
        return tuple(sorted(t for t in self._tables
                            if t not in self._placed and t not in self.refused
                            and t not in self.unanswered
                            and t not in self.undecided))

    def unknown_reason(self, table: str) -> str | None:
        """Why whether *table* is registered is not known, as a clause,
        or None when it is known: its own mirror did not answer; it was
        not checked, as the time bound ran out (after which mirrors did
        not answer); or it may be the repository whose mirror did not
        answer.  Each names only mirrors that were probed and did not
        answer."""
        silent = " and ".join(self.undecided.get(table, ()))
        if table in self.unanswered:
            return f"its mirror {self._tables[table].mirror_path} did not answer"
        if table in self.out_of_time:
            after = f" after {silent} did not answer" if silent else ""
            return f"it was not checked: the mirror checks ran out of time{after}"
        if table in self.undecided:
            return (f"it may be a catalog repository whose mirror did not "
                    f"answer: {silent}")
        return None

    def scan_first(self, table: str) -> bool:
        """Whether :meth:`unplaced_sentence` offers ``lcsas scan`` first
        for *table*: the key files were not read, and a catalog
        repository no table is joined to records a key file, so the scan
        may join the table to it (a table renamed in a catalog rebuilt
        from discs, :func:`scan_may_join`)."""
        return (self.reads < Reads.KEY_FILES
                and scan_may_join(self.repositories,
                                  set(self.config_names())))

    def unplaced_sentence(self, table: str) -> str:
        """What to say of *table*, one of :meth:`unplaced_tables`: no
        catalog repository is joined to it, as it was never registered
        with ``repo add`` (#1184).  Scan skips it, so no disc holds it.
        The table name is free for ``repo add``: a catalog name or ID
        equal to it would have placed or refused the table.  The scan is
        offered first only while the key files are unread and a catalog
        repository that no table is joined to records a key file
        (:func:`scan_may_join`): a table renamed in a catalog rebuilt
        from discs is joined by its key files only at the scan.  A new
        mirror whose ``repo add`` was forgotten gets none.  ``config
        check``, ``scan``, ``stage`` and ``status`` all say this."""
        mirror = str(self._tables[table].mirror_path)
        scan = (f" {scan_sentence(f'its mirror {mirror}')}"
                if self.scan_first(table) else "")
        return (
            f"[repos.{table}]: no catalog repository is joined to it (none "
            f"has its mirror path {mirror}, its name or its catalog ID), so "
            f"'lcsas scan' and 'lcsas stage' leave it out: no disc holds "
            f"its backups or lists it.{scan} I{NEW_SET_IF[1:]}, register it "
            f"with 'lcsas repo add {table} {mirror}'."
        )

    def backup_sets(self) -> tuple[str, ...]:
        """The table names of the backup sets the heir is told are on the
        discs, sorted: each table placed on a catalog repository that is
        not retired (#1184, #1185).  A table no step places (never
        registered with ``repo add``), a refused one and a retired
        repository's kept table are none: a retired repository is named
        only among the retired sets."""
        return tuple(sorted(t for t, (repo, _e) in self._placed.items()
                            if repo.status != REPO_STATUS_RETIRED))

    def heir_config(self, config: LCSASConfig) -> LCSASConfig:
        """*config* with only the repository tables of
        :meth:`backup_sets`: what every page an heir reads that lists the
        backup sets (a data disc's START_HERE.txt, PASSWORD_INFO.txt and
        CONFIG_SUMMARY.txt, the estate card) is given, never the raw
        lcsas.toml tables.  *config* is the config this join was made
        of.  START_HERE.txt, PASSWORD_INFO.txt and the estate card also
        name each active catalog repository with no table, from the
        password states (``lcsas.staging.metadata.backup_set_names``,
        #1261)."""
        from dataclasses import replace

        return replace(config, repositories={
            t: config.repositories[t] for t in self.backup_sets()})

    def key_file_doubt(
        self, ref: str, repo: Repository, key_ids: Collection[str] | None,
        *, opened: bool = False,
    ) -> str | None:
        """Why writing for *repo*, the row :meth:`find` gave for the
        table name *ref*, would be a guess by its key files, or None.

        A defence in depth for the commands that write a repository's
        record (``password split``/``unsplit``, ``repo activate``/
        ``remove``, #1156).  *key_ids* are the key files of *ref*'s
        mirror (:func:`table_key_ids`, None when not read) or, with
        *opened*, the one key file its password opens (None when not
        checked).  It is a guess when they hold the recorded key file of
        another row and not *repo*'s.  A word that is no table name is a
        catalog name or ID the owner typed: never a doubt.
        """
        if ref not in self._tables:
            return None
        held = set(key_ids or ())
        mine = repo.encryption_key_id
        what = ("its password opens" if opened else
                f"its mirror {self._tables[ref].mirror_path} holds")
        others = [r for r in self.repositories
                  if r.repo_id != repo.repo_id and holds_recorded_key(r, held)]
        if others and mine not in held:
            return (
                f"[repos.{ref}] is catalog repository '{repo.name}' "
                f"({repo.repo_id}), but {what} the key file of catalog "
                f"repository {_listed_and(others)}. Which repository it is "
                f"is not guessed.")
        return None

    def activation_doubt(
        self, repo: Repository, timeout: float | None = None,
    ) -> str | None:
        """Why activating the retired repository *repo* would join it to
        a table that is another repository's, or None (#1166 review).

        Once active, *repo* is joined by its name to the table of that
        name (exactly, else ignoring case), unless that table's mirror
        path places it on another row first.  That table's ``keys/`` is
        listed now, with a time bound (*timeout*, default
        :data:`lcsas.utils.fs.MIRROR_PROBE_TIMEOUT_S`; one that does not
        answer is no doubt): it is a guess when it holds the recorded key
        file of another row and not *repo*'s.  For ``repo activate``,
        before the status changes, whatever word found *repo*."""
        table = self._name_table(repo.name)
        if table is None:
            return None
        hit = self._placed.get(table)
        if (hit is not None and hit[1] == "mirror path"
                and hit[0].repo_id != repo.repo_id):
            return None
        if timeout is None:
            from lcsas.utils.fs import MIRROR_PROBE_TIMEOUT_S

            timeout = MIRROR_PROBE_TIMEOUT_S
        mirror = self._tables[table].mirror_path
        held = set(table_key_ids(mirror, timeout) or ())
        mine = repo.encryption_key_id
        others = [r for r in self.repositories
                  if r.repo_id != repo.repo_id and holds_recorded_key(r, held)]
        if not others or mine in held:
            return None
        own = " and not the one the catalog records for it" if mine else ""
        return (
            f"Once active, catalog repository '{repo.name}' "
            f"({repo.repo_id}) would be joined by its name to "
            f"[repos.{table}], but that table's mirror {mirror} holds the "
            f"key file of catalog repository {_listed_and(others)}{own}. "
            f"Which repository the table is is not guessed. Name the table "
            f"after the repository whose mirror it is (its catalog name or "
            f"ID), then run the command again.")

    def _name_table(self, name: str) -> str | None:
        """The table the name step would give an active row named *name*:
        that table name, else the one equal to it ignoring case."""
        if name in self._tables:
            return name
        folded = [t for t in self._tables if t.lower() == name.lower()]
        return folded[0] if len(folded) == 1 else None

    def mirror_doubt(
        self, ref: str, repo: Repository, timeout: float | None = None,
    ) -> str | None:
        """:meth:`key_file_doubt` on the key files of the mirror of the
        table named *ref*, listed now whatever :attr:`reads` is, with a
        time bound (*timeout*, default
        :data:`lcsas.utils.fs.MIRROR_PROBE_TIMEOUT_S`): one that does not
        answer is no doubt.  For ``repo activate``/``remove`` and
        ``password unsplit``, just before they write."""
        cfg = self._tables.get(ref)
        if cfg is None:
            return None
        if timeout is None:
            from lcsas.utils.fs import MIRROR_PROBE_TIMEOUT_S

            timeout = MIRROR_PROBE_TIMEOUT_S
        return self.key_file_doubt(
            ref, repo, table_key_ids(cfg.mirror_path, timeout))

    # -- the words typed after --repo ----------------------------------

    def find(self, ref: str) -> Repository | None:
        """The catalog repository *ref* means.

        A table name means its table's repository (:meth:`repository`,
        a refusal included: a table named after a retired repository is
        refused, and so is its name here), never anything else.  Any
        other word is a catalog name (any status), then a catalog ID,
        then a catalog name ignoring case.  Raises ValueError when a name
        matches two rows (:class:`TableRefusedError` is one).
        """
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
        probe_timeout: float | None = None,
        name_key_files: float | None = None,
    ) -> None:
        self.rows = rows
        self.tables = tables
        self.reads = reads
        self.probe_timeout = probe_timeout
        #: Rule (b) only, at Reads.PATHS, within this bound (#1167).
        self.name_key_files = name_key_files
        self.placed: dict[str, tuple[Repository, Evidence]] = {}
        self.refused: dict[str, str] = {}
        #: Table -> the retired rows its name reached (placed nothing).
        self.retired_by_name: dict[str, tuple[Repository, ...]] = {}
        #: Table -> the step (a key of _CLAUSE) that placed it.
        self.steps: dict[str, str] = {}
        #: Table -> (step, its name's row, the key files' rows): refused
        #: by rule (b), worded at the end of :meth:`run`.
        self._outweighed: dict[
            str, tuple[str, Repository, list[Repository]]] = {}
        #: Table -> its ``keys/`` listing; None when it could not be read.
        self._keys: dict[str, list[str] | None] = {}
        #: Unplaced table -> its ``keys/`` listing, read only to word
        #: rule (b) at Reads.PATHS (#1167); None when it could not be
        #: read, did not answer or was not asked in time.
        self._peeked: dict[str, list[str] | None] = {}
        #: TableJoin.unanswered, .undecided and .out_of_time.
        self.unanswered: set[str] = set()
        self.undecided: dict[str, tuple[str, ...]] = {}
        self.out_of_time: set[str] = set()
        self._resolved_rows: dict[str, Path | None] = {}
        #: The active rows' mirror paths that did not answer in time.
        self._silent_rows: list[str] = []
        #: Whether an active row's mirror was left unprobed (no time left).
        self._unchecked_rows = False
        #: Every mirror path probed that did not answer, in order.
        self._timed_out: list[str] = []
        #: When every probe must have answered (one bound for the join).
        self._deadline = (None if probe_timeout is None
                          else time.monotonic() + probe_timeout)

    def run(self) -> tuple[dict[str, tuple[Repository, Evidence]],
                           dict[str, str], dict[str, _Named], set[str],
                           dict[str, tuple[str, ...]], set[str]]:
        self._round(self._lexical_path)
        if self.reads >= Reads.PATHS:
            self._round(self._resolved_path)
        self._round(self._exact_name)
        self._round(self._catalog_id)
        self._round(self._folded_name)
        if self.reads >= Reads.KEY_FILES:
            self._names_against_key_files()
            self._round(self._key_file)
        elif self.name_key_files is not None:
            # #1167: rule (b) only.  The paths are resolved by now, so
            # this bound starts here and covers only these listings.
            if self._deadline is None:
                self._deadline = time.monotonic() + self.name_key_files
            self._names_against_key_files()
        for table, (step, repo, others) in self._outweighed.items():
            self.refused[table] = self._outweighed_sentence(
                table, step, repo, others)
        # After the key-file step, which may still place such a table.
        # Decision 13: a table named after a retired row is refused.
        named: dict[str, _Named] = {}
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
            # #1166 review: the scan joins the table to any
            # row whose key file its mirror holds, of any status (state
            # pA: the active set the table is), so it is offered first
            # whenever it may, never only for the retired row's own key.
            # It may only when such a row has no table yet: one another
            # table holds is a clash at the key-file step, never a join.
            scan = (self.reads < Reads.KEY_FILES
                    and scan_may_join(self.rows, holder))
            change = (self._change(table, repos[0])
                      if len(repos) == 1 else "")
            named[table] = _Named(repos, scan, change)
            self.refused[table] = (
                self._retired_sentence(table, repos[0], scan, change)
                if len(repos) == 1 else
                self._retired_rows_sentence(table, repos, scan))
        return (self.placed, self.refused, named, self.unanswered,
                self.undecided, self.out_of_time)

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
                self.steps[table] = hit.step

    def _clash(self, table: str, hit: _Candidate, others: list[str]) -> str:
        mirror = self.tables[table].mirror_path
        clause = _CLAUSE[hit.step].format(mirror=mirror)
        # A table that reached the row by its path or its key files has a
        # registered repository's mirror: never a new one.
        new = (f"; {NEW_SET_IF}, {new_set_step(str(mirror))}"
               if hit.step in ("name", "name ignoring case") else "")
        tables = ", ".join(f"[repos.{t}]" for t in others)
        return (
            f"[repos.{table}]: {clause} catalog repository "
            f"'{hit.repo.name}' ({hit.repo.repo_id}), which {tables} also "
            f"joins. Which table is that repository is not guessed; "
            f"nothing was done for [repos.{table}]. If it is another "
            f"catalog repository, give it that one's mirror_path, or its "
            f"catalog ID as the table name ('lcsas repo list'); if the "
            f"tables are one repository, keep only one of them{new}."
        )

    def _by_path(
        self, table: str, same: Callable[[Repository], bool],
    ) -> _Candidate | None:
        """The row at *table*'s mirror path; a path two rows share is
        told apart by the table name (pre-#685 catalogs): the catalog
        name of one of them, else its catalog ID; else refused."""
        by_path = [r for r in self.rows if r.mirror_path and same(r)]
        if len(by_path) > 1:
            named = ([r for r in by_path if r.name == table]
                     or [r for r in by_path if r.repo_id == table])
            if len(named) == 1:
                return _Candidate(named[0], "mirror path")
            raise TableRefusedError(
                f"More than one repository in the catalog has the mirror "
                f"path {self.tables[table].mirror_path}: {_listed(by_path)}. "
                f"{_NAME_BY_ID} If they are one repository that was "
                f"registered twice, remove the one with no packs with "
                f"'lcsas repo remove <catalog ID>'."
            )
        return _Candidate(by_path[0], "mirror path") if by_path else None

    def _lexical_path(self, table: str) -> _Candidate | None:
        mirror = self.tables[table].mirror_path
        return self._by_path(
            table, lambda r: same_mirror_path(r.mirror_path, mirror))

    def _resolved_path(self, table: str) -> _Candidate | None:
        mirror = self.tables[table].mirror_path
        mine, how = self._bounded_resolved(mirror)
        if how == _SILENT:
            self.unanswered.add(table)
            return None
        if how == _UNCHECKED:
            self._ran_out(table)
            return None
        if mine is None:
            return None
        hit = self._by_path(table, lambda r: self._row_is(r, mine))
        if hit is None and self._unchecked_rows:
            self._ran_out(table)
        elif hit is None and self._silent_rows:
            # A row whose mirror did not answer may be this table's.
            self.undecided[table] = tuple(self._silent_rows)
        return hit

    def _ran_out(self, table: str) -> None:
        """*table* was left unchecked: the time bound was spent."""
        self.out_of_time.add(table)
        self.undecided[table] = tuple(self._timed_out)

    def _row_is(self, repo: Repository, mine: Path) -> bool:
        """Whether *repo*'s mirror is the resolved path *mine*.  A
        bounded join never touches a retired repository's mirror
        (pre-tag D4-2: it may be gone for good, or a stale mount): its
        recorded path, which 'repo add' resolved, is compared as it is."""
        if (self.probe_timeout is not None
                and repo.status == REPO_STATUS_RETIRED):
            return same_mirror_path(repo.mirror_path, mine)
        return self._row_resolved(repo) == mine

    def _row_resolved(self, repo: Repository) -> Path | None:
        if repo.repo_id not in self._resolved_rows:
            got, how = self._bounded_resolved(Path(repo.mirror_path))
            if how == _SILENT:
                self._silent_rows.append(repo.mirror_path)
            elif how == _UNCHECKED:
                self._unchecked_rows = True
            self._resolved_rows[repo.repo_id] = got
        return self._resolved_rows[repo.repo_id]

    def _left(self) -> float | None:
        """What is left of the join's time bound (None for none), or 0
        when too little is left to start a probe (:data:`_MIN_PROBE_S`):
        such a probe would give up before a healthy mirror answered."""
        if self._deadline is None:
            return None
        left = self._deadline - time.monotonic()
        return left if left >= _MIN_PROBE_S else 0.0

    def _bounded_resolved(self, path: Path) -> tuple[Path | None, str]:
        """:func:`resolved_path`, after a probe of *path* with what is left
        of the time bound when there is one (#427), and how the probe
        went: answered; probed and silent (:data:`_SILENT`); or never
        started, as the bound was spent (:data:`_UNCHECKED`).

        Only a path the probe found to be a directory is resolved:
        ``resolve()`` stats every component, unbounded.  One it did not
        find (not there, or its stat failed: the probe cannot tell them
        apart) is no mirror on this computer, and is compared with
        nothing (#427: a stale mount whose stat fails at once must not
        be stat-ed again outside the probe)."""
        from lcsas.utils import fs

        left = self._left()
        if left is None or not str(path) or str(path) == ".":
            return resolved_path(path), _ANSWERED
        if left == 0:
            return None, _UNCHECKED
        found = fs.is_dir_bounded(path, left)
        if found is None:
            self._timed_out.append(str(path))
            return None, _SILENT
        return (resolved_path(path) if found else None), _ANSWERED

    def _active(self) -> list[Repository]:
        return [r for r in self.rows if r.status != REPO_STATUS_RETIRED]

    def _exact_name(self, table: str) -> _Candidate | None:
        named = [r for r in self._active() if r.name == table]
        if len(named) > 1:
            raise TableRefusedError(
                f"{_named(named, table)} {_NAME_BY_ID}")
        return _Candidate(named[0], "name") if named else None

    def _catalog_id(self, table: str) -> _Candidate | None:
        by_id = [r for r in self.rows if r.repo_id == table]
        return _Candidate(by_id[0], "catalog ID") if by_id else None

    def _folded_name(self, table: str) -> _Candidate | None:
        """The last name step; a table it leaves open whose name is a
        retired row's is noted (:attr:`retired_by_name`)."""
        folded = [r for r in self._active()
                  if r.name.lower() == table.lower()]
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

    def _key_ids(self, table: str) -> list[str] | None:
        """*table*'s ``keys/`` listing, read once (:func:`table_key_ids`);
        None when it could not be read or did not answer in time."""
        if table not in self._keys:
            mirror = Path(self.tables[table].mirror_path)
            left = self._left()
            if left == 0:  # the bound is spent: not asked
                self._keys[table] = None
                self._ran_out(table)
                return None
            keys, answered = _list_keys(mirror, left)
            self._keys[table] = keys
            if not answered:
                self._timed_out.append(str(mirror / "keys"))
                self.unanswered.add(table)
        return self._keys[table]

    def _names_against_key_files(self) -> None:
        """A table the name step placed whose mirror holds the key file
        of another row and not its own row's is refused: the key files
        say it is not the row its name says (#1156 review); with those of
        several other rows it is no less another's (#1217).  The test is
        :meth:`TableJoin.key_file_doubt`'s.  Placing it on
        the key files' row instead would let a later step outweigh an
        earlier one, so neither is guessed."""
        for table in sorted(self.placed):
            step = self.steps.get(table)
            if step not in ("name", "name ignoring case"):
                continue
            repo = self.placed[table][0]
            key_ids = self._key_ids(table)
            if not key_ids:
                continue
            matches = [r for r in self.rows if holds_recorded_key(r, key_ids)]
            if not matches or repo in matches:
                continue
            del self.placed[table]
            # Worded once every step has placed what it can (_outweighed).
            self.refused[table] = ""
            self._outweighed[table] = (step, repo, matches)

    def _outweighed_sentence(
        self, table: str, step: str, repo: Repository,
        others: list[Repository],
    ) -> str:
        """A table rule (b) refused, with its ways out: its catalog ID
        as its name (while no other table is that repository, and only
        when the key files are of one other row), or its own repository's
        mirror."""
        mirror = self.tables[table].mirror_path
        if len(others) > 1:
            return (
                f"[repos.{table}]: {_CLAUSE[step]} catalog repository "
                f"'{repo.name}' ({repo.repo_id}), but its mirror {mirror} "
                f"holds the key files of catalog repositories "
                f"{_listed_and(others)}, and not its own. Which repository "
                f"it is is not guessed; nothing was done for "
                f"[repos.{table}]. Point its mirror_path at its own "
                f"repository's mirror."
            )
        other = others[0]
        held = any(r.repo_id == other.repo_id
                   for r, _e in self.placed.values())
        if (not held and self.reads < Reads.KEY_FILES
                and self.name_key_files is not None):
            held = self._key_file_step_may_hold(other)
        rename = ("If" if held else
                  f"If it is '{other.name}', name the table "
                  f"[repos.{other.repo_id}]; if")
        return (
            f"[repos.{table}]: {_CLAUSE[step]} catalog repository "
            f"'{repo.name}' ({repo.repo_id}), but its mirror {mirror} "
            f"holds the key file of catalog repository "
            f"'{other.name}' ({other.repo_id}). Which "
            f"repository it is is not guessed; nothing was done for "
            f"[repos.{table}]. {rename} it is '{repo.name}', "
            f"point its mirror_path at the mirror of '{repo.name}'."
        )

    def _key_file_step_may_hold(self, repo: Repository) -> bool:
        """At ``Reads.PATHS`` with *name_key_files* (#1167): whether the
        key-file step, had it run, would join a table to *repo*, so that
        rule (b)'s sentence is worded as at ``Reads.KEY_FILES``.  It
        would when exactly one table left open holds *repo*'s recorded
        key file and no other row's (two such tables are both refused).
        A table whose ``keys/`` could not be listed in time, or at all,
        may hold it: then True, so the catalog ID is not offered as the
        table name on a guess.  Places nothing."""
        reaching = 0
        for table in self._open():
            key_ids = self._peek_key_ids(table)
            if key_ids is None:
                return True
            matches = [r for r in self.rows if holds_recorded_key(r, key_ids)]
            if len(matches) == 1 and matches[0].repo_id == repo.repo_id:
                reaching += 1
        return reaching == 1

    def _peek_key_ids(self, table: str) -> list[str] | None:
        """*table*'s ``keys/`` listing within what is left of the join's
        bound, read once, for :meth:`_key_file_step_may_hold` only: it
        marks nothing unanswered or undecided (the table is not placed
        by it).  None when it could not be read, did not answer, or too
        little time was left to ask."""
        if table not in self._peeked:
            left = self._left()
            self._peeked[table] = (
                None if left == 0 else
                _list_keys(Path(self.tables[table].mirror_path), left)[0])
        return self._peeked[table]

    def _key_file(self, table: str) -> _Candidate | None:
        mirror = self.tables[table].mirror_path
        key_ids = self._key_ids(table)
        if key_ids is None:
            return None  # unreadable, or a stale mount (#427): nothing
        matches = [r for r in self.rows if holds_recorded_key(r, key_ids)]
        if len(matches) > 1:
            raise TableRefusedError(
                f"[repos.{table}]: its mirror {mirror} holds the key files "
                f"of more than one catalog repository: {_listed(matches)}. "
                f"Which one it is is not guessed; nothing was done for it. "
                f"Set its mirror_path to its own repository's mirror, or "
                f"name the table [repos.<catalog ID>]."
            )
        return _Candidate(matches[0], "key file") if matches else None

    def _says_no_key_file(self, table: str, repo: Repository) -> bool:
        """The key files were read, and none is the one *repo* records."""
        key_ids = self._keys.get(table) if self.reads >= Reads.KEY_FILES else None
        return (key_ids is not None and bool(repo.encryption_key_id)
                and repo.encryption_key_id not in key_ids)

    def _change(self, table: str, repo: Repository) -> str:
        """How *table* may still be the retired row *repo* (a key of
        :data:`_CHANGE`), by what was read: its key files unread, it
        moved or its password changed (when the catalog records a mirror
        elsewhere); read and none is its own, its password changed (and
        it moved, when the catalog records a mirror elsewhere); an empty
        ``keys/``, nothing."""
        moved = bool(repo.mirror_path)
        if not self._says_no_key_file(table, repo):
            return "moved or rekeyed" if moved else ""
        if not self._keys.get(table):
            return ""
        return "moved and rekeyed" if moved else "rekeyed"

    def _retired_sentence(
        self, table: str, repo: Repository, scan: bool, change: str,
    ) -> str:
        """A table whose name reaches only one retired row (#1156,
        decision 13).

        Its ways out: first a scan (*scan*: the key files were not read,
        and some row records one), which joins the table to whichever
        row's key file its mirror holds, of any status; then activating
        the row by its catalog ID, registering a repository the catalog
        does not have yet, and removing the table, each said as a
        condition.  A moved or re-keyed mirror of the row looks just
        like a new repository's (#958), so which is true is never
        guessed.  At ``Reads.KEY_FILES`` the table's mirror holds no
        row's key file here: one that held another row's would have been
        placed on it, or refused with its own sentence.
        """
        mirror = self.tables[table].mirror_path
        recorded = (f"the catalog records its mirror at {repo.mirror_path}, "
                    f"not {mirror}" if repo.mirror_path else
                    "the catalog records no mirror path for it")
        check = (f" Its mirror {mirror} holds none of its key files either."
                 if self._says_no_key_file(table, repo) else "")
        ways = retired_ways_out(
            table, mirror, scan=scan,
            when=f"that retired repository{change_note(change)}",
            then=f"run 'lcsas repo activate {repo.repo_id}' to back it up "
                 f"again")
        return (
            f"[repos.{table}]: its name is the name of retired catalog "
            f"repository '{repo.name}' ({repo.repo_id}), but a retired "
            f"repository is joined to a table only by its mirror path, its "
            f"catalog ID or its key files, never by its name alone, and "
            f"{recorded}.{check} {ways} Nothing was done for "
            f"[repos.{table}]."
        )

    def _retired_rows_sentence(
        self, table: str, repos: tuple[Repository, ...], scan: bool,
    ) -> str:
        """A table whose name reaches two retired rows of one name (a
        catalog from before #685): the same ways out, for one of them."""
        ways = retired_ways_out(
            table, self.tables[table].mirror_path, scan=scan,
            when="one of them",
            then="run 'lcsas repo activate' with its catalog ID to back it "
                 "up again", keep="them")
        return (
            f"[repos.{table}]: its name is the name of the retired catalog "
            f"repositories {_grouped(repos)}, but a retired "
            f"repository is joined to a table only by its mirror path, its "
            f"catalog ID or its key files, never by its name alone. {ways} "
            f"Nothing was done for [repos.{table}]."
        )


def retired_ways_out(
    table: str, mirror: Path, *, scan: bool, when: str, then: str,
    keep: str = "it",
) -> str:
    """What to do about *table*, refused for a retired repository's name
    (#1160 decision 13), as one numbered list: each way out once, with
    its condition, as the join cannot tell which is true.  The scan is
    first (*scan*: while it may join the table); *then* is what to do
    when the table is *when*; *keep* is who stays retired ("it",
    "them")."""
    ways = [
        f"if [repos.{table}] is {when}, {then}",
        f"if [repos.{table}] is a repository the catalog does not have yet, "
        f"{new_set_step(str(mirror))}",
        f"to keep {keep} retired, remove the [repos.{table}] table",
    ]
    if scan:
        ways.insert(0, (
            f"if its mirror {mirror} holds the key files of a catalog "
            f"repository no other table is joined to, run 'lcsas scan', "
            f"which joins the table to it by them"))
    listed = "; ".join(f"({i}) {way}" for i, way in enumerate(ways, 1))
    return f"Do the first of these that fits: {listed}."


#: The condition of the way out for a repository the catalog does not
#: have yet (``repo add``): one the catalog has is joined by a scan or a
#: table named after it, never registered twice (``repo add`` refuses a
#: mirror holding a registered repository's key file).
NEW_SET_IF = "if it is a repository the catalog does not have yet"


def new_set_step(mirror: str) -> str:
    """What to run for :data:`NEW_SET_IF`, for a table whose name the
    join refuses (#1186): a new table name first, then ``repo add`` under
    it.  ``repo add`` refuses a name any catalog repository has, of any
    status, and the discs and the estate card name a backup set by its
    table name: a table that kept the old name would be joined to the
    new repository by its mirror path, and two backup sets would have
    one name.  *mirror* is how the mirror is named ("/m")."""
    return (f"rename the table to [repos.<new name>], a name no catalog "
            f"repository has, and register it with 'lcsas repo add <new "
            f"name> {mirror}'")

#: The scan, first, before another way to join a refused table (the
#: rebuild warning, ``--record-existing``): offered while the key files
#: are unread and some catalog row records one.
SCAN_IF = ("if its mirror holds the key files of a catalog repository "
           "no other table is joined to, 'lcsas scan' joins the table to "
           "it by them; ")


def scan_may_join(
    rows: Iterable[Repository], holders: Collection[str],
) -> bool:
    """Whether ``lcsas scan`` may join a table by its key files to one of
    *rows*: some row records a key file and has no table joined to it
    (*holders*: the catalog IDs that have one).  A row another table
    holds is a clash at the key-file step, never a join."""
    return any(r.encryption_key_id and r.repo_id not in holders
               for r in rows)


def scan_sentence(mirror: str) -> str:
    """The scan, first, as a sentence: *mirror* is how the table's
    mirror is named ("its mirror /m", or just "/m")."""
    return (f"If {mirror} holds the key files of a catalog repository no "
            f"other table is joined to, 'lcsas scan' joins the table to it "
            f"by them; run it first.")


def _grouped(repos: Iterable[Repository]) -> str:
    """``'photos' (id-1 and id-2)``: each name once, with its IDs."""
    by_name: dict[str, list[str]] = {}
    for r in repos:
        by_name.setdefault(r.name, []).append(r.repo_id)
    each = []
    for name, ids in by_name.items():
        listed = (", ".join(ids[:-1]) + " and " + ids[-1]
                  if len(ids) > 1 else ids[0])
        each.append(f"'{name}' ({listed})")
    return (", ".join(each[:-1]) + " and " + each[-1]
            if len(each) > 1 else each[0])


def table_key_ids(
    mirror: Path, timeout: float | None = None,
) -> list[str] | None:
    """The key file names in *mirror*'s ``keys/`` (an empty list when it
    has none), or None when it cannot be read.  With *timeout*, a
    ``keys/`` that does not answer in time (a stale mount, #427) is None
    and is never listed."""
    return _list_keys(Path(mirror), timeout)[0]


def _list_keys(
    mirror: Path, timeout: float | None,
) -> tuple[list[str] | None, bool]:
    """:func:`table_key_ids`, and False when it did not answer in time.

    With *timeout*, ``keys/`` is listed only once the bounded probe found
    it a directory (#427): one it did not find is listed as having no
    key file, as :func:`lcsas.utils.fs.read_repo_key_ids` lists it, and
    is never touched outside the probe."""
    from lcsas.utils import fs

    if timeout is not None:
        found = fs.is_dir_bounded(mirror / "keys", timeout)
        if found is None:
            return None, False
        if not found:
            return [], True
    try:
        return fs.read_repo_key_ids(mirror), True
    except OSError:
        return None, True


def _evidence(step: str) -> Evidence:
    if step in ("name", "name ignoring case"):
        return "name"
    if step == "catalog ID":
        return "catalog ID"
    if step == "key file":
        return "key file"
    return "mirror path"


#: How a bounded probe went (_Placement._bounded_resolved).
_ANSWERED, _SILENT, _UNCHECKED = "answered", "silent", "unchecked"
#: The least time left for a probe to be started at all: a probe given
#: less gives up before a healthy mirror's forked child has exited, and
#: would be taken for a hang.
_MIN_PROBE_S = 0.05


def resolved_path(path: Path) -> Path | None:
    """``path.resolve()``, None when it cannot be (an OSError) or the
    path is blank (``Path('')`` is the current folder, never a mirror)."""
    if not str(path) or str(path) == ".":
        return None
    try:
        return path.resolve()
    except OSError:
        return None


__all__ = [
    "NEW_SET_IF",
    "SCAN_IF",
    "Evidence",
    "Reads",
    "RefusedTablesError",
    "TableJoin",
    "TableRefusedError",
    "change_note",
    "new_set_step",
    "resolved_path",
    "retired_ways_out",
    "scan_may_join",
    "scan_sentence",
    "table_key_ids",
]

