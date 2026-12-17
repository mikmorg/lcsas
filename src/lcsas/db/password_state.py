"""The password state of each repository: its recorded split, the split
discs state, split drift and password changes (KEY-08, #956, #1160 C2).

One read, :func:`password_states`, and one write, :func:`set_split`.
Every rule of the catalog's split records sits behind them: the
``key_escrow`` table (schema v9+; the table keeps that name), the
records an earlier build keyed by the repository's name (#571), and the
catalog vintages without the table or without a ``name`` or ``status``
column.  Policy (refuse, warn, write a NOTE) stays with the callers.

A split is keyed by the catalog repo_id (the UUID ``repo add`` assigns),
the ID the packs being staged carry.  Builds before #571 keyed it by the
repository's name; such a record is still honoured
(:meth:`PasswordStates.record_for`), and the write drops it.
"""

from __future__ import annotations

import dataclasses
import logging
import shlex
import sqlite3
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, overload

from lcsas.utils.timestamps import utc_now

if TYPE_CHECKING:
    # Types only: nothing under db/ imports config at module level.
    from lcsas.config.settings import LCSASConfig
    from lcsas.config.table_join import TableJoin

_logger = logging.getLogger(__name__)

_RETIRED = "retired"  # lcsas.db.repos.REPO_STATUS_RETIRED

# #1003: said wherever a changed password is reported.  A password change
# does not reach the discs already burned: they carry the old key file.
KEEP_OLD_PASSWORD = (
    "Discs burned before the change open only with the OLD password. Keep "
    "the old password card or share cards until a disc staged after the "
    "change is burned and a restore from that disc has passed with the new "
    "one."
)


class SplitDriftError(RuntimeError):
    """Config split/K/N disagrees with the recorded split (KEY-08).

    Burning would print share instructions that contradict the split that was
    actually performed — permanently, on discs read decades later.  The
    message names BOTH sides of the disagreement.  Raised by the burn,
    never by this module.
    """


#: How ``password split --record-existing`` stored the date of a card
#: before rc16: midnight UTC of that day.
_LEGACY_MIDNIGHT = "T00:00:00.000+00:00"


@dataclass(frozen=True)
class SplitDate:
    """When a recorded split was made, as far as the catalog knows.

    This slice reads two forms of ``key_escrow.split_at``: an instant
    (``utc_now``'s form, written by ``password split``) and the midnight
    UTC of a share card's day (``DT00:00:00.000+00:00``, written by
    ``--record-existing``).  Both print as stored.
    """

    #: ``key_escrow.split_at`` as stored.
    stored: str

    @classmethod
    def now(cls) -> SplitDate:
        """An instant: now (``password split``)."""
        return cls(utc_now())

    @property
    def precision(self) -> Literal["instant", "day"]:
        """``day`` for the midnight of a card's day, else ``instant``."""
        return "day" if self.stored.endswith(_LEGACY_MIDNIGHT) else "instant"

    @property
    def day_text(self) -> str:
        """The day of the split, ``YYYY-MM-DD``."""
        return self.stored[:10]

    def __str__(self) -> str:
        """The "split on X" form: the stored text, verbatim."""
        return self.stored


@dataclass(frozen=True)
class Split:
    """A split of a repository's password into SLIP-39 share cards."""

    k: int                       # shares needed to rebuild the password
    n: int                       # shares made
    split_id: int | None = None  # SLIP-39 split ID; None from the config
    made: SplitDate | None = None  # None from the config


