"""``lcsas location``."""

from __future__ import annotations

import argparse
from typing import Any

from lcsas.cli.common import _load_config_opt, _log_no_config, _open_catalog
from lcsas.log import get_logger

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
    # #1096: list, status and discs only read.  They run with --catalog
    # and no config, and take neither the catalog lock nor a migration.
    reads = args.location_command in ("list", "status", "discs")
    if config is None and not (reads and getattr(args, "db", None)):
        _log_no_config("location")
        return 1

    with _open_catalog(args, config, mode="read" if reads else "write") as conn:
        if args.location_command == "list":
            from lcsas.db.locations import list_locations
            from lcsas.db.queries import get_location_summary

            locations = list_locations(conn)
            if not locations:
                logger.info("No locations registered.")
                return 0

            summaries = get_location_summary(conn)
            summary_map = {s["location"]: s for s in summaries}

            on_no_disc = _packs_on_no_disc(conn)
            for loc in locations:
                s = summary_map.get(loc.name, {"volumes": 0, "packs": 0, "missing": 0})
                if s["missing"]:
                    status = f"{s['missing']} packs behind"
                elif on_no_disc:
                    status = "holds every burned pack"
                else:
                    status = "all current"
                logger.info(
                    "  %-20s %d volumes, %d packs, %s",
                    loc.name, s["volumes"], s["packs"], status,
                )
            _log_retired_absent(conn)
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
                    logger.info(f"    {repo}: {len(packs)} packs ({total_size / 1e9:.1f} GB)")
            _log_packs_on_no_disc(conn, "  ")

        elif args.location_command == "discs":
            return _log_discs_at(conn, args.name)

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
            # #968: the config names locations too, and the catalog cannot
            # change it: say which lines to change.
            stale = []
            assert config is not None  # only list and status run without
            if config.default_location == args.old_name:
                stale.append(f'[defaults] location = "{new_name}"')
            for cname, coll in sorted(config.collections.items()):
                if coll.location == args.old_name:
                    stale.append(
                        f'[collections.{cname}] location = "{new_name}"'
                    )
            if stale:
                logger.warning(
                    f"The config still names {args.old_name}. Change it "
                    f"in {args.config}:"
                )
                for line in stale:
                    logger.warning(f"  {line}")

        elif args.location_command == "remove":
            from lcsas.db.locations import delete_location
            try:
                delete_location(conn, args.name)
            except ValueError as exc:
                logger.error(str(exc))
                return 1
            logger.info(f"Removed location: {args.name}")

        elif args.location_command == "move":
            from lcsas.db.volume_copies import move_volume_copy
            from lcsas.db.volumes import get_volume_by_label

            vol = get_volume_by_label(conn, args.volume_label)
            if vol is None:
                logger.error(f"Volume '{args.volume_label}' not found.")
                return 1
            from_location = args.from_location or _only_disc_location(
                conn, vol.volume_id, args.volume_label)
            if from_location is None:
                return 1
            try:
                move_volume_copy(
                    conn, vol.volume_id, from_location, args.to_location
                )
            except ValueError as exc:
                logger.error(str(exc))
                return 1
            logger.info(f"Moved {args.volume_label}: {from_location} → {args.to_location}")

        else:
            logger.error(
                "Usage: lcsas location "
                "{list|add|status|discs|rename|remove|move}"
            )
            return 1
    return 0


def _only_disc_location(conn: Any, volume_id: int, label: str) -> str | None:
    """``location move`` without ``--from`` (#1009): the location of the
    volume's one disc in service.  None, logged, when it has none (there
    is nothing to move) or several (``--from`` says which)."""
    from lcsas.db.volume_copies import get_copies_for_volume

    held = sorted(d.location for d in get_copies_for_volume(conn, volume_id))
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
    discs = discs_at_location(conn, name)
    kept = [(lbl, d) for lbl, d in discs if d.status in ("ACTIVE", "DEPRECATED")]
    gone = len(discs) - len(kept)
    if not kept:
        logger.info(f"No disc is kept at {name}.")
    else:
        in_service = sum(1 for _lbl, d in kept if d.status == "ACTIVE")
        logger.info(f"Discs kept at {name}: {in_service} in service, "
                    f"{len(kept) - in_service} deprecated")
        logger.info(f"  {'LABEL':<25} {'STATUS':<11} {'BURNED':<10}  "
                    f"{'LAST READ':<10}  MEDIA BATCH")
        for label, d in kept:
            word = disc_status_word(conn, d.volume_id, name, d.status)
            logger.info(
                f"  {label:<25} {word:<11} {(d.burn_date or '')[:10]:<10}  "
                f"{(d.last_verified_at or 'never')[:10]:<10}  "
                f"{d.media_serial or '-'}"
            )
    if gone:
        logger.info(f"  {gone} more disc record(s) at {name} are destroyed "
                    "or lost, so not kept there.")
    return 0
