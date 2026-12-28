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
from dataclasses import dataclass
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
    from lcsas.db.password_state import PasswordStates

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
    locations: tuple[DiscLocation, ...] = ()
    # No catalog: the config's split (password_states(None, config)).
    states: PasswordStates | None = None
    card_states: PasswordStates | None = None
    retired: tuple[str, ...] = ()
    drift: list[str] = []
    # No catalog yet: no table is joined to anything, and the card names
    # the tables of lcsas.toml, as it always did.
    sets_config = status_config = config
    db_path = _resolve_db_path(args, config)
    if db_path.exists():
        # #684: ensure_schema may migrate the catalog, so it runs under
        # the catalog lock like every other writer.
        with _open_catalog(args, db_path=db_path) as conn:
            disc_count, states, retired = card_catalog_facts(conn, config)
            locations = card_disc_locations(conn)
            # #1160 decision 7 (#1212), fork 1: the card shows the split
            # the catalog records (each set's stated split), and says
            # where lcsas.toml disagrees.
            from lcsas.db.password_state import (
                can_record_splits,
                password_states,
            )
            drift = (split_drift(conn, config, _typed_globals(args))
                     if can_record_splits(conn) else [])
            # The stage's join depth, so the card lists what the discs do;
            # and the join 'status' makes, to compare with (#427).
            from lcsas.config.table_join import Reads, TableJoin
            sets_config = card_sets_config(conn, config, reads=Reads.PATHS)
            status_config = card_sets_config(conn, config, reads=Reads.NONE)
            # The states by the card's own join (#1212): with the record
            # winning, a table the PATHS join places and the NONE join
            # does not (a symlink of the mirror path, before the first
            # scan) must still find its repository's record.
            card_states = password_states(
                conn, config, TableJoin.of(conn, config, reads=Reads.PATHS),
            )

    card = _render_card(sets_config, states=card_states,
                        disc_count=disc_count, retired=retired,
                        card_date=date.today().isoformat(),
                        locations=locations)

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
    if args.output is None and sys.stdout.isatty():
        # #1220: looked at on the screen, not printed.
        print("\nThis card was not recorded as printed. To print it, write "
              "it to a file with --output FILE.", file=sys.stderr)
    elif db_path.exists():
        # #1044: what 'lcsas status' compares with, to say when the
        # printed card is out of date.
        _record_card_printed(
            db_path, date.today().isoformat(),
            _fingerprint(sets_config, card_states, retired, locations),
            _fingerprint(status_config, states, retired, locations),
            output=args.output,
        )
    if drift:
        # On stderr: with no --output the card itself is on stdout.
        from lcsas.log import log_to_stderr
        with log_to_stderr():
            for message in drift:
                # #1160 fork 1: a WARNING line, as 'status' and the
                # meta build give it.
                logger.warning(
                    "WARNING: %s Print the estate card again once "
                    "lcsas.toml and the catalog agree.", message,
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
    from lcsas.db.password_state import password_states

    try:
        join = TableJoin.of(conn, config, reads=Reads.PATHS)
        drifts = password_states(conn, config, join).drifts()
    except (sqlite3.Error, ValueError) as e:
        logger.debug("Split drift check skipped: %s", e)
        return []
    return [drift.message(commands) for drift in drifts]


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


@dataclass(frozen=True)
class DiscLocation:
    """One line of the estate card's WHERE THE DISCS ARE block (#1294):
    a location that keeps an in-service data disc."""

    name: str
    #: In-service data discs kept there; None on the card's fingerprint,
    #: which every burn must not change (#1044).
    discs: int | None
    #: The ``volumes.media_type`` names of those discs, sorted.
    media_types: tuple[str, ...]
    #: The location holds every archived pack (none missing there):
    #: its discs alone hold every backup set.
    complete: bool = False
    #: #1318: the only packs missing there are a retired set's, which no
    #: stage burns again: one sentence for each set, "X lacks N packs of
    #: the retired set S: restore it from Y."  Such a location is not
    #: complete, and not behind either: it restores every live set.
    lacks_retired: tuple[str, ...] = ()

    def unburned(self) -> DiscLocation:
        """This location as the fingerprint sees it: no count.  Whether
        it is complete stays: the card says which locations' discs are
        enough on their own and names each location whose discs are not
        (#1313), so a location that turns complete, or falls behind,
        dates the card."""
        return DiscLocation(self.name, None, self.media_types,
                            complete=self.complete,
                            lacks_retired=self.lacks_retired)


def card_disc_locations(
    conn: sqlite3.Connection,
) -> tuple[DiscLocation, ...]:
    """Each location that keeps an in-service data disc, by name (#1294).

    The discs counted are the ones the card's ``Data discs`` line
    counts (:func:`card_catalog_facts`): an ACTIVE disc of a burned
    volume, or of one burned and later deprecated.  A location with
    none is left out: heir text names no location that holds no disc
    (#1020).  Empty on a catalog that cannot answer."""
    from lcsas.constants import STATUS_DEPRECATED
    from lcsas.db.pack_copies import DURABLE_VOLUME_STATUSES
    from lcsas.db.queries import get_location_summary, retired_packs_missing

    burned = (*DURABLE_VOLUME_STATUSES, STATUS_DEPRECATED)
    try:
        rows = conn.execute(
            "SELECT c.location, v.media_type, COUNT(*) "
            "FROM volume_copies c "
            "JOIN volumes v ON v.volume_id = c.volume_id "
            "WHERE c.status = 'ACTIVE' "
            f"  AND v.status IN ({', '.join('?' * len(burned))}) "
            "GROUP BY c.location, v.media_type",
            burned,
        ).fetchall()
        summary = get_location_summary(conn)
        gaps = retired_packs_missing(conn)
    except sqlite3.Error as e:
        logger.debug("Disc locations for the estate card skipped: %s", e)
        return ()
    discs: dict[str, int] = {}
    media: dict[str, set[str]] = {}
    for name, media_type, count in rows:
        discs[str(name)] = discs.get(str(name), 0) + int(count)
        media.setdefault(str(name), set()).add(str(media_type))
    complete = {
        str(s["location"]) for s in summary
        if s["packs"] > 0 and s["missing"] == 0
    }
    # #1318: a location whose missing packs are all a retired set's.
    missing = {str(s["location"]): int(s["missing"]) for s in summary}
    retired_missing: dict[str, int] = {}
    for gap in gaps:
        retired_missing[gap.location] = (
            retired_missing.get(gap.location, 0) + gap.missing)
    lacks = {
        name: tuple(g.sentence(quote="") for g in gaps
                    if g.location == name)
        for name, count in retired_missing.items()
        if count and count == missing.get(name)
    }
    return tuple(
        DiscLocation(name, discs[name], tuple(sorted(media[name])),
                     complete=name in complete,
                     lacks_retired=lacks.get(name, ()))
        for name in sorted(discs)
    )


def card_catalog_facts(
    conn: sqlite3.Connection, config: LCSASConfig,
) -> tuple[int | None, PasswordStates, tuple[str, ...]]:
    """What the estate card reads from the catalog: the number of data
    discs the heir can hold, the password states by the join 'status'
    makes (``Reads.NONE``: each set's stated split), and one sentence
    per retired backup set."""
    from lcsas.constants import STATUS_DEPRECATED
    from lcsas.db.pack_copies import DURABLE_VOLUME_STATUSES

    # #684: count the volumes the heir can hold: burned (and
    # beyond) with at least one ACTIVE disc.  Not in-progress
    # STAGING/BURNING volumes, not DESTROYED ones, and not a
    # volume whose every disc was destroyed or retired (a lost
    # volume, Q33, or one superseded by consolidation).  Copies
    # of one volume share its label, so this counts labels.
    burned = (*DURABLE_VOLUME_STATUSES, STATUS_DEPRECATED)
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
    from lcsas.db.password_state import password_states
    states = password_states(
        conn, config, TableJoin.of(conn, config, reads=Reads.NONE))
    return disc_count, states, retired


def _render_card(
    config: LCSASConfig,
    *,
    states: PasswordStates | None = None,
    disc_count: int | None,
    retired: tuple[str, ...],
    card_date: str,
    locations: tuple[DiscLocation, ...] = (),
) -> str:
    """The estate card text for *config* and the catalog facts.

    *locations*: where the data discs are (#1294,
    :func:`card_disc_locations`); empty leaves the block a fill-in
    blank.

    *states*: the password states, read with the join *config* came
    from.  The card states each backup set's stated split, as the disc
    pages do (``split_view``): on a catalog that records splits, each set
    split exactly as it records (#1160 decision 7, #1212, fork 1); before
    v9, or with no catalog (None), the config's split.  Its backup sets
    are the pages' (``backup_set_names``): with tables, an active
    catalog repository with no table is named too (#1261)."""
    # The card text is frozen in main.py; imported here, not at the top,
    # because main.py imports this module.
    from lcsas.cli.main import _estate_card_text
    from lcsas.config.owner_text import OwnerText
    from lcsas.staging.metadata import backup_set_names, split_view

    view = split_view(config, states)
    uniform = view.uniform if view is not None else None
    mixed = view is not None and uniform is None
    owner_text = OwnerText.of(config)
    return _estate_card_text(
        owner=owner_text.archive_owner,
        description=owner_text.archive_description,
        technical_contact=owner_text.technical_contact,
        repositories=backup_set_names(config, states),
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
        locations=locations,
    )


def _fingerprint(
    config: LCSASConfig,
    states: PasswordStates | None,
    retired: tuple[str, ...],
    locations: tuple[DiscLocation, ...] = (),
) -> str:
    """A hash of the card without its date and disc counts (#1044).

    It changes with what the heir reads on the card: the backup sets,
    how each password is kept, the retired sets, the owner's fields,
    which locations keep discs on which media, and which of them hold
    every backup set (#1294).  Not with each burn: the disc counts go up
    with every disc.  #1313: the card names each location whose discs
    do not hold every backup, and tells the heir which discs to use
    instead, so a location that falls behind another, or catches up,
    changes the fingerprint: the printed card then says something that
    is no longer so.
    """
    text = _render_card(config, states=states, disc_count=None,
                        retired=retired, card_date="",
                        locations=tuple(loc.unburned() for loc in locations))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def card_record_path(db_path: Path) -> Path:
    """The file beside the catalog that records the last printed estate
    card (#1044), as ``<catalog>.lock`` sits beside it.  Not in the
    catalog: no schema change, and no disc carries it."""
    return db_path.with_name(db_path.name + ".estate-card")


def _recorded_output(record_path: Path) -> Path | None:
    """The ``output`` of the record at *record_path*; None when there is
    no record, or one with no path (rc17 and before wrote none)."""
    try:
        output = json.loads(record_path.read_text(encoding="utf-8"))["output"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return Path(output) if isinstance(output, str) and output else None


def printed_card_path(db_path: Path) -> Path | None:
    """The file the last estate card was written to (#1227), while its
    folder is still there; else None."""
    output = _recorded_output(card_record_path(db_path))
    try:
        return output if output is not None and output.parent.is_dir() else None
    except OSError:
        return None


def _record_card_printed(
    db_path: Path, card_date: str, fingerprint: str,
    status_fingerprint: str | None = None,
    *, output: Path | None = None,
) -> None:
    """Write the record atomically.  A failure only warns: the card was
    printed, and 'status' then reminds once too often.

    *status_fingerprint*, the card's fingerprint by the join 'status'
    makes (``Reads.NONE``), is recorded only when it differs from
    *fingerprint* (``Reads.PATHS``): a table at a symlink of its catalog
    mirror path, before the first scan.

    *output*, the file the card was written to, is recorded as a full
    path for the reminder to print again (#1227).  A card on stdout
    (None) keeps the path recorded before it.

    Up to rc16 a record could also list the locations the card called
    complete, which 'status' then kept counting as complete; #1313
    dropped that (a record that still has the key is read without it)."""
    path = card_record_path(db_path)
    tmp = path.with_name(path.name + ".tmp")
    record: dict[str, object] = {"printed": card_date,
                                 "fingerprint": fingerprint}
    if status_fingerprint is not None and status_fingerprint != fingerprint:
        record["status_fingerprint"] = status_fingerprint
    written = output.absolute() if output is not None else _recorded_output(path)
    if written is not None:
        record["output"] = str(written)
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

    #1313: which locations hold every backup set is part of what the
    card says (the locations whose discs are enough on their own, and
    each location whose discs are not, with the discs to use instead).
    So a location that falls behind another dates the card, and so does
    one that catches up; once the locations are again as the card says,
    the card is current again.  Up to rc16 a location the printed card
    called complete counted as complete still (#1294): the card then
    went on saying that either location's discs alone are enough while
    one of them was behind.
    """
    from lcsas.config.table_join import Reads

    try:
        disc_count, states, retired = card_catalog_facts(conn, config)
        sets_config = card_sets_config(conn, config, reads=Reads.NONE)
        locations = card_disc_locations(conn)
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
    now = _fingerprint(sets_config, states, retired, locations)
    if now in (before, before_status):
        return None
    return (f"The estate card printed on {printed} is out of date: a backup "
            "set, a password split, a retired set, where the discs are, "
            "which locations' discs are complete or the archive details in "
            "lcsas.toml changed since.")
