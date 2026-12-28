"""The password state of each repository: its recorded split, the split
discs state, split drift and password changes (KEY-08, #956, #1160 C2).

One read, :func:`password_states`, and one write, :func:`set_split`.
Every rule of the catalog's split records sits behind them: the
``key_escrow`` table (schema v9+; the table keeps that name), and the
catalog vintages without the table or without a ``name`` or ``status``
column.  Policy (refuse, warn, write a NOTE) stays with the callers.

A split is keyed by the catalog repo_id (the UUID ``repo add`` assigns),
the ID the packs being staged carry.  Builds before v1.0.0-rc3 keyed it
by the repository's name (#571).  The upgrade to schema v13 keys such a
record by the repo_id (#1220); an older catalog that is only read gets the
same answer from :func:`~lcsas.db.old_catalogs.splits_by_name`.
"""

from __future__ import annotations

import dataclasses
import functools
import logging
import re
import shlex
import sqlite3
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NamedTuple, overload

from lcsas.db.old_catalogs import columns, keeps_facts_in_notes, splits_by_name
from lcsas.exceptions import StagingError
from lcsas.utils.timestamps import parse_utc, utc_now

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


class SplitDriftError(StagingError, RuntimeError):
    """Config split/K/N disagrees with the recorded split (KEY-08).

    Burning would print share instructions that contradict the split that was
    actually performed — permanently, on discs read decades later.  The
    message names BOTH sides of the disagreement.  Raised by the burn,
    never by this module.
    """


#: How ``password split --record-existing`` stored the date of a card
#: before rc16: midnight UTC of that day.
_LEGACY_MIDNIGHT = "T00:00:00.000+00:00"
#: A card's day, as the card prints it and ``split_at`` stores it.
_DAY = re.compile(r"\d{4}-\d\d-\d\d")
#: What a split of unknown date prints as ("split on an unknown date").
_UNKNOWN_ON = "an unknown date"


