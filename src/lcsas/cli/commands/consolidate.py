"""``lcsas consolidate``."""

from __future__ import annotations

import argparse
from typing import TYPE_CHECKING, Any

from lcsas.cli.common import (
    _confirm,
    _load_config_opt,
    _log_no_config,
    _open_catalog,
    unknown_location_message,
)
from lcsas.config.restage import (
    collections_at,
    restage_command,
    sets_of,
    with_collections,
)
from lcsas.log import get_logger
from lcsas.utils.sizes import size_text

if TYPE_CHECKING:
    from lcsas.config.settings import CollectionConfig, LCSASConfig

logger = get_logger()


def _resolve_volume_refs(
    conn: Any, refs: list[int | str],
) -> list[int] | None:
    """Catalog volume IDs for *refs*: each a volume label or an ID (#581).

    Logs and returns None if any ref matches no volume.
    """
    from lcsas.db.volumes import get_volume_by_id, get_volume_by_label

    ids: list[int] = []
    for ref in refs:
        vol = None if isinstance(ref, int) else get_volume_by_label(conn, ref)
        if vol is None and str(ref).isdigit():
            try:
                vol = get_volume_by_id(conn, int(ref))
            except ValueError:
                vol = None
        if vol is None:
            logger.error(f"Volume '{ref}' not found (give a label or an ID).")
            return None
        ids.append(vol.volume_id)
    return ids


