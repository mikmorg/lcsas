"""What a catalog answers to the questions the owner's commands ask of it.

``answers.json`` in ``tests/fixtures/catalogs/schema-v10/`` and
``schema-v12/`` holds these answers as the last LCSAS of schema v12 gave
them for the catalog kept there.  Every later LCSAS must give the same ones: for
that catalog read as it is, after its migration, and rebuilt from a disc
that carries it (``test_schema_v13.py``).
"""

from __future__ import annotations

import sqlite3
from typing import Any

from lcsas.consolidate.merger import consolidation_sources
from lcsas.db.lifecycle import VolumeLifecycle
from lcsas.db.queries import (
    deprecated_by_loss,
    get_lost_volume_ids,
    get_redundancy_report,
    get_unarchived_packs,
)
from lcsas.db.sessions import list_sessions
from lcsas.db.volume_copies import (
    disc_status_word,
    get_copies_for_volume,
    get_disc_retired_at,
    why_disc_not_passed,
)
from lcsas.db.volume_iso import get_iso_sha256_for_label, volume_iso


def catalog_answers(conn: sqlite3.Connection) -> dict[str, Any]:
    """The answers, as JSON values: volumes by label, discs by disc
    number, packs by SHA-256."""
    labels = {int(r[0]): str(r[1]) for r in conn.execute(
        "SELECT volume_id, label FROM volumes ORDER BY label")}
    lifecycle = VolumeLifecycle(conn)
    discs = [(vid, d) for vid in labels
             for d in get_copies_for_volume(conn, vid, active_only=False)]
    sessions = list_sessions(conn)
    return {
        "lost": sorted(labels[v] for v in get_lost_volume_ids(conn)),
        "deprecated_by_loss": [
            label for v, label in labels.items()
            if deprecated_by_loss(conn, v)],
        "unarchived": sorted(p.sha256 for p in get_unarchived_packs(conn)),
        "on_fewer_discs_than": {
            str(n): sorted(p.sha256 for p in get_redundancy_report(conn, n))
            for n in (1, 2, 3)},
        "disc_words": {str(d.id): disc_status_word(conn, d)
                       for _v, d in discs},
        "disc_doubts": {str(d.id): why_disc_not_passed(conn, d)
                        for _v, d in discs},
        # Asked only of a place with no disc of the volume in service (the
        # receipt import, #666).
        "retired_at": {
            f"{labels[v]} at {place}": get_disc_retired_at(conn, v, place)
            for v, place in sorted(
                {(v, d.location) for v, d in discs}
                - {(v, d.location) for v, d in discs
                   if d.status == "ACTIVE"})},
        "burn_evidence": {label: lifecycle.burn_evidence(v)
                          for v, label in labels.items()},
        "burn_unknown": [label for v, label in labels.items()
                         if lifecycle.burn_unknown(v)],
        "may_burn": {label: lifecycle.may_burn(v)
                     for v, label in labels.items()},
        "consolidation_sources": {
            s.session_id: [label for _v, label in found] for s in sessions
            if (found := consolidation_sources(conn, s.session_id))},
        "sessions": {s.session_id: s.status for s in sessions},
        "iso": {label: list(volume_iso(conn, v) or ())
                for v, label in labels.items()},
        "iso_hash": {label: get_iso_sha256_for_label(conn, label)
                     for label in labels.values()},
    }