def _read_day(text: str) -> date | None:
    """*text* (``YYYY-MM-DD``) as a date, or None."""
    if not _DAY.fullmatch(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _local_day(when: datetime) -> date:
    """The day *when* falls on in the process's time zone: the zone
    ``date.today()`` dated the share card in.  A time at the edge of
    the calendar, where the zone's offset runs past it: its UTC day."""
    try:
        return when.astimezone().date()
    except (OverflowError, ValueError):
        return when.astimezone(UTC).date()


def _local_day_end(day: date) -> datetime:
    """The first instant after the local *day*, in UTC.  The calendar's
    last day (a hand-made card date): the last instant there is."""
    try:
        return datetime.combine(
            day + timedelta(days=1), time()).astimezone(UTC)
    except (OverflowError, ValueError):
        return datetime.max.replace(tzinfo=UTC)


@functools.total_ordering
@dataclass(frozen=True)
class SplitDate:
    """When a recorded split was made, as far as the catalog knows.

    ``key_escrow.split_at`` holds one of (#1159, #1160 C2):

    - an instant, ``utc_now``'s form (``password split``);
    - a card's day ``D/R`` (``password split --record-existing``, an
      ISO 8601 interval): made on the local day *D* the card prints,
      and before *R*, the instant the record was written;
    - an unknown date ``../R`` (a card that prints no date): made
      before *R*;
    - before rc16, a card's day as midnight UTC of it
      (``DT00:00:00.000+00:00``): read as the day *D*, with no *R*.

    ``julianday()`` reads neither ``D/R`` nor ``../R``; nothing but the
    catalog rebuild's freshness reads ``split_at`` in SQL, and it skips
    them.  Instants and rc15 days print as stored.  Two dates order by
    the latest instant each split may have been made.
    """

    #: ``key_escrow.split_at`` as stored.
    stored: str

    @classmethod
    def now(cls) -> SplitDate:
        """An instant: now (``password split``)."""
        return cls(utc_now())

    @classmethod
    def from_card(
        cls, day: str | None, *, recorded_at: str | None = None,
    ) -> SplitDate:
        """A split recorded from its share cards (``--record-existing``):
        *day*, the ``YYYY-MM-DD`` the cards print, or None when they print
        none (or none that reads as a date: it is never claimed).
        *recorded_at*: when the record is written, in the catalog's UTC
        form; None is now."""
        recorded = utc_now() if recorded_at is None else recorded_at
        if parse_utc(recorded) is None:
            raise ValueError(f"not a time: {recorded_at!r}")
        if day is not None and _read_day(day) is not None:
            return cls(f"{day}/{recorded}")
        return cls(f"../{recorded}")

    def _parts(
        self,
    ) -> tuple[Literal["instant", "day", "unknown"],
               datetime | None, date | None, datetime | None]:
        """``(precision, instant, day, recorded)``: the instant of an
        instant; the day (and the recording instant, unless rc15's form)
        of a day; the recording instant of an unknown date.  A text none
        of these reads is an instant with no instant."""
        text = self.stored
        if "/" in text:
            start, _, end = text.partition("/")
            recorded = parse_utc(end)
            if recorded is not None and start == "..":
                return "unknown", None, None, recorded
            day = _read_day(start)
            if recorded is not None and day is not None:
                return "day", None, day, recorded
            return "instant", None, None, None
        if text.endswith(_LEGACY_MIDNIGHT) and len(text) == 10 + len(
                _LEGACY_MIDNIGHT):
            day = _read_day(text[:10])
            if day is not None:
                return "day", None, day, None
        return "instant", parse_utc(text), None, None

    @property
    def precision(self) -> Literal["instant", "day", "unknown"]:
        """``instant``: when the split was made; ``day``: the local day it
        was made on; ``unknown``: only that it was made before it was
        recorded."""
        return self._parts()[0]

    @property
    def day_text(self) -> str:
        """The "(X)" and JSON form: the day of the split, ``YYYY-MM-DD``
        (an instant's UTC day, as stored), or ``date unknown``."""
        precision, _, day, _ = self._parts()
        if precision == "unknown":
            return "date unknown"
        if day is not None:
            return day.isoformat()
        return self.stored[:10]

    @property
    def on_day(self) -> str:
        """The "split on X" form cut to the day: ``YYYY-MM-DD`` (an
        instant's UTC day, as stored), or ``an unknown date``."""
        if self.precision == "unknown":
            return _UNKNOWN_ON
        return self.day_text

    def __str__(self) -> str:
        """The "split on X" form: an instant and an rc15 day as stored, a
        day ``YYYY-MM-DD``, an unknown date ``an unknown date``."""
        precision, _, day, recorded = self._parts()
        if precision == "unknown":
            return _UNKNOWN_ON
        if day is not None and recorded is not None:
            return day.isoformat()
        return self.stored

    def may_follow(self, instant: str) -> bool:
        """Whether the split may have been made after *instant* (a UTC
        ISO 8601 time, as the catalog writes it).

        An instant: after it.  A day: *instant* falls on that local day
        or before it, and before the record was written (a stage after
        the record read it, #1160 fork 3).  An unknown date: *instant* is
        before the record was written.  An *instant* that does not read
        as a time: True; a ``split_at`` that does not: False.
        """
        when = parse_utc(instant)
        precision, made, day, recorded = self._parts()
        if precision == "instant" and made is None:
            return False
        if when is None:
            return True
        if made is not None:
            return made > when
        if day is not None and _local_day(when) > day:
            return False
        return recorded is None or when < recorded

    def may_precede(self, instant: str) -> bool:
        """Whether the split may have been made before *instant*.

        An instant: before it.  A day: *instant* falls on that local day
        or after it, or after the record was written (the split was
        made by then, even when the card was dated in a zone ahead of
        this process's).  An unknown date: always.  An *instant* that
        does not read as a time: True; a ``split_at`` that does not:
        False.
        """
        when = parse_utc(instant)
        precision, made, day, recorded = self._parts()
        if precision == "instant" and made is None:
            return False
        if when is None:
            return True
        if made is not None:
            return made < when
        if recorded is not None and when > recorded:
            return True
        if day is not None:
            return _local_day(when) >= day
        return True

    def _latest(self) -> datetime:
        """The latest instant the split may have been made: an instant
        itself; a day's end (local), or its recording if earlier; an
        unknown date's recording.  A ``split_at`` no form reads: the
        earliest of all."""
        _, made, day, recorded = self._parts()
        if made is not None:
            return made
        if day is not None:
            end = _local_day_end(day)
            return end if recorded is None else min(end, recorded)
        if recorded is not None:
            return recorded
        return datetime.min.replace(tzinfo=UTC)

    def __lt__(self, other: object) -> bool:
        """Ordered by the latest instant each split may have been made
        (the newest split is the greatest); the stored text breaks a
        tie, so the order agrees with ``==``."""
        if not isinstance(other, SplitDate):
            return NotImplemented
        return (self._latest(), self.stored) < (other._latest(), other.stored)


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
    #: When the recorded split was made; None when the password is not
    #: split.
    split_on: SplitDate | None
    #: The mirror's first key file now.
    key: str

    def split_text(self) -> str:
        """What ``stage`` and ``status`` say of a changed split password."""
        on = None if self.split_on is None else self.split_on.on_day
        return (
            f"The password of '{self.name}' was changed after it was "
            f"split on {on}: the share cards "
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
    #: The recorded split; None when there is none, and
    #: before schema v9.
    record: Split | None
    #: The stated split: the record on a catalog that can record splits
    #: (v9+) for a catalog repository; the config's otherwise.  The
    #: backup set marker, the disc pages and the estate card all state
    #: it (#1160 fork 1).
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
    """Every ``key_escrow`` row by its repo_id (one an older catalog keeps
    under a repository's name too, :func:`splits_by_name`), the first row
    of a key a hand-built table holds twice; None when the catalog has no ``key_escrow`` table.

    A row whose numbers do not read as numbers (a hand-edited catalog;
    the schema says NOT NULL) is left out on its own, so it costs only
    its own key: the old reader looked up one key at a time, and a bad
    row elsewhere never reached it (#1160 C2 PR1 review)."""
    if not can_record_splits(conn):
        return None
    named = (splits_by_name(conn).of_repo if keeps_facts_in_notes(conn)
             else {})
    out: dict[str, Split] = {}
    for r in conn.execute(
        "SELECT repo_id, threshold, shares, slip39_id, split_at "
        "FROM key_escrow"
    ).fetchall():
        key = named.get(str(r[0]), str(r[0]))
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

    def shown_names(self) -> dict[str, str]:
        """By repo_id, the name a page, a card or a marker gives each
        catalog repository's backup set (#1217).

        :attr:`PasswordState.name`, except for a table named by its own
        repository's catalog ID, which the config join advises when a
        name would be a guess: an heir cannot tell sets apart by a UUID,
        so the set has its catalog name.  It keeps the ID when another
        set has that name, ignoring case: no two sets share a name
        because of this rule.  ``--repo``, ``repo_split`` and the
        ``config.repositories`` keys take the table name, never this."""
        rows = [(s.repo_id, s) for s in self._states if s.repo_id is not None]
        shown = {rid: (s.catalog_name or rid) if s.config_name == rid
                 else s.name for rid, s in rows}
        out = dict(shown)
        for rid, state in rows:
            if state.config_name != rid:
                continue
            others = {name.lower() for r, name in shown.items() if r != rid}
            # A retired set is listed by its catalog name.
            others |= {(s.catalog_name or "").lower() for r, s in rows
                       if r != rid and not s.active}
            if shown[rid].lower() in others:
                out[rid] = rid
        return out

    def record_for(self, repo_id: str) -> Split | None:
        """The recorded split of *repo_id*, or None: none is recorded, or
        the catalog has no ``key_escrow`` table.  Never one recorded for
        another repository of the same name (#1220)."""
        return None if self._splits is None else self._splits.get(repo_id)

    def first_drift(
        self, *, within: Collection[str] | None = None,
    ) -> Drift | None:
        """The first split drift, by repo_id: among the active catalog
        repositories, or with *within* among exactly those IDs, whatever
        their status.  None without a config.  Every drift, for a
        warning: :meth:`drifts`."""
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

    def drifts(self) -> list[Drift]:
        """Every split drift, one per active catalog repository whose
        split in lcsas.toml disagrees with its record, by the
        repository's name (:attr:`Drift.name`), then repo_id: what
        ``status``, the estate card and the meta build warn of (#1160
        forks 1 and 2).  Empty without a config, and on a catalog that
        cannot record splits (before v9): there the stated split is the
        config's, and nothing disagrees."""
        if not self.can_record:
            return []
        drifted = [(s.drift, s.repo_id or "") for s in self._states
                   if s.drift is not None]
        return [d for d, _ in sorted(drifted, key=lambda x: (x[0].name, x[1]))]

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
        and never shows a retired one's record (#1156).  Needs the join.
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
        return out

    def split_since(
        self, staged_at: str | None, *, burned_at: str | None = None,
    ) -> SplitSince | None:
        """The splits recorded after *staged_at* (a session's
        ``created_at``), and with *burned_at* (a UTC ISO-8601 time) only
        those made before it (#1152); None when there is none, or the
        catalog cannot record splits.

        A split counts when it may have been made after *staged_at*
        (:meth:`SplitDate.may_follow`) and, with *burned_at*, before it
        (:meth:`SplitDate.may_precede`), to the precision it is recorded
        with (#1159): a split recorded from a card's day counts for a
        session staged on that day (in the owner's time zone) before the
        record was written, and one from an undated card for every
        session staged before the record.  A ``split_at`` that does not
        read as a time counts for none.
        """
        found = [
            (row.name or repo_id, made)
            for repo_id, split in (self._splits or {}).items()
            if (row := self._rows.get(repo_id)) is not None
            and split.made is not None
            and (made := split.made).may_follow(staged_at or "")
            and (burned_at is None or made.may_precede(burned_at))
        ]
        if not found:
            return None
        return SplitSince(sorted({name for name, _ in found}),
                          max(made for _, made in found))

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
            if len(recorded) != 64 <= len(found[0]):
                # #1220: 'repo add' once took a stray file for the key.
                continue
            record = self.record_for(repo_id)
            changes.append(PasswordChange(
                repo_id, names.get(repo_id, repo.name),
                None if record is None else record.made, found[0],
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


class OldPasswordLocation(NamedTuple):
    """A location whose every disc in service was staged before a
    repository's password change was recorded.  They may open only with the
    old password; one staged while both key files were in the mirror opens
    with either."""

    #: The repository's table, or its catalog name.
    name: str
    #: Its table; None when it has none.
    table: str | None
    location: str
    #: When the change was recorded, as stored.
    changed_at: str


def old_password_locations(
    conn: sqlite3.Connection, config_names: Mapping[str, str],
) -> list[OldPasswordLocation]:
    """#1302: the locations that keep a disc with packs of an active
    repository whose password was changed, and no disc in service made
    since.  By repository, then location.  *config_names*: catalog ID ->
    table name.

    Every disc carries the key files of all repositories as they were when
    its volume was staged.  So one volume made since the change, whatever
    packs it holds, opens at its location with the new password.  Empty on
    a catalog older than schema v13, which has no date of the change."""
    if "key_changed_at" not in columns(conn, "repositories"):
        return []
    found = [
        OldPasswordLocation(config_names.get(str(r[0]), str(r[1])),
                            config_names.get(str(r[0])), str(r[2]), str(r[3]))
        for r in conn.execute(
            # The newest volume of each location first, once: asked again for
            # each pack, a settled change cost seconds on every status.  No
            # readable date there (NULL) is no volume made since.
            """WITH newest AS (
                   SELECT d.location, MAX(julianday(v.created_at)) AS made
                   FROM volume_copies d
                   JOIN volumes v ON v.volume_id = d.volume_id
                   WHERE d.status = 'ACTIVE'
                   GROUP BY d.location)
               SELECT r.repo_id, r.name, n.location, r.key_changed_at
               FROM repositories r CROSS JOIN newest n
               WHERE r.key_changed_at IS NOT NULL AND r.status = 'active'
                 AND COALESCE(n.made >= julianday(r.key_changed_at), 0) = 0
                 AND EXISTS (
                     SELECT 1 FROM volume_copies d
                     JOIN volume_packs vp ON vp.volume_id = d.volume_id
                     JOIN packs p ON p.pack_id = vp.pack_id
                     WHERE d.location = n.location AND d.status = 'ACTIVE'
                       AND p.repo_id = r.repo_id)""")]
    return sorted(found, key=lambda o: (o.name, o.location))


def set_split(
    conn: sqlite3.Connection,
    repo_id: str,
    split: Split | None,
    *,
    commit: bool = True,
) -> Split | None:
    """Record, replace (on rotation) or with *split* None clear the
    recorded split of the catalog repository *repo_id*, in one
    transaction.  Returns the split it replaced or cleared, or None.

    Re-splitting overwrites the prior record:
    the newest split is the one heirs should follow.  Clearing on a
    catalog with no ``key_escrow`` table does nothing.

    Raises ValueError when *repo_id* is not in the catalog, or *split*
    has no split ID or date, or not ``1 <= K <= N``.
    """
    if conn.execute(
        "SELECT 1 FROM repositories WHERE repo_id = ?", (repo_id,)
    ).fetchone() is None:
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
        # The stored form, not ``str()``: a card's day prints as the day.
        assert split.made is not None  # noqa: S101 - checked above
        conn.execute(
            """INSERT INTO key_escrow
                   (repo_id, threshold, shares, slip39_id, split_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(repo_id) DO UPDATE SET
                   threshold = excluded.threshold,
                   shares    = excluded.shares,
                   slip39_id = excluded.slip39_id,
                   split_at  = excluded.split_at""",
            (repo_id, split.k, split.n, split.split_id, split.made.stored),
        )
    if commit:
        conn.commit()
    return old
