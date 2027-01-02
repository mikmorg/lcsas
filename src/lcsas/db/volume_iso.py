"""The hash and size of a volume's ISO image (#1226, #1334).

A volume has one ISO image: ``lcsas stage`` hashes it once, when it is
finished, and every disc of the volume is burned from it.  The
catalog keeps the pair once, in ``volumes.iso_sha256`` and
``volumes.iso_size_bytes``; only this module writes them.
"""

from __future__ import annotations

import sqlite3
from typing import NamedTuple


class VolumeIso(NamedTuple):
    """The ISO image of a volume, as staged (after ECC)."""

    sha256: str
    #: None when only the hash is on record.
    size_bytes: int | None


def volume_iso(conn: sqlite3.Connection, volume_id: int) -> VolumeIso | None:
    """The ISO of the volume, or None when none is on record: its stage is
    not finished (#665), or the catalog was rebuilt from discs that do not
    say."""
    row = conn.execute(
        "SELECT iso_sha256, iso_size_bytes FROM volumes WHERE volume_id = ?",
        (volume_id,),
    ).fetchone()
    if row is None or not row[0]:
        return None
    return VolumeIso(str(row[0]), None if row[1] is None else int(row[1]))


def get_iso_sha256_for_label(
    conn: sqlite3.Connection, volume_label: str,
) -> str | None:
    """The hash of the volume's ISO, or None when the label is unknown or
    no hash is on record."""
    row = conn.execute("SELECT volume_id FROM volumes WHERE label = ?",
                       (volume_label,)).fetchone()
    iso = None if row is None else volume_iso(conn, int(row[0]))
    return None if iso is None else iso.sha256


def record_volume_iso(
    conn: sqlite3.Connection, volume_id: int, sha256: str | None,
    size_bytes: int | None,
) -> None:
    """The ISO of the volume was finished with this hash and size; an empty
    *sha256* says it is being made (again).  In the caller's transaction."""
    conn.execute(
        "UPDATE volumes SET iso_sha256 = ?, iso_size_bytes = ? "
        "WHERE volume_id = ?",
        (sha256 or None, size_bytes if sha256 else None, volume_id))


def fill_volume_iso(
    conn: sqlite3.Connection, volume_id: int, sha256: str | None,
    size_bytes: int | None,
) -> bool:
    """Add what the catalog lacks of the volume's ISO: the hash, or the
    size of the ISO with this hash.  What is on record is never changed: a
    catalog rebuilt from discs may lack the pair, and a receipt of a disc
    gives it (#754).  True when something was added.  In the caller's
    transaction."""
    if not sha256:
        return False
    cur = conn.execute(
        """UPDATE volumes SET
               iso_size_bytes = COALESCE(iso_size_bytes, :size),
               iso_sha256 = :sha
           WHERE volume_id = :vid
             AND (COALESCE(iso_sha256, '') = ''
                  OR (iso_sha256 = :sha AND iso_size_bytes IS NULL
                      AND :size IS NOT NULL))""",
        {"sha": sha256, "size": size_bytes, "vid": volume_id})
    return cur.rowcount > 0


def iso_columns_sql(table: str) -> str:
    """The rest of a SELECT list after *table*'s own columns: the ISO hash
    and size of the row's volume."""
    return "".join(
        f", (SELECT iv.{column} FROM volumes iv "
        f"WHERE iv.volume_id = {table}.volume_id) AS {column}"
        for column in ("iso_sha256", "iso_size_bytes"))
