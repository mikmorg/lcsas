"""Put a volume in a status for a test (#892).

Production changes a volume's status only through the events of
``lcsas.db.lifecycle.VolumeLifecycle``
(``tests/unit/test_volume_status_writers.py``).  A test that needs a
volume in some status, without driving the event that leads there, uses
one of these two helpers; they are the only places tests write
``volumes.status``.
"""

from __future__ import annotations

import sqlite3
from typing import Any


def update_status(
    conn: sqlite3.Connection,
    volume_id: int,
    status: str,
    *,
    commit: bool = True,
    force: bool = False,
) -> None:
    """Move the volume to *status* along the status graph, as
    ``lcsas.db.volumes.update_status`` did before #892: the graph is
    checked (``ValueError``), DEPRECATED is refused when a pack would be
    on no other live volume, VERIFIED stamps ``verified_at``, and the
    "Status changed: X → Y" note is written.

    With *force*, which production has not since #1228, the change is
    written with neither check (the note and ``verified_at`` too)."""
    from lcsas.db.lifecycle import _update_status

    if not force:
        _update_status(conn, volume_id, status, commit=commit)
        return
    from lcsas.db.volume_events import add_event
    from lcsas.utils.timestamps import utc_now

    (current,) = conn.execute(
        "SELECT status FROM volumes WHERE volume_id = ?", (volume_id,),
    ).fetchone()
    stamp = {"verified_at": utc_now()} if status == "VERIFIED" else {}
    force_status(conn, volume_id, status, **stamp)
    add_event(conn, volume_id, "NOTE",
              detail=f"Status changed: {current} → {status}",
              status_change=(current, status), commit=False)
    if commit:
        conn.commit()


def force_status(
    conn: sqlite3.Connection, volume_id: int, status: str, **columns: Any,
) -> None:
    """Write *status*, and any other ``volumes`` *columns* given, straight
    into the volume's row: no graph, no note, no commit.  For a state no
    event leaves, or the history of an older LCSAS.  A cause of an earlier
    DEPRECATED goes with that status, unless one is given."""
    if any(r[1] == "deprecated_cause"
           for r in conn.execute("PRAGMA table_info(volumes)")):
        columns = {"deprecated_cause": None, **columns}
    names = ["status", *columns]
    conn.execute(
        f"UPDATE volumes SET {', '.join(f'{n} = ?' for n in names)} "
        f"WHERE volume_id = ?",
        (status, *columns.values(), volume_id),
    )
