"""``lcsas burn`` and ``lcsas burn-iso``."""

from __future__ import annotations

import argparse
import logging
import os
import shlex
import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from lcsas.cli.common import (
    _load_config_opt,
    _log_no_config,
    _no_drive_message,
    _open_catalog,
    _resolve_device,
    _typed_globals,
    _validate_config_or_exit,
    unknown_location_message,
)
from lcsas.log import get_logger

if TYPE_CHECKING:
    import sqlite3

    from lcsas.burn.disc_check import DiscCheck
    from lcsas.burn.next_step import BurnPlan
    from lcsas.config.settings import LCSASConfig
    from lcsas.iso.xorriso import XorrisoRunner

logger = get_logger()


def cmd_burn_session(args: argparse.Namespace) -> int:
    """Burn a staged session to disc."""
    from lcsas.burn.orchestrator import BurnOrchestrator
    from lcsas.ecc.dvdisaster import SubprocessDVDisasterRunner
    from lcsas.iso.xorriso import SubprocessXorrisoRunner

    config = _load_config_opt(args)
    if config is None:
        _log_no_config("burn")
        return 1
    if not _validate_config_or_exit(config):
        return 1
    media_batch = _media_batch_arg(args)
    if media_batch is None:
        return 2

    with _open_catalog(args, config) as conn:
        orch = BurnOrchestrator(
            config, conn,
            SubprocessXorrisoRunner(tmpdir=config.staging_path),
            SubprocessDVDisasterRunner(tmpdir=config.staging_path),
        )

        session_ref = _session_to_burn(conn, args)
        if session_ref is None:
            return 1
        from lcsas.db.sessions import resolve_session_id
        try:
            session_id = resolve_session_id(conn, session_ref)
        except ValueError as e:
            logger.error("%s", e)
            return 1
        # #1090 (owner decision 2026-12-08): the discs of volumes that have
        # none yet are recorded at the location the volumes were staged
        # for, whether the session was named or picked (#1009).  Another
        # --location is refused unless --allow-other-location confirms it,
        # as 'catalog import-receipts' does (#669).  Volumes that already
        # have a verified disc take more discs anywhere (the multi-copy
        # cycle: burn --session latest --location Offsite_Safe).
        location = _burn_location(conn, args, session_id,
                                  config.default_location)
        if location is None:
            return 1
        # Issue #19: reject unknown --location names rather than silently
        # auto-creating a phantom row. Owners opt into creation with
        # --create-location (or by pre-registering via `location add`).
        # #1086: the new name must be one `location add` accepts, and it
        # is created by the burn itself, once its own checks have passed;
        # never by --dry-run.
        from lcsas.db.locations import (
            UnknownLocationError,
            check_new_location_name,
            resolve_location,
        )
        from lcsas.exceptions import InputError
        new_location = False
        try:
            resolve_location(conn, location)
        except UnknownLocationError as exc:
            if not getattr(args, "create_location", False):
                logger.error(
                    "--location: %s Add it first with 'lcsas location add "
                    "%s', or pass --create-location to create it during the "
                    "burn. Nothing was burned.",
                    unknown_location_message(exc), location)
                return 1
            try:
                check_new_location_name(location)
            except InputError as bad:
                logger.error("--location: %s. Nothing was burned.",
                             str(bad).rstrip("."))
                return 1
            new_location = True

        if getattr(args, "dry_run", False):
            return _burn_dry_run(conn, args, config, session_id, location,
                                 new_location=new_location)

        # #1009 (lead decision 2026-12-10): a session staged before its
        # password was split is refused, with no override: its discs would
        # give the heir out-of-date password instructions, and staging
        # again costs little.  Said before the drive is looked for; the
        # plan's other refusals are raised by the burn itself, after it,
        # with their hints.
        from lcsas.burn.next_step import plan_burn

        plan = plan_burn(conn, session_id, location,
                         reburn=getattr(args, "reburn", False))
        split = [r for r in plan.refusals if r.split is not None]
        if split:
            for refusal in split:
                logger.error("%s", refusal.message)
            return 1

        device = _resolve_device(args, config)
        if not os.path.exists(device):
            logger.error("%s", _no_drive_message(device))
            return 1

        _warn_other_collection(conn, plan)

        from lcsas.utils.timestamps import utc_now

        started = utc_now()
        try:
            receipts = orch.burn_session(
                session_ref=session_id,
                location=location,
                device=device,
                interactive=not getattr(args, "no_prompt", False),
                reburn=getattr(args, "reburn", False),
            )
        finally:
            # #1097: also after a stopped burn, for the discs it recorded.
            if media_batch:
                _record_media_batch(conn, session_id, location,
                                    media_batch, started)
        # #1207: burning such a volume there again needs --reburn when its
        # disc there is verified (#814), as the burn's own message says.
        from lcsas.db.volume_copies import has_verified_disc_at

        reburn = any(
            r.disc_kept and r.volume_id is not None
            and has_verified_disc_at(conn, r.volume_id, location)
            for r in receipts)

    if not receipts:
        # #814: every volume already has a verified disc there.
        return 0
    logger.info(f"Burned {len(receipts)} volume(s) to {location}:")
    for r in receipts:
        if r.verify_passed:
            logger.info(f"  {r.volume_label} → {r.pack_count} packs")
        elif r.disc_kept:
            # #1207: a re-burn whose new disc failed; the disc recorded
            # there before is unchanged.
            logger.error(
                f"  {r.volume_label} → VERIFY FAILED — the new disc was "
                f"not recorded; the disc recorded at {location} before is "
                f"unchanged"
            )
        else:
            logger.error(
                f"  {r.volume_label} → VERIFY FAILED — no disc recorded; "
                f"needs re-burn at {location}"
            )
    failed = [r for r in receipts if not r.verify_passed]
    if failed:
        # BURN-05: re-burning at the same location records the disc
        # normally once verification passes.  #1207: the re-run of a
        # failed re-burn needs --reburn again (the disc there is
        # verified).
        logger.error(
            "%d volume(s) failed verification. "
            "Inspect the disc/drive and re-run: "
            "lcsas burn --session %s --location %s%s%s%s",
            len(failed),
            failed[0].session_id, location,
            " --reburn" if reburn else "",
            # #1090: the re-run needs the same confirmation.
            " --allow-other-location"
            if getattr(args, "allow_other_location", False) else "",
            " (with --reburn it burns every volume of the session again)"
            if reburn else "",
        )
        return 1
    # BURN-06: ISOs persist so the same session can be burned at more
    # locations; cleanup is the explicit `stage --clean` step.
    sid = receipts[0].session_id
    from lcsas.config.restage import stages_elsewhere

    elsewhere = stages_elsewhere(location)
    if elsewhere is None:
        logger.info(
            "The ISOs of burn session %s are kept in the staging area, so "
            "the same volumes can be burned for another location with: "
            "lcsas burn --session %s --location <location>",
            sid, sid,
        )
    else:
        # #1302: each collection has volumes of its own, so this session
        # at another one's location is what the burn warns of.
        logger.info("The ISOs of burn session %s are kept in the staging "
                    "area.", sid)
        if elsewhere:
            logger.info("Another collection gets volumes of its own: %s",
                        elsewhere)
    logger.info(
        "When %s, remove the ISOs with: lcsas stage --clean --session %s",
        "every location has its discs" if elsewhere is None
        else "you need no more discs of it", sid,
    )
    return 0