def cmd_consolidate(args: argparse.Namespace) -> int:
    """Plan and optionally execute volume consolidation."""
    from lcsas.config.media import MediaType
    from lcsas.config.settings import allow_unverified_formats
    from lcsas.consolidate.merger import VolumeMerger
    from lcsas.db.volumes import get_volume_by_id

    if args.deprecate and args.execute:
        logger.error("--deprecate and --execute are mutually exclusive.")
        return 2
    consolidate_all = getattr(args, "consolidate_all", False)
    if consolidate_all and args.volume_ids:
        logger.error("Give the labels of the volumes to consolidate, or "
                     "--all, not both.")
        return 2
    if not consolidate_all and not args.volume_ids:
        logger.error("Give the labels of the volumes to consolidate, or "
                     "--all for every VERIFIED volume.")
        return 2

    config = _load_config_opt(args)
    if config is not None:
        config = allow_unverified_formats(
            config, getattr(args, "allow_unverified_repo_format", False))
    # #1302: --collection sets the location and the media type.
    collection = None
    if getattr(args, "collection", None):
        if config is None:
            _log_no_config("consolidate --collection")
            return 1
        collection = _collection(config, args)
    where = (collection.location if collection is not None
             else getattr(args, "location", None))
    # The next steps repeat it.
    for_it = f" --collection {collection.name}" if collection else ""
    with _open_catalog(args, config) as conn:
        # #1009: the configured media type, as stage uses, not a fixed
        # MDISC100 the plan showed whatever the config said.
        target = args.target_media
        if collection is not None and collection.media_type is not None:
            target = collection.media_type.name
        if target is None:
            target = (config.default_media_type.name if config is not None
                      else "MDISC100")
        try:
            media_type = MediaType[target]
        except KeyError:
            valid = ", ".join(m.name for m in MediaType)
            logger.error(f"Unknown media type '{target}'. "
                         f"Valid types: {valid}")
            return 2

        held_repos: list[str] = []
        if collection is not None and config is not None:
            # As its stage: each of its repositories and its location
            # must be in the catalog (--deprecate stages nothing).
            from lcsas.cli.commands.stage import _collection_catalog_check

            held_repos, problems = (
                ([], []) if args.deprecate
                else _collection_catalog_check(conn, config, collection))
            if problems:
                for problem in problems:
                    logger.error("%s", problem)
                return 1
        if consolidate_all and collection is not None:
            volume_ids = _all_volume_ids_at(
                conn, collection.location, deprecate=args.deprecate)
        elif consolidate_all:
            volume_ids = _all_volume_ids(conn, deprecate=args.deprecate)
        else:
            volume_ids = _resolve_volume_refs(conn, args.volume_ids)
        if volume_ids is None:
            return 1
        args.volume_ids = volume_ids
        if (collection is not None and not args.deprecate
                and not _all_kept_at(conn, volume_ids, collection)):
            return 1

        # With a config the preview plans as --execute stages: the
        # measured disc metadata and the stage's bin-packing (#862).
        orch = None
        if config is not None:
            from lcsas.burn.orchestrator import BurnOrchestrator
            from lcsas.ecc.dvdisaster import SubprocessDVDisasterRunner
            from lcsas.iso.xorriso import SubprocessXorrisoRunner

            orch = BurnOrchestrator(
                config, conn,
                SubprocessXorrisoRunner(tmpdir=config.staging_path),
                SubprocessDVDisasterRunner(tmpdir=config.staging_path),
                allow_no_password_hint=getattr(
                    args, "allow_no_password_hint", False),
            )
        reserve = config.metadata_reserve_bytes if config else 104_857_600
        merger = VolumeMerger(
            conn, metadata_reserve_bytes=reserve,
            plan_volumes=orch.plan_volumes if orch is not None else None,
        )
        from lcsas.exceptions import LcsasError
        try:
            plan = merger.plan_consolidation(args.volume_ids, media_type)
        except (ValueError, LcsasError) as e:
            logger.error("Cannot plan the consolidation: %s", e)
            return 1

        logger.info("Consolidation Plan:")
        logger.info(f"  Source volumes: {', '.join(plan.source_labels)}")
        logger.info(f"  Active packs:  {len(plan.active_packs)}")
        logger.info(f"  Total size:    {size_text(plan.total_active_bytes)}")
        logger.info(f"  Target media:  {plan.target_media_type.name}")
        logger.info(f"  Volumes needed: {plan.volumes_needed}")
        if plan.pruned_left_behind:
            left_bytes = sum(p.size_bytes for p in plan.pruned_left_behind)
            logger.warning(
                f"  Pruned left behind: {len(plan.pruned_left_behind)} pack(s) "
                f"({left_bytes:,} bytes) on the source volume(s) are marked "
                f"pruned and will NOT migrate. If any were pruned by mistake, "
                f"run 'lcsas pack unprune <sha256>' and re-plan first:"
            )
            for p in plan.pruned_left_behind[:20]:
                logger.warning(f"    {p.sha256}")
            if len(plan.pruned_left_behind) > 20:
                logger.warning(
                    f"    … and {len(plan.pruned_left_behind) - 20} more"
                )

        # Handle --deprecate flag (separate from --execute)
        if args.deprecate:
            return _deprecate(conn, merger, args)

        # The owner and the heir know volumes by label, not catalog ID.
        # #1097: --all may be hundreds of volumes; the next steps say
        # --all again (--deprecate --all takes the CONSOLIDATING ones).
        source_labels = "--all" if consolidate_all else " ".join(
            get_volume_by_id(conn, vid).label for vid in args.volume_ids
        )
        if not args.execute:
            logger.info("")
            given = "".join(
                f" {flag} {value}" for flag, value in (
                    ("--media-type", args.target_media),
                    ("--location", getattr(args, "location", None)),
                    ("--collection", getattr(args, "collection", None)),
                ) if value
            )
            logger.info("To stage the new volumes: lcsas consolidate %s%s "
                        "--execute", source_labels, given)
            logger.info("Then burn them (lcsas burn), verify their discs, "
                        "and run: lcsas consolidate --deprecate %s%s",
                        source_labels, for_it)
            return 0

        if config is None or orch is None:
            _log_no_config("consolidate --execute")
            return 1

        # #677: only VERIFIED volumes can become CONSOLIDATING.  Refuse
        # anything else now, before the prompt, not with an invalid-
        # transition error after the owner typed "yes".
        not_ready = [get_volume_by_id(conn, vid) for vid in args.volume_ids]
        not_ready = [v for v in not_ready if v.status != "VERIFIED"]
        if not_ready:
            for v in not_ready:
                hint = {
                    "BURNED": f"verify its disc first ('lcsas verify "
                              f"{v.label} --disc')",
                    "CONSOLIDATING": "it is already being consolidated: burn "
                                     "that session and run 'consolidate "
                                     "--deprecate', or 'lcsas session abort' "
                                     "it",
                }.get(v.status, "only VERIFIED volumes can be consolidated")
                logger.error(f"Volume {v.label} is {v.status}: {hint}.")
                if v.status == "CONSOLIDATING":
                    # #1302: the volume of two locations, asked for again
                    # for the second one.
                    done = _consolidated_for(conn, v.volume_id)
                    kept = [loc for loc in _locations_of(conn, v.volume_id)
                            if loc not in done]
                    if done and any(collections_at(loc) for loc in kept):
                        logger.error("%s", _other_locations_text(
                            conn, [v.label], v.label, kept))
            logger.error("Nothing was staged.")
            return 1

        # #1215: --all leaves these out; named, they are refused, before
        # the prompt (the stage would refuse them after it).
        held = _holding_retired_packs(conn)
        held_labels = [get_volume_by_id(conn, vid).label
                       for vid in args.volume_ids if vid in held]
        if held_labels:
            logger.error(
                "%s hold(s) packs of a retired repository, which a stage "
                "never burns again. Leave it out and keep its discs. "
                "Nothing was staged.", ", ".join(held_labels),
            )
            return 1

        # #960, #1009: consolidation discs carry the owner text too.
        from lcsas.config.owner_text import PrintedOn, require_owner_text
        require_owner_text(
            config, PrintedOn.DATA_DISC,
            allow_no_password_hint=getattr(
                args, "allow_no_password_hint", False),
        )

        location = where or config.default_location
        # A typo must not stage discs for a place that does not exist.
        if args.location and not _location_known(conn, location, "--location"):
            return 1

        # #1180, Q6 (rc14): a catalog older than discs burned from it,
        # and an active repository's unreadable mirror, refuse the stage;
        # say so before the prompt, not after "yes".
        orch.refuse_catalog_behind_receipts()
        orch.check_active_mirrors("consolidate")

        # Confirmation prompt before staging.  Not irreversible: 'lcsas
        # session abort' of the new session returns the sources to
        # VERIFIED, as the text after the stage says (#1009).
        logger.warning("")
        logger.warning(
            "This stages %d packs on %d new volume(s) for %s, and marks the "
            "%d source volume(s) CONSOLIDATING until you deprecate them. "
            "Until the new volumes are burned, 'lcsas session abort' of "
            "their burn session undoes it.",
            len(plan.active_packs), plan.volumes_needed, location,
            len(args.volume_ids),
        )
        asked = _ask_yes(args, "Nothing was staged.")
        if asked is not None:
            return asked

        # Execute: stage exactly the active packs from the consolidation
        # plan (#677: stage() used to intersect them with the unarchived pool,
        # which never holds packs of VERIFIED volumes).  The sources stay
        # VERIFIED until staging succeeded, so a failed stage changes
        # nothing.
        from lcsas.db.password_state import SplitDriftError
        from lcsas.staging.builder import MissingPacksError
        from lcsas.staging.metadata import MirrorIndexChangedError

        pack_shas = [p.sha256 for p in plan.active_packs]
        try:
            session = orch.stage(
                media_type=media_type,
                for_location=location,
                pack_sha256s=pack_shas,
                # #1302: a collection's discs restore on their own
                # (#1292); plain --location keeps its exception.
                held_location=(collection.location if collection is not None
                               else None),
                held_repos=held_repos,
            )
        except MirrorIndexChangedError as e:
            # #1177: the stage's hint names 'lcsas stage', which does not
            # consolidate.
            logger.error("Staging failed: %s", e)
            logger.error(
                "The source volumes were not changed. When the backup or "
                "prune has finished, run 'lcsas scan', then this 'lcsas "
                "consolidate' command again."
            )
            return 1
        except (ValueError, OSError, MissingPacksError,
                SplitDriftError) as e:
            # SplitDriftError: drift in any active repository refuses the
            # stage, merged volumes' repositories or not (#1157); its text
            # says how to fix it, and nothing was changed yet.
            logger.error("Staging failed: %s", e)
            if isinstance(e, OSError) and "Insufficient disk space" in str(e):
                # #1097: the stage's advice names 'stage --max-volumes',
                # which consolidate does not take: it stages its whole plan.
                logger.error(
                    "'lcsas stage --max-volumes' does not apply here: "
                    "consolidate stages every volume of its plan at once. "
                    "Consolidate a few volumes at a time instead, giving "
                    "their labels oldest first ('lcsas status' lists "
                    "them), and burn each group before the next."
                )
            logger.error("The source volumes were not changed.")
            return 1
        except KeyboardInterrupt:
            logger.error("Stopped. Nothing was staged, and the source "
                         "volumes were not changed.")
            raise

        # Mark the sources CONSOLIDATING, tied to the new burn session:
        # 'lcsas session abort' of it returns them to VERIFIED.
        merger.mark_sources_consolidating(
            args.volume_ids, session_id=session.session_id,
        )
        logger.info("Marked %d source volume(s) as CONSOLIDATING", len(args.volume_ids))
        from lcsas.burn.next_step import burn_command

        logger.info(f"Staged {len(session.manifests)} volume(s) for {location}.")
        if collection is not None:
            from lcsas.cli.commands.stage import _report_snapshot_coverage
            _report_snapshot_coverage(session)
        logger.info(
            "Consolidation staged.  Next steps:\n"
            "  1. burn them: %s\n"
            "  2. verify the new volumes (%s)\n"
            "  3. then deprecate sources with: lcsas consolidate "
            "--deprecate %s%s\n"
            "To cancel instead: lcsas session abort %s (the sources return "
            "to VERIFIED)",
            burn_command(session.session_id, location),
            " ".join(m.volume_label for m in session.manifests),
            source_labels, for_it,
            session.session_id,
        )
        # #1178: deprecating the sources retires their discs at every
        # location; a location the new volumes have no disc at would be
        # left without these packs, which --deprecate refuses.
        elsewhere = sorted({
            loc for vid in args.volume_ids
            for loc in _locations_of(conn, vid)} - {location})
        if elsewhere and collection is not None:
            # #1302: the other locations have volumes of their own.
            logger.info("%s", _other_locations_text(
                conn, [get_volume_by_id(conn, vid).label
                       for vid in args.volume_ids],
                source_labels, elsewhere))
        elif elsewhere:
            logger.info(
                "The source volumes also have discs at %s. Before "
                "deprecating them, burn the new volumes there too (%s), or "
                "deprecate with --allow-fewer-locations to keep these packs "
                "at fewer locations.",
                ", ".join(elsewhere),
                ", ".join(burn_command(session.session_id, loc)
                          for loc in elsewhere),
            )

    return 0


