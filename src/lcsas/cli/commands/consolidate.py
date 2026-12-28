"""``lcsas consolidate``."""

from __future__ import annotations

import argparse
from typing import Any

from lcsas.cli.common import (
    _confirm,
    _load_config_opt,
    _log_no_config,
    _open_catalog,
    _size_text,
    unknown_location_message,
)
from lcsas.config.restage import sets_of, with_collections
from lcsas.log import get_logger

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

    consolidate_all = getattr(args, "consolidate_all", False)
    if consolidate_all and args.volume_ids:
        logger.error("Give the labels of the volumes to consolidate, or "
                     "--all, not both.")
        return 1
    if not consolidate_all and not args.volume_ids:
        logger.error("Give the labels of the volumes to consolidate, or "
                     "--all for every VERIFIED volume.")
        return 1

    config = _load_config_opt(args)
    if config is not None:
        config = allow_unverified_formats(
            config, getattr(args, "allow_unverified_repo_format", False))
    with _open_catalog(args, config) as conn:
        # #1009: the configured media type, as stage uses, not a fixed
        # MDISC100 the plan showed whatever the config said.
        target = args.target_media
        if target is None:
            target = (config.default_media_type.name if config is not None
                      else "MDISC100")
        try:
            media_type = MediaType[target]
        except KeyError:
            valid = ", ".join(m.name for m in MediaType)
            logger.error(f"Unknown media type '{target}'. "
                         f"Valid types: {valid}")
            return 1

        if consolidate_all:
            volume_ids = _all_volume_ids(conn, deprecate=args.deprecate)
        else:
            volume_ids = _resolve_volume_refs(conn, args.volume_ids)
        if volume_ids is None:
            return 1
        args.volume_ids = volume_ids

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
        logger.info(f"  Total size:    {_size_text(plan.total_active_bytes)}")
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
            if args.execute:
                logger.error("--deprecate and --execute are mutually exclusive.")
                return 1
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
                ) if value
            )
            logger.info("To stage the new volumes: lcsas consolidate %s%s "
                        "--execute", source_labels, given)
            logger.info("Then burn them (lcsas burn), verify their discs, "
                        "and run: lcsas consolidate --deprecate %s",
                        source_labels)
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

        location = args.location or config.default_location
        if args.location:
            # A typo must not stage discs for a place that does not exist.
            from lcsas.db.locations import UnknownLocationError, resolve_location
            try:
                resolve_location(conn, location)
            except UnknownLocationError as exc:
                logger.error(
                    "--location: %s Add it with 'lcsas location add %s' "
                    "first.", unknown_location_message(exc), exc.name)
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
        logger.info(
            "Consolidation staged.  Next steps:\n"
            "  1. burn them: %s\n"
            "  2. verify the new volumes (%s)\n"
            "  3. then deprecate sources with: lcsas consolidate "
            "--deprecate %s\n"
            "To cancel instead: lcsas session abort %s (the sources return "
            "to VERIFIED)",
            burn_command(session.session_id, location),
            " ".join(m.volume_label for m in session.manifests),
            source_labels,
            session.session_id,
        )
        # #1178: deprecating the sources retires their discs at every
        # location; a location the new volumes have no disc at would be
        # left without these packs, which --deprecate refuses.
        from lcsas.db.volume_copies import get_copies_for_volume

        elsewhere = sorted({
            c.location for vid in args.volume_ids
            for c in get_copies_for_volume(conn, vid)} - {location})
        if elsewhere:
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