def _warn_other_collection(conn: sqlite3.Connection, plan: BurnPlan) -> None:
    """#1302: before the first blank: the burn puts volumes of another
    collection at a location that a collection is kept at.  Not for a
    volume that has or had another disc there, which the new one replaces
    or joins, nor when the burn is refused."""
    from lcsas.burn.next_step import other_collection_text
    from lcsas.db.volume_copies import discs_of_volume_at

    if plan.refused:
        return
    text = other_collection_text(
        conn, [step.label for step in plan.to_burn
               if not discs_of_volume_at(conn, step.volume_id,
                                         plan.location)], plan.location)
    if text is not None:
        logger.warning("WARNING: %s", text)


def _media_batch_arg(args: argparse.Namespace) -> str | None:
    """``--media-batch`` as stored: "" when not given, None (logged)
    when the name is not one (#1097)."""
    from lcsas.db.volume_copies import clean_media_batch

    given = getattr(args, "media_batch", None)
    if given is None:
        return ""
    try:
        return clean_media_batch(given)
    except ValueError as exc:
        logger.error("%s Nothing was burned.", exc)
        return None


def _record_media_batch(
    conn: sqlite3.Connection,
    session_id: str,
    location: str,
    media_batch: str,
    started: str,
) -> None:
    """Record *media_batch* on every disc this burn run recorded at
    *location* (#1097).  The burn itself records the disc; this stamps it
    after, so a failure here never undoes a burn: it says how to record
    the batch by hand instead."""
    from lcsas.db.volume_copies import stamp_media_batch_since

    try:
        vids = [int(r[0]) for r in conn.execute(
            "SELECT volume_id FROM session_volumes WHERE session_id = ?",
            (session_id,),
        )]
        labels = stamp_media_batch_since(conn, vids, location, media_batch,
                                         started)
        conn.commit()
    except Exception as exc:  # noqa: BLE001 - never mask the burn's own error
        logger.warning(
            "Could not record media batch %s on the discs just burned "
            "(%s). Record it when you next read each disc: lcsas verify "
            "LABEL --disc --location %s --media-batch %s",
            media_batch, exc, location, media_batch,
        )
        return
    if labels:
        logger.info("Recorded media batch %s on %d disc(s) at %s: %s",
                    media_batch, len(labels), location, " ".join(labels))