@dataclass(frozen=True)
class Drift:
    """lcsas.toml and the recorded split disagree about a repository's
    password: whether it is split, or its K/N (split drift)."""

    #: ``unrecorded``: the config says split, the catalog records none;
    #: ``mismatch``: both say split, with other K/N; ``unconfigured``:
    #: the catalog records a split, the config says not split.
    kind: Literal["unrecorded", "mismatch", "unconfigured"]
    #: The repository's catalog name, else its ID.
    name: str
    #: The table placed on it, or None.
    key: str | None
    #: The config's K/N for it.
    k: int
    n: int
    #: The recorded split (None for ``unrecorded``).
    record: Split | None

    @property
    def text(self) -> str:
        """The sentence ``stage`` refuses with."""
        return self.message()

    def message(self, commands: str | None = None) -> str:
        """The drift sentence.  *commands*: the ``--config``/``--catalog``
        the owner typed (``_typed_globals``).  Given, every command in it
        is one the owner can run as printed, with ``--repo`` naming the
        repository's table (#1244 review: the estate card).  None gives
        the text ``stage`` prints, ``lcsas --config ...``."""
        name, key, threshold, shares = self.name, self.key, self.k, self.n
        where = f"[repos.{key or name}] or [defaults]"
        lcsas = "lcsas --config ..." if commands is None else f"lcsas{commands}"
        word = name if commands is None else shlex.quote(key or name)
        resplit = ("lcsas password split" if commands is None
                   else f"{lcsas} password split --repo {word}")
        record = self.record
        if self.kind == "unrecorded" or record is None:
            return (
                f"password split drift for repository '{name}': lcsas.toml says "
                f"split=true {threshold}-of-{shares} but "
                f"the catalog records no split for this repository. Discs would "
                f"print instructions to gather share cards that were never "
                f"made. If the cards of a split were handed out (a "
                f"catalog rebuilt from discs has no record of a split "
                f"made after its newest disc), record that split again "
                f"from one card, which makes no new shares: '{lcsas} "
                f"password split --repo {word} "
                f"--record-existing --share-file <card>'. If no cards "
                f"were made, run '{lcsas} password split "
                f"--repo {word}' or set split=false under {where}."
            )
        if self.kind == "mismatch":
            return (
                f"password split drift for repository '{name}': lcsas.toml says "
                f"split=true {threshold}-of-{shares} but "
                f"the catalog records a {record.k}-of-"
                f"{record.n} split on {record.made}. Discs would "
                f"print wrong instructions. Re-run '{resplit}' or fix "
                f"split_threshold/split_shares under {where}."
            )
        return (
            f"password split drift for repository '{name}': lcsas.toml says "
            f"split=false but the catalog records a "
            f"{record.k}-of-{record.n} split on "
            f"{record.made}. Discs would tell the heir to find a "
            f"single password that was superseded by that split. Set "
            f"split=true (split_threshold={record.k}, "
            f"split_shares={record.n}) under {where}, or, if the "
            f"split was abandoned, run '{lcsas} password "
            f"unsplit --repo {word}' to clear the recorded split."
        )


@dataclass(frozen=True)
class PasswordChange:
    """A repository whose recorded key file is gone from its mirror (#956)."""

    repo_id: str
    name: str
    #: The date of the recorded split; None when the password is not split.
    split_on: str | None
    #: The mirror's first key file now.
    key: str

    def split_text(self) -> str:
        """What ``stage`` and ``status`` say of a changed split password."""
        return (
            f"The password of '{self.name}' was changed after it was "
            f"split on {self.split_on}: the share cards "
            f"rebuild a password that no longer opens new discs. "
            f"Split the new password (lcsas password split --repo "
            f"{self.name}) and hand out new cards, or clear the record "
            f"(lcsas password unsplit --repo {self.name}). If the cards "
            f"were made after the change, show that with K of them "
            f"(lcsas password split --repo {self.name} --record-existing "
            f"--share-file CARD ...)."
        )


@dataclass(frozen=True)
class SplitSince:
    """The splits recorded after a session was staged."""

    #: The repositories split since, by catalog name, sorted.
    names: list[str]
    #: When the newest of those splits was made.
    newest: SplitDate


