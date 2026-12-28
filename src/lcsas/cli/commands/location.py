"""``lcsas location``."""

from __future__ import annotations

import argparse
import sqlite3
from typing import TYPE_CHECKING, Any

from lcsas.cli.common import (
    _load_config_opt,
    _log_no_config,
    _oldest_pack_text,
    _open_catalog,
    _resolve_repo_names_to_ids,
)
from lcsas.log import get_logger
from lcsas.utils.sizes import size_text

if TYPE_CHECKING:
    from lcsas.config.settings import LCSASConfig

logger = get_logger()


def _packs_on_no_disc(conn: Any) -> int:
    """Packs on no disc at all: staged on a volume not yet burned, or on
    no volume in service (``status``'s staged and unarchived buckets)."""
    from lcsas.db.queries import get_archive_status_summary

    summary = get_archive_status_summary(conn)
    return int(summary["staged"] or 0) + int(summary["unarchived"] or 0)


def _log_packs_on_no_disc(conn: Any, indent: str = "") -> None:
    """#968: "all current" and "Packs missing: 0" compare a location with
    the burned packs only; say what is on no disc at all."""
    n = _packs_on_no_disc(conn)
    if n:
        logger.info(
            f"{indent}{n} pack(s) are on no disc at all, at any location "
            "('lcsas status' shows them)."
        )


def cmd_location(args: argparse.Namespace) -> int:
    """Handle location subcommands."""
    from lcsas.utils.labels import sanitize_name

    config = _load_config_opt(args)
    # #1096: list, status, discs and copies only read.  They run with
    # --catalog and no config, and take neither the catalog lock nor a
    # migration.
    reads = args.location_command in ("list", "status", "discs", "copies")
    if config is None and not (reads and getattr(args, "db", None)):
        _log_no_config("location")
        return 1

    with _open_catalog(args, config, mode="read" if reads else "write") as conn:
        if args.location_command == "list":
            from lcsas.db.locations import list_locations
            from lcsas.db.pack_copies import (
                copies_histogram,
                copies_text,
                packs_only_on_failed,
            )
            from lcsas.db.queries import (
                get_location_summary,
                retired_packs_missing,
            )

            locations = list_locations(conn)
            if not locations:
                logger.info("No locations registered.")
                return 0

            summaries = get_location_summary(conn)
            summary_map = {s["location"]: s for s in summaries}
            # #1318: a retired set's missing packs are counted apart: no
            # stage burns them again, so they are not "behind".
            gaps = retired_packs_missing(conn)
            retired_missing: dict[str, int] = {}
            for gap in gaps:
                retired_missing[gap.location] = (
                    retired_missing.get(gap.location, 0) + gap.missing)

            on_no_disc = _packs_on_no_disc(conn)
            for loc in locations:
                s = summary_map.get(loc.name, {"volumes": 0, "packs": 0, "missing": 0})
                apart = retired_missing.get(loc.name, 0)
                behind = s["missing"] - apart
                if behind:
                    status = f"{behind} packs behind"
                elif on_no_disc:
                    status = "holds every burned pack"
                else:
                    status = "all current"
                if apart and s["packs"]:
                    status += f", lacks {apart} of a retired set"
                logger.info(
                    "  %-20s %d volumes, %d packs, %s",
                    loc.name, s["volumes"], s["packs"], status,
                )
                # #1322: how many discs there hold each pack.
                if s["packs"]:
                    logger.info("  %-20s copies: %s", "", copies_text(
                        copies_histogram(conn, loc.name)))
                    bad = packs_only_on_failed(conn, loc.name)
                    if bad:
                        logger.info(
                            "  %-20s %d pack(s) only on discs whose last "
                            "check failed", "", bad)
            _log_retired_absent(conn)
            for gap in gaps:
                # A location with no disc of the set at all has the line
                # above (#1020); one with no disc of anything, none.
                if gap.held:
                    logger.info(
                        "%s A stage never burns a retired repository "
                        "again.", gap.sentence())
            _log_packs_on_no_disc(conn)

        elif args.location_command == "add":
            from lcsas.db.locations import create_location, get_location
            name = sanitize_name(args.name, "location name")
            # #968: init registers the config's default location, so the
            # documented "location add <it>" may find it there already.
            try:
                get_location(conn, name)
            except ValueError:
                create_location(conn, name, args.description)
                logger.info(f"Added location: {name}")
            else:
                logger.info(f"Location {name} is already registered.")

        elif args.location_command == "status":
            from lcsas.db.locations import get_location
            from lcsas.db.queries import get_packs_at_location, get_packs_missing_at_location

            # An unknown name used to print "0 archived / 0 missing", which
            # reads as "a location that holds nothing" (#491).
            try:
                get_location(conn, args.name)
            except ValueError as exc:
                logger.error(f"{exc}. See `lcsas location list`.")
                return 1

            at_loc = get_packs_at_location(conn, args.name)
            missing = get_packs_missing_at_location(conn, args.name)

            logger.info(f"Location: {args.name}")
            logger.info(f"  Packs archived here: {len(at_loc)}")
            logger.info(f"  Packs missing: {len(missing)}")
            if missing:
                from lcsas.db.repos import list_repos

                # Group by repository, named as the owner knows it (#968).
                names = {r.repo_id: r.name for r in list_repos(conn)}
                by_repo: dict[str, list[Any]] = {}
                for p in missing:
                    repo = names.get(p.repo_id, p.repo_id or "unknown")
                    by_repo.setdefault(repo, []).append(p)
                for repo, packs in sorted(by_repo.items()):
                    total_size = sum(p.size_bytes for p in packs)
                    # #1299: how far this location lags for that set.
                    oldest = _oldest_pack_text(packs)
                    logger.info(
                        f"    {repo}: {len(packs)} packs "
                        f"({size_text(total_size)})"
                        + (f", the oldest {oldest}" if oldest else ""))
            _log_packs_on_no_disc(conn, "  ")

        elif args.location_command == "discs":
            return _log_discs_at(conn, args.name)

        elif args.location_command == "copies":
            return _log_copies_at(conn, config, args)

        elif args.location_command == "rename":
            from lcsas.db.locations import rename_location
            new_name = sanitize_name(args.new_name, "location name")
            try:
                moved = rename_location(conn, args.old_name, new_name)
            except ValueError as exc:
                logger.error(str(exc))
                return 1
            logger.info(
                f"Renamed location {args.old_name} → {new_name} "
                f"({moved} disc, event and volume record(s) updated)."
            )
            _log_config_names(args, args.old_name, new_name)

        elif args.location_command == "remove":
            from lcsas.db.locations import delete_location
            try:
                delete_location(conn, args.name)
            except ValueError as exc:
                logger.error(str(exc))
                return 1
            logger.info(f"Removed location: {args.name}")

        elif args.location_command == "move":
            return _move(conn, args)

        elif args.location_command == "merge":
            return _merge(conn, args)

        else:
            logger.error(
                "Usage: lcsas location "
                "{list|add|status|discs|copies|rename|remove|move|merge}"
            )
            return 1
    return 0