def _burn_location(
    conn: sqlite3.Connection,
    args: argparse.Namespace,
    session_id: str,
    default_location: str,
) -> str | None:
    """The location ``burn`` records the discs of *session_id* at, or None
    after saying why it refuses (#1090).

    The volumes that have no disc yet were staged for a location: their
    first disc is recorded there.  ``--location`` naming another one is
    refused unless ``--allow-other-location``.  With none of them left
    (every volume has a verified disc: a burn for one more location), or
    none recording a location, it is ``--location`` or the configured
    default, as before.

    #1204: volumes staged by LCSAS v1.0.0-rc7 or older recorded the
    ``[defaults]`` location whatever ``--for-location`` named, so the
    location they are for is not known: without ``--location`` the burn
    is refused (never the recorded default), and with it the discs are
    recorded there.
    """
    from lcsas.burn.next_step import (
        burn_command,
        plan_burn,
        staged_for_unknown_burn_refusal,
    )
    from lcsas.db.first_disc import staged_elsewhere, staged_for_unknown
    from lcsas.db.first_disc import staged_for as staged_for_of
    from lcsas.db.sessions import get_session_volumes
    from lcsas.db.volumes import get_volume_by_id

    vols = [get_volume_by_id(conn, sv.volume_id)
            for sv in get_session_volumes(conn, session_id)]
    unknown = [vol.label for vol in vols if staged_for_unknown(conn, vol)]
    first = [vol for vol in vols if staged_for_of(conn, vol) is not None]
    staged_for = sorted({vol.location for vol in first})
    if args.location is None and unknown:
        # #1150: the step status and stage name for them (a split's
        # fix, a disc to record, ...), never a burn 'burn' refuses.
        logger.error("%s Nothing was burned.", staged_for_unknown_burn_refusal(
            conn, session_id, sorted(unknown), _typed_globals(args)))
        return None
    if args.location is None:
        if len(staged_for) > 1:
            logger.error(
                "The volumes of burn session %s that have no disc yet were "
                "staged for different locations:", session_id,
            )
            for loc in staged_for:
                logger.error("  %s: %s", loc, ", ".join(
                    v.label for v in first if v.location == loc))
            logger.error("Name the location with --location (a volume "
                         "staged for another one then needs "
                         "--allow-other-location). Nothing was burned.")
            return None
        return staged_for[0] if staged_for else default_location
    location: str = args.location
    elsewhere = [vol for vol in first
                 if staged_elsewhere(conn, vol, location)]
    if elsewhere and not getattr(args, "allow_other_location", False):
        places = ", ".join(sorted({v.location for v in elsewhere}))
        logger.error(
            "%s %s staged for %s, not %s: a volume's first disc is recorded "
            "at the location it was staged for. Nothing was burned.",
            ", ".join(v.label for v in elsewhere),
            "was" if len(elsewhere) == 1 else "were", places, location,
        )
        # #1155: never a burn that 'burn' refuses: the fix of its
        # refusal instead (a split's, or any other: O1 fork 1), once.
        here = (plan_burn(conn, session_id, staged_for[0])
                if len(staged_for) == 1 else None)
        if here is not None:
            if here.refused:
                logger.error("%s", here.next_step)
            else:
                logger.error("To burn them for %s: %s", staged_for[0],
                             burn_command(session_id))
        there = plan_burn(conn, session_id, location,
                          reburn=getattr(args, "reburn", False))
        if not there.refused:
            logger.error(
                "If these discs really are to be kept at %s, run the same "
                "command again with --allow-other-location.", location,
            )
        elif here is None or not here.refused:
            logger.error("%s", there.next_step)
        return None
    return location


def _session_to_burn(
    conn: sqlite3.Connection, args: argparse.Namespace,
) -> str | None:
    """The burn session ``burn`` works on (#1009), or None after saying why.

    ``--session`` names it (an id or 'latest').  Without it, the one
    session waiting to be burned is taken.  With none or several
    waiting, nothing is guessed: the full command for each session that
    waits, else for each that keeps its ISOs, is printed; a session
    ``burn`` refuses gets its refusal's fix instead (#1147, #1150; any
    refusal: O1 fork 1).  Each is its burn plan at ``--location``, else
    where ``burn`` would take it (:func:`~lcsas.burn.next_step.burn_plans`).
    """
    from lcsas.burn.next_step import burn_plans

    if args.session:
        # Resolved by the burn itself, as before #1009.
        return str(args.session)
    location = args.location or None
    waiting = burn_plans(conn, location, waiting_only=True)
    if len(waiting) == 1:
        [plan] = waiting
        # #1204: a session staged by rc7 or older is for no known
        # location; _burn_location then asks for --location.
        for_what = ("for a location not known"
                    if plan.location_unknown and not args.location
                    else f"for location {plan.location}")
        logger.info("Burn session %s is the one waiting to be burned "
                    "(%s; %s).", plan.session_id, ", ".join(plan.waiting),
                    for_what)
        return plan.session_id
    # Only with none waiting are the sessions that keep ISOs planned.
    plans = waiting or burn_plans(conn, location)
    if waiting:
        logger.error(
            "%d burn sessions are waiting to be burned; name one with "
            "--session:", len(waiting),
        )
    elif plans:
        logger.error(
            "No burn session is waiting to be burned. These sessions' ISOs "
            "are still in the staging area, to burn discs for another "
            "location; name one with --session:"
        )
    else:
        logger.error(
            "No burn session is waiting to be burned. Stage one first with: "
            "lcsas stage"
        )
        return None
    for plan in plans:
        if plan.refused:
            for refusal in plan.refusals:
                logger.error("  %s", refusal.fix)
            continue
        logger.error("  %s    (%s)", plan.command,
                     ", ".join(plan.waiting or plan.kept))
    return None