@dataclass(frozen=True)
class PasswordState:
    """One repository's password state."""

    #: The catalog ID; None for a ``[repos.X]`` with no catalog repository.
    repo_id: str | None
    #: The table placed on it (the config join's), or the table's name.
    config_name: str | None
    #: ``repositories.name``; None with no catalog row or no name.
    catalog_name: str | None
    #: Not retired (a catalog with no ``status`` column: active).
    active: bool
    #: The recorded split (by repo_id, else the #571 name key); None
    #: before schema v9.
    record: Split | None
    #: The stated split: the record on a catalog that can record splits
    #: (v9+) for a catalog repository; the config's otherwise.
    split: Split | None
    #: Split drift: active catalog repositories only, with a config only.
    drift: Drift | None
    #: The password change, when the states were read with ``keys``.
    password_changed: PasswordChange | None

    @property
    def name(self) -> str:
        """The config's table name, else the catalog name, else the ID."""
        return self.config_name or self.catalog_name or self.repo_id or ""


@dataclass(frozen=True)
class _Row:
    """One catalog repository.  Hand-built catalogs may hold a repo_id
    twice: *name* and *active* are then its first row's, and *shown* is
    the last name that is not NULL (as the markers read it)."""

    repo_id: str
    name: str | None
    active: bool
    shown: str | None


def can_record_splits(conn: sqlite3.Connection) -> bool:
    """True when the catalog has a ``key_escrow`` table (schema v9+).

    On such a catalog, no record for a repository means no split was
    recorded for it: the burn's drift guard says the cards were never
    made.  A catalog without the table (before v9) cannot tell.
    """
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='key_escrow'"
    ).fetchone()
    return row is not None


def _catalog_rows(conn: sqlite3.Connection) -> list[_Row]:
    """Every catalog repository, of any vintage, by repo_id.  No
    ``repositories`` table: none; no ``name`` column: no names; no
    ``status`` column: every one active."""
    cols = {str(r[1]) for r in conn.execute(
        "PRAGMA table_info(repositories)").fetchall()}
    if "repo_id" not in cols:
        return []
    name = "name" if "name" in cols else "NULL"
    status = "status" if "status" in cols else "NULL"
    first: dict[str, _Row] = {}
    for r in conn.execute(
        f"SELECT repo_id, {name}, {status} FROM repositories"
    ).fetchall():
        repo_id = str(r[0])
        named = None if r[1] is None else str(r[1])
        row = first.get(repo_id)
        if row is None:
            first[repo_id] = _Row(repo_id, named, str(r[2] or "") != _RETIRED,
                                  named)
        elif named is not None:
            first[repo_id] = dataclasses.replace(row, shown=named)
    return sorted(first.values(), key=lambda r: r.repo_id)


def _split_rows(conn: sqlite3.Connection) -> dict[str, Split] | None:
    """Every ``key_escrow`` row by its key (a repo_id, or a name, #571),
    the first row of a key a hand-built table holds twice; None when the
    catalog has no ``key_escrow`` table.

    A row whose numbers do not read as numbers (a hand-edited catalog;
    the schema says NOT NULL) is left out on its own, so it costs only
    its own key: the old reader looked up one key at a time, and a bad
    row elsewhere never reached it (#1160 C2 PR1 review)."""
    if not can_record_splits(conn):
        return None
    out: dict[str, Split] = {}
    for r in conn.execute(
        "SELECT repo_id, threshold, shares, slip39_id, split_at "
        "FROM key_escrow"
    ).fetchall():
        key = str(r[0])
        if key in out:
            continue
        try:
            split = Split(int(r[1]), int(r[2]), int(r[3]),
                          SplitDate(str(r[4])))
        except (TypeError, ValueError):
            continue
        out[key] = split
    return out