def _collection(
    config: LCSASConfig, args: argparse.Namespace,
) -> CollectionConfig:
    """The collection ``--collection`` names (#1302); raises InputError
    for an unknown one, and UsageError beside a flag it sets."""
    from lcsas.cli.commands.stage import named_collection
    from lcsas.exceptions import UsageError

    clash = [flag for flag, given in (
        ("--location", args.location), ("--media-type", args.target_media),
    ) if given]
    if clash:
        raise UsageError(
            f"--collection {args.collection} sets the location and the "
            f"media type; do not also pass {', '.join(clash)}.")
    return named_collection(config, args.collection)


def _location_known(conn: Any, location: str, named_by: str) -> bool:
    """Whether *location*, which *named_by* names, is registered; says so
    when it is not."""
    from lcsas.db.locations import UnknownLocationError, resolve_location

    try:
        resolve_location(conn, location)
    except UnknownLocationError as exc:
        logger.error("%s: %s Add it with 'lcsas location add %s' first.",
                     named_by, unknown_location_message(exc), exc.name)
        return False
    return True


def _locations_of(conn: Any, volume_id: int) -> list[str]:
    """Where *volume_id* has a disc in service, sorted."""
    from lcsas.db.volume_copies import get_copies_for_volume

    return sorted({c.location for c in get_copies_for_volume(conn, volume_id)})


