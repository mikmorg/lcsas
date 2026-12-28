"""Read a restore pick list in a test."""

from __future__ import annotations

import sqlite3

from lcsas.db.models import Pack
from lcsas.restore.planner import RestorePlanner


def packs_by_disc(
    conn: sqlite3.Connection, pack_ids: list[str],
) -> dict[str, list[Pack]]:
    """The packs to copy from each volume, by its label, in the pick list
    ``lcsas restore`` uses (:meth:`RestorePlanner.generate_pick_list`)."""
    pick = RestorePlanner(conn).generate_pick_list(pack_ids)
    return {label: [source.pack for source in sources]
            for label, sources in pick.volumes.items()}