class PasswordStates(Sequence[PasswordState]):
    """The password state of every repository, as read once: catalog
    repositories by repo_id, then the ``[repos.X]`` tables no catalog
    repository has, by name.  Nothing is cached: read again after
    :func:`set_split`."""

    def __init__(
        self,
        conn: sqlite3.Connection | None,
        config: LCSASConfig | None,
        join: TableJoin | None,
        config_names: Mapping[str, str],
        keys: Literal["no", "active", "carried"],
        probe_timeout: float | None = None,
        tolerate_damage: bool = False,
    ) -> None:
        self._conn = conn
        self._config = config
        self._join = join
        self._config_names = dict(config_names)
        rows: list[_Row] = []
        self._splits: dict[str, Split] | None = None
        if conn is not None and not tolerate_damage:
            rows = _catalog_rows(conn)
            self._splits = _split_rows(conn)
        elif conn is not None:
            # Each part sqlite cannot read is read as empty, on its own:
            # the repositories (no names), whether key_escrow is there (it
            # is not), and its rows (no record, though it is there).
            try:
                rows = _catalog_rows(conn)
            except sqlite3.DatabaseError:
                rows = []
            try:
                there = can_record_splits(conn)
            except sqlite3.DatabaseError:
                there = False
            if there:
                try:
                    self._splits = _split_rows(conn)
                except sqlite3.DatabaseError:
                    self._splits = {}
        self._rows = {r.repo_id: r for r in rows}
        #: The catalog can record a split (it has ``key_escrow``, v9+).
        self.can_record = self._splits is not None
        changes = ({} if keys == "no" else {
            c.repo_id: c for c in self._changes(keys, probe_timeout)})
        self._password_changes = list(changes.values())
        states = [self._state(r, changes.get(r.repo_id)) for r in rows]
        placed = set(self._config_names.values())
        for key in sorted(config.repositories if config is not None else ()):
            if key not in placed:
                states.append(self._config_state(key))
        self._states = states
        self._by_id = {s.repo_id: s for s in states if s.repo_id is not None}

    # -- Sequence ---------------------------------------------------------

    @overload
    def __getitem__(self, index: int) -> PasswordState: ...
    @overload
    def __getitem__(self, index: slice) -> Sequence[PasswordState]: ...

    def __getitem__(
        self, index: int | slice,
    ) -> PasswordState | Sequence[PasswordState]:
        return self._states[index]

    def __len__(self) -> int:
        return len(self._states)

    def __iter__(self) -> Iterator[PasswordState]:
        return iter(self._states)

    # -- reads ------------------------------------------------------------

    def get(self, repo_id: str) -> PasswordState | None:
        """The state of the catalog repository *repo_id*, or None."""
        return self._by_id.get(repo_id)

    def record_for(self, repo_id: str) -> Split | None:
        """The recorded split of *repo_id*.

        Looks under *repo_id* first.  If nothing is there, looks under
        the repository's catalog name: builds before #571 recorded the
        split under the name given to ``password split --repo``.  An ID
        the catalog does not have is looked up under itself only.  None
        on a catalog with no ``key_escrow`` table.
        """
        if self._splits is None:
            return None
        record = self._splits.get(repo_id)
        if record is not None:
            return record
        row = self._rows.get(repo_id)
        name = row.name if row is not None else None
        if name is None or name == repo_id:
            return None
        return self._splits.get(name)

    def first_drift(
        self, *, within: Collection[str] | None = None,
    ) -> Drift | None:
        """The first split drift, by repo_id: among the active catalog
        repositories, or with *within* among exactly those IDs, whatever
        their status (``estate card`` passes each repository it
        prints, one at a time).  None without a config."""
        if within is not None:
            for repo_id in sorted(set(within)):
                drift = self._drift(repo_id)
                if drift is not None:
                    return drift
            return None
        for state in self._states:
            if state.drift is not None:
                return state.drift
        return None

    def password_changes(self) -> list[PasswordChange]:
        """The repositories whose recorded key file is no longer in their
        mirror (#956), by repo_id; empty unless read with ``keys``."""
        return list(self._password_changes)

    def recorded_kn(self) -> dict[str, tuple[int, int]]:
        """``(K, N)`` of each recorded split, by the name of the table
        placed on its repository (#587, KEY-08).  Repositories with no
        table or no recorded split are left out."""
        out: dict[str, tuple[int, int]] = {}
        for repo_id, key in self._config_names.items():
            record = self.record_for(repo_id)
            if record is not None:
                out[key] = (record.k, record.n)
        return out

    def card_recorded_kn(self) -> dict[str, tuple[int, int]]:
        """``(K, N)`` of each configured repository's recorded split, by
        table name, for readers outside the burn (meta disc, estate card).

        :meth:`recorded_kn`, then: a retired repository with no table
        joined to it whose name a refused table has
        (``join.named_table``, #1160 decision 13) shows its record on that
        table's line, so the refusal never puts the config's K/N there.
        A table placed on another repository is that repository's line,
        and never shows a retired one's record (#1156).  A table the join
        leaves unplaced (not refused) is still looked up by its name:
        splits recorded before #571 were keyed by name.  Needs the join.
        """
        join = self._join
        if join is None:
            raise ValueError("card_recorded_kn needs the config join")
        out = self.recorded_kn()
        for repo in join.repositories:
            if (repo.status != _RETIRED
                    or join.table(repo.repo_id) is not None):
                continue
            named = join.named_table(repo.repo_id)
            record = (self.record_for(repo.repo_id)
                      if named is not None else None)
            if named is not None and record is not None:
                out[named.name] = (record.k, record.n)
        for key in join.unplaced_tables():
            record = (self._splits.get(key)
                      if self._splits is not None else None)
            if record is not None:
                out[key] = (record.k, record.n)
        return out

    def split_since(
        self, staged_at: str | None, *, burned_at: str | None = None,
    ) -> SplitSince | None:
        """The splits recorded after *staged_at* (a session's
        ``created_at``), and with *burned_at* (a UTC ISO-8601 time) only
        those made before it (#1152); None when there is none, or the
        catalog cannot record splits.

        ``split_at`` is compared with ``julianday``, as the two may be
        written in different forms.  A record keyed by a repository's
        name (#571) counts for that repository.
        """
        if self._conn is None or not self.can_record:
            return None
        rows = self._conn.execute(
            """SELECT r.name, ke.split_at FROM key_escrow ke
               JOIN repositories r
                 ON ke.repo_id = r.repo_id OR ke.repo_id = r.name
               WHERE julianday(ke.split_at) > julianday(?)
                 AND (? IS NULL OR julianday(ke.split_at) < julianday(?))
               ORDER BY julianday(ke.split_at), r.name""",
            (staged_at, burned_at, burned_at),
        ).fetchall()
        if not rows:
            return None
        return SplitSince(sorted({str(r[0]) for r in rows}),
                          SplitDate(str(rows[-1][1])))

    # -- building ---------------------------------------------------------

    def _state(
        self, row: _Row, change: PasswordChange | None,
    ) -> PasswordState:
        record = self.record_for(row.repo_id)
        key = self._config_names.get(row.repo_id)
        split = (record if self.can_record
                 else self._config_split(key))
        return PasswordState(
            repo_id=row.repo_id, config_name=key, catalog_name=row.shown,
            active=row.active, record=record, split=split,
            drift=self._drift(row.repo_id) if row.active else None,
            password_changed=change,
        )

    def _config_state(self, key: str) -> PasswordState:
        return PasswordState(
            repo_id=None, config_name=key, catalog_name=None, active=True,
            record=None, split=self._config_split(key), drift=None,
            password_changed=None,
        )

    def _config_says(self, key: str | None) -> tuple[bool, int, int] | None:
        """The config's ``(split, K, N)`` for the table *key* (its
        ``[repos.<key>]``, else ``[defaults]``); None with no config."""
        config = self._config
        if config is None:
            return None
        if key is not None:
            return config.repo_split(key)
        return (config.key_split, config.key_threshold, config.key_shares)

    def _config_split(self, key: str | None) -> Split | None:
        says = self._config_says(key)
        if says is None or not says[0]:
            return None
        return Split(says[1], says[2])

    def _drift(self, repo_id: str) -> Drift | None:
        """The split drift of *repo_id* (any ID), or None.

        The config's split is its table's (the one placed on it), else
        ``[defaults]``: never the table of another repository that
        happens to share its catalog name (#1156).  Config says split, no
        record (or K/N mismatch): drift.  A record, config says
        ``split=false``: drift (the heir would be told to find a single
        password that was superseded by the split).  Neither: no split.
        """
        key = self._config_names.get(repo_id)
        says = self._config_says(key)
        if says is None:
            return None
        split, k, n = says
        record = self.record_for(repo_id)
        row = self._rows.get(repo_id)
        # Name the repository the way ``--repo`` takes it, not by its UUID.
        name = (row.name if row is not None else None) or repo_id
        if split:
            if record is None:
                return Drift("unrecorded", name, key, k, n, None)
            if (record.k, record.n) != (k, n):
                return Drift("mismatch", name, key, k, n, record)
        elif record is not None:
            return Drift("unconfigured", name, key, k, n, record)
        return None

    def _changes(
        self, keys: Literal["active", "carried"], probe_timeout: float | None,
    ) -> list[PasswordChange]:
        """#956: the repositories whose password changed since it was
        recorded, read from the mirrors *keys* says.

        ``carried``: every catalog repository's mirror on the join
        (:func:`lcsas.config.mirrors.mirror_paths`), the stage's.
        ``active``: pre-tag D4-2 (#427), a retired repository is skipped
        and its mirror not touched; each other mirror is placed without
        touching the file system (its table's path, else the catalog's),
        and its ``keys/`` is probed with a time bound before it is read
        (*probe_timeout*, else :data:`lcsas.utils.fs.MIRROR_PROBE_TIMEOUT_S`);
        one that does not answer in time says nothing, so a stale mount
        cannot hang ``status``.
        """
        join = self._join
        if join is None or self._conn is None:
            raise ValueError(f"keys={keys!r} needs a catalog and its config join")
        if keys == "carried":
            from lcsas.config.mirrors import mirror_paths

            return self._changed(mirror_paths(join), join.config_names())

        from lcsas.utils.fs import MIRROR_PROBE_TIMEOUT_S, is_dir_bounded

        timeout = (MIRROR_PROBE_TIMEOUT_S if probe_timeout is None
                   else probe_timeout)
        mirrors: dict[str, Path] = {}
        names: dict[str, str] = {}
        for repo in join.repositories:
            if repo.status == _RETIRED:
                continue
            cfg = join.table(repo.repo_id)
            if cfg is not None:
                path = cfg.mirror_path
                names[repo.repo_id] = cfg.name
            elif repo.mirror_path:
                path = Path(repo.mirror_path)
            else:
                continue
            if is_dir_bounded(path / "keys", timeout) is not True:
                _logger.debug("Password check: %s/keys is not there or did "
                              "not answer; nothing is said of '%s'.",
                              path, repo.name)
                continue
            mirrors[repo.repo_id] = path
        return self._changed(mirrors, names)

    def _changed(
        self, mirrors: Mapping[str, Path], names: Mapping[str, str],
    ) -> list[PasswordChange]:
        """``repositories.encryption_key_id`` names the key file the
        password opened when it was recorded: the one a split password
        opens (``password split``), else the first key file at ``repo
        add``.  A repository of *mirrors* (repo_id -> mirror) is listed
        when that key file is no longer in its mirror, under its name in
        *names* (repo_id -> config key) or else its catalog name.

        A mirror with no readable or no non-empty ``keys/`` (not mounted,
        a retired repository), or no recorded key file, is skipped: that
        is not a password change.
        """
        from lcsas.db.repos import get_repo
        from lcsas.utils.fs import read_repo_key_ids

        conn = self._conn
        assert conn is not None  # noqa: S101 - checked by _changes
        changes: list[PasswordChange] = []
        for repo_id, mirror in sorted(mirrors.items()):
            try:
                repo = get_repo(conn, repo_id)
            except ValueError:  # the "default" fallback: no catalog row
                continue
            recorded = repo.encryption_key_id
            if not recorded:
                continue
            try:
                found = read_repo_key_ids(mirror)
            except OSError:
                continue
            if not found or recorded in found:
                continue
            record = self.record_for(repo_id)
            changes.append(PasswordChange(
                repo_id, names.get(repo_id, repo.name),
                None if record is None else str(record.made)[:10], found[0],
            ))
        return changes