def _burn_dry_run(
    conn: sqlite3.Connection,
    args: argparse.Namespace,
    config: LCSASConfig,
    session_id: str,
    location: str,
    *,
    new_location: bool = False,
) -> int:
    """``burn --dry-run``: what a real run would do (#814, #968, #1009).

    It renders the burn plan the burn itself carries out
    (:func:`~lcsas.burn.next_step.plan_burn`): the location the discs
    would be recorded at, the drive, each volume with its media type and
    whether it would be skipped, and how many blank discs of which type
    the burn needs.  Nothing is touched.

    #1155: when the burn would be refused (staged before a password
    split, a stage that did not finish, ...), it says so with each
    refusal's fix and names no burn; otherwise it ends with the command
    to run, with the flags the burn needs.  Either way it exits 0: the
    dry run itself succeeded (owner decision 2026-12-12).
    """
    from lcsas.burn.next_step import Why, burn_command, plan_burn
    from lcsas.config.media import MediaType
    from lcsas.db.queries import get_lost_volume_ids, volume_display_status
    from lcsas.db.volumes import get_volume_by_id

    reburn = getattr(args, "reburn", False)
    plan = plan_burn(conn, session_id, location, reburn=reburn)
    lost_ids = get_lost_volume_ids(conn)
    device = _resolve_device(args, config)
    logger.info(f"[DRY RUN] Session {session_id}: {len(plan.volumes)} "
                f"volume(s)")
    logger.info(f"  Location: {location} (the discs would be recorded there)")
    if new_location:
        # #1086: a dry run creates nothing.
        logger.info(f"  {location} is not registered yet: the burn "
                    f"(--create-location) would register it.")
    drive = "" if os.path.exists(device) else (
        "  (that path does not exist now: a burn would stop)")
    logger.info(f"  Device:   {device}{drive}")
    for step in plan.volumes:
        shown = volume_display_status(get_volume_by_id(conn, step.volume_id),
                                      lost_ids)
        logger.info(f"  {step.label}  status={shown}{step.note}")
    blanks = plan.blanks()
    if blanks:
        def _kind(name: str) -> str:
            try:
                return f" ({MediaType[name].family})"
            except KeyError:
                return ""
        need = ", ".join(f"{n} x {name}{_kind(name)}"
                         for name, n in sorted(blanks.items()))
        logger.info(f"  Blank discs needed: {need}")
    else:
        logger.info("  Blank discs needed: none")
    skipped = sum(1 for step in plan.volumes if step.why is Why.DONE)
    if skipped:
        logger.info(f"  Skipped: {skipped} volume(s) already have a verified "
                    f"disc at {location} (--reburn burns them again).")
    stops = sum(1 for step in plan.volumes if step.why is Why.ISO_GONE)
    if stops:
        logger.info(f"  Stops: {stops} volume(s) have no ISO to burn.")
    # #1009: what the real burn refuses the session with.
    for refusal in plan.refusals:
        logger.warning("WARNING: %s A burn refuses this session.",
                       refusal.fix)
    if plan.refused:
        # #1155: never a burn that 'burn' refuses.
        logger.info("[DRY RUN] Nothing was burned.")
        return 0
    _warn_other_collection(conn, plan)
    command = burn_command(
        session_id, location, reburn=reburn,
        allow_other_location=getattr(args, "allow_other_location", False),
        create_location=new_location,
    )
    logger.info(f"[DRY RUN] Nothing was burned. To burn: {command}")
    return 0