def _consolidated_for(conn: Any, volume_id: int) -> set[str]:
    """The locations the CONSOLIDATING *volume_id*'s packs were staged for
    on new volumes."""
    from lcsas.consolidate.merger import sources_consolidated_for

    return {loc for (loc,) in conn.execute(
        "SELECT DISTINCT location FROM volumes WHERE location != ''",
    ).fetchall() if volume_id in sources_consolidated_for(conn, loc)}


def _other_locations_text(
    conn: Any, labels: list[str], deprecate: str, locations: list[str],
) -> str:
    """#1302: the way out for source volumes *labels* that also have discs
    at *locations*, where a collection has volumes of its own.
    *deprecate* is how ``--deprecate`` names them."""
    sets = sets_of(conn, labels)
    stages = ", and ".join(
        f"for {loc} '{restage_command(loc, sets)}'" for loc in locations)
    places = " and ".join(locations)
    one = len(labels) == 1
    return (
        f"{'It' if one else 'These volumes'} also {'has' if one else 'have'} "
        f"discs at {places}, for which other volumes are staged. A volume is "
        f"consolidated once, so when the new volumes are burned and their "
        f"discs checked: run 'lcsas consolidate --deprecate {deprecate} "
        f"--allow-fewer-locations', then {stages}, and burn what that "
        f"stages. Keep the old discs at {places} until then.")


