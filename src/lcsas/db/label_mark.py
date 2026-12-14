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

A catalog copied back from a backup has the mark of the day the backup
was taken.  The burn receipts beside the catalog name the discs burned
since, so ``stage`` refuses a catalog that is older than one of them
(:func:`refuse_catalog_behind_receipts`, #1180).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from lcsas.db.disc_catalog import disc_catalog_uri
from lcsas.exceptions import CatalogError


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


class CatalogBehindDiscsError(CatalogError):
    """The catalog is older than a disc burned from it: a burn receipt
    beside it names a label number above every number it knows (#1180).
    A stage would issue that number again."""


def labels_above_mark(
    conn: sqlite3.Connection, receipts_dir: Path,
) -> list[str]:
    """The labels named by burn receipts in *receipts_dir* whose number is
    above every label number the catalog of *conn* knows, lowest first.

    The mark is raised when a volume is staged, before any disc of it is
    burned, so no receipt of a disc burned from this catalog can be
    numbered above it.  One that is shows the catalog went back: it was
    copied back from a backup taken before that disc was burned (#1180).
    A receipt file that cannot be read is passed over.
    """
    from lcsas.burn.receipt import InvalidReceiptError, read_receipt

    top = next_label_seq(conn, "") - 1
    found: set[str] = set()
    for path in sorted(receipts_dir.glob("*.json")):
        try:
            label = read_receipt(path).volume_label
        except InvalidReceiptError:
            continue
        seq = label_seq(label)
        if seq is not None and seq > top:
            found.add(label)
    return sorted(found, key=lambda label: (label_seq(label) or 0, label))


def refuse_catalog_behind_receipts(
    conn: sqlite3.Connection, db_path: Path,
) -> None:
    """Raise :class:`CatalogBehindDiscsError` when a burn receipt in
    ``<catalog folder>/receipts``, where ``lcsas burn`` keeps them, names
    a label numbered above every label the catalog knows (#1180).

    ``stage`` calls it before it numbers a volume: the catalog was copied
    back from a backup made before that disc was burned, and new volumes
    would get numbers already burned, so the heir's "the highest number is
    the newest disc" would point at an older disc.  The remedy is the
    procedure for a lost catalog: a rebuild from the newest disc, whose
    catalog carries the session's mark (#957), clears it.
    """
    from lcsas.db.backup import catalog_file

    receipts_dir = Path(db_path).parent / "receipts"
    behind = labels_above_mark(conn, receipts_dir)
    if not behind:
        return
    # The file *conn* has open, when it is one: under --catalog it may
    # differ from the config's path, beside which the receipts are kept.
    db_path = catalog_file(conn) or Path(db_path)
    top = next_label_seq(conn, "") - 1
    shown = behind if len(behind) <= 5 else [*behind[:4], "...", behind[-1]]
    raise CatalogBehindDiscsError(
        f"The catalog at {db_path} is older than discs burned from it: the "
        f"burn receipts in {receipts_dir} name {', '.join(shown)}, numbered "
        f"above every label the catalog knows (its highest number is "
        f"{top}). It was probably copied back from a backup made before "
        "those discs were burned. A stage now would give new volumes "
        "numbers already burned. Nothing was staged.",
        recovery_hint=(
            "That backup is out of date: the newest disc carries a newer "
            "copy of the catalog. Rebuild the catalog from the disc with "
            "the highest number instead, as 'The master catalog is lost' "
            "in docs/guides/occasional-tasks.md says: move "
            f"{db_path} and every file beside it whose name starts with "
            f"{db_path.name} into another folder, run 'lcsas catalog "
            f"rebuild <newest disc folder> --output {db_path}', then "
            "follow steps 2 to 4 there."
        ),
    )
