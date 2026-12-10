"""``lcsas burn`` and ``lcsas burn-iso``."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import TYPE_CHECKING

from lcsas.cli.common import (
    _load_config_opt,
    _log_no_config,
    _no_drive_message,
    _open_catalog,
    _resolve_device,
    _validate_config_or_exit,
)
from lcsas.log import get_logger

if TYPE_CHECKING:
    import sqlite3

    from lcsas.burn.next_step import SplitAfterStage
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
        return 1

    with _open_catalog(args, config) as conn:
        orch = BurnOrchestrator(
            config, conn,
            SubprocessXorrisoRunner(tmpdir=config.staging_path),
            SubprocessDVDisasterRunner(tmpdir=config.staging_path),
        )

        picked = _session_to_burn(conn, args)
        if picked is None:
            return 1
        session_ref, _ = picked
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
                logger.error(str(exc))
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
        # again costs little.
        late = _split_after_stage_of(conn, session_id, location,
                                     reburn=getattr(args, "reburn", False))
        if late:
            from lcsas.burn.next_step import split_after_stage_text

            for found in late:
                logger.error("%s Nothing was burned.",
                             split_after_stage_text(found))
            return 1

        device = _resolve_device(args, config)
        if not os.path.exists(device):
            logger.error("%s", _no_drive_message(device))
            return 1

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

    if not receipts:
        # #814: every volume already has a verified disc there.
        return 0
    logger.info(f"Burned {len(receipts)} volume(s) to {location}:")
    for r in receipts:
        if r.verify_passed:
            logger.info(f"  {r.volume_label} → {r.pack_count} packs")
        else:
            logger.error(
                f"  {r.volume_label} → VERIFY FAILED — no disc recorded; "
                f"needs re-burn at {location}"
            )
    failed = [r for r in receipts if not r.verify_passed]
    if failed:
        # BURN-05: the session stays PARTIAL; re-burning at the same
        # location records the disc normally once verification passes.
        logger.error(
            "%d volume(s) failed verification — session %s is PARTIAL. "
            "Inspect the disc/drive and re-run: "
            "lcsas burn --session %s --location %s%s",
            len(failed), failed[0].session_id,
            failed[0].session_id, location,
            # #1090: the re-run needs the same confirmation.
            " --allow-other-location"
            if getattr(args, "allow_other_location", False) else "",
        )
        return 1
    # BURN-06: ISOs persist so the same session can be burned at more
    # locations; cleanup is the explicit `stage --clean` step.
    sid = receipts[0].session_id
    logger.info(
        "The ISOs of burn session %s are kept in the staging area, so "
        "the same volumes can be burned for another location with: "
        "lcsas burn --session %s --location <location>",
        sid, sid,
    )
    logger.info(
        "When every location has its discs, remove the ISOs with: "
        "lcsas stage --clean --session %s", sid,
    )
    return 0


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
    """
    from lcsas.db.first_disc import needs_first_disc, staged_elsewhere
    from lcsas.db.sessions import get_session_volumes
    from lcsas.db.volumes import get_volume_by_id

    first = [
        vol for vol in (get_volume_by_id(conn, sv.volume_id)
                        for sv in get_session_volumes(conn, session_id))
        if needs_first_disc(vol) and vol.location
    ]
    staged_for = sorted({vol.location for vol in first})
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
    elsewhere = [vol for vol in first if staged_elsewhere(vol, location)]
    if elsewhere and not getattr(args, "allow_other_location", False):
        places = ", ".join(sorted({v.location for v in elsewhere}))
        logger.error(
            "%s %s staged for %s, not %s: a volume's first disc is recorded "
            "at the location it was staged for. Nothing was burned.",
            ", ".join(v.label for v in elsewhere),
            "was" if len(elsewhere) == 1 else "were", places, location,
        )
        if len(staged_for) == 1:
            logger.error("To burn them for %s: lcsas burn --session %s",
                         staged_for[0], session_id)
        logger.error(
            "If these discs really are to be kept at %s, run the same "
            "command again with --allow-other-location.", location,
        )
        return None
    return location