def _all_kept_at(
    conn: Any, volume_ids: list[int], collection: CollectionConfig,
) -> bool:
    """Whether each of *volume_ids* has a disc in service at the location
    of *collection*; names the ones that have none (#1302)."""
    from lcsas.db.volumes import get_volume_by_id

    away = [get_volume_by_id(conn, vid).label for vid in volume_ids
            if collection.location not in _locations_of(conn, vid)]
    if away:
        logger.error(
            "--collection %s consolidates the volumes kept at %s, and %s "
            "no disc in service there. Nothing was staged.",
            collection.name, collection.location,
            f"{', '.join(away)} {'has' if len(away) == 1 else 'have'}")
    return not away


def _ask_yes(args: argparse.Namespace, nothing: str) -> int | None:
    """Ask the owner to type 'yes' unless --yes: None to go on, else the
    exit code (0 when the owner said no, 1 with no terminal)."""
    if getattr(args, "yes", False):
        return None
    try:
        if _confirm("Are you sure you want to proceed? Type 'yes' to "
                    "confirm: "):
            return None
    except EOFError:
        logger.error("No terminal available for confirmation (redirected "
                     "input). %s", nothing)
        logger.error("Run it again from a terminal so it can ask, or "
                     "pass --yes.")
        return 1
    logger.info("Consolidation canceled. %s", nothing)
    return 0


def _deprecate(conn: Any, merger: Any, args: argparse.Namespace) -> int:
    """``consolidate --deprecate``: the step that cannot be undone, so it
    says what it does and asks first (#1009).  The source volumes become
    DEPRECATED and their discs in service deprecated discs
    (``VolumeLifecycle.consolidation_finished``).  A refusal (a status
    that is never deprecated, packs on no other volume, packs relying on
    a disc that has not passed its check, or a location left without
    some of their packs, #1178, #1179) is one line, and no volume
    changes (#905)."""
    from lcsas.db.lifecycle import (
        VolumeLifecycle,
        deprecation_shortfall,
        stage_back_text,
    )
    from lcsas.db.volume_copies import get_copies_for_volume
    from lcsas.db.volumes import get_volume_by_id

    allow_fewer = getattr(args, "allow_fewer_locations", False)
    labels = [get_volume_by_id(conn, vid).label for vid in args.volume_ids]
    sets = sets_of(conn, labels)
    # A refusal comes before the question, not after "yes" (#677): try
    # it, and roll the try back.  Each source is checked as the real run
    # sees it, after the ones before it were deprecated.
    fewer: dict[str, set[int]] = {}
    try:
        lifecycle = VolumeLifecycle(conn)
        for vid in args.volume_ids:
            for location, packs in deprecation_shortfall(
                    conn, vid).fewer_locations.items():
                fewer.setdefault(location, set()).update(packs)
            lifecycle.consolidation_finished(
                vid, allow_fewer_locations=allow_fewer)
    except ValueError as e:
        conn.rollback()
        logger.error("%s Nothing was deprecated.", with_collections(str(e), sets))
        return 1
    conn.rollback()
    discs = [f"{label} at {c.location}"
             for vid, label in zip(args.volume_ids, labels, strict=True)
             for c in sorted(get_copies_for_volume(conn, vid),
                             key=lambda c: c.location)]
    logger.warning("")
    logger.warning(
        "This deprecates %d source volume(s) (%s): their packs are on the "
        "new volumes, so their discs are no longer needed. %s It cannot "
        "be undone: a deprecated volume is never in service again.",
        len(labels), ", ".join(labels),
        (f"Their {len(discs)} disc(s) in service become deprecated discs: "
         f"{', '.join(discs)}." if discs else "No disc of them is in "
                                              "service."),
    )
    if fewer:
        # Only with --allow-fewer-locations (#1178): say what each
        # location will no longer hold.
        logger.warning(
            "With --allow-fewer-locations: %s of their packs on any disc "
            "in service; the new volumes hold them at other locations. "
            "%s.",
            " and ".join(f"{location} will no longer hold {len(packs)}"
                         for location, packs in sorted(fewer.items())),
            with_collections(stage_back_text(sorted(fewer)), sets),
        )
    asked = _ask_yes(args, "Nothing was deprecated.")
    if asked is not None:
        return asked
    try:
        merger.deprecate_sources(args.volume_ids,
                                 allow_fewer_locations=allow_fewer)
    except ValueError as e:
        logger.error("%s Nothing was deprecated.", with_collections(str(e), sets))
        return 1
    logger.info("Marked %d source volume(s) as DEPRECATED%s.",
                len(labels),
                f" and {len(discs)} disc(s) as deprecated" if discs else "")
    return 0


