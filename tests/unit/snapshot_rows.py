"""Put one snapshot row in a catalog for a test, through the function
``lcsas scan`` uses (:func:`lcsas.db.snapshots.bulk_upsert_snapshots`)."""

from __future__ import annotations

import sqlite3

from lcsas.db.models import Snapshot
from lcsas.db.snapshots import bulk_upsert_snapshots


def add_snapshot(
    conn: sqlite3.Connection,
    snapshot_id: str,
    repo_id: str,
    hostname: str = "",
    timestamp: str = "",
    paths: str = "[]",
    tags: str = "[]",
    description: str = "",
) -> None:
    """Insert the snapshot, or replace the row with its ID."""
    bulk_upsert_snapshots(conn, [Snapshot(
        snapshot_id=snapshot_id, repo_id=repo_id, hostname=hostname,
        timestamp=timestamp, paths=paths, tags=tags, description=description,
    )])