def _session_to_burn(
    conn: sqlite3.Connection, args: argparse.Namespace,
) -> tuple[str, str | None] | None:
    """The burn session ``burn`` works on (#1009), or None after saying why.

    ``--session`` names it (an id or 'latest'): ``(ref, None)``.  Without
    it, the one session waiting to be burned is taken, with the location
    it was staged for: ``(id, location)``.  With none or several waiting,
    nothing is guessed: the full command for each is printed.
    """
    from lcsas.burn.next_step import burn_command, kept_sessions, waiting_sessions

    if args.session:
        # Resolved by the burn itself, as before #1009.
        return str(args.session), None
    waiting = waiting_sessions(conn)
    if len(waiting) == 1:
        ws = waiting[0]
        logger.info("Burn session %s is the one waiting to be burned "
                    "(%s; for location %s).", ws.session_id,
                    ", ".join(ws.labels), args.location or ws.location)
        return ws.session_id, ws.location
    if waiting:
        logger.error(
            "%d burn sessions are waiting to be burned; name one with "
            "--session:", len(waiting),
        )
        for ws in waiting:
            logger.error("  %s    (%s)",
                         burn_command(ws.session_id,
                                      args.location or ws.location),
                         ", ".join(ws.labels))
        return None
    kept = kept_sessions(conn)
    if kept:
        logger.error(
            "No burn session is waiting to be burned. These sessions' ISOs "
            "are still in the staging area, to burn discs for another "
            "location; name one with --session:"
        )
        for ws in kept:
            logger.error("  %s    (%s)",
                         burn_command(ws.session_id,
                                      args.location or "<location>"),
                         ", ".join(ws.labels))
        return None
    logger.error(
        "No burn session is waiting to be burned. Stage one first with: "
        "lcsas stage"
    )
    return None