def password_states(
    conn: sqlite3.Connection | None,
    config: LCSASConfig | None = None,
    join: TableJoin | None = None,
    *,
    config_names: Mapping[str, str] | None = None,
    keys: Literal["no", "active", "carried"] = "no",
    probe_timeout: float | None = None,
    tolerate_damage: bool = False,
) -> PasswordStates:
    """Read the password state of every repository.

    *conn*: the catalog, of any vintage, opened with any row factory;
    None is no catalog.  *config*: lcsas.toml (the ``[defaults]`` and
    ``[repos.X]`` splits); None is no config, and no drift.  *join*: the
    config join of the two (:class:`lcsas.config.table_join.TableJoin`),
    which says which table each catalog repository has; without one,
    *config_names* (catalog ID -> table name) says it, else none has a
    table.

    *keys* (needs *conn* and *join*): ``active`` reads the password
    changes as ``status`` does (active repositories only, ``keys/``
    probed with a time bound first); ``carried`` as ``stage`` does
    (every repository whose ``keys/`` a disc carries, read unbounded).
    *probe_timeout*: the ``active`` probe's bound, in seconds.
    *tolerate_damage* (the backup set markers): a part of the catalog
    sqlite cannot read is read as empty instead of raising: the
    repositories, whether ``key_escrow`` is there, its rows.

    It tolerates a missing ``key_escrow`` or ``repositories`` table, and
    a missing ``name`` or ``status`` column; it raises only on a catalog
    sqlite cannot read.
    """
    names = (config_names if config_names is not None
             else join.config_names() if join is not None else {})
    return PasswordStates(conn, config, join, names, keys, probe_timeout,
                          tolerate_damage)