def cmd_burn_iso(args: argparse.Namespace) -> int:
    """Burn a single ISO file to optical media (standalone).

    With ``--verify-only`` nothing is burned: the disc already in the drive
    is checked against the ISO and a receipt is written for it, which
    replaces a receipt that was lost (#673).  The ISO's ``.iso.staged``
    file or the disc's burn receipt can stand in for the ISO then (#1216).
    """
    from lcsas.burn.iso_sidecar import (
        IsoSidecarError,
        checking_file,
        read_checking_file,
        read_sidecar,
        sidecar_path,
    )
    from lcsas.iso.xorriso import SubprocessXorrisoRunner

    iso_path = args.iso_path
    emit_receipt = getattr(args, "emit_receipt", None)
    verify_only = bool(getattr(args, "verify_only", False))
    # #1216: a small file that says what the disc must hold, given in
    # place of the ISO.
    record = checking_file(iso_path)
    if record is not None and not verify_only and record == iso_path:
        logger.error(
            "%s is not an ISO image: it only says what the ISO was. A disc "
            "can be checked against it (add --verify-only), not burned from "
            "it. Nothing was burned.", iso_path)
        return 1
    if not iso_path.exists() and (record is None or not verify_only):
        logger.error(f"ISO file not found: {iso_path}")
        return 1
    # What the ISO must be is said there: the text names that file.
    said_in = record or sidecar_path(iso_path)

    # #1299: the staged ISO's hash and location, when they came with it.
    try:
        staged = (read_checking_file(record) if record is not None
                  else read_sidecar(iso_path))
    except IsoSidecarError as exc:
        if record is not None:
            logger.error(
                "%s, so the disc cannot be checked against it. Give another "
                "receipt of this disc, the ISO's .iso.staged file or the "
                "ISO. Nothing was checked.", exc)
            return 1
        logger.error(
            "%s. It says what the staged ISO must be, so the ISO may be "
            "damaged too: copy both files again from the computer that "
            "staged them. Nothing was burned or checked.", exc,
        )
        return 1
    location = args.location or (staged.location if staged else "") or None
    if (staged is not None and staged.location and location != staged.location
            and not getattr(args, "allow_other_location", False)):
        logger.error(
            "--location says %s, but this %s for location %s "
            "(%s). Leave out --location to use %s. If this disc really is "
            "for %s, run again with --allow-other-location. Nothing was "
            "burned or checked.",
            location, "ISO was staged" if record is None else "disc is",
            staged.location, said_in, staged.location, location,
        )
        return 1
    if emit_receipt is not None and not location:
        logger.error("--location is required when --emit-receipt is given.")
        return 2
    if verify_only and not args.verify:
        logger.error("--verify-only checks the disc; it cannot be combined "
                     "with --no-verify.")
        return 2
    if not verify_only:
        # #862: an ISO still in the staging folder of a killed stage.
        from lcsas.burn.orchestrator import unfinished_stage_refusal_for_iso

        refusal = unfinished_stage_refusal_for_iso(iso_path)
        if refusal is not None:
            logger.error(refusal)
            return 1

    runner = SubprocessXorrisoRunner()
    # burn-iso is the portable half of the split workflow: it needs no
    # CATALOG, so it never opens one.  It does still read config — via
    # _resolve_device, which falls back to `--config`'s optical_device so
    # an owner who recorded the drive there need not repeat it as
    # --device on every burn.  That read happens only when --device was
    # not given and only when --config was: --device short-circuits
    # first, and _load_config_opt returns None without a --config.
    device = _resolve_device(args)
    # #1009: no drive at that path is said up front, before the ISO is
    # hashed and before xorriso prints its own lines about it.
    if not os.path.exists(device):
        logger.error("%s", _no_drive_message(device))
        return 1

    # #514: the parent directory was the default label, but `lcsas stage`
    # writes <session>/<LABEL>.iso, so that gave the session name and the
    # identity check below then failed.  The ISO's PVD volume ID is the
    # label it was mastered with, wherever the file sits.
    volume_id = (_iso_volume_id(iso_path) if record is None or staged is None
                 else staged.volume_label)
    if args.label and volume_id and args.label != volume_id:
        # The disc is identified by the ISO's volume ID after the burn, so
        # another --label was refused only once the disc was spent.
        logger.error(
            "--label says %s, but %s holds the volume %s. Leave --label "
            "out: it is only for an ISO that has no volume ID. Nothing was "
            "burned or read.", args.label, record or iso_path, volume_id)
        return 1
    label = args.label or volume_id or iso_path.parent.name
    from lcsas.db.meta_discs import META_LABEL

    # #1318: 'stage' writes the .iso.staged file when the whole stage has
    # finished, just before session.json.  A data ISO without it cannot
    # be checked against what was staged, and may be one of a stage that
    # was killed: its disc would list backups whose packs are on no disc
    # (#862), and here no catalog says so.  A META ISO has no such file.
    if (staged is None and label != META_LABEL and not verify_only
            and not getattr(args, "allow_no_staged_file", False)):
        logger.error(
            "There is no %s beside the ISO. 'lcsas stage' writes that file "
            "when the stage has finished, so without it this copy cannot "
            "be checked against the ISO that was staged, and its stage may "
            "not have finished. Copy the ISO again together with that "
            "file. If the computer that staged it has no such file either, "
            "run 'lcsas status' there: it says what to do with that burn "
            "session. Nothing was burned. To burn the ISO as it is (one "
            "staged by a release that wrote no such file, or not staged by "
            "LCSAS), run again with --allow-no-staged-file.",
            sidecar_path(iso_path).name,
        )
        return 1

    # Hash before burn — cheap insurance against the file changing under
    # us, and the hash the disc is read back against (#664).
    iso_sha256 = ""
    iso_size_bytes: int | None = None
    if record is not None and staged is not None:
        iso_sha256 = staged.iso_sha256
        iso_size_bytes = staged.iso_size_bytes
    elif emit_receipt is not None or args.verify or staged is not None:
        from lcsas.utils.hashing import sha256_file
        iso_sha256 = sha256_file(iso_path)
        iso_size_bytes = iso_path.stat().st_size
    # #1299: a copy damaged on its way here would pass its own read-back,
    # and only the import would refuse it, after the disc is spent.
    if staged is not None and iso_sha256 != staged.iso_sha256:
        logger.error(
            "%s is not the ISO that was staged: its SHA-256 is %s, and %s "
            "says %s. The copy is damaged or is another ISO. Copy it again "
            "from the computer that staged it. Nothing was burned or "
            "checked.",
            iso_path, iso_sha256, sidecar_path(iso_path), staged.iso_sha256,
        )
        return 1
    # #1312: one session's volumes may be on different disc sizes.
    if staged is not None and staged.media_type and not verify_only:
        from lcsas.config.media import media_type_text
        logger.info("This ISO was staged for the media type %s.",
                    media_type_text(staged.media_type))

    if staged is None and label != META_LABEL:
        # Only --verify-only and --allow-no-staged-file come here (#1318).
        logger.warning(
            "WARNING: there is no %s beside the ISO, so this copy cannot be "
            "checked against the ISO that was staged. If the ISO was copied "
            "from another computer, compare its sha256sum on both before "
            "you burn it.", sidecar_path(iso_path).name,
        )

    # #675: settle where the receipt goes, and refuse a clash, BEFORE the
    # burn: a refusal after it would leave a disc with no receipt.
    out_path: Path | None = None
    if emit_receipt is not None:
        from lcsas.burn.receipt import (
            burn_iso_receipt_path,
            overwrite_refusal,
            receipt_now,
        )

        assert location is not None  # refused above
        out_path = burn_iso_receipt_path(
            str(emit_receipt), label, location,
            checked_date=receipt_now() if record is not None else None)
        if (record is not None and out_path.exists()
                and out_path.samefile(record)):
            logger.error(
                "--emit-receipt names %s, the file the disc is checked "
                "against; it is kept as it is. Give --emit-receipt a folder "
                "or another file name. Nothing was checked.", record)
            return 1
        refusal = overwrite_refusal(out_path, label, location)
        if refusal is not None:
            logger.error(refusal)
            return 1

    if verify_only:
        logger.info(
            f"--verify-only: checking the disc in {device} against "
            f"{iso_path if record is None else f'the checksum in {record}'}"
            f"; nothing is burned."
        )
    else:
        # FUP-01 mitigation 2: blank-media pre-check (behind --verify). A
        # disc that already carries data is refused before the burn, not
        # after.
        if args.verify:
            from lcsas.iso.xorriso import MediaStatus
            status = runner.media_status(device=device)
            if status is MediaStatus.CLOSED:
                logger.error(
                    "Disc in %s is not blank (it already contains data). "
                    "Remove it and insert a blank disc.", device,
                )
                return 1
            if status is MediaStatus.UNKNOWN:
                if not os.path.exists(device):
                    # #1009: no drive there, so nothing to burn on.
                    logger.error("%s", _no_drive_message(device))
                    return 1
                logger.warning(
                    "Could not determine the media status of %s — "
                    "proceeding anyway.", device,
                )

        logger.info(f"Burning {iso_path} to {device} ...")
        import subprocess
        try:
            runner.burn_iso(iso_path, device=device)
        except subprocess.CalledProcessError as exc:
            # #1009: said as one error, not "Unexpected error".
            if not os.path.exists(device):
                logger.error("%s", _no_drive_message(device))
            else:
                # #1314: what to do with the disc, as after a failed
                # read-back.
                logger.error(
                    "The burn to %s failed (xorriso exit %s; its messages "
                    "are above). No receipt was written. If the drive "
                    "wrote anything, that disc is spoiled: do not write a "
                    "label on it and do not keep it with the others. Run "
                    "the same command again with a new blank.",
                    device, exc.returncode,
                )
            return 1
        logger.info("Burn complete.")

    # None = not verified (--no-verify).  It used to default to True, so a
    # disc never read back imported as VERIFIED (#514).
    verify_passed: bool | None = None
    device_sha256: str | None = None
    if args.verify:
        logger.info(f"Verifying disc on {device} ...")
        verify_passed, device_sha256, unseen = _burn_iso_readback(
            runner, device, label, iso_sha256, iso_size_bytes,
            just_burned=not verify_only, location=location,
            against="the ISO" if record is None else "the recorded checksum",
        )
        if unseen:
            # #1318: not a failed disc, so no FAILED receipt: imported,
            # it would put the volume back in the pool while a good disc
            # of it may exist (after a burn), or count against a disc
            # that was never read (--verify-only on an empty drive).
            logger.error("  Verify: NOT DONE")
            return 1
        logger.log(logging.INFO if verify_passed else logging.ERROR,
                   "  Verify: %s", "PASS" if verify_passed else "FAIL")

    if out_path is not None:
        from lcsas.burn.receipt import BurnIsoCheck, BurnReceipt, receipt_now

        assert location is not None  # refused above
        BurnReceipt(
            volume_label=label,
            session_id=(args.session
                        or (staged.session_id if staged is not None else "")),
            location=location,
            device=device,
            # A receipt is a file, not the catalog: its burn date keeps the
            # format receipts always had (microseconds), and import copies
            # it to the disc record through to_utc_iso, as it always did.
            burn_date=receipt_now(),
            iso_sha256=iso_sha256,
            iso_size_bytes=iso_size_bytes,
            verify_passed=verify_passed,
            burn_iso=BurnIsoCheck(device_sha256=device_sha256,
                                  verify_only=verify_only),
        ).write(out_path)
        logger.info(f"Receipt written: {out_path}")

    if verify_passed is False:
        if not verify_only:
            logger.error("Do not write a label on this disc and do not keep "
                         "it with the others: it failed its check.")
        return 1
    # #1299: last, where it is read: 'burn' says it after each disc, and
    # an heir finds the newest disc by what is written on it.
    from lcsas.burn.orchestrator import write_on_disc_text

    logger.info(write_on_disc_text(label, location))
    if label == META_LABEL:
        # #1223: burn-iso never opens a catalog (it often runs on another
        # computer), so it says how to record the disc.
        where = shlex.quote(location) if location else "<where it is kept>"
        if verify_only:
            # 'meta record' adds a disc each time, so a disc that was only
            # read again must not be recorded again.
            logger.info(
                "If this disc is already in the catalog, there is nothing "
                "to record: 'lcsas location discs LOCATION' lists the discs "
                "at a location. If it is not, record it on the computer "
                "that has the catalog, with the date it was burned:\n"
                "    lcsas meta record --location %s "
                "--burn-date <YYYY-MM-DD>", where)
        else:
            logger.info(
                "Write today's date below it. Then record the disc, on the "
                "computer that has the catalog:\n"
                "    lcsas meta record --location %s", where)
    return 0