def _split_after_stage_of(
    conn: sqlite3.Connection, session_id: str, location: str,
    *, reburn: bool,
) -> list[SplitAfterStage]:
    """*session_id*, if it was staged before a password split (#1009).

    Its volumes that never burned, as ``status`` sees them (``session
    abort`` removes those), and #1144 its burned volumes that a burn at
    *location* would burn again from their kept ISOs.
    """
    from lcsas.burn.next_step import (
        burned_split_after_stage,
        split_after_stage,
        waiting_sessions,
    )

    found = split_after_stage(conn, [
        ws for ws in waiting_sessions(conn) if ws.session_id == session_id])
    burned = burned_split_after_stage(conn, session_id, location,
                                      reburn=reburn)
    return found + ([burned] if burned is not None else [])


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

    The location the discs would be recorded at, the drive, each volume
    with its media type and whether it would be skipped, and how many
    blank discs of which type the burn needs.  Nothing is touched.
    """
    from lcsas.burn.next_step import burn_command, split_after_stage_text
    from lcsas.config.media import MediaType
    from lcsas.db.queries import get_lost_volume_ids, volume_display_status
    from lcsas.db.sessions import get_session_volumes
    from lcsas.db.volume_copies import has_verified_disc_at
    from lcsas.db.volumes import get_volume_by_id

    vols = get_session_volumes(conn, session_id)
    lost_ids = get_lost_volume_ids(conn)
    reburn = getattr(args, "reburn", False)
    device = _resolve_device(args, config)
    logger.info(f"[DRY RUN] Session {session_id}: {len(vols)} volume(s)")
    logger.info(f"  Location: {location} (the discs would be recorded there)")
    if new_location:
        # #1086: a dry run creates nothing.
        logger.info(f"  {location} is not registered yet: the burn "
                    f"(--create-location) would register it.")
    drive = "" if os.path.exists(device) else (
        "  (that path does not exist now: a burn would stop)")
    logger.info(f"  Device:   {device}{drive}")
    blanks: dict[str, int] = {}
    skipped = 0
    stops = 0
    for sv in vols:
        vol = get_volume_by_id(conn, sv.volume_id)
        shown = volume_display_status(vol, lost_ids)
        # #814: what a real run would skip.
        skip = (
            "" if reburn
            or not has_verified_disc_at(conn, sv.volume_id, location)
            else f"  (verified disc at {location}: skipped)"
        )
        if skip:
            skipped += 1
        elif not Path(sv.iso_path).is_file():
            # #968: what the real burn stops on.
            stops += 1
            skip = (
                "  (its ISO is gone: the session's staging area was "
                "cleaned; a burn stops here. Stage it again with "
                f"'lcsas stage --for-location {location}')"
            )
        else:
            blanks[vol.media_type] = blanks.get(vol.media_type, 0) + 1
        logger.info(f"  {vol.label}  status={shown}{skip}")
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
    if skipped:
        logger.info(f"  Skipped: {skipped} volume(s) already have a verified "
                    f"disc at {location} (--reburn burns them again).")
    if stops:
        logger.info(f"  Stops: {stops} volume(s) have no ISO to burn.")
    # #1009: discs whose texts predate a password split; the real burn
    # refuses the session.
    for found in _split_after_stage_of(conn, session_id, location,
                                       reburn=reburn):
        logger.warning("WARNING: %s A burn refuses this session.",
                       split_after_stage_text(found))
    logger.info(
        f"[DRY RUN] Nothing was burned. To burn: "
        f"{burn_command(session_id, location)}"
        f"{' --reburn' if reburn else ''}"
    )
    return 0


def cmd_burn_iso(args: argparse.Namespace) -> int:
    """Burn a single ISO file to optical media (standalone).

    With ``--verify-only`` nothing is burned: the disc already in the drive
    is checked against the ISO and a receipt is written for it, which
    replaces a receipt that was lost (#673).
    """
    from datetime import UTC, datetime

    from lcsas.iso.xorriso import SubprocessXorrisoRunner

    iso_path = args.iso_path
    if not iso_path.exists():
        logger.error(f"ISO file not found: {iso_path}")
        return 1

    emit_receipt = getattr(args, "emit_receipt", None)
    verify_only = bool(getattr(args, "verify_only", False))
    if emit_receipt is not None and not args.location:
        logger.error("--location is required when --emit-receipt is given.")
        return 1
    if verify_only and not args.verify:
        logger.error("--verify-only checks the disc; it cannot be combined "
                     "with --no-verify.")
        return 1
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

    # Hash before burn — cheap insurance against the file changing under
    # us, and the hash the disc is read back against (#664).
    iso_sha256 = ""
    iso_size_bytes: int | None = None
    if emit_receipt is not None or args.verify:
        from lcsas.utils.hashing import sha256_file
        iso_sha256 = sha256_file(iso_path)
        iso_size_bytes = iso_path.stat().st_size

    # #514: the parent directory was the default label, but `lcsas stage`
    # writes <session>/<LABEL>.iso, so that gave the session name and the
    # identity check below then failed.  The ISO's PVD volume ID is the
    # label it was mastered with, wherever the file sits.
    label = args.label or _iso_volume_id(iso_path) or iso_path.parent.name

    # #675: settle where the receipt goes, and refuse a clash, BEFORE the
    # burn: a refusal after it would leave a disc with no receipt.
    out_path: Path | None = None
    if emit_receipt is not None:
        out_path = _receipt_out_path(str(emit_receipt), label, args.location)
        refusal = _receipt_overwrite_refusal(out_path, label, args.location)
        if refusal is not None:
            logger.error(refusal)
            return 1

    if verify_only:
        logger.info(
            f"--verify-only: checking the disc in {device} against "
            f"{iso_path}; nothing is burned."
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
                logger.error(
                    "The burn to %s failed (xorriso exit %s; its messages "
                    "are above).",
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
        verify_passed, device_sha256 = _burn_iso_readback(
            runner, device, label, iso_sha256, iso_size_bytes,
        )
        logger.info(f"  Verify: {'PASS' if verify_passed else 'FAIL'}")

    if out_path is not None:
        receipt = {
            "volume_label": label,
            "session_id": args.session,
            "location": args.location,
            "device": device,
            # A receipt is a file, not the catalog: its burn date keeps the
            # format receipts always had (microseconds), and import copies
            # it to the disc record through to_utc_iso, as it always did.
            "burn_date": datetime.now(UTC).isoformat(),
            "iso_sha256": iso_sha256,
            "iso_size_bytes": iso_size_bytes,
            "verify_passed": verify_passed,
            # #664: SHA-256 of the bytes read back from the disc (null when
            # nothing was read back).
            "device_sha256": device_sha256,
            # #673: true when this run checked a disc burned earlier instead
            # of burning one (a receipt that replaces a lost one).
            "verify_only": verify_only,
        }
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(receipt, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        logger.info(f"Receipt written: {out_path}")

    if verify_passed is False:
        return 1

    return 0


def _burn_iso_readback(
    runner: XorrisoRunner,
    device: str,
    label: str,
    iso_sha256: str,
    iso_size_bytes: int | None,
) -> tuple[bool, str | None]:
    """burn-iso's check of the disc in *device* against the ISO (#664).

    The same steps as the direct burn path (``_verify_burned_disc``): the
    PVD volume ID equals *label* (FUP-01: the right disc), then exactly
    *iso_size_bytes* read back from the device must have the ISO's
    SHA-256.  That read covers every byte of the image, so no separate
    ``xorriso -check_media`` pass runs (#1081: it doubled the time and
    its fixed timeout failed good BD50/BDXL discs).  Returns ``(passed,
    hash read back)``; the hash is None when the read-back did not run or
    failed.
    """
    from lcsas.burn.device_verify import read_device_sha256

    disc_id = runner.read_disc_volume_id(device=device)
    if disc_id != label:
        logger.error(
            "Disc in %s identifies as '%s' — expected '%s'. "
            "Wrong disc?", device, disc_id, label,
        )
        return False, None
    if not iso_sha256 or not iso_size_bytes:
        logger.error("The ISO is empty; there is nothing to compare the "
                     "disc with.")
        return False, None
    try:
        device_sha256 = read_device_sha256(device, iso_size_bytes)
    except (OSError, ValueError) as exc:
        logger.error(f"Reading the disc back from {device} failed: {exc}")
        return False, None
    if device_sha256 != iso_sha256:
        logger.error(
            f"The disc in {device} does not match the ISO: read back "
            f"SHA-256 {device_sha256}, ISO SHA-256 {iso_sha256}."
        )
        return False, device_sha256
    logger.info(f"  Read back {iso_size_bytes:,} bytes; SHA-256 matches "
                f"the ISO ({device_sha256[:16]}..).")
    return True, device_sha256


def _receipt_out_path(target: str, label: str, location: str) -> Path:
    """Where ``burn-iso --emit-receipt TARGET`` writes the receipt (#675).

    TARGET is a folder when it is one, when it ends in a path separator,
    or when it does not exist and has no file extension: the receipt is
    then ``<label>_<location>.json`` inside it (the folder is created when
    the receipt is written).  Any other TARGET is the receipt file itself.
    """
    path = Path(target)
    seps = tuple(s for s in (os.sep, os.altsep) if s)
    if path.is_dir() or target.endswith(seps) or (
        not path.exists() and not path.suffix
    ):
        from lcsas.utils.labels import file_name_part

        return path / f"{file_name_part(label)}_{file_name_part(location)}.json"
    return path


def _receipt_overwrite_refusal(
    out_path: Path, label: str, location: str,
) -> str | None:
    """Why the receipt may not be written to *out_path*, or None (#675).

    A file already there may only be replaced by a receipt for the same
    volume and location (a re-run); anything else is another disc's
    receipt, or not a receipt at all, and is kept.  The folder the receipt
    goes in must be one, or be creatable: a file in its place (e.g. a
    'receipts' file written before #675) is refused too.
    """
    ancestor = out_path.parent
    while not ancestor.exists() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    if ancestor.exists() and not ancestor.is_dir():
        return (
            f"{ancestor} is a file, not a folder, so the receipt cannot be "
            f"written in it.  Move that file aside or give --emit-receipt "
            f"another folder.  Nothing was burned or checked."
        )
    if not out_path.exists():
        return None
    existing: object = None
    if out_path.is_file():
        try:
            with open(out_path, encoding="utf-8") as f:
                existing = json.load(f)
        except (OSError, ValueError):
            existing = None
    if isinstance(existing, dict) and (
        existing.get("volume_label") == label
        and existing.get("location") == location
    ):
        return None
    if isinstance(existing, dict) and "volume_label" in existing:
        owner = (f"the receipt of volume '{existing.get('volume_label')}' "
                 f"at '{existing.get('location')}'")
    else:
        owner = "not a receipt of this volume"
    return (
        f"{out_path} already exists and is {owner}; refusing to overwrite "
        f"it.  Give --emit-receipt a folder (for example 'receipts/') or "
        f"another file name.  Nothing was burned or checked."
    )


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