def set_split(
    conn: sqlite3.Connection,
    repo_id: str,
    split: Split | None,
    *,
    legacy_key: str | None = None,
    commit: bool = True,
) -> Split | None:
    """Record, replace (on rotation) or with *split* None clear the
    recorded split of the catalog repository *repo_id*, in one
    transaction.  Returns the split it replaced or cleared, or None.

    A record an earlier build left under the repository's name (#571) is
    dropped too, unless that name is another repository's ID, so one row
    stands for one repository.  Re-splitting overwrites the prior record:
    the newest split is the one heirs should follow.  Clearing on a
    catalog with no ``key_escrow`` table does nothing.

    *legacy_key* (``password split``): drop the record kept under that
    key instead (the name the owner typed), unless it is the ID of any
    catalog repository.

    Raises ValueError when *repo_id* is not in the catalog, or *split*
    has no split ID or date, or not ``1 <= K <= N``.
    """
    row = conn.execute(
        "SELECT name FROM repositories WHERE repo_id = ?", (repo_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"repository '{repo_id}' is not in the catalog")
    if split is not None and (
        split.split_id is None or split.made is None
        or not 1 <= split.k <= split.n
    ):
        raise ValueError(f"not a recordable split: {split!r}")
    if split is None and not can_record_splits(conn):
        return None
    old = password_states(conn).record_for(repo_id)
    if split is None:
        conn.execute("DELETE FROM key_escrow WHERE repo_id = ?", (repo_id,))
    else:
        conn.execute(
            """INSERT INTO key_escrow
                   (repo_id, threshold, shares, slip39_id, split_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(repo_id) DO UPDATE SET
                   threshold = excluded.threshold,
                   shares    = excluded.shares,
                   slip39_id = excluded.slip39_id,
                   split_at  = excluded.split_at""",
            (repo_id, split.k, split.n, split.split_id, str(split.made)),
        )
    if legacy_key is not None:
        if conn.execute(
            "SELECT 1 FROM repositories WHERE repo_id = ?", (legacy_key,)
        ).fetchone() is None:  # the key isn't a repository's id
            conn.execute("DELETE FROM key_escrow WHERE repo_id = ?",
                         (legacy_key,))
    elif (name := row[0]) is not None and name != repo_id and conn.execute(
        "SELECT 1 FROM repositories WHERE repo_id = ?", (name,)
    ).fetchone() is None:  # the name isn't another repository's id
        conn.execute("DELETE FROM key_escrow WHERE repo_id = ?", (name,))
    if commit:
        conn.commit()
    return old
