"""Events written into a catalog as an earlier command left them."""

from __future__ import annotations

import sqlite3

from lcsas.db.volume_events import add_event


def add_history(
    conn: sqlite3.Connection, volume_id: int, event_type: str,
    location: str | None = None, detail: str = "",
    event_date: str | None = None,
) -> None:
    """An event as LCSAS writes it: the NOTE of a status change carries
    the two statuses in their columns too."""
    change = None
    if event_type == "NOTE" and detail.startswith("Status changed: "):
        old, new = detail.removeprefix("Status changed: ").split(" → ")
        change = (old, new)
    add_event(conn, volume_id, event_type, location=location, detail=detail,
              event_date=event_date, status_change=change)
