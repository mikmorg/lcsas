"""CRUD operations for the repositories table."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from lcsas.db.models import Repository

# Valid values for ``repositories.status`` (schema v10).
#
#   active   — the repository is live; its mirror is expected to be
#              reachable and `lcsas meta build` requires its Rustic keys to
#              be bundled.
#   retired  — the mirror is gone for good.  The catalog row must stay
#              (its packs are on burned discs, so `repo remove` refuses
#              it, #962), but the owner
#              has said so explicitly, so the meta-build key gate skips it.
#
# Enforced here rather than by a SQL CHECK: SQLite cannot retro-apply a
# CHECK via ALTER TABLE ADD COLUMN, so a constraint in the CREATE would
# exist on fresh v10 catalogs and be silently absent on migrated ones.
REPO_STATUS_ACTIVE = "active"
REPO_STATUS_RETIRED = "retired"
REPO_STATUSES: tuple[str, ...] = (REPO_STATUS_ACTIVE, REPO_STATUS_RETIRED)


def _row_to_repo(row: sqlite3.Row) -> Repository:
    # created_at may be absent on catalogs from schema v2
    try:
        created_at = row["created_at"]
    except (IndexError, KeyError):
        created_at = ""
    # status is absent on catalogs older than v10 (including read-only
    # disc catalogs, which are never migrated in place) — those
    # repositories pre-date retirement and are therefore active.
    try:
        status = row["status"]
    except (IndexError, KeyError):
        status = REPO_STATUS_ACTIVE
    return Repository(
        repo_id=row["repo_id"],
        name=row["name"],
        mirror_path=row["mirror_path"],
        encryption_key_id=row["encryption_key_id"],
        created_at=created_at,
        status=status or REPO_STATUS_ACTIVE,
    )


def register_repo(
    conn: sqlite3.Connection,
    repo_id: str,
    name: str,
    mirror_path: str,
    encryption_key_id: str = "",
) -> Repository:
    """Insert a repository. Returns the created Repository object."""
    from lcsas.utils.timestamps import utc_now

    conn.execute(
        """INSERT INTO repositories (repo_id, name, mirror_path,
                                     encryption_key_id, created_at)
           VALUES (?, ?, ?, ?, ?)""",
        (repo_id, name, mirror_path, encryption_key_id, utc_now()),
    )
    conn.commit()
    return get_repo(conn, repo_id)


def get_repo(conn: sqlite3.Connection, repo_id: str) -> Repository:
    """Fetch a repository by ID. Raises ValueError if not found."""
    row = conn.execute(
        "SELECT * FROM repositories WHERE repo_id = ?", (repo_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"Repository '{repo_id}' not found")
    return _row_to_repo(row)


def get_repo_by_name(conn: sqlite3.Connection, name: str) -> Repository | None:
    """Fetch a repository by its name (what ``--repo`` takes), or None.

    ``repo add`` gives each repository a UUID repo_id, so the name the
    owner types is not the ID the catalog keys on.  The name column has no
    UNIQUE constraint, so two rows can share a name: that raises
    ValueError rather than guessing which one was meant.
    """
    rows = conn.execute(
        "SELECT * FROM repositories WHERE name = ? ORDER BY repo_id", (name,)
    ).fetchall()
    if not rows:
        return None
    if len(rows) > 1:
        ids = ", ".join(r["repo_id"] for r in rows)
        raise ValueError(
            f"More than one repository in the catalog is named '{name}' "
            f"(IDs: {ids})."
        )
    return _row_to_repo(rows[0])


def refresh_mirror_path(
    conn: sqlite3.Connection, repo: Repository, mirror_path: str | Path,
) -> bool:
    """Record *mirror_path* as where *repo*'s mirror is, when the catalog
    says otherwise (#958).  Returns whether it changed.

    The config owns a mirror's path; the catalog column is the last path
    ``lcsas scan`` saw, kept for the commands that run with no config.
    """
    if repo.mirror_path and same_mirror_path(repo.mirror_path, mirror_path):
        return False
    conn.execute(
        "UPDATE repositories SET mirror_path = ? WHERE repo_id = ?",
        (str(mirror_path), repo.repo_id),
    )
    conn.commit()
    return True


def same_mirror_path(a: str | Path, b: str | Path) -> bool:
    """Whether two mirror paths name the same directory, compared lexically.

    No filesystem access: a stale mount must not hang a lookup (#427).
    """
    return os.path.normpath(str(a)) == os.path.normpath(str(b))


def resolve_repo(
    conn: sqlite3.Connection,
    ref: str,
    mirror_path: str | Path | None = None,
) -> Repository | None:
    """The catalog repository an owner means by *ref* (#687).

    The ONE resolver every command uses for a repository it is given.
    *ref* is usually a ``[repos.<name>]`` config key; *mirror_path* is that
    key's configured mirror, when there is a config.  Order:

    1. the catalog repository with that mirror path — the config key may
       differ from the catalog name (``repo add`` takes any name, and a
       config can be renamed);
    2. the repository named *ref*;
    3. the repository whose catalog ID is *ref*;
    4. the one repository named *ref* ignoring case.

    Returns None when nothing matches.  Raises ValueError when a step
    matches more than one repository rather than guessing (#685).
    """
    repos = list_repos(conn)
    if mirror_path is not None:
        by_path = [r for r in repos if same_mirror_path(r.mirror_path, mirror_path)]
        if len(by_path) > 1:
            # Only a catalog from before #685 can hold these.  The name may
            # still single one out; two of that name too is the name's error.
            named = [r for r in by_path if r.name == ref]
            if len(named) == 1:
                return named[0]
            if named:
                get_repo_by_name(conn, ref)  # raises, naming both
        if len(by_path) > 1:
            names = ", ".join(f"'{r.name}' ({r.repo_id})" for r in by_path)
            raise ValueError(
                f"More than one repository in the catalog has the mirror "
                f"path {mirror_path}: {names}."
            )
        if by_path:
            return by_path[0]
    repo = get_repo_by_name(conn, ref)  # raises ValueError when ambiguous
    if repo is not None:
        return repo
    by_id = [r for r in repos if r.repo_id == ref]
    if by_id:
        return by_id[0]
    matches = [r for r in repos if r.name.lower() == ref.lower()]
    if len(matches) > 1:
        raise ValueError(
            f"'{ref}' matches {len(matches)} repositories; use its catalog ID "
            "(`lcsas repo list`)."
        )
    return matches[0] if matches else None


def holds_recorded_key(repo: Repository, key_ids: Iterable[str]) -> bool:
    """Whether a mirror whose ``keys/`` holds *key_ids* is *repo* (#962).

    ``repositories.encryption_key_id`` is the first key file name ``repo
    add`` saw in the mirror's ``keys/`` (or the one a split password
    opens).  A mirror holding that key file is that repository, wherever
    it now lives and whatever it is called.  False when *repo* records
    no key id.
    """
    return bool(repo.encryption_key_id) and repo.encryption_key_id in set(key_ids)


@dataclass
class ConfigJoin:
    """How each ``[repos.<key>]`` table joins its catalog repository (#982)."""

    #: Config key -> its catalog repository.
    placed: dict[str, Repository] = field(default_factory=dict)
    #: The keys of *placed* that the key id joined (the name did not).
    by_key_id: dict[str, str] = field(default_factory=dict)
    #: Config key -> why it is refused (it names every candidate).
    refused: dict[str, str] = field(default_factory=dict)


def join_config_tables(
    conn: sqlite3.Connection, mirrors: Mapping[str, Path],
) -> ConfigJoin:
    """Join each config key (with its mirror, *mirrors*) to its catalog
    repository (#982): the ``scan`` join.

    1. :func:`resolve_repo`: the mirror path, then the name (#687).
    2. Only for a table step 1 did not place: the key id, the catalog's
       ``encryption_key_id`` against the file names in the mirror's
       ``keys/`` (:func:`holds_recorded_key`).  A catalog rebuilt from
       discs has no mirror paths (#958), so a config key that differs
       from the catalog name joins here.

    Never guesses: a table is refused, naming every candidate, when its
    key files match more than one catalog repository, or when the
    repository it matches by key is also placed by another table.  A
    table neither step places is in none of the three fields.
    """
    from lcsas.utils.fs import read_repo_key_ids

    out = ConfigJoin()
    for key, mirror in mirrors.items():
        try:
            repo = resolve_repo(conn, key, mirror)
        except ValueError as exc:
            out.refused[key] = str(exc)
            continue
        if repo is not None:
            out.placed[key] = repo

    repos = list_repos(conn)
    by_key: dict[str, Repository] = {}
    for key, mirror in mirrors.items():
        if key in out.placed or key in out.refused:
            continue
        try:
            key_ids = read_repo_key_ids(Path(mirror))
        except OSError:
            continue  # an unreadable keys/ places nothing
        matches = [r for r in repos if holds_recorded_key(r, key_ids)]
        if len(matches) > 1:
            names = ", ".join(f"'{r.name}' ({r.repo_id})" for r in matches)
            out.refused[key] = (
                f"[repos.{key}]: its mirror {mirror} holds the key files of "
                f"more than one catalog repository: {names}. Which one it is "
                f"is not guessed; nothing was done for it."
            )
        elif matches:
            by_key[key] = matches[0]

    named = dict(out.placed)
    for key, repo in by_key.items():
        others = sorted(
            [k for k, r in named.items() if r.repo_id == repo.repo_id]
            + [k for k, r in by_key.items()
               if r.repo_id == repo.repo_id and k != key])
        if others:
            tables = ", ".join(f"[repos.{k}]" for k in others)
            out.refused[key] = (
                f"[repos.{key}]: its mirror {mirrors[key]} holds "
                f"the key file of catalog repository '{repo.name}' "
                f"({repo.repo_id}), which {tables} also joins. Which table "
                f"is that repository is not guessed; nothing was done for "
                f"[repos.{key}]."
            )
            continue
        out.placed[key] = repo
        out.by_key_id[key] = repo.encryption_key_id
    return out


def list_repos(conn: sqlite3.Connection) -> list[Repository]:
    """List all registered repositories."""
    rows = conn.execute("SELECT * FROM repositories ORDER BY name").fetchall()
    return [_row_to_repo(r) for r in rows]


def set_repo_status(
    conn: sqlite3.Connection, repo_id: str, status: str
) -> Repository:
    """Set a repository's lifecycle status.  Returns the updated repository.

    Raises:
        ValueError: If *status* is not one of :data:`REPO_STATUSES`, or if
            the repository does not exist.
    """
    if status not in REPO_STATUSES:
        raise ValueError(
            f"Invalid repository status '{status}'. "
            f"Expected one of: {', '.join(REPO_STATUSES)}"
        )
    get_repo(conn, repo_id)  # raises ValueError when unknown
    conn.execute(
        "UPDATE repositories SET status = ? WHERE repo_id = ?",
        (status, repo_id),
    )
    conn.commit()
    return get_repo(conn, repo_id)


def set_encryption_key_id(
    conn: sqlite3.Connection, repo_id: str, key_id: str, *, commit: bool = True,
) -> None:
    """Record *key_id* as the repository's key file (#956).

    ``repo add`` records the first key file of the mirror;
    ``password split`` records the one the split password opens, and
    ``stage`` the current one after the password of a repository with no
    recorded split changed.  ``stage`` compares it with the mirror's
    ``keys/``.
    """
    conn.execute(
        "UPDATE repositories SET encryption_key_id = ? WHERE repo_id = ?",
        (key_id, repo_id),
    )
    if commit:
        conn.commit()


def delete_repo(conn: sqlite3.Connection, repo_id: str) -> None:
    """Delete a repository from the catalog.

    Raises:
        ValueError: If the repository has associated packs.  Delete or
            reassign them first, or use the *force* parameter.
    """
    row = conn.execute(
        "SELECT COUNT(*) FROM packs WHERE repo_id = ?", (repo_id,)
    ).fetchone()
    if row and row[0] > 0:
        raise ValueError(
            f"Repository '{repo_id}' has {row[0]} associated pack(s). "
            "Remove all packs before deleting the repository."
        )
    conn.execute("DELETE FROM repositories WHERE repo_id = ?", (repo_id,))
    conn.commit()


class RetiredSet:
    """A retired backup set and the disc an heir starts it from (#959)."""

    def __init__(self, name: str, last_label: str | None,
                 last_date: str | None, repo_id: str = "",
                 starts: Sequence[tuple[str, Sequence[str]]] = (),
                 absent: Sequence[str] = ()) -> None:
        self.name = name
        #: Its id: the folder name of its metadata on its discs (#992).
        self.repo_id = repo_id
        #: The highest-numbered burned volume holding a pack of the set
        #: (None: none of its packs was ever burned).
        self.last_label = last_label
        #: The date (YYYY-MM-DD) that volume was prepared.
        self.last_date = last_date
        #: #1018: when the locations hold different start discs, each
        #: start disc (highest label first) and the locations whose
        #: newest disc of the set it is.  Empty: one disc for all.
        self.starts: tuple[tuple[str, tuple[str, ...]], ...] = tuple(
            (label, tuple(locs)) for label, locs in starts)
        #: #1020: the locations that keep discs but none of this set
        #: (empty when *starts* is).  A stage never burns a retired set
        #: again, so a location added after the retirement has none.
        self.absent: tuple[str, ...] = tuple(absent)

    def where(self) -> str:
        """Where its discs are, for owner messages (#1020): "up to X at A
        and B", several joined as in :meth:`sentence`; "up to X" when the
        catalog cannot say where every disc of it is."""
        if not self.starts:
            return f"up to {self.last_label}"
        parts = [f"up to {label} at {_and_list(locs)}"
                 for label, locs in self.starts]
        if len(parts) == 1:
            return parts[0]
        return ", ".join(parts[:-1]) + ", and " + parts[-1]

    def sentence(self, card: bool = False) -> str:
        """The one sentence the discs, the estate card and `repo retire`
        print.  The catalog records no retirement date, so the date is
        that of the set's last disc, and the sentence says "after".

        #1018: an heir starts from the newest disc of the set that THEY
        hold, so when the locations hold different ones the sentence
        names each location's own.

        #1020: when some location holds no disc of it, the one-disc
        sentence names the locations that do; the estate card (*card*,
        reprinted by the owner) also names those that do not, last, so that
        "that disc" still follows the disc it means.

        #1029 item 6: a disc says nothing of a location that has none,
        and it may be read at that location (a disc staged for it), so
        there it does not presume the reader holds a disc of the set:
        "get that disc and use it", not "use that disc"."""
        if self.last_label is None:
            return (f"{self.name}: retired.  None of its backups is on a "
                    "disc.")
        missing = ""
        if card and self.absent:
            missing = f"  There is no disc of it at {_and_list(self.absent)}."
        # The disc text, when some location keeps none of its discs.
        fetch = bool(self.absent) and not card
        if len(self.starts) > 1:
            how = ("get the highest-numbered of those discs that you can, "
                   "and use it" if fetch else
                   "use the highest-numbered of those discs that you have")
            return (f"{self.name}: retired after {self.last_date}.  Its "
                    f"backups are on the discs {self.where()}.  To "
                    f'restore it, {how} as the "newest data disc".{missing}')
        where = (self.where() if self.absent
                 else f"up to {self.last_label}")
        how = "get that disc and use it" if fetch else "use that disc"
        return (f"{self.name}: retired after {self.last_date}.  Its backups "
                f"are on the discs {where}.  To restore it, "
                f'{how} as the "newest data disc".{missing}')


def _and_list(items: Sequence[str]) -> str:
    """"A", "A and B", "A, B and C"."""
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def _start_discs(
    conn: sqlite3.Connection, repo_id: str,
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """#1018: the newest disc of repository *repo_id* at each location,
    grouped by label, highest label first.  Empty when the catalog cannot
    say where every disc of the set is (a burned volume of it with no
    disc record, or no ``volume_copies`` table): one disc is then named,
    as before.

    A location holds a volume when an ACTIVE disc of it is there and the
    volume is durable: the same rule as ``location list`` and
    ``stage --for-location`` (``_HELD_AT_LOCATION`` in db/queries.py).
    """
    from lcsas.db.label_mark import label_seq
    from lcsas.db.queries import DURABLE_VOLUME_STATUSES

    durable = ", ".join(f"'{s}'" for s in DURABLE_VOLUME_STATUSES)
    try:
        unrecorded = conn.execute(
            """SELECT 1 FROM volumes v
               JOIN volume_packs vp ON vp.volume_id = v.volume_id
               JOIN packs p ON p.pack_id = vp.pack_id
               WHERE p.repo_id = ?
                 AND v.status NOT IN ('STAGING', 'BURNING', 'DESTROYED')
                 AND NOT EXISTS (SELECT 1 FROM volume_copies vc
                                 WHERE vc.volume_id = v.volume_id)
               LIMIT 1""",
            (repo_id,),
        ).fetchone()
        if unrecorded is not None:
            return ()
        rows = conn.execute(
            f"""SELECT DISTINCT vc.location, v.label FROM volumes v
               JOIN volume_copies vc ON vc.volume_id = v.volume_id
               JOIN volume_packs vp ON vp.volume_id = v.volume_id
               JOIN packs p ON p.pack_id = vp.pack_id
               WHERE p.repo_id = ?
                 AND vc.status = 'ACTIVE'
                 AND v.status IN ({durable})""",
            (repo_id,),
        ).fetchall()
    except sqlite3.Error:
        return ()

    def rank(label: str) -> tuple[int, str]:
        return (label_seq(label) or 0, label)

    newest: dict[str, str] = {}
    for loc, label in ((str(r[0]), str(r[1])) for r in rows):
        if loc not in newest or rank(label) > rank(newest[loc]):
            newest[loc] = label
    by_label: dict[str, list[str]] = {}
    for loc in sorted(newest):
        by_label.setdefault(newest[loc], []).append(loc)
    return tuple((label, tuple(by_label[label]))
                 for label in sorted(by_label, key=rank, reverse=True))


def locations_keeping_discs(conn: sqlite3.Connection) -> tuple[str, ...]:
    """The locations that keep an ACTIVE disc of a durable volume, sorted
    (#1020).  A location registered with nothing burned there is not
    one: heir text never names a location that holds no disc at all."""
    from lcsas.db.queries import DURABLE_VOLUME_STATUSES

    durable = ", ".join(f"'{s}'" for s in DURABLE_VOLUME_STATUSES)
    try:
        rows = conn.execute(
            f"""SELECT DISTINCT vc.location FROM volume_copies vc
               JOIN volumes v ON v.volume_id = vc.volume_id
               WHERE vc.status = 'ACTIVE' AND v.status IN ({durable})"""
        ).fetchall()
    except sqlite3.Error:
        return ()
    return tuple(sorted(str(r[0]) for r in rows))


def retired_backup_sets(
    conn: sqlite3.Connection, also_locations: Sequence[str] = (),
) -> list[RetiredSet]:
    """Each retired repository, by name, with its last burned disc (#959).

    "Burned" is a volume that has left STAGING/BURNING and was not
    DESTROYED; the last one is the highest label number (the number at
    the end of the label, as the heir ranks discs).  #1018: when the
    catalog records where each disc of it is, the last one is the
    highest-numbered disc still kept at a location, and when the
    locations hold different newest discs of it, each location's too.

    #1020: ``absent`` is the locations that keep discs
    (:func:`locations_keeping_discs`, plus *also_locations*: the
    location of a volume being staged) but none of the set.
    """
    from lcsas.db.label_mark import label_seq

    keeping = sorted(set(locations_keeping_discs(conn)) | set(also_locations))
    out: list[RetiredSet] = []
    for repo in sorted(list_repos(conn), key=lambda r: r.name):
        if repo.status != REPO_STATUS_RETIRED:
            continue
        rows = conn.execute(
            """SELECT DISTINCT v.label, v.created_at FROM volumes v
               JOIN volume_packs vp ON vp.volume_id = v.volume_id
               JOIN packs p ON p.pack_id = vp.pack_id
               WHERE p.repo_id = ?
                 AND v.status NOT IN ('STAGING', 'BURNING', 'DESTROYED')""",
            (repo.repo_id,),
        ).fetchall()
        if not rows:
            out.append(RetiredSet(repo.name, None, None, repo.repo_id))
            continue
        dates = {str(r[0]): str(r[1] or "") for r in rows}
        label = max(dates, key=lambda lab: (label_seq(lab) or 0, lab))
        starts = _start_discs(conn, repo.repo_id)
        if starts and starts[0][0] in dates:
            # #1018: the highest-numbered disc still kept somewhere, not
            # one no location holds any more (lost, destroyed).
            label = starts[0][0]
        held = {loc for _label, locs in starts for loc in locs}
        absent = [loc for loc in keeping if loc not in held] if starts else []
        out.append(RetiredSet(repo.name, label, dates[label][:10],
                              repo.repo_id, starts=starts, absent=absent))
    return out
