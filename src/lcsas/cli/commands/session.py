"""``lcsas session``: list, abort."""

from __future__ import annotations

import argparse
import sqlite3

from lcsas.cli.common import (
    _confirm,
    _load_config_opt,
    _log_no_config,
    _open_catalog,
)
from lcsas.log import get_logger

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
    if yes and not args.volume and args.ref == "latest":
        # #1096: a script must name what it deletes; the latest session
        # may be one staged or being burned elsewhere.
        logger.error(
            "With --yes, name the session to abort by its ID ('lcsas "
            "session list' shows them), not 'latest': the latest session "
            "may be one that is being burned. Nothing was deleted."
        )
        return 1

    with _open_catalog(args, config) as conn:
        if not yes:
            try:
                answer = _confirm_abort(conn, args)
            except ValueError as e:
                logger.error("%s", e)
                return 1
            if isinstance(answer, int):
                return answer
            args.ref = answer
        orch = BurnOrchestrator(
            config, conn,
            SubprocessXorrisoRunner(tmpdir=config.staging_path),
            SubprocessDVDisasterRunner(tmpdir=config.staging_path),
        )
        try:
            never_burned = getattr(args, "never_burned", False)
            if args.volume:
                orch.abort_volume(args.volume, never_burned=never_burned)
            else:
                # #677: a consolidation session's sources go back to
                # VERIFIED inside abort_session (clean_session, #817), and
                # it logs their labels.
                orch.abort_session(args.ref, never_burned=never_burned)
        except ValueError as e:
            logger.error("%s", e)
            return 1
    return 0


def _confirm_abort(conn: sqlite3.Connection, args: argparse.Namespace) -> str | int:
    """Say what ``session abort`` deletes and ask first (#1096).

    It deletes volumes and their ISOs, and a disc burned from one of
    those ISOs on another computer could then not be recorded, so it
    asks, as ``catalog reconcile --fix`` does.  Returns the session ID
    to abort (``'latest'`` resolved, so what was shown is what goes), or
    the exit code: 0 when the owner cancels, 1 with no terminal.
    """
    from lcsas.db.sessions import get_session, resolve_session_id

    if args.volume:
        row = conn.execute(
            "SELECT status FROM volumes WHERE label = ?", (args.volume,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Volume '{args.volume}' not found in catalog.")
        what = (f"This deletes volume {args.volume} ({row[0]}) and its ISO "
                "image, and returns its packs to the unarchived pool.")
        session_id = str(args.ref)
    else:
        session_id = resolve_session_id(conn, args.ref)
        session = get_session(conn, session_id)
        labels = [
            f"{r[0]} ({r[1]})" for r in conn.execute(
                "SELECT v.label, v.status FROM session_volumes sv "
                "JOIN volumes v USING (volume_id) WHERE sv.session_id = ? "
                "ORDER BY v.label", (session_id,),
            )
        ]
        what = (
            f"This aborts burn session {session_id} ({session.status}, "
            f"staged {session.created_at[:19]}): it deletes its volumes "
            f"that were never burned ({', '.join(labels) or 'none'}) and "
            "their ISO images, and returns their packs to the unarchived "
            "pool."
        )
    logger.warning(
        "%s A disc burned from one of these ISO images (on another "
        "computer, say) could then no longer be recorded.", what,
    )
    try:
        if not _confirm("Type 'yes' to abort it, or anything else to "
                        "cancel: "):
            logger.info("Canceled: nothing was deleted.")
            return 0
    except (EOFError, OSError):
        logger.error(
            "No terminal available for confirmation (redirected input). "
            "Nothing was deleted. Run it from a terminal, or add --yes and "
            "name the session by its ID to abort it without asking."
        )
        return 1
    return session_id
