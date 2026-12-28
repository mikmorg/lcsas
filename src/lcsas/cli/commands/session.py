"""``lcsas session``: list, abort."""

from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

from lcsas.cli.common import (
    _confirm,
    _load_config_opt,
    _log_no_config,
    _open_catalog,
)
from lcsas.log import get_logger

if TYPE_CHECKING:
    from lcsas.burn.orchestrator import BurnOrchestrator

logger = get_logger()


def cmd_session_list(args: argparse.Namespace) -> int:
    """List burn sessions stored in the catalog."""
    from lcsas.db.sessions import get_session_volumes, list_sessions

    config = _load_config_opt(args)
    # #1096: with --catalog the list needs no config.
    if config is None and not getattr(args, "db", None):
        _log_no_config("session list")
        return 1
    with _open_catalog(args, config, mode="unlocked") as conn:
        sessions = list_sessions(conn, status_filter=args.status)

        if not sessions:
            status_filter = f" with status={args.status}" if args.status else ""
            logger.info("No sessions found%s.", status_filter)
            return 0

        logger.info("%-36s  %-10s  %-10s  %s", "SESSION ID", "STATUS", "MEDIA", "CREATED")
        logger.info("-" * 80)

        # #748: the owner and heir know volumes by label, not catalog id.
        labels = {
            int(r[0]): str(r[1])
            for r in conn.execute("SELECT volume_id, label FROM volumes")
        }
        for s in sessions:
            vols = get_session_volumes(conn, s.session_id)
            vol_labels = ", ".join(
                labels.get(sv.volume_id, f"volume {sv.volume_id}")
                for sv in vols
            )
            logger.info(
                "%-36s  %-10s  %-10s  %s",
                s.session_id, s.status, s.media_type,
                s.created_at[:19] if s.created_at else "",
            )
            if vols:
                logger.info("  volumes(%d): %s", len(vols), vol_labels)

    return 0


def cmd_session_abort(args: argparse.Namespace) -> int:
    """Abort a never-burned burn session (or one stranded volume), reclaiming packs."""
    from lcsas.burn.orchestrator import BurnOrchestrator
    from lcsas.ecc.dvdisaster import SubprocessDVDisasterRunner
    from lcsas.iso.xorriso import SubprocessXorrisoRunner

    config = _load_config_opt(args)
    if config is None:
        _log_no_config("session abort")
        return 1
    yes = getattr(args, "yes", False)
    dry_run = getattr(args, "dry_run", False)
    if yes and not dry_run and not args.volume and args.ref == "latest":
        # #1096: a script must name what it deletes; the latest session
        # may be one staged or being burned elsewhere.
        logger.error(
            "With --yes, name the session to abort by its ID ('lcsas "
            "session list' shows them), not 'latest': the latest session "
            "may be one that is being burned. Nothing was deleted."
        )
        return 1

    with _open_catalog(args, config) as conn:
        orch = BurnOrchestrator(
            config, conn,
            SubprocessXorrisoRunner(tmpdir=config.staging_path),
            SubprocessDVDisasterRunner(tmpdir=config.staging_path),
        )
        never_burned = getattr(args, "never_burned", False)
        # #1318: a volume that a disc in service at the same location
        # names is deleted only when the owner says so.
        allow = getattr(args, "allow_incomplete_location", False)
        try:
            if dry_run:
                # #1237 review: the preview #1085 gave 'stage --clean
                # --force --dry-run' (#1208): every refusal is checked,
                # then what would go is said; nothing changes, no question.
                if args.volume:
                    orch.abort_volume(args.volume, never_burned=never_burned,
                                      dry_run=True,
                                      allow_incomplete_location=allow)
                else:
                    orch.clean_session(args.ref, force=True,
                                       never_burned=never_burned,
                                       dry_run=True,
                                       allow_incomplete_location=allow)
                return 0
            if not yes:
                answer = _confirm_abort(orch, args, never_burned=never_burned)
                if isinstance(answer, int):
                    return answer
                args.ref = answer
            # #1231: the question showed the pack-list warning already.
            if args.volume:
                orch.abort_volume(args.volume, never_burned=never_burned,
                                  warned=not yes,
                                  allow_incomplete_location=allow)
            else:
                # #677: a consolidation session's sources go back to
                # VERIFIED inside abort_session (clean_session, #817), and
                # it logs their labels.
                orch.abort_session(args.ref, never_burned=never_burned,
                                   warned=not yes,
                                   allow_incomplete_location=allow)
        except ValueError as e:
            logger.error("%s", e)
            return 1
    return 0


def _confirm_abort(
    orch: BurnOrchestrator, args: argparse.Namespace, *, never_burned: bool,
) -> str | int:
    """Say what ``session abort`` deletes and ask first (#1096).

    It deletes volumes and their ISOs, and a disc burned from one of
    those ISOs on another computer could then not be recorded, so it
    asks, as ``catalog reconcile --fix`` does.  The refusals the abort
    would raise come first (ValueError), and only the volumes it really
    deletes are named (#1237 review).  Returns the session ID to abort
    (``'latest'`` resolved, so what was shown is what goes), or the exit
    code: 0 when the owner cancels, 1 with no terminal.
    """
    allow = getattr(args, "allow_incomplete_location", False)
    if args.volume:
        vol = orch.abortable_volume(args.volume, never_burned=never_burned,
                                    allow_incomplete_location=allow)
        what = (f"This deletes volume {args.volume} ({vol.status}) and its "
                "ISO image, and returns its packs to the unarchived pool.")
        lists_warning = orch.burned_siblings_warning([vol.volume_id])
        session_id = str(args.ref)
    else:
        plan = orch.abort_plan(args.ref, never_burned=never_burned,
                               allow_incomplete_location=allow)
        session_id = plan.session_id
        if plan.volumes:
            listed = ", ".join(f"{label} ({status})"
                               for label, status in plan.volumes)
            deletes = (
                f"it deletes its volumes that were never burned ({listed}) "
                "and their ISO images, and returns their packs to the "
                "unarchived pool."
            )
        else:
            deletes = (
                "no volume of it is left that was never burned, so it "
                "deletes no volume; it removes its ISO images and staging "
                "folder."
            )
        what = (f"This aborts burn session {session_id} ({plan.status}, "
                f"staged {plan.staged_at}): {deletes}")
        if plan.kept:
            # #1216: the dry run lists these ISOs too.
            one = len(plan.kept) == 1
            what += (
                " It keeps "
                + ", ".join(f"{label} ({status})"
                            for label, status in plan.kept)
                + f" but removes {'its ISO image' if one else 'their ISO images'}"
                f", so another disc of {'it' if one else 'them'} must be "
                f"staged again.")
        if plan.sources:
            what += (" The volumes it was consolidating go back to "
                     f"VERIFIED: {', '.join(plan.sources)}.")
        lists_warning = plan.lists_warning
    logger.warning(
        "%s A disc burned from one of these ISO images (on another "
        "computer, say) could then no longer be recorded.", what,
    )
    if lists_warning:
        # #1231: burned discs of the same session name these volumes.
        logger.warning("%s", lists_warning)
    try:
        if not _confirm("Type 'yes' to abort it, or anything else to "
                        "cancel: "):
            logger.info("Canceled: nothing was deleted.")
            return 0
    except (EOFError, OSError):
        logger.error(
            "No terminal available for confirmation (redirected input). "
            "Nothing was deleted. Run it from a terminal, or add --yes and "
            "name the session by its ID to abort it without asking "
            "(--dry-run shows what it would do)."
        )
        return 1
    return session_id