def _holding_retired_packs(conn: Any) -> set[int]:
    """The volumes that hold a pack of a retired repository, but for
    pruned ones, which no consolidation carries over."""
    return {int(r[0]) for r in conn.execute(
        """SELECT DISTINCT vp.volume_id FROM volume_packs vp
           JOIN packs p ON p.pack_id = vp.pack_id
           JOIN repositories r ON r.repo_id = p.repo_id
           WHERE r.status = 'retired' AND p.is_pruned = 0"""
    )}


def _all_volume_ids_at(
    conn: Any, location: str, *, deprecate: bool,
) -> list[int] | None:
    """:func:`_all_volume_ids` for the collection kept at *location*
    (#1302): the VERIFIED volumes whose discs in service are all there,
    naming the ones left out for a disc elsewhere; with *deprecate*, the
    CONSOLIDATING volumes that were staged again for it."""
    from lcsas.consolidate.merger import sources_consolidated_for
    from lcsas.db.volumes import get_volume_by_id

    if deprecate:
        mine = sorted(sources_consolidated_for(conn, location))
        if not mine:
            logger.error("No volume is CONSOLIDATING for %s: there is "
                         "nothing to deprecate.", location)
        return mine or None
    verified = _all_volume_ids(conn, deprecate=False)
    if verified is None:
        return None
    kept = {vid: places for vid in verified
            if location in (places := _locations_of(conn, vid))}
    if not kept:
        logger.error("No VERIFIED volume to consolidate has a disc in "
                     "service at %s.", location)
        return None
    both = [f"{get_volume_by_id(conn, vid).label} "
            f"({', '.join(p for p in places if p != location)})"
            for vid, places in kept.items() if places != [location]]
    if both:
        logger.warning(
            "Left out %d volume(s) that also have discs at another "
            "location: %s. Consolidate each by its label, with the same "
            "--collection; the command then says how to put its packs on "
            "new discs at the other location.", len(both), ", ".join(both))
    ids = [vid for vid, places in kept.items() if places == [location]]
    if not ids:
        logger.error("Every volume with a disc at %s has one elsewhere too: "
                     "there is nothing to consolidate with --all.", location)
    return ids or None


def _all_volume_ids(conn: Any, *, deprecate: bool) -> list[int] | None:
    """The volumes ``consolidate --all`` takes (#1097): every VERIFIED
    volume, oldest first, to re-burn the whole archive onto fresh discs,
    except those holding packs of a retired repository; with
    ``--deprecate``, every CONSOLIDATING volume, the sources a
    consolidation staged.  Logs and returns None when there is none."""
    from lcsas.db.volumes import list_volumes

    status = "CONSOLIDATING" if deprecate else "VERIFIED"
    volumes = list_volumes(conn, status)
    if not deprecate:
        # A stage never burns a retired repository again (#1020), and its
        # mirror may be gone: its volumes keep their discs.
        retired = _holding_retired_packs(conn)
        left_out = [v.label for v in volumes if v.volume_id in retired]
        if left_out:
            logger.info(
                "Left out %d volume(s) that hold packs of a retired "
                "repository, which a stage never burns again; their discs "
                "stay in service: %s",
                len(left_out), " ".join(left_out),
            )
        volumes = [v for v in volumes if v.volume_id not in retired]
    ids = [v.volume_id for v in volumes]
    if not ids:
        logger.error(
            "No volume is CONSOLIDATING: there is nothing to deprecate."
            if deprecate else
            "No volume is VERIFIED: there is nothing to consolidate."
        )
        return None
    return ids
