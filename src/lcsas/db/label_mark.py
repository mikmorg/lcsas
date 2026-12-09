"""Volume label high-water mark: a label number is never issued twice (#676).

Labels end in a sequence number (``LCSAS_BD25_2026_0007``).  Taking the
highest number among the catalog's volumes plus one reissues a number
once its volume is gone (``lcsas session abort``, a volume delete), so a
disc burned from the first ISO and a disc of the new volume could carry
one label.

The catalog therefore remembers the highest number ever issued, in the
SQLite header field ``PRAGMA user_version``.  That is not a schema change:
no table or column changes, and the schema version stays as it is.  It
survives every row delete, travels in each disc catalog (a copy of the
file), and a catalog rebuilt from discs takes the highest mark and label
it finds (``db/rebuild.py``).

Tier 1 ranks the catalogs it finds by the mark (#950), so the field is
part of the frozen catalog contract (``TIER1_LABEL_MARK_PRAGMA`` in
``db/schema.py``, #961): it holds the label mark and nothing else.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from lcsas.db.disc_catalog import disc_catalog_uri


def label_seq(label: str) -> int | None:
    """The sequence number at the end of a volume label, or None."""
    parts = label.split("_")
    if len(parts) < 4:
        return None
    try:
        return int(parts[-1])
    except ValueError:
        return None


def label_high_water(conn: sqlite3.Connection, schema: str = "main") -> int:
    """The highest label number ever issued in this catalog (0 if none)."""
    row = conn.execute(f"PRAGMA {schema}.user_version").fetchone()
    return int(row[0]) if row is not None else 0


def raise_label_high_water(conn: sqlite3.Connection, seq: int) -> None:
    """Record that label number *seq* was issued.  Never lowers the mark.

    Runs inside the caller's open transaction, so it commits (or rolls
    back) together with the volume row that took the number.
    """
    if seq > label_high_water(conn):
        conn.execute(f"PRAGMA user_version = {int(seq)}")


def _highest_label_seq(conn: sqlite3.Connection) -> int:
    """The highest number at the end of any label in the catalog (0 if none)."""
    return max(
        (label_seq(str(r[0])) or 0
         for r in conn.execute("SELECT label FROM volumes")),
        default=0,
    )


def next_label_seq(conn: sqlite3.Connection, prefix: str) -> int:
    """The number for the next new volume label: above every label in the
    catalog and above every number ever issued.

    One sequence runs across the whole archive, whatever the label prefix
    (#1094): the number is the last field of every label.  Matching the
    prefix by its first ``_`` field restarted the numbers at 0001 for a
    prefix holding ``_`` (``MY_ARCH``) on a catalog with no mark, and a
    changed ``label_prefix`` restarted them too, so the heir's "highest
    number is the newest disc" would point at an older disc.  *prefix*
    is kept for the callers; it does not change the number.
    """
    del prefix  # one sequence for every prefix (#1094)
    return max(_highest_label_seq(conn), label_high_water(conn)) + 1


def seed_label_high_water(conn: sqlite3.Connection) -> int:
    """Raise the mark to the highest label number in the catalog (#1094).

    A catalog from before #676 has labels but a mark of 0.  Run on every
    writable open (``ensure_schema``), so the mark that travels in the
    next disc catalog, and that tier 1 ranks catalogs by (#950), covers
    every label the catalog holds.  Never lowers the mark; never runs on
    a read-only (disc) catalog.  Returns the mark.
    """
    mark = label_high_water(conn)
    top = _highest_label_seq(conn)
    if top > mark:
        conn.execute(f"PRAGMA user_version = {int(top)}")
        conn.commit()
        return top
    return mark


def merge_label_high_water(
    conn: sqlite3.Connection, source_dbs: list[Path],
) -> int:
    """Set *conn*'s mark to at least the highest mark and label number in
    *conn* and in each disc catalog in *source_dbs*.  Returns the mark.

    Used by a catalog rebuild from discs.  An unreadable source is
    skipped; the rebuild reports it separately.
    """
    mark = label_high_water(conn)
    for (label,) in conn.execute("SELECT label FROM volumes"):
        mark = max(mark, label_seq(str(label)) or 0)
    for db in source_dbs:
        try:
            # Read-only and immutable, as every disc catalog is read
            # (#963): a -wal or -journal beside it is never touched.
            src = sqlite3.connect(disc_catalog_uri(db), uri=True)
        except sqlite3.Error:
            continue
        try:
            mark = max(mark, label_high_water(src))
            for (label,) in src.execute("SELECT label FROM volumes"):
                mark = max(mark, label_seq(str(label)) or 0)
        except sqlite3.Error:
            pass
        finally:
            src.close()
    if mark > label_high_water(conn):
        conn.execute(f"PRAGMA user_version = {int(mark)}")
        conn.commit()
    return mark
