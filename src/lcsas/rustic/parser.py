"""Parsers for Rustic CLI JSON output.

These functions are pure: they take strings and return dataclass instances.
They can be tested independently with fixture JSON strings.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from typing import Any

from lcsas.rustic.types import BackupResult, SnapshotInfo

_logger = logging.getLogger(__name__)


def parse_backup_output(output: str) -> BackupResult:
    """Parse the JSON output of ``rustic backup --json``.

    Handles a single JSON object, pretty-printed over many lines as
    rustic 0.11 prints the new snapshot (its counts under ``summary``,
    #969: found by the first test that ran the real binary), and
    line-delimited JSON, where the summary is the last line with an id.
    """
    try:
        whole = json.loads(output)
    except json.JSONDecodeError:
        whole = None
    candidates: list[Any] = [whole] if isinstance(whole, dict) else []
    # Rustic may emit multiple JSON lines; find the summary
    for line in reversed(output.strip().splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            candidates.append(json.loads(line))
        except json.JSONDecodeError:
            continue

    for data in candidates:
        # Look for summary-like fields
        if isinstance(data, dict):
            snap_id = (
                data.get("snapshot_id", "")
                or data.get("id", "")
                or data.get("short_id", "")
            )
            if snap_id:
                summary = data.get("summary")
                counts = summary if isinstance(summary, dict) else data
                return BackupResult(
                    snapshot_id=snap_id,
                    files_new=counts.get("files_new", 0),
                    files_changed=counts.get("files_changed", 0),
                    files_unmodified=counts.get("files_unmodified", 0),
                    data_added_bytes=counts.get("data_added", 0),
                    total_duration_secs=counts.get("total_duration", 0.0),
                )

    # Fallback: couldn't parse structured output
    raise ValueError(
        f"Could not extract snapshot_id from {len(output.strip().splitlines())} "
        "line(s) of rustic output — output format may have changed or rustic failed"
    )


def parse_snapshots_output(output: str) -> list[SnapshotInfo]:
    """Parse the JSON output of ``rustic snapshots --json``."""
    try:
        data = json.loads(output)
    except json.JSONDecodeError:
        _logger.warning(
            "parse_snapshots_output: failed to parse JSON — "
            "rustic output format may have changed"
        )
        return []

    if not isinstance(data, list):
        data = [data]

    snapshots: list[SnapshotInfo] = []
    skipped = 0
    for item, group in _iter_snapshot_dicts(data):
        snapshot_id = item.get("id", item.get("short_id", "")) or ""
        if not snapshot_id:
            skipped += 1
            continue
        snapshots.append(SnapshotInfo(
            snapshot_id=snapshot_id,
            timestamp=item.get("time", ""),
            hostname=item.get("hostname") or group.get("hostname", ""),
            paths=item.get("paths") or group.get("paths", []),
            tags=item.get("tags", []),
        ))
    if skipped:
        _logger.warning(
            "parse_snapshots_output: skipped %d entr%s with no snapshot id — "
            "rustic output format may have changed",
            skipped, "y" if skipped == 1 else "ies",
        )

    return snapshots


def _iter_snapshot_dicts(
    data: list[object],
) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    """Yield ``(snapshot, group_key)`` pairs from ``snapshots --json`` output.

    restic (and rustic with grouping off) prints a flat list of snapshots.
    rustic 0.11 groups by default: ``[{"group_key": {...}, "snapshots":
    [...]}]``, and some older rustic releases printed ``[[group_key,
    [snapshots]]]``.  A group object is not a snapshot (#536).
    """
    for item in data:
        group: object
        members: list[object]
        if isinstance(item, dict) and isinstance(item.get("snapshots"), list):
            group, members = item.get("group_key"), item["snapshots"]
        elif (isinstance(item, list) and len(item) == 2
              and isinstance(item[1], list)):
            group, members = item[0], item[1]
        elif isinstance(item, dict):
            yield item, {}
            continue
        else:
            continue
        group_key = group if isinstance(group, dict) else {}
        for snap in members:
            if isinstance(snap, dict):
                yield snap, group_key