def _is_block_device(device: str) -> bool:
    """True when *device* is a block device: a drive, which may have a
    tray.  A plain file (an image, a test's stand-in) has none."""
    try:
        return stat.S_ISBLK(os.stat(device).st_mode)
    except OSError:
        return False


#: #1318: how long burn-iso waits for the drive to show the disc after
#: the tray was opened and closed (a 100 GB disc can take a minute to be
#: recognised; a tray closed by hand takes the owner's time too), and
#: how often it asks.
_RELOAD_WAIT_S = 180.0
_RELOAD_POLL_S = 3.0


def _reload_disc(
    runner: XorrisoRunner,
    device: str,
    *,
    wait_s: float | None = None,
    poll_s: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Open and close the tray, then wait until the drive shows the disc
    (#1318): what the read-back does when the drive did not show the disc
    it has just burned (:func:`_burn_iso_readback`).

    Some drives keep reporting the blank (its size, no volume ID) until
    the medium is loaded anew.  Not done after every burn: the tray of
    most slim drives is closed by hand, so the owner would push it for
    every disc.  Best effort: a drive whose tray does not open by
    command, or a computer without ``eject``, is left as it is.  Returns
    True when the tray was opened.
    """
    from lcsas.burn import operator

    if not _is_block_device(device) or not operator.eject_tray(device):
        return False
    wait_s = _RELOAD_WAIT_S if wait_s is None else wait_s
    poll_s = _RELOAD_POLL_S if poll_s is None else poll_s
    if operator.close_tray(device):
        logger.info("Opened and closed the tray of %s, so that the drive "
                    "reads the new disc afresh. Waiting for the disc ...",
                    device)
    else:
        logger.info("The tray of %s is open and does not close by itself: "
                    "push it closed now, with the disc in it. The check "
                    "starts again when the drive shows the disc (it waits "
                    "up to %d minutes).",
                    device, int(wait_s // 60))
    deadline = clock() + wait_s
    while not runner.read_disc_volume_id(device=device):
        if clock() >= deadline:
            break
        sleep(poll_s)
    return True


def _not_loaded_yet(check: DiscCheck, not_seen: str) -> str:
    """*not_seen* in the words for a disc read before the tray was opened
    and closed: a drive that ends early then still shows the blank, so
    "truncated burn?" would call a good disc ruined.  The full words stay
    for a disc that ends early after that step (#1303)."""
    from lcsas.burn.device_verify import ReadBackError

    if isinstance(check.error, ReadBackError) and check.error.short:
        return f"it shows only {check.error.offset:,} bytes of it"
    return not_seen


def _new_disc_not_seen(check: DiscCheck) -> str | None:
    """Why a read-back straight after a burn says nothing about the disc
    (#1318), or None when it does.

    The drive showed no disc (no volume ID could be read), nothing at
    all could be read from it, or it ended before the image's length (it
    reports another size than the disc just written has).  That is what
    a drive gives that has not loaded the new disc yet.  A read that got
    data and then failed, or data that differs, is a result about the
    disc.
    """
    from lcsas.burn.device_verify import ReadBackError
    from lcsas.burn.disc_check import Found

    if check.found is Found.WRONG_DISC and not check.disc_id:
        return "it reports no disc, or one with no volume ID"
    if check.found is Found.READ_ERROR and isinstance(
            check.error, ReadBackError) and (
                check.error.short or check.error.offset == 0):
        return str(check.error)
    return None


def _burn_iso_readback(
    runner: XorrisoRunner,
    device: str,
    label: str,
    iso_sha256: str,
    iso_size_bytes: int | None,
    *,
    just_burned: bool = False,
    location: str | None = None,
    against: str = "the ISO",
) -> tuple[bool, str | None, bool]:
    """burn-iso's check of the disc in *device* against the ISO (#664).
    *against* names what the hash and size come from: the ISO, or a file
    that recorded them (#1216).

    The same steps as the direct burn path
    (:func:`~lcsas.burn.disc_check.check_disc`): the PVD volume ID equals
    *label* (FUP-01: the right disc), then exactly *iso_size_bytes* read
    back from the device must have the ISO's SHA-256.  That read covers
    every byte of the image, so no separate ``xorriso -check_media`` pass
    runs (#1081: it doubled the time and its fixed timeout failed good
    BD50/BDXL discs).  Returns ``(passed, hash read back, not seen)``;
    the hash is None when the read-back did not run or failed.

    #1318: with *just_burned* (the read-back straight after the burn),
    a drive that shows no disc, or not the one just written
    (:func:`_new_disc_not_seen`), is not a failed disc.  The disc is read
    at once, as it always was; only when the drive does not show it is
    the tray opened and closed (:func:`_reload_disc`) and the disc read
    once more.  If the drive still does not show it (or its tray could
    not be opened), *not seen* is True, the message says to open and
    close the tray and to check the disc with ``--verify-only``, and the
    caller writes no receipt.  A read that got data and found it wrong
    is a failed disc, the first time: the tray is not touched.

    Without *just_burned* (``--verify-only``: a disc the owner put in),
    a drive that shows no disc at all (no volume ID could be read: an
    empty tray, a drive that has not noticed the disc) has checked
    nothing either: *not seen* is True and no receipt is written.  Its
    receipt, imported, would count as a failed check of the disc in
    service at *location*, or put the volume back in the pool.  The
    message says to check the disc is in and to run the command again,
    and what to do with a disc no drive shows.  The tray is not touched:
    the owner loaded the disc.  A disc that is seen and reads short or
    wrong is a failed check, with its receipt.
    """
    from lcsas.burn.disc_check import Found, RecordedImage, check_disc

    def read() -> DiscCheck:
        return check_disc(
            runner, device, label,
            # An empty ISO has nothing to compare the disc with.
            lambda: RecordedImage(iso_sha256 or None, iso_size_bytes or None),
        )

    check = read()
    not_seen = _new_disc_not_seen(check) if just_burned else None
    if not_seen is not None:
        logger.info(
            "The drive %s does not show the new disc yet (%s). That says "
            "nothing bad about the disc: some drives need the tray opened "
            "and closed first.",
            device, _not_loaded_yet(check, not_seen))
        if _reload_disc(runner, device):
            logger.info("Reading the disc once more ...")
            check = read()
            not_seen = _new_disc_not_seen(check)
        else:
            # No tray step was made: still nothing bad about the disc.
            not_seen = _not_loaded_yet(check, not_seen)
    if not_seen is not None:
        logger.error(
            "The drive %s did not show the disc it has just burned: %s. "
            "That does not say the disc is bad: many drives show a new "
            "disc only after the tray was opened and closed. Do not throw "
            "the disc away, and do not write a label on it yet. Open and "
            "close the tray, wait until the drive is quiet, then run the "
            "same command again with --verify-only added: it burns "
            "nothing and checks this disc. No receipt was written.",
            device, not_seen,
        )
        return False, None, True
    if (not just_burned and check.found is Found.WRONG_DISC
            and not check.disc_id):
        logger.error(
            "The drive %s shows no disc (no volume ID could be read), so "
            "nothing was checked. That does not say the disc is bad. "
            "Check that the disc is in the drive, open and close the "
            "tray, wait until the drive is quiet, then run the same "
            "command again. No receipt was written. If the drive, and "
            "another one, still shows no disc with the disc in it, the "
            "disc cannot be read: record that on the server with 'lcsas "
            "verify %s --mark-failed --location %s'.",
            device, label, location or "<location>",
        )
        return False, None, True
    if check.found is Found.WRONG_DISC:
        logger.error(
            "Disc in %s identifies as '%s' — expected '%s'. "
            "Wrong disc?", device, check.disc_id, label,
        )
        return False, None, False
    if check.found in (Found.NO_HASH, Found.NO_SIZE):
        logger.error("The ISO is empty; there is nothing to compare the "
                     "disc with.")
        return False, None, False
    if check.found is Found.READ_ERROR:
        logger.error(f"Reading the disc back from {device} failed: "
                     f"{check.error}")
        return False, None, False
    device_sha256 = check.device_sha256 or ""
    if check.found is not Found.MATCH:
        logger.error(
            f"The disc in {device} does not match {against}: read back "
            f"SHA-256 {device_sha256}, ISO SHA-256 {iso_sha256}."
        )
        return False, device_sha256, False
    logger.info(f"  Read back {iso_size_bytes:,} bytes; SHA-256 matches "
                f"{against} ({device_sha256[:16]}..).")
    return True, device_sha256, False


def _iso_volume_id(iso_path: Path) -> str | None:
    """The ISO 9660 primary volume descriptor's volume identifier, or None.

    lcsas masters every image with its volume label as the PVD volume ID
    (and burn-iso's identity check compares the burned disc against it),
    so this names the volume whatever the file is called (#514).
    """
    try:
        with open(iso_path, "rb") as f:
            for sector in range(16, 48):          # descriptors from LBA 16
                f.seek(sector * 2048)
                desc = f.read(2048)
                if len(desc) < 72 or desc[1:6] != b"CD001":
                    return None
                if desc[0] == 1:                  # primary volume descriptor
                    vid = desc[40:72].decode("ascii", "replace").strip(" \x00")
                    return vid or None
                if desc[0] == 255:                # set terminator
                    return None
    except OSError:
        return None
    return None
