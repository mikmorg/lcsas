"""Which ``lcsas stage`` a hint names for a location (#1299).

Every hint that says to stage a location's packs again printed ``lcsas
stage --for-location LOC``.  With ``[collections.<name>]`` tables that
command leaves out the collection's media type, its backup sets and its
minimum fill, so a replacement disc of a location that keeps M-DISCs was
staged on the ``[defaults]`` medium.  :func:`stage_command` is the one
builder of that command: it names the collection kept at the location.

The hints are made deep in code that reads only the catalog, so the
collections of the config in use are kept here for the process, as
``lcsas.db.connection.set_lock_holder_label`` keeps the command's name:
the CLI sets them each time it loads the config, and clears them when a
command ends.  With none set (no config, or no collections) the command is
the ``--for-location`` one, as before.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from lcsas.config.settings import LCSASConfig

#: The location a hint names when it does not know one (#1147).
ANY_LOCATION = "<location>"

# Location -> the names of the collections kept there.
_COLLECTIONS: dict[str, list[str]] = {}


def use_collections(config: LCSASConfig | None) -> None:
    """Name *config*'s collections in the hints from now on; None: name
    no collection."""
    _COLLECTIONS.clear()
    if config is None:
        return
    for name, collection in sorted(config.collections.items()):
        _COLLECTIONS.setdefault(collection.location, []).append(name)


def _collection_word(names: Iterable[str]) -> str:
    """One collection's name, or ``<a|b>`` for the owner to pick from."""
    found = sorted(names)
    return found[0] if len(found) == 1 else f"<{'|'.join(found)}>"


def stage_command(location: str) -> str:
    """The ``lcsas stage`` command that stages what *location* lacks:
    ``--collection`` with the collection kept there, else
    ``--for-location``.  For :data:`ANY_LOCATION`, any of the
    collections."""
    names = ([n for found in _COLLECTIONS.values() for n in found]
             if location == ANY_LOCATION else _COLLECTIONS.get(location, []))
    if names:
        return f"lcsas stage --collection {_collection_word(names)}"
    return f"lcsas stage --for-location {location}"


def with_collections(text: str) -> str:
    """*text* with each quoted ``lcsas stage --for-location LOC`` in it as
    :func:`stage_command` names it.  For the texts of ``lcsas.db``: its
    source is copied onto every disc, so it does not name the config."""
    return re.sub(r"'lcsas stage --for-location ([^' ]+)'",
                  lambda m: f"'{stage_command(m[1])}'", text)


def next_stage_command() -> str:
    """The ``lcsas stage`` a "Next:" line names: with collections, one of
    them; else the plain stage."""
    names = [n for found in _COLLECTIONS.values() for n in found]
    return (f"lcsas stage --collection {_collection_word(names)}" if names
            else "lcsas stage")
