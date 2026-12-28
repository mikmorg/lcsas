"""Which ``lcsas stage`` a hint names for a location (#1299).

Every hint that says to stage a location's packs again printed ``lcsas
stage --for-location LOC``.  With ``[collections.<name>]`` tables that
command leaves out the collection's media type, its backup sets and its
minimum fill, so a replacement disc of a location that keeps M-DISCs was
staged on the ``[defaults]`` medium.  :func:`stage_command` names the
collection kept at the location instead; :func:`restage_command`, for
packs whose disc failed or is gone, also gets them past the minimum fill.

The hints are made deep in code that reads only the catalog, so the
collections of the config in use are kept here for the process, as
``lcsas.db.connection.set_lock_holder_label`` keeps the command's name:
the CLI sets them each time it loads the config, and clears them when a
command ends.  With none set (no config, or no collections) the command is
the ``--for-location`` one, as before.

#1302: a location's discs may hold a backup set that its collection does
not list (a stage without ``--collection``, or a list made shorter since).
The collection's stage never takes such a set, so a hint that knows which
volumes it is about passes their sets (:func:`sets_of`), and the command
for the sets left out is named too.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import sqlite3

    from lcsas.config.settings import LCSASConfig
    from lcsas.db.models import Pack

#: The location a hint names when it does not know one (#1147).
ANY_LOCATION = "<location>"

# Location -> the names of the collections kept there.
_COLLECTIONS: dict[str, list[str]] = {}

# The names of the collections with a minimum fill.
_MIN_FILL: set[str] = set()

# The config in use, when it has collections (one item, or none).
_CONFIG: list[LCSASConfig] = []


def use_collections(config: LCSASConfig | None) -> None:
    """Name *config*'s collections in the hints from now on; None: name
    no collection."""
    _COLLECTIONS.clear()
    _MIN_FILL.clear()
    _CONFIG.clear()
    if config is None or not config.collections:
        return
    _CONFIG.append(config)
    for name, collection in sorted(config.collections.items()):
        _COLLECTIONS.setdefault(collection.location, []).append(name)
        if collection.min_fill_pct > 0:
            _MIN_FILL.add(name)


def _collection_word(names: Iterable[str]) -> str:
    """One collection's name, or ``<a|b>`` for the owner to pick from."""
    found = sorted(names)
    return found[0] if len(found) == 1 else f"<{'|'.join(found)}>"


def _names_at(location: str) -> list[str]:
    """The collections kept at *location*; for :data:`ANY_LOCATION`, all."""
    if location == ANY_LOCATION:
        return [n for found in _COLLECTIONS.values() for n in found]
    return _COLLECTIONS.get(location, [])


def _tables_and_retired(
    conn: sqlite3.Connection,
) -> tuple[dict[str, str], set[str]]:
    """The table of each repository that the catalog alone can place, by
    its ID, and the IDs of the retired repositories."""
    from lcsas.config.table_join import Reads, TableJoin
    from lcsas.db.repos import REPO_STATUS_RETIRED

    join = TableJoin.of(conn, _CONFIG[0], reads=Reads.NONE)
    return join.config_names(), {r.repo_id for r in join.repositories
                                 if r.status == REPO_STATUS_RETIRED}


def _repos_on(conn: sqlite3.Connection, label: str) -> set[str]:
    """The IDs of the repositories with packs, not pruned, on a volume."""
    return {str(r[0]) for r in conn.execute(
        """SELECT DISTINCT p.repo_id FROM volumes v
           JOIN volume_packs vp ON vp.volume_id = v.volume_id
           JOIN packs p ON p.pack_id = vp.pack_id
           WHERE v.label = ? AND p.is_pruned = 0""", (label,))}


def sets_by_volume(
    conn: sqlite3.Connection, labels: Iterable[str],
) -> dict[str, frozenset[str]]:
    """Each volume of *labels* -> the ``[repos.<name>]`` tables of the
    repositories its packs belong to, for :func:`restage_command`.

    A retired repository is left out: no stage takes its packs.  A volume
    is left out when one of its repositories has no table that the catalog
    alone can tell, and all of them when no collection is in use: the hint
    then names the location's collection only, as before."""
    if not _CONFIG:
        return {}
    names, retired = _tables_and_retired(conn)
    found = {}
    for label in labels:
        repos = _repos_on(conn, label) - retired
        if repos and repos <= names.keys():
            found[label] = frozenset(names[r] for r in repos)
    return found


def sets_in(
    by_volume: dict[str, frozenset[str]], labels: Iterable[str],
) -> frozenset[str] | None:
    """The tables of the volumes *labels* together, from
    :func:`sets_by_volume`; None when one of them is not known."""
    wanted = list(labels)
    if not wanted or any(label not in by_volume for label in wanted):
        return None
    return frozenset(name for label in wanted for name in by_volume[label])