def _move(conn: Any, args: argparse.Namespace) -> int:
    """``lcsas location move LABEL --from A --to B [--disc-number N]``:
    a disc in service moves.  Other discs of the volume may already be
    at B (schema v11, #969).  ``LCSAS_META`` moves a meta disc."""
    from lcsas.db.meta_discs import (
        META_LABEL,
        list_meta_discs,
        move_meta_disc,
        select_meta_disc,
    )
    from lcsas.db.volume_copies import discs_of_volume_at, move_volume_copy
    from lcsas.db.volumes import get_volume_by_label

    number = getattr(args, "disc_number", None)
    from_location = args.from_location
    try:
        if args.volume_label == META_LABEL:
            if from_location is None:
                from_location = _one_place(
                    sorted({m.location for m in list_meta_discs(conn)
                            if m.status == "ACTIVE"}), META_LABEL)
                if from_location is None:
                    return 1
            meta = select_meta_disc(
                conn, from_location, number, prefer=(("ACTIVE",),),
                none_message=(f"No meta disc in service at "
                              f"'{from_location}'"))
            move_meta_disc(conn, meta, args.to_location)
            moved = meta.id
            others = any(m.id != meta.id
                         and m.location in (from_location, args.to_location)
                         for m in list_meta_discs(conn))
        else:
            vol = get_volume_by_label(conn, args.volume_label)
            if vol is None:
                logger.error(f"Volume '{args.volume_label}' not found.")
                return 1
            if from_location is None:
                from_location = _only_disc_location(
                    conn, vol.volume_id, args.volume_label)
                if from_location is None:
                    return 1
            moved = move_volume_copy(
                conn, vol.volume_id, from_location, args.to_location,
                disc_number=number,
            ).id
            others = any(d.id != moved
                         for loc in (from_location, args.to_location)
                         for d in discs_of_volume_at(conn, vol.volume_id, loc))
    except ValueError as exc:
        logger.error(f"{str(exc).rstrip('.')}. Nothing was recorded.")
        return 1
    # The disc number only where another disc of the volume is recorded
    # at either place (schema v11): there the label and places alone do
    # not say which disc moved.
    which = f" (disc number {moved})" if others else ""
    logger.info(f"Moved {args.volume_label}{which}: "
                f"{from_location} → {args.to_location}")
    return 0


