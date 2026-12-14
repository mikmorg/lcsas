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

import os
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
    """The catalog is older than a disc burned from it (#1180): a burn
    receipt beside it names a label number above every number it knows
    (a stage would issue that number again), or a disc whose volume the
    catalog still has waiting, with no disc recorded."""


def _shown(labels: list[str]) -> str:
    shown = labels if len(labels) <= 5 else [*labels[:4], "...", labels[-1]]
    return ", ".join(shown)


def receipts_ahead_of_catalog(
    conn: sqlite3.Connection, receipts_dir: Path,
) -> tuple[list[str], list[str]]:
    """What the burn receipts in *receipts_dir* know that the catalog of
    *conn* does not (#1180), each list of labels lowest number first:

    - labels numbered above every label number the catalog knows.  The
      mark is raised when a volume is staged, before any disc of it is
      burned, so a receipt of a disc burned from this catalog is never
      numbered above it.  One that is shows the catalog went back: it was
      copied back from a backup taken before that volume was staged.
    - labels of a disc that was burned and read back good, whose volume
      the catalog still has waiting to be burned (``STAGING`` or
      ``BURNING``) with no disc recorded at all.  A burn records the disc
      before it writes the receipt, so this shows a backup taken between
      the volume's stage and its burn.  A failed read-back (the volume
      waits again for a new disc) is not counted.

    A receipt file that cannot be read is passed over.
    """
    from lcsas.burn.receipt import InvalidReceiptError, read_receipt

    top = next_label_seq(conn, "") - 1
    above: set[str] = set()
    unrecorded: set[str] = set()
    for path in sorted(receipts_dir.glob("*.json")):
        try:
            receipt = read_receipt(path)
        except InvalidReceiptError:
            continue
        label = receipt.volume_label
        seq = label_seq(label)
        if seq is not None and seq > top:
            above.add(label)
        elif receipt.verify_passed is True and conn.execute(
            "SELECT 1 FROM volumes v WHERE v.label = ? "
            "AND v.status IN ('STAGING', 'BURNING') AND NOT EXISTS ("
            "SELECT 1 FROM volume_copies c WHERE c.volume_id = v.volume_id)",
            (label,),
        ).fetchone() is not None:
            unrecorded.add(label)

    def order(labels: set[str]) -> list[str]:
        return sorted(labels, key=lambda lb: (label_seq(lb) or 0, lb))

    return order(above), order(unrecorded)


def refuse_catalog_behind_receipts(
    conn: sqlite3.Connection, receipts_dir: Path,
) -> None:
    """Raise :class:`CatalogBehindDiscsError` when the burn receipts in
    *receipts_dir* (beside the catalog, where ``lcsas burn`` keeps them)
    show the catalog is older than discs burned from it
    (:func:`receipts_ahead_of_catalog`, #1180).

    ``stage`` calls it before it numbers a volume: a catalog copied back
    from a backup would give new volumes numbers already burned, so the
    heir's "the highest number is the newest disc" would point at an
    older disc; and it would not know discs burned after the backup.  A
    receipt carries no mark of its archive, so the refusal also says what
    to do when the receipts are another archive's.
    """
    from lcsas.db.backup import catalog_file

    above, unrecorded = receipts_ahead_of_catalog(conn, receipts_dir)
    if not above and not unrecorded:
        return
    db_path = catalog_file(conn) or receipts_dir.parent / "catalog.db"
    name = db_path.name
    foreign = (
        f"Only if those receipts are not from this archive (another "
        f"archive's catalog kept in {db_path.parent}), move them out of "
        f"{receipts_dir} instead; never move them when this catalog was "
        "copied back from a backup."
    )
    if above:
        top = next_label_seq(conn, "") - 1
        raise CatalogBehindDiscsError(
            f"The catalog at {db_path} is older than discs burned from it: "
            f"the burn receipts in {receipts_dir} name {_shown(above)}, "
            "numbered above every label the catalog knows (its highest "
            f"number is {top}). It was probably copied back from a backup "
            "made before those volumes were staged. A stage now would give "
            "new volumes numbers already burned. Nothing was staged.",
            recovery_hint=(
                "That backup is out of date: the newest disc carries a newer "
                "copy of the catalog. Rebuild the catalog from the disc with "
                "the highest number instead, as 'The master catalog is lost' "
                f"in docs/guides/occasional-tasks.md says: move {name}, "
                f"{name}-wal and {name}-shm out of {db_path.parent} into "
                "another folder, run 'lcsas catalog rebuild <newest disc "
                f"folder> --output {db_path}', then follow steps 2 to 4 "
                f"there. {foreign}"
            ),
        )
    raise CatalogBehindDiscsError(
        f"The catalog at {db_path} does not know that discs of "
        f"{_shown(unrecorded)} were burned: their burn receipts in "
        f"{receipts_dir} say so, but the catalog still has those volumes "
        "waiting to be burned, with no disc recorded. It was probably "
        "copied back from a backup made between their stage and their "
        "burn. Nothing was staged.",
        recovery_hint=(
            "Record those discs from their receipts: 'lcsas catalog "
            f"import-receipts {receipts_dir}{os.sep}*.json' (a receipt "
            "already recorded is skipped), then run the stage again. "
            f"{foreign}"
        ),
    )
