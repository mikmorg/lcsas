"""``lcsas estate card``.

The card text itself is in :mod:`lcsas.cli.main`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from lcsas.cli.common import (
    _load_config_opt,
    _log_no_config,
    _open_catalog,
    _resolve_db_path,
    _typed_globals,
)
from lcsas.log import get_logger

if TYPE_CHECKING:
    from lcsas.config.settings import LCSASConfig
    from lcsas.config.table_join import Reads

logger = get_logger()


def cmd_estate_card(args: argparse.Namespace) -> int:
    """Generate the whole-archive estate card (UX-09).

    Reads survivability fields from the config and, when a catalog is
    reachable, the burned-disc count.  Never fails on a missing/old
    catalog — the disc inventory degrades to a fill-in blank.
    """
    from datetime import date

    config = _load_config_opt(args)
    if config is None:
        _log_no_config("estate card")
        return 1
    # #960, #1009: the card prints the same owner text the discs carry.
    from lcsas.config.owner_text import PrintedOn, require_owner_text
    require_owner_text(
        config, PrintedOn.ESTATE_CARD,
        allow_no_password_hint=getattr(args, "allow_no_password_hint", False),
    )

    disc_count: int | None = None
    recorded: dict[str, tuple[int, int]] = {}
    card_recorded: dict[str, tuple[int, int]] = {}
    retired: tuple[str, ...] = ()
    record_wins = False
    drift: list[str] = []
    # No catalog yet: no table is joined to anything, and the card names
    # the tables of lcsas.toml, as it always did.
    sets_config = status_config = config
    db_path = _resolve_db_path(args, config)
    if db_path.exists():
        # #684: ensure_schema may migrate the catalog, so it runs under
        # the catalog lock like every other writer.
        with _open_catalog(args, db_path=db_path) as conn:
            disc_count, recorded, retired = card_catalog_facts(conn, config)
            # #1160 decision 7 (#1212): the card shows the split the
            # catalog records, and says where lcsas.toml disagrees.
            from lcsas.db.key_escrow import can_record_splits
            record_wins = can_record_splits(conn)
            drift = (split_drift(conn, config, _typed_globals(args))
                     if record_wins else [])
            # The stage's join depth, so the card lists what the discs do;
            # and the join 'status' makes, to compare with (#427).
            from lcsas.config.table_join import Reads, TableJoin
            sets_config = card_sets_config(conn, config, reads=Reads.PATHS)
            status_config = card_sets_config(conn, config, reads=Reads.NONE)
            # The records by the card's own join (#1212): with the record
            # winning, a table the PATHS join places and the NONE join
            # does not (a symlink of the mirror path, before the first
            # scan) must still find its repository's record.
            from lcsas.db.key_escrow import recorded_splits_by_name
            card_recorded = recorded_splits_by_name(
                conn, TableJoin.of(conn, config, reads=Reads.PATHS))

    card = _render_card(sets_config, disc_count=disc_count,
                        recorded=card_recorded, retired=retired,
                        card_date=date.today().isoformat(),
                        record_wins=record_wins)

    if args.output is not None:
        args.output.write_text(card, encoding="utf-8")
        print(f"Wrote estate card to {args.output}")
        print(
            "  Store this sheet WITH the discs; store the password "
            "SOMEWHERE ELSE.",
            file=sys.stderr,
        )
    else:
        print(card, end="")
    if db_path.exists():
        # #1044: what 'lcsas status' compares with, to say when the
        # printed card is out of date.
        _record_card_printed(
            db_path, date.today().isoformat(),
            _fingerprint(sets_config, card_recorded, retired, record_wins),
            _fingerprint(status_config, recorded, retired, record_wins),
        )
    if drift:
        # On stderr: with no --output the card itself is on stdout.
        from lcsas.log import log_to_stderr
        with log_to_stderr():
            for message in drift:
                logger.warning(
                    "%s Print the estate card again once lcsas.toml and the "
                    "catalog agree.", message,
                )
    return 0


def split_drift(
    conn: sqlite3.Connection, config: LCSASConfig, commands: str,
) -> list[str]:
    """The split drift sentence of each active repository whose split in
    lcsas.toml disagrees with the catalog's record: the sentence
    ``stage`` refuses with (#1157, every active repository), which the
    estate card prints as a warning (#1160 decision 7, #1212), with
    commands the owner can run as printed (*commands*: the typed
    ``--config``/``--catalog``).  Empty when the join cannot be made:
    the card's own join has said why."""
    from lcsas.config.table_join import Reads, TableJoin
    from lcsas.db.key_escrow import detect_escrow_drift
    from lcsas.db.repos import REPO_STATUS_RETIRED

    try:
        join = TableJoin.of(conn, config, reads=Reads.PATHS)
        names = join.config_names()
        out: list[str] = []
        for repo in sorted(join.repositories, key=lambda r: r.name):
            if repo.status == REPO_STATUS_RETIRED:
                continue
            message = detect_escrow_drift(
                conn, [repo.repo_id],
                config_split=config.key_split,
                config_threshold=config.key_threshold,
                config_shares=config.key_shares,
                split_for=config.repo_split,
                config_names=names,
                commands=commands,
            )
            if message is not None:
                out.append(message)
    except (sqlite3.Error, ValueError) as e:
        logger.debug("Split drift check skipped: %s", e)
        return []
    return out


def card_sets_config(
    conn: sqlite3.Connection, config: LCSASConfig, *, reads: Reads,
) -> LCSASConfig:
    """*config* with only the repository tables of the backup sets the
    discs hold, by the config join (:meth:`TableJoin.heir_config`,
    #1184, #1185): the card lists no table that was never registered
    with 'repo add', and names a retired repository only among the
    retired sets.

    ``estate card`` joins at ``Reads.PATHS``, as ``stage`` does, so the
    card and the discs list the same sets: a table at a symlink of the
    mirror path ``repo add`` recorded (``resolve()``d) is joined only
    once paths are resolved.  ``status`` joins at ``Reads.NONE`` (#427:
    it reads no mirror); the two agree from the first ``scan`` (or
    ``stage``), which records the table's own mirror path.  Until then
    the card records both fingerprints, and ``status`` takes either as
    current (:func:`estate_card_out_of_date`)."""
    from lcsas.config.table_join import TableJoin

    return TableJoin.of(conn, config, reads=reads).heir_config(config)


def card_catalog_facts(
    conn: sqlite3.Connection, config: LCSASConfig,
) -> tuple[int | None, dict[str, tuple[int, int]], tuple[str, ...]]:
    """What the estate card reads from the catalog: the number of data
    discs the heir can hold, the splits recorded by set name, and one
    sentence per retired backup set."""
    from lcsas.constants import (
        STATUS_BURNED,
        STATUS_CONSOLIDATING,
        STATUS_DEPRECATED,
        STATUS_VERIFIED,
    )

    # #684: count the volumes the heir can hold: burned (and
    # beyond) with at least one ACTIVE disc.  Not in-progress
    # STAGING/BURNING volumes, not DESTROYED ones, and not a
    # volume whose every disc was destroyed or retired (a lost
    # volume, Q33, or one superseded by consolidation).  Copies
    # of one volume share its label, so this counts labels.
    burned = (
        STATUS_BURNED, STATUS_VERIFIED, STATUS_CONSOLIDATING,
        STATUS_DEPRECATED,
    )
    row = conn.execute(
        "SELECT COUNT(*) FROM volumes v "
        f"WHERE v.status IN ({', '.join('?' * len(burned))}) "
        "AND EXISTS (SELECT 1 FROM volume_copies c "
        "            WHERE c.volume_id = v.volume_id "
        "              AND c.status = 'ACTIVE')",
        burned,
    ).fetchone()
    # None, not 0, before the first burn: a card printed then (or
    # from staged drill discs) leaves the fill-in blank instead of
    # telling the heir there are "0 disc(s)".
    disc_count = int(row[0]) or None
    # #959: each retired backup set and the disc it starts from.
    from lcsas.db.repos import retired_backup_sets
    retired = tuple(rs.sentence(card=True)
                    for rs in retired_backup_sets(conn))
    # KEY-08 / #573: print the split actually performed, not the
    # config's K/N.
    from lcsas.config.table_join import Reads, TableJoin
    from lcsas.db.key_escrow import recorded_splits_by_name
    recorded = recorded_splits_by_name(
        conn, TableJoin.of(conn, config, reads=Reads.NONE))
    return disc_count, recorded, retired


def _render_card(
    config: LCSASConfig,
    *,
    disc_count: int | None,
    recorded: dict[str, tuple[int, int]],
    retired: tuple[str, ...],
    card_date: str,
    record_wins: bool = False,
) -> str:
    """The estate card text for *config* and the catalog facts.

    *record_wins*: a catalog that records splits is there, and the card
    shows each backup set split exactly as it records (#1160 decision 7,
    #1212); without one, the config's split."""
    # The card text is frozen in main.py; imported here, not at the top,
    # because main.py imports this module.
    from lcsas.cli.main import _estate_card_text
    from lcsas.config.owner_text import OwnerText
    from lcsas.staging.metadata import split_view

    view = split_view(config, recorded=recorded, record_wins=record_wins)
    uniform = view.uniform if view is not None else None
    mixed = view is not None and uniform is None
    owner_text = OwnerText.of(config)
    return _estate_card_text(
        owner=owner_text.archive_owner,
        description=owner_text.archive_description,
        technical_contact=owner_text.technical_contact,
        repositories=sorted(config.repositories),
        key_storage_hints=owner_text.password_hints,
        key_split=uniform is not None,
        key_threshold=uniform[0] if uniform else config.key_threshold,
        key_shares=uniform[1] if uniform else config.key_shares,
        label_prefix=config.label_prefix,
        disc_count=disc_count,
        card_date=card_date,
        split_repos=view.by_repo if mixed and view is not None else None,
        unsplit_repos=view.unsplit if mixed and view is not None else (),
        retired_sets=retired,
    )


def _fingerprint(
    config: LCSASConfig,
    recorded: dict[str, tuple[int, int]],
    retired: tuple[str, ...],
    record_wins: bool = False,
) -> str:
    """A hash of the card without its date and disc count (#1044).

    It changes with what the heir reads on the card: the backup sets,
    how each password is kept, the retired sets, the owner's fields.
    Not with each burn: the disc count goes up with every disc, and the
    heir starts from the highest-numbered disc whatever the card says.
    """
    text = _render_card(config, disc_count=None, recorded=recorded,
                        retired=retired, card_date="",
                        record_wins=record_wins)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def card_record_path(db_path: Path) -> Path:
    """The file beside the catalog that records the last printed estate
    card (#1044), as ``<catalog>.lock`` sits beside it.  Not in the
    catalog: no schema change, and no disc carries it."""
    return db_path.with_name(db_path.name + ".estate-card")


def _record_card_printed(
    db_path: Path, card_date: str, fingerprint: str,
    status_fingerprint: str | None = None,
) -> None:
    """Write the record atomically.  A failure only warns: the card was
    printed, and 'status' then reminds once too often.

    *status_fingerprint*, the card's fingerprint by the join 'status'
    makes (``Reads.NONE``), is recorded only when it differs from
    *fingerprint* (``Reads.PATHS``): a table at a symlink of its catalog
    mirror path, before the first scan."""
    path = card_record_path(db_path)
    tmp = path.with_name(path.name + ".tmp")
    record = {"printed": card_date, "fingerprint": fingerprint}
    if status_fingerprint is not None and status_fingerprint != fingerprint:
        record["status_fingerprint"] = status_fingerprint
    try:
        tmp.write_text(json.dumps(record) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError as e:
        logger.warning(
            "Could not record that the estate card was printed (%s): "
            "'lcsas status' will still remind you to print it.", e,
        )


def estate_card_out_of_date(
    conn: sqlite3.Connection, config: LCSASConfig, db_path: Path,
) -> str | None:
    """The status line when the printed estate card is out of date, or
    None (#1044, the reminder of #1032 Q7/Q11 at a later 'status').

    Out of date: the card printed last (recorded beside the catalog by
    'estate card') no longer matches what it would print now.  With no
    record, it reminds only once a disc is burned (a card printed before
    the first burn, or by an LCSAS that kept no record, counts as none).
    """
    from lcsas.config.table_join import Reads
    from lcsas.db.key_escrow import can_record_splits

    try:
        disc_count, recorded, retired = card_catalog_facts(conn, config)
        now = _fingerprint(card_sets_config(conn, config, reads=Reads.NONE),
                           recorded, retired, can_record_splits(conn))
    except (sqlite3.Error, ValueError) as e:
        logger.debug("Estate card check skipped: %s", e)
        return None
    try:
        record = json.loads(card_record_path(db_path).read_text(encoding="utf-8"))
        printed, before = str(record["printed"]), str(record["fingerprint"])
        # The same card by the join 'status' makes, when it differed.
        before_status = str(record.get("status_fingerprint", before))
    except (OSError, ValueError, KeyError, TypeError):
        if disc_count is None:
            return None
        return ("No printed estate card is on record for this catalog: the "
                "heir starts from it.")
    if now in (before, before_status):
        return None
    return (f"The estate card printed on {printed} is out of date: a backup "
            "set, a password split, a retired set or the archive details in "
            "lcsas.toml changed since.")