def _merge(conn: Any, args: argparse.Namespace) -> int:
    """``lcsas location merge FROM INTO [--yes]`` (#1009): every disc
    at FROM is recorded at INTO, which already exists, with the history;
    FROM goes.  Asks first unless ``--yes``: it cannot be undone by a
    rename, since the discs of both places are then one list."""
    from lcsas.cli.common import _confirm
    from lcsas.db.locations import get_location, merge_location
    from lcsas.db.meta_discs import list_meta_discs
    from lcsas.db.volume_copies import discs_at_location

    src, into = args.from_name, args.into_name
    try:
        get_location(conn, src)
        get_location(conn, into)
    except ValueError as exc:
        logger.error(f"{exc}. See `lcsas location list`. Nothing was "
                     "recorded.")
        return 1
    if src == into:
        logger.error("A location cannot be merged into itself.")
        return 1
    discs = discs_at_location(conn, src)
    metas = list_meta_discs(conn, location=src)
    # Discs still kept at both places: a destroyed or lost record is not.
    both = sorted({lbl for lbl, d in discs if d.status != "DESTROYED"}
                  & {lbl for lbl, d in discs_at_location(conn, into)
                     if d.status != "DESTROYED"})
    if not getattr(args, "yes", False):
        logger.warning(
            f"This records the {len(discs)} disc record(s) and "
            f"{len(metas)} meta disc record(s) at {src}, with their history, "
            f"at {into}, and removes {src}. Do it only if the discs kept at "
            f"{src} are now kept at {into}."
        )
        if both:
            logger.warning(
                f"{into} already holds discs of {len(both)} of the same "
                f"volume(s) ({', '.join(both[:5])}"
                f"{', ...' if len(both) > 5 else ''}): each disc keeps its "
                f"own disc number there."
            )
        try:
            if not _confirm(f"Type 'yes' to merge {src} into {into}, or "
                            "anything else to cancel: "):
                logger.info("Canceled: nothing was recorded.")
                return 0
        except (EOFError, OSError):
            logger.error(
                "No terminal available for confirmation (redirected input). "
                "Nothing was recorded. Run it from a terminal, or add --yes."
            )
            return 1
    try:
        moved = merge_location(conn, src, into)
    except ValueError as exc:
        logger.error(f"{str(exc).rstrip('.')}. Nothing was recorded.")
        return 1
    logger.info(f"Merged location {src} into {into} ({moved} disc, event "
                f"and volume record(s) updated). {src} is removed.")
    _log_config_names(args, src, into)
    return 0


def _log_config_names(args: argparse.Namespace, old: str, new: str) -> None:
    """#968: the config names locations too, and the catalog cannot
    change it: say which lines to change."""
    config = _load_config_opt(args)
    if config is None:
        return
    stale = []
    if config.default_location == old:
        stale.append(f'[defaults] location = "{new}"')
    for cname, coll in sorted(config.collections.items()):
        if coll.location == old:
            stale.append(f'[collections.{cname}] location = "{new}"')
    if stale:
        logger.warning(f"The config still names {old}. Change it in "
                       f"{args.config}:")
        for line in stale:
            logger.warning(f"  {line}")


def _only_disc_location(conn: Any, volume_id: int, label: str) -> str | None:
    """``location move`` without ``--from`` (#1009): the one location
    that holds the volume's discs in service (schema v11: maybe two discs
    there; ``--disc-number`` then says which).  None, logged, when none is
    in service (there is nothing to move) or they are at several places
    (``--from`` says which)."""
    from lcsas.db.volume_copies import get_copies_for_volume

    held = sorted({d.location for d in get_copies_for_volume(conn, volume_id)})
    return _one_place(held, label)