def sets_of(
    conn: sqlite3.Connection, labels: Iterable[str],
) -> frozenset[str] | None:
    """:func:`sets_in` of the volumes *labels*, read from *conn*."""
    wanted = list(labels)
    return sets_in(sets_by_volume(conn, wanted), wanted)


def _tables_of(name: str) -> frozenset[str]:
    """The ``repos`` list of the collection *name*."""
    return frozenset(_CONFIG[0].collections[name].repos)


def collections_at(location: str) -> tuple[str, ...]:
    """The names of the collections kept at *location*, sorted."""
    return tuple(_COLLECTIONS.get(location, ()))


def to_catch_up(
    conn: sqlite3.Connection, location: str, label: str,
    lacking: Iterable[Pack],
) -> tuple[list[Pack], frozenset[str] | None]:
    """Of the packs *lacking* at *location*, where a disc of the volume
    *label* went out of service: those the location is to have, and their
    tables for :func:`restage_command` (None: not known).

    With a collection kept there, that is the sets it lists and the sets
    the volume held; another set is not at the location on purpose.  The
    packs of a retired repository the volume held stay in the list, but no
    stage takes them, so no table is given for them.  With no collection there, or a volume
    whose sets are not known, every pack counts, as before."""
    packs = list(lacking)
    if not _names_at(location):
        return packs, None
    names, retired = _tables_and_retired(conn)
    on_it = _repos_on(conn, label)
    held = on_it - retired
    if not held <= names.keys():
        return packs, None
    listed = {t for name in _names_at(location) for t in _tables_of(name)}
    wanted = (held | {r for r, t in names.items() if t in listed}) - retired
    return ([p for p in packs if p.repo_id in wanted | on_it],
            frozenset(names[p.repo_id] for p in packs if p.repo_id in wanted))


def stage_command(location: str) -> str:
    """The ``lcsas stage`` command that stages what *location* lacks:
    ``--collection`` with the collection kept there, else
    ``--for-location``.  For :data:`ANY_LOCATION`, any of the
    collections."""
    names = _names_at(location)
    if names:
        return f"lcsas stage --collection {_collection_word(names)}"
    return f"lcsas stage --for-location {location}"


def stages_elsewhere(location: str) -> str | None:
    """The stage of the collections kept at a location other than
    *location*, "" when there is none; None when no collection is in
    use."""
    if not _COLLECTIONS:
        return None
    names = [n for where, found in _COLLECTIONS.items() if where != location
             for n in found]
    return (f"lcsas stage --collection {_collection_word(names)}" if names
            else "")


def _restage_with(names: Collection[str]) -> str:
    """The stage of one of the collections *names*, past its minimum
    fill."""
    partial = " --partial" if _MIN_FILL.intersection(names) else ""
    return f"lcsas stage --collection {_collection_word(names)}{partial}"


def restage_command(
    location: str, sets: Collection[str] | None = None,
    *, between: str = "' and '",
) -> str:
    """:func:`stage_command` for packs that had a volume or a disc and
    need a new one: with ``--partial`` when the collection has a minimum
    fill.  A replacement is often small; held back, that stage exits 0
    with nothing staged, and the ``burn --session latest`` a hint names
    next would burn an older session.

    *sets* are the tables of the repositories those packs belong to
    (:func:`sets_of`; None or empty: not known).  #1302: a collection is
    named for the sets it lists only, and a ``--for-location`` stage for
    the ones no collection of the location lists, with the media type for
    the owner to fill in.  Two commands are joined with *between*, which
    fits a text that has the command in single quotes."""
    names = _names_at(location)
    if not names:
        return stage_command(location)
    covering = [n for n in names if sets and _tables_of(n) >= set(sets)]
    if covering or not sets or location == ANY_LOCATION:
        return _restage_with(covering or names)
    left = set(sets)
    commands = []
    for name in names:
        if left & _tables_of(name):
            commands.append(_restage_with([name]))
            left -= _tables_of(name)
    if left:
        commands.append(f"lcsas stage --for-location {location} --repo "
                        f"{' '.join(sorted(left))} --media-type <media type>")
    return between.join(commands)


def with_collections(text: str, sets: Collection[str] | None = None) -> str:
    """*text* with each quoted ``lcsas stage --for-location LOC`` in it as
    :func:`restage_command` names it for *sets*.  For the texts of
    ``lcsas.db``: its source is copied onto every disc, so it does not
    name the config."""
    return re.sub(r"'lcsas stage --for-location ([^' ]+)'",
                  lambda m: f"'{restage_command(m[1], sets)}'", text)


def next_stage_command() -> str:
    """The ``lcsas stage`` a "Next:" line names: with collections, one of
    them; else the plain stage."""
    names = _names_at(ANY_LOCATION)
    return (f"lcsas stage --collection {_collection_word(names)}" if names
            else "lcsas stage")