def _one_place(held: list[str], label: str) -> str | None:
    if len(held) == 1:
        return held[0]
    if not held:
        logger.error(f"{label} has no disc in service, so there is no disc "
                     "to move. Nothing was changed.")
    else:
        logger.error(f"{label} has discs in service at {', '.join(held)}. "
                     "Name the one that moved with --from. Nothing was "
                     "changed.")
    return None


def _log_retired_absent(conn: Any) -> None:
    """#1020: a location that keeps discs but none of a retired
    repository gets none by any stage.  The counts above are unchanged;
    this says why such a location stays behind."""
    from lcsas.db.repos import retired_backup_sets

    for rs in retired_backup_sets(conn):
        held = sorted({loc for _label, locs in rs.starts for loc in locs})
        there = (", ".join(held[:-1]) + " and " + held[-1]
                 if len(held) > 1 else "".join(held))
        for loc in rs.absent:
            logger.info(
                "Retired repository '%s' has no disc at %s; its discs are "
                "at %s. A stage never burns a retired repository again.",
                rs.name, loc, there,
            )


def _log_discs_at(conn: Any, name: str) -> int:
    """``lcsas location discs NAME`` (#1097): the discs kept at one
    location, in service or deprecated (a deprecated disc is still
    there), with when each was burned and last read back and its media
    batch.  Destroyed and lost discs are no longer there: only counted."""
    from lcsas.db.locations import get_location
    from lcsas.db.volume_copies import disc_status_word, discs_at_location

    try:
        get_location(conn, name)
    except ValueError as exc:
        logger.error(f"{exc}. See `lcsas location list`.")
        return 1
    from lcsas.db.meta_discs import (
        META_LABEL,
        list_meta_discs,
        meta_disc_status_word,
    )

    discs = discs_at_location(conn, name)
    kept = [(lbl, d) for lbl, d in discs if d.status in ("ACTIVE", "DEPRECATED")]
    metas = list_meta_discs(conn, location=name)
    kept_metas = [m for m in metas if m.status in ("ACTIVE", "DEPRECATED")]
    gone = len(discs) - len(kept) + len(metas) - len(kept_metas)
    if not kept and not kept_metas:
        logger.info(f"No disc is kept at {name}.")
    else:
        in_service = (sum(1 for _lbl, d in kept if d.status == "ACTIVE")
                      + sum(1 for m in kept_metas if m.status == "ACTIVE"))
        deprecated = len(kept) + len(kept_metas) - in_service
        logger.info(f"Discs kept at {name}: {in_service} in service, "
                    f"{deprecated} deprecated")
        # #969: the disc number tells two discs of one volume apart.
        logger.info(f"  {'LABEL':<25} {'DISC':>5}  {'STATUS':<11} "
                    f"{'BURNED':<10}  {'LAST READ':<10}  MEDIA BATCH")
        for label, d in kept:
            word = disc_status_word(conn, d)
            logger.info(
                f"  {label:<25} {d.number:>5}  {word:<11} "
                f"{(d.burn_date or '')[:10]:<10}  "
                f"{(d.last_verified_at or 'never')[:10]:<10}  "
                f"{d.media_serial or '-'}"
            )
        for m in kept_metas:
            # A meta disc is not read back by verify, and has no batch.
            logger.info(
                f"  {META_LABEL:<25} {m.id:>5}  "
                f"{meta_disc_status_word(m):<11} {m.burn_date[:10]:<10}  "
                f"{'-':<10}  -"
            )
    if gone:
        logger.info(f"  {gone} more disc record(s) at {name} are destroyed "
                    "or lost, so not kept there.")
    return 0


def _log_copies_at(
    conn: sqlite3.Connection, config: LCSASConfig | None,
    args: argparse.Namespace,
) -> int:
    """``lcsas location copies NAME`` (#1322): how many discs in service
    at one location hold each pack, for each repository the fewest copies
    any pack of its newest backup has there, and with ``--packs`` every
    pack with the labels of its discs, the fewest copies first."""
    from lcsas.db.locations import get_location
    from lcsas.db.pack_copies import pack_discs
    from lcsas.db.repos import list_repos

    name = args.name
    try:
        get_location(conn, name)
    except ValueError as exc:
        logger.error(f"{exc}. See `lcsas location list`.")
        return 1
    if args.max is not None and args.max < 1:
        logger.error(f"--max must be 1 or more, not {args.max}")
        return 1
    try:
        repo_ids = _resolve_repo_names_to_ids(
            conn, [args.repo] if args.repo else None, config)
    except ValueError as exc:
        logger.error(str(exc))
        return 1

    held = pack_discs(conn, name, repo_ids)
    of_set = f" of repository '{args.repo}'" if args.repo else ""
    if not held:
        logger.info(f"No disc in service at {name} holds a pack{of_set}.")
        return 0
    shown = [d for d in held if args.max is None or d.copies <= args.max]
    logger.info(f"Packs{of_set} at {name}, by the number of discs in service "
                f"there that hold each:")
    totals: dict[int, tuple[int, int]] = {}
    for d in shown:
        packs, size = totals.get(d.copies, (0, 0))
        totals[d.copies] = (packs + 1, size + d.pack.size_bytes)
    for copies, (packs, size) in sorted(totals.items()):
        logger.info(f"  on {copies} disc(s): {packs} pack(s), "
                    f"{size_text(size)}")
    if not shown:
        logger.info(f"  None is on {args.max} disc(s) or fewer.")
    # Of every pack held, whatever --max shows.
    bad = [d for d in held if d.only_on_failed]
    if bad:
        on = sorted({label for d in bad for label, _n, _bad in d.volumes})
        logger.info(f"  {len(bad)} pack(s) only on discs whose last check "
                    f"failed: {', '.join(on)}")

    names = {r.repo_id: r.name for r in list_repos(conn)}
    copies_of: dict[str, dict[str, int]] = {}
    for d in held:
        copies_of.setdefault(d.pack.repo_id, {})[d.pack.sha256] = d.copies
    logger.info(f"The newest backup of each repository, at {name}:")
    for repo_id in sorted(copies_of, key=lambda r: names.get(r, r)):
        logger.info("  %s: %s", names.get(repo_id, repo_id),
                    _newest_backup_copies(conn, config, repo_id, name,
                                          copies_of[repo_id]))

    if args.packs and shown:
        logger.info(f"  {'PACK':<12} {'REPOSITORY':<20} {'SIZE':>10} "
                    f"{'COPIES':>6}  DISCS")
        for d in shown:
            logger.info(
                f"  {d.pack.sha256[:12]:<12} "
                f"{names.get(d.pack.repo_id, d.pack.repo_id):<20} "
                f"{size_text(d.pack.size_bytes):>10} {d.copies:>6}  "
                f"{d.labels_text}")
    return 0


def _newest_backup_copies(
    conn: sqlite3.Connection, config: LCSASConfig | None, repo_id: str,
    location: str, copies: dict[str, int],
) -> str:
    """The fewest discs at *location* that any pack of *repo_id*'s newest
    backup is on; *copies* maps the pack IDs held there to their number.

    Which packs a snapshot needs is in the mirror, behind the password:
    the walk of ``volume impact --snapshots`` (#948).  Without them it
    says that it cannot tell, and what is missing.
    """
    from lcsas.packs.snapshot_coverage import SnapshotPacksError, snapshot_packs

    if config is None:
        return ("cannot tell how many copies its packs have: that needs "
                "the mirror and the password file (pass --config).")
    from lcsas.config.table_join import Reads, TableJoin

    table = TableJoin.of(conn, config, reads=Reads.KEY_FILES).table(repo_id)
    if table is None or table.password_file is None:
        return ("cannot tell how many copies its packs have: the config "
                "has no password_file for it.")
    if not table.mirror_path.is_dir():
        return (f"cannot tell how many copies its packs have: its mirror "
                f"{table.mirror_path} is not there.")
    try:
        walked = snapshot_packs(table.mirror_path, table.password_file)
    except SnapshotPacksError as exc:
        return f"cannot tell how many copies its packs have: {exc}"
    if not walked:
        return "its mirror has no snapshot."
    newest = walked[-1]
    which = f"{newest.snapshot_id[:8]}, {newest.time[:16]}"
    if newest.unreadable:
        return (f"cannot tell how many copies the packs of its newest "
                f"backup ({which}) have: part of that backup cannot be "
                f"read in the mirror.")
    absent = sum(1 for sha in newest.packs if sha not in copies)
    if absent:
        return (f"{absent} of the {len(newest.packs)} pack(s) of its newest "
                f"backup ({which}) are on no disc there.")
    if not newest.packs:
        return f"its newest backup ({which}) needs no pack."
    fewest = min(copies[sha] for sha in newest.packs)
    return (f"every pack of its newest backup ({which}) is on at least "
            f"{fewest} disc(s) there.")
