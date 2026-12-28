"""``lcsas verify``."""

from __future__ import annotations

import argparse
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any, Final

from lcsas.cli.common import (
    _load_config_opt,
    _open_catalog,
    _resolve_db_path,
    _resolve_device,
    _unknown_location_msg,
)
from lcsas.exceptions import EccImageError, ToolError
from lcsas.log import get_logger

logger = get_logger()

#: ``--iso`` given with no PATH: check the ISO image staged for the volume
#: (argparse stores this object itself, so it is matched by identity).
ISO_FROM_SESSION: Final = Path("<the ISO image staged for the volume>")


def _checks_iso(args: argparse.Namespace) -> bool:
    """``--iso`` was given: check ISO images, read no disc (#1009).

    ``lcsas verify``, unqualified, reads the disc back (CONTEXT.md:
    "Verify"); before rc15 it checked the ISO image unless ``--disc``
    was given.
    """
    return getattr(args, "iso", None) is not None


def _no_disc_read(
    command: str, checked: str | None = None, discs: str = "a disc",
) -> str:
    """The last line of every check that read no disc (#1005).

    With ``--iso``, ``lcsas verify`` checks ISO images in the staging
    area.  "PASS" then says nothing about a burned disc, and "ISO file
    not found" does not mean a disc failed: the line says so, and names
    *command*, which reads *discs* back.  *checked* is what was checked
    (None when nothing was).
    """
    head = f"Checked {checked}. " if checked else ""
    return f"{head}No disc was read. To read {discs} back: {command}"


def _check_disc_for_volume(
    conn: sqlite3.Connection,
    volume_id: int,
    label: str,
    device: str,
) -> str:
    """FMA-03 disc check chain: identity gate → device hash (BURN-04), as
    :func:`~lcsas.burn.disc_check.check_disc` runs it for every reader.

    Returns ``"PASS"``, ``"FAIL"``, ``"UNREADABLE"``, ``"NO_DISC"`` or
    ``"WRONG_DISC"``.  WRONG_DISC means the disc in the drive is
    (provably) another one, and NO_DISC that no written disc was found
    in the drive (none, a blank, or a drive xorriso cannot classify) —
    the owner's mistake, not evidence about the volume's burned disc, so
    callers must record NOTHING for them.  UNREADABLE (#1084): the drive
    holds a written disc whose Volume ID cannot be read — the rotted
    disc a check exists to find; callers record it as a failure.

    The image's hash and length are the ones on record
    (:func:`~lcsas.burn.disc_check.recorded_image`).  The read-back reads
    every byte of the image, so ``xorriso -check_media`` (readability
    only: any readable disc in the tray passes it) runs only for a volume
    with no hash on record (a pre-Phase-13 volume), timed for the
    volume's medium (#1081).  A hash on record with no ISO byte length is
    a FAIL: -check_media alone is not enough evidence for it.
    """
    from lcsas.burn.disc_check import Found, check_disc, recorded_image
    from lcsas.iso.xorriso import MediaStatus, SubprocessXorrisoRunner

    def check_media(size_bytes: int) -> bool:
        return SubprocessXorrisoRunner().verify_disc(
            device=device, size_bytes=size_bytes,
        )

    runner = SubprocessXorrisoRunner()
    check = check_disc(
        runner, device, label,
        lambda: recorded_image(conn, volume_id, check_media),
    )
    found = check.found
    if found is Found.WRONG_DISC:
        if check.disc_id:
            logger.error(
                f"Disc in {device} identifies as '{check.disc_id}' — "
                f"expected '{label}'. Wrong disc? "
                f"Nothing was recorded."
            )
            return "WRONG_DISC"
        if runner.media_status(device=device) in (
            MediaStatus.CLOSED, MediaStatus.APPENDABLE,
        ):
            logger.error(
                f"The disc in {device} holds data, but its Volume ID "
                f"cannot be read: it may be damaged.  Expected "
                f"'{label}'.  Recorded as a failed check; clean the disc "
                f"and try it again, or in another drive."
            )
            return "UNREADABLE"
        logger.error(
            f"Could not read a Volume ID from the disc in "
            f"{device} — cannot confirm it is "
            f"'{label}'. Nothing was recorded."
        )
        return "NO_DISC"
    if found in (Found.NO_HASH_READ_OK, Found.NO_HASH_READ_FAILED):
        ok = found is Found.NO_HASH_READ_OK
        logger.info(f"  Disc verify (check_media): {'PASS' if ok else 'FAIL'}")
        if not ok:
            return "FAIL"
        logger.warning(
            "  No recorded ISO SHA-256 for %s (a volume staged by an "
            "early version) — device hash check skipped; the disc was "
            "only proved readable.",
            label,
        )
        return "PASS"
    if found is Found.NO_SIZE:
        logger.warning(
            "  cannot device-verify %s: no recorded ISO size (pre-upgrade "
            "session) and the ISO file is gone — NOT passing on "
            "check_media alone.",
            label,
        )
        return "FAIL"
    if found is Found.READ_ERROR:
        logger.error(f"  Device hash verify: FAIL (read error: {check.error})")
        return "FAIL"
    ok = found is Found.MATCH
    logger.info(f"  Device hash verify: {'PASS' if ok else 'FAIL'}")
    if not ok:
        expected = (check.image.sha256 if check.image else None) or ""
        device_hash = check.device_sha256 or ""
        logger.error(
            f"  device hash mismatch: expected {expected[:8]}.., "
            f"got {device_hash[:8]}.."
        )
        return "FAIL"
    return "PASS"


def _first_disc_refusal(
    conn: sqlite3.Connection,
    vol: Any,
    location: str | None,
    args: argparse.Namespace,
    *,
    check_hash: bool,
) -> str | None:
    """Why this check may not give *vol* its first disc, or None (#1080):
    :func:`~lcsas.db.first_disc.first_disc_refusal` with the command's
    ``--allow-*`` flags."""
    from lcsas.db.first_disc import first_disc_refusal

    return first_disc_refusal(
        conn, vol, location, check_hash=check_hash,
        allow_other_location=getattr(args, "allow_other_location", False),
        allow_incomplete_staging=getattr(args, "allow_incomplete_staging",
                                         False),
        allow_unhashed=getattr(args, "allow_unhashed", False),
    )


def _mark_verified(
    conn: sqlite3.Connection,
    label: str,
    args: argparse.Namespace,
    media_batch: str = "",
) -> int:
    """``lcsas verify <label> --mark-verified``: the owner states that a
    disc of the volume was checked elsewhere.

    A volume with no ACTIVE disc on record also needs ``--location``:
    VERIFIED with no disc anywhere would leave its packs looking archived
    on nothing (#673).  The disc is then recorded there, with the staged
    ISO's hash, and the volume is closed, as an imported receipt does.
    ``last_verified_at`` stays NULL: nothing here read the disc.

    The owner's word stands in for a receipt, so the receipt's checks
    apply (#1080): the location must be a registered one (nothing is
    created), and :func:`_first_disc_refusal` with the hash check.
    """
    from lcsas.db.lifecycle import VolumeLifecycle
    from lcsas.db.queries import get_lost_volume_ids, volume_display_status
    from lcsas.db.volume_copies import get_copies_for_volume
    from lcsas.db.volumes import get_volume_by_label

    location: str | None = args.location
    detail: str = args.detail
    vol = get_volume_by_label(conn, label)
    if vol is None:
        logger.error(f"Volume '{label}' not found.")
        return 1
    shown = volume_display_status(vol, get_lost_volume_ids(conn))
    if shown not in ("BURNED", "STAGING"):
        logger.error(
            f"Cannot mark volume {vol.label} VERIFIED: status is {shown} "
            f"(only BURNED or STAGING allowed)"
        )
        return 1

    active = get_copies_for_volume(conn, vol.volume_id)
    if not active and not location:
        logger.error(
            f"Volume {vol.label} has no disc recorded.  Give --location "
            f"to say where its disc is kept, and that disc is recorded.  "
            f"To check the disc itself, use 'lcsas burn-iso --verify-only' "
            f"and import its receipt (docs/workflows/burn-iso-portable.md, "
            f"\"Missing receipt\")."
        )
        return 1
    if active and location and location not in {c.location for c in active}:
        held = ", ".join(sorted(c.location for c in active))
        logger.error(
            f"Volume {vol.label} has discs at {held}, not at {location}.  "
            f"--mark-verified records a disc only for a volume with none; "
            f"record another disc by importing its burn receipt."
        )
        return 1
    if not active and location:
        # #1080 (#669): a mistyped name must not become a new location.
        from lcsas.db.locations import UnknownLocationError, resolve_location
        try:
            resolve_location(conn, location)
        except UnknownLocationError as exc:
            logger.error(_unknown_location_msg(exc) + "  Nothing was recorded.")
            return 1
    batch_at = location
    if media_batch and active and location is None:
        # #1097: which disc the batch is for.
        if len(active) > 1:
            held = ", ".join(sorted(c.location for c in active))
            logger.error(
                f"Volume {vol.label} has discs at {held}.  Give --location "
                f"to say which disc --media-batch is for.  Nothing was "
                f"recorded."
            )
            return 1
        batch_at = active[0].location
    refusal = _first_disc_refusal(
        conn, vol, location if not active else None, args, check_hash=True,
    )
    if refusal is not None:
        logger.error(f"{refusal}  Nothing was recorded.")
        return 1

    if media_batch and active and batch_at is not None:
        from lcsas.db.volume_copies import set_media_batch

        # Committed with the VERIFY_PASS that verified_by_hand writes.
        # #969: --disc-number names one of several discs there; without
        # it the newest disc in service there gets the batch.
        set_media_batch(conn, vol.volume_id, batch_at, media_batch,
                        disc_number=getattr(args, "disc_number", None))
    VolumeLifecycle(conn).verified_by_hand(
        vol.volume_id, location=location, record_disc=not active,
        detail=detail or "Manual verification (remote)",
        media_batch=media_batch,
        # #1183: the one disc in service is the one the owner vouches for.
        disc_id=active[0].id if len(active) == 1 else None,
    )
    logger.info(f"Volume {vol.label}: status {vol.status} → VERIFIED")
    if not active and location:
        logger.info(f"Volume {vol.label}: disc recorded at {location}")
    if media_batch and batch_at is not None:
        logger.info(f"Volume {vol.label}: media batch {media_batch} recorded "
                    f"on the disc at {batch_at}")
    return 0


def _mark_failed_disc(
    conn: sqlite3.Connection, vol: Any, args: argparse.Namespace,
) -> tuple[str | None, int | None] | None:
    """Where the disc ``verify --mark-failed`` records as failed is kept,
    and its disc number, as a disc check resolves them (#1183); None,
    logged, when the owner must say which disc.

    ``--location`` names the place, one where the volume has discs in
    service; without it, the one place where it has.  At that place,
    ``--disc-number`` or the one disc in service there.  A volume with
    no disc in service gets a failure at ``--location`` naming no disc,
    or with no location, as before."""
    from lcsas.db.locations import UnknownLocationError, resolve_location
    from lcsas.db.volume_copies import (
        DiscChoiceError,
        discs_of_volume_at,
        get_copies_for_volume,
        select_disc,
    )

    location: str | None = args.location
    disc_number: int | None = getattr(args, "disc_number", None)
    if location is None:
        held = sorted({c.location
                       for c in get_copies_for_volume(conn, vol.volume_id)})
        if len(held) > 1:
            logger.error(
                f"Volume {vol.label} has discs in service at "
                f"{', '.join(held)}.  Give --location to say which disc "
                f"failed.  Nothing was recorded.")
            return None
        if not held:
            if disc_number is not None:
                logger.error(
                    f"Volume {vol.label} has no disc in service.  "
                    f"Nothing was recorded.")
                return None
            return None, None
        location = held[0]
    else:
        try:
            resolve_location(conn, location)
        except UnknownLocationError as exc:
            logger.error(_unknown_location_msg(exc) + "  Nothing was recorded.")
            return None
        held = sorted({c.location
                       for c in get_copies_for_volume(conn, vol.volume_id)})
        if held and location not in held:
            logger.error(
                f"Volume {vol.label} has no disc in service at {location}; "
                f"it has discs in service at {', '.join(held)}.  Give "
                f"the --location of the disc that failed.  Nothing was "
                f"recorded.")
            return None
    here = discs_of_volume_at(conn, vol.volume_id, location, ("ACTIVE",))
    if disc_number is None and len(here) <= 1:
        return location, here[0].id if here else None
    try:
        disc = select_disc(
            conn, vol.volume_id, location, disc_number,
            prefer=(("ACTIVE",),),
            none_message=f"No disc of {vol.label} is in service at {location}",
        )
    except DiscChoiceError as exc:
        logger.error(f"{str(exc).rstrip('.')}. Nothing was recorded.")
        return None
    return location, disc.id


def _location_filter_refusal(
    conn: sqlite3.Connection, location: str,
) -> str | None:
    """The error for a ``verify --all --location`` naming no registered
    location, or None (#1088)."""
    from lcsas.db.locations import (
        UnknownLocationError,
        list_locations,
        resolve_location,
    )

    try:
        resolve_location(conn, location)
    except UnknownLocationError as exc:
        hint = (f" (did you mean: {', '.join(exc.suggestions)}?)"
                if exc.suggestions else "")
        known = [loc.name for loc in list_locations(conn)]
        listed = (f" Registered locations: {', '.join(known)}." if known
                  else " No location is registered yet.")
        return (f"--location: location '{location}' is not registered"
                f"{hint}.{listed} Nothing was verified.")
    return None


def _media_batch_arg(args: argparse.Namespace) -> str | None:
    """``--media-batch`` as stored (#1097): "" when not given; None,
    logged, when it is not a name or is given where no disc is checked
    one at a time."""
    from lcsas.db.volume_copies import clean_media_batch

    given = getattr(args, "media_batch", None)
    if given is None:
        return ""
    reads_disc = not (_checks_iso(args) or args.mark_verified
                      or args.mark_failed)
    if getattr(args, "verify_all", False) or not (
            reads_disc or args.mark_verified):
        logger.error(
            "--media-batch records the batch of one disc: use it when "
            "reading one volume's disc, or with --mark-verified (not with "
            "--all or --iso)."
        )
        return None
    try:
        return clean_media_batch(given)
    except ValueError as exc:
        logger.error("%s Nothing was recorded.", exc)
        return None


def cmd_verify(args: argparse.Namespace) -> int:
    """Verify a volume's burned disc, or with ``--iso`` its ISO image.

    Supports three modes:
    - Reading the disc back (default; #1009), or checking the ISO image
      with ``--iso``
    - Manual marking: --mark-verified / --mark-failed for remote workflows
    - All volumes: --all to verify every BURNED/VERIFIED volume
    """
    from lcsas.db.lifecycle import VolumeLifecycle
    from lcsas.db.volume_events import add_event, iso_check_detail
    from lcsas.db.volumes import get_volume_by_label

    config = _load_config_opt(args)
    db_path = _resolve_db_path(args, config)
    device = _resolve_device(args, config)
    media_batch = _media_batch_arg(args)
    if media_batch is None:
        return 1
    with _open_catalog(args, db_path=db_path) as conn:
        # --- All volumes: verify --all ---
        if args.verify_all:
            if args.mark_verified or args.mark_failed:
                # #1222: it read every disc and ignored the mark.
                logger.error(
                    "%s records a check of one volume's disc, so it does "
                    "not go with --all. Give the volume's label instead. "
                    "Nothing was checked or recorded.",
                    "--mark-verified" if args.mark_verified
                    else "--mark-failed",
                )
                return 2
            if args.location is not None:
                # #1088: a mistyped --location matched no disc, so the
                # batch verified nothing and exited 0 (a cron job passed
                # forever).  As `stage --for-location` does, name the
                # registered locations.
                refusal = _location_filter_refusal(conn, args.location)
                if refusal is not None:
                    logger.error(refusal)
                    return 1
            if args.iso is not None and args.iso is not ISO_FROM_SESSION:
                logger.error(
                    "--iso PATH names one volume's ISO file; with --all, "
                    "give --iso alone (each volume's staged ISO is checked)."
                )
                return 1
            if not _checks_iso(args):
                return _verify_all_disc(conn, args, device)
            return _verify_all(conn, args, config)

        # --- Single volume mode ---
        if not args.volume_label:
            iso = getattr(args, "iso", None)
            if (iso is not None and iso is not ISO_FROM_SESSION
                    and not Path(iso).exists()):
                # `lcsas verify --iso LABEL`: --iso took the label as its
                # PATH (#1009).
                logger.error(
                    f"No ISO file {iso}.  To check the ISO image staged "
                    f"for a volume, put the label first: 'lcsas verify "
                    f"{iso} --iso'."
                )
                return 1
            logger.error("Volume label required (or use --all to verify every volume).")
            return 1

        vol = get_volume_by_label(conn, args.volume_label)
        if vol is None:
            logger.error(f"Volume '{args.volume_label}' not found.")
            return 1

        # --- Manual marking (remote verification workflow) ---
        if args.mark_verified:
            return _mark_verified(conn, vol.label, args, media_batch)

        if args.mark_failed:
            # #1183: the failure names its disc, as a disc check does.
            failed_disc = _mark_failed_disc(conn, vol, args)
            if failed_disc is None:
                return 1
            fail_at, fail_disc = failed_disc
            add_event(
                conn, vol.volume_id, "VERIFY_FAIL", location=fail_at,
                detail=args.detail or "Manual failure report",
                disc_id=fail_disc,
            )
            which = ""
            if fail_at is not None:
                which = f" for its disc at {fail_at}"
                if fail_disc is not None:
                    which += f" (disc number {fail_disc})"
            logger.info(f"Volume {vol.label}: VERIFY_FAIL event recorded"
                        f"{which}")
            return 0

        # --- Physical verification ---
        reads_disc = not _checks_iso(args)
        # With a bare --iso, the ISO path recorded when it was staged.
        iso_path: Path | None = args.iso
        if iso_path is ISO_FROM_SESSION:
            row = conn.execute(
                "SELECT iso_path FROM session_volumes WHERE volume_id = ? "
                "ORDER BY rowid DESC LIMIT 1",
                (vol.volume_id,),
            ).fetchone()
            if row and row["iso_path"]:
                iso_path = Path(row["iso_path"])
            else:
                logger.error(
                    f"No ISO image is recorded for {vol.label}.  Give its "
                    f"path: 'lcsas verify {vol.label} --iso PATH'; or read "
                    f"its disc: 'lcsas verify {vol.label}'."
                )
                return 1

        passed = True
        recorded_disc = False
        # #1183: where the disc read is kept, and its disc number when
        # known; the event names both.
        stamp_location: str | None = None
        checked_disc: int | None = None
        iso_how = ""
        read_disc = f"lcsas verify {vol.label} [--location NAME]"
        check_iso = f"lcsas verify {vol.label} --iso"

        if reads_disc:
            from lcsas.db.volume_copies import (
                add_volume_copy,
                get_copies_for_volume,
                set_media_batch,
                touch_last_verified,
            )
            from lcsas.utils.timestamps import utc_now

            # FMA-05: resolve which disc this IS before touching
            # the device — with several ACTIVE discs the owner must
            # say which one is in the drive, or the stamp would assert
            # freshness for a disc that was never read.
            stamp_location = args.location
            # #678: --location names a place where no disc of this volume
            # is recorded (a catalog rebuilt from discs has no record for
            # the newest burn session).  A passing check records the disc
            # there.  The location must already exist, so a typo cannot
            # create a phantom one (#19).
            record_location = False
            if stamp_location is not None and conn.execute(
                "SELECT 1 FROM volume_copies WHERE volume_id = ? "
                "AND location = ?",
                (vol.volume_id, stamp_location),
            ).fetchone() is None:
                from lcsas.db.locations import (
                    UnknownLocationError,
                    resolve_location,
                )
                try:
                    resolve_location(conn, stamp_location)
                except UnknownLocationError as exc:
                    logger.error(_unknown_location_msg(exc))
                    return 1
                record_location = True
            if stamp_location is None:
                active = get_copies_for_volume(conn, vol.volume_id)
                if not active:
                    # #906: VERIFIED means a disc of the volume was read
                    # back, so the disc a check reads must be recorded
                    # somewhere, as --mark-verified requires (#673).
                    logger.error(
                        f"Volume {vol.label} has no disc recorded.  Give "
                        f"--location to say where the disc in the drive "
                        f"is kept, and a passing check records it there.  "
                        f"Nothing was read.  To check its ISO image "
                        f"instead: '{check_iso}'."
                    )
                    return 1
                if len({c.location for c in active}) == 1:
                    stamp_location = active[0].location
                else:
                    locs = ", ".join(sorted(c.location for c in active))
                    logger.error(
                        f"Volume {vol.label} has discs in service at {locs} — "
                        f"pass --location to record which disc is being "
                        f"verified."
                    )
                    return 1
            # #969: with several discs in service at that location, the
            # owner says which one is in the drive before it is read.
            stamp_disc: int | None = getattr(args, "disc_number", None)
            if not record_location:
                from lcsas.db.volume_copies import (
                    DiscChoiceError,
                    disc_status_word,
                    discs_of_volume_at,
                    select_disc,
                )

                here = discs_of_volume_at(conn, vol.volume_id,
                                          stamp_location, ("ACTIVE",))
                if not here:
                    # Reading it would stamp no disc, yet made the volume
                    # VERIFIED and wrote a pass for the location.
                    out = discs_of_volume_at(
                        conn, vol.volume_id, stamp_location,
                        ("DEPRECATED", "DESTROYED"))
                    was = ", ".join(sorted(
                        {disc_status_word(conn, d) for d in out}))
                    logger.error(
                        f"No disc of {vol.label} is in service at "
                        f"{stamp_location}: the disc there is recorded as "
                        f"{was}.  If you have it and want to keep using it, "
                        f"run 'lcsas disc reinstate {vol.label} "
                        f"{stamp_location}' first, then check it.  If it is "
                        f"a new disc, import its burn receipt.  Nothing was "
                        f"read."
                    )
                    return 1
                if stamp_disc is not None or len(here) > 1:
                    try:
                        stamp_disc = select_disc(
                            conn, vol.volume_id, stamp_location, stamp_disc,
                            prefer=(("ACTIVE",),),
                            none_message=(f"No disc of {vol.label} is in "
                                          f"service at {stamp_location}"),
                        ).id
                    except DiscChoiceError as exc:
                        logger.error(f"{str(exc).rstrip('.')}. Nothing was read.")
                        return 1
                checked_disc = (stamp_disc if stamp_disc is not None
                                else here[0].id if len(here) == 1 else None)
            # #1080: a volume whose stage did not finish is not made
            # VERIFIED by a disc check either (#665).  The location and the
            # ISO hash are not checked here: this check reads the disc and
            # its label, and in a catalog rebuilt from discs (#678) the
            # newest burn session has no hash, and its disc may be the one
            # burned for another location.
            refusal = _first_disc_refusal(
                conn, vol, None, args, check_hash=False,
            )
            if refusal is not None:
                logger.error(f"{refusal}  Nothing was read.")
                return 1
            logger.info(f"Verifying disc on {device} ...")
            # FMA-03: identity gate first.  If the disc in the drive is
            # not this volume (or carries no readable Volume ID), record
            # NOTHING — a wrong disc is owner error, not evidence
            # about this volume's burned discs.
            outcome = _check_disc_for_volume(
                conn, vol.volume_id, vol.label, device,
            )
            if outcome == "NO_DISC":
                # #1009: plain `verify` reads the disc; before rc15 it
                # checked the ISO image, so name the flag for that.
                logger.error(
                    f"No disc was read.  Put the disc of {vol.label} in "
                    f"{device} and run it again, or check its ISO image "
                    f"instead: '{check_iso}'."
                )
                return 1
            if outcome == "WRONG_DISC":
                return 1
            passed = outcome == "PASS"
            if passed:
                if record_location:
                    # Uncommitted: committed below, together with the
                    # VERIFY_PASS event and the volume's new status.
                    checked_disc = add_volume_copy(
                        conn, vol.volume_id, stamp_location,
                        notes=(
                            "recorded by 'lcsas verify'; the burn "
                            "date is the date it was recorded"
                        ),
                        last_verified_at=utc_now(),
                        media_serial=media_batch,
                        commit=False,
                    ).id
                    recorded_disc = True
                    logger.info(
                        f"  Recorded the disc of {vol.label} at {stamp_location}"
                    )
                    if media_batch:
                        logger.info(f"  Media batch {media_batch} recorded "
                                    "on it")
                # Uncommitted too, for the same reason.
                elif touch_last_verified(
                    conn, vol.volume_id, stamp_location,
                    disc_number=stamp_disc, commit=False,
                ):
                    logger.info(
                        f"  Stamped last_verified_at on the disc at {stamp_location}"
                    )
                    if media_batch:
                        # #1097: a disc recorded before gets its batch.
                        set_media_batch(conn, vol.volume_id, stamp_location,
                                        media_batch, disc_number=stamp_disc)
                        logger.info(f"  Media batch {media_batch} recorded "
                                    "on it")
                else:
                    logger.warning(
                        f"  No disc of {vol.label} in service at {stamp_location} — "
                        f"last_verified_at not updated"
                    )
        else:
            assert iso_path is not None  # --iso was given
            if not iso_path.exists():
                logger.error(f"ISO file not found: {iso_path}")
                logger.error(_no_disc_read(read_disc))
                return 1

            # FMT-01: try an RS03 ECC verify first (can detect
            # AND repair).  Prefer the real dvdisaster when installed; else
            # fall back to the bundled in-house lcsas-ecc (decode-only) so a
            # host without dvdisaster still spends the burned parity.  If
            # NEITHER ECC tool is present, fall back to a portable SHA-256
            # compare against the hash recorded at burn time (detect-only).
            # See docs/history/CROSS_PLATFORM_META_RFC.md §6 Q2 for the rationale.
            from lcsas.db.volume_copies import get_iso_sha256_for_label
            from lcsas.ecc.dvdisaster import select_ecc_runner
            from lcsas.restore.executor import verify_iso_sha256

            logger.info(f"Verifying ISO: {iso_path}")
            ecc_runner = select_ecc_runner()
            try:
                if ecc_runner is None:
                    raise FileNotFoundError(
                        "no dvdisaster or lcsas-ecc on PATH"
                    )
                ok = ecc_runner.verify_iso(iso_path)
                iso_how = "ECC"
                logger.info(f"  ECC verify: {'PASS' if ok else 'FAIL'}")
            except EccImageError as e:
                # The image is at fault, not the tool.
                ok = False
                iso_how = "ECC"
                logger.info(f"  ECC verify: FAIL ({e})")
            except (FileNotFoundError, RuntimeError) as e:
                # No usable ECC tool — fall back to SHA-256.
                logger.info(
                    "  ECC tool unavailable (%s); falling back to "
                    "portable SHA-256 verify", e.__class__.__name__,
                )
                expected = get_iso_sha256_for_label(conn, args.volume_label)
                if not expected:
                    logger.error(
                        "  No recorded ISO SHA-256 for %s — cannot verify "
                        "without dvdisaster.  (Volumes staged by an early "
                        "version have no hash recorded.)",
                        args.volume_label,
                    )
                    logger.error(_no_disc_read(read_disc))
                    return 1
                ok = verify_iso_sha256(iso_path, expected)
                iso_how = "SHA-256"
                logger.info(f"  SHA-256 verify: {'PASS' if ok else 'FAIL'}")
            if not ok:
                passed = False

        # Record event.  #1183: a disc check names the disc read and
        # where it is kept; an ISO image check is a CONDITION_CHECK,
        # never a disc's verify result, and names the ISO by its file
        # name only (#1202: the events go onto every disc).
        if reads_disc:
            add_event(conn, vol.volume_id,
                      "VERIFY_PASS" if passed else "VERIFY_FAIL",
                      location=stamp_location,
                      detail=args.detail or "Disc verify",
                      disc_id=checked_disc, commit=False)
        else:
            assert iso_path is not None
            detail = iso_check_detail(passed, iso_how, iso_path.name)
            if args.detail:
                detail += f"; {args.detail}"
            add_event(conn, vol.volume_id, "CONDITION_CHECK", detail=detail,
                      commit=False)

        # A passing disc check may promote the volume to VERIFIED: a
        # BURNED one, or (#678) a STAGING/BURNING one whose disc this
        # check identified, read and recorded.  An ISO check never does:
        # VERIFIED means a disc was read back (#906).
        promoted = None
        if passed and reads_disc:
            promoted = VolumeLifecycle(conn).disc_check_passed(
                vol.volume_id, disc_recorded=recorded_disc,
            )
        # #1216: the check's result, the disc and the status together.
        conn.commit()
        if promoted is not None:
            logger.info(
                f"Volume {vol.label}: promoted {vol.status} → VERIFIED"
            )
        elif passed and not reads_disc and vol.status == "BURNED":
            logger.info(
                f"Volume {vol.label} stays BURNED: checking its ISO image "
                f"does not verify a disc."
            )

        if not reads_disc:
            # #1005: PASS or FAIL, it was the ISO image's, not a disc's.
            where = (f"at {iso_path}" if args.iso is not ISO_FROM_SESSION
                     else "in the staging area")
            logger.info(_no_disc_read(read_disc, f"the ISO image {where}"))
        return 0 if passed else 1


def _verify_all(conn: sqlite3.Connection, args: argparse.Namespace, config: Any) -> int:
    """Verify all BURNED/VERIFIED volumes in one run, optionally at a location."""
    from lcsas.db.volume_copies import get_copies_for_volume
    from lcsas.db.volume_events import add_event, iso_check_detail
    from lcsas.db.volumes import list_volumes

    vols_burned = list_volumes(conn, status_filter="BURNED")
    vols_verified = list_volumes(conn, status_filter="VERIFIED")
    candidates = vols_burned + vols_verified

    if args.location:
        # Filter to volumes with a disc at the given location
        filtered = []
        for vol in candidates:
            copies = get_copies_for_volume(conn, vol.volume_id)
            if any(c.location == args.location for c in copies):
                filtered.append(vol)
        candidates = filtered

    if not candidates:
        logger.info("No volumes to verify.")
        return 0

    logger.info(f"Verifying {len(candidates)} volume(s)...")
    passed_count = 0
    failed_count = 0
    read_discs = "lcsas verify --all"
    if args.location:
        read_discs += f" --location {args.location}"

    # FMT-01: probe the ECC tool ONCE up front, not
    # per-volume.  Prefer real dvdisaster, else the in-house lcsas-ecc
    # (decode-only) so a host without dvdisaster still spends the burned
    # parity; if neither is present, fall back to SHA-256 verification
    # against the catalog-recorded hash.
    from lcsas.db.volume_copies import get_iso_sha256_for_label
    from lcsas.ecc.dvdisaster import select_ecc_runner
    from lcsas.restore.executor import verify_iso_sha256

    ecc_runner = select_ecc_runner()
    if ecc_runner is None:
        logger.info(
            "  no ECC tool (dvdisaster / lcsas-ecc) available; falling "
            "back to portable SHA-256 verify for all volumes."
        )

    for vol in candidates:
        # Try to find the ISO path
        row = conn.execute(
            "SELECT iso_path FROM session_volumes WHERE volume_id = ? "
            "ORDER BY rowid DESC LIMIT 1",
            (vol.volume_id,),
        ).fetchone()

        if not row or not row["iso_path"]:
            # FMA-05: 'stage --clean' removes the ISO images, so for a
            # burned volume this is the NORMAL state: point at the disc
            # check (plain --all) instead of leaving a bare skip.
            logger.info(
                f"  {vol.label}: no ISO image recorded — use "
                f"'lcsas verify --all' to read the disc"
            )
            continue

        iso_path = Path(row["iso_path"])
        if not iso_path.exists():
            logger.info(
                f"  {vol.label}: its ISO image was removed ({iso_path}) — use "
                f"'lcsas verify --all' to read the disc"
            )
            continue

        checked: bool | None = None
        if ecc_runner is not None:
            try:
                checked = ecc_runner.verify_iso(iso_path)
            except EccImageError as e:
                checked = False
                logger.info(f"  {vol.label}: {e}")
            except ToolError as e:
                logger.info(f"  {vol.label}: {e}; falling back to portable "
                            "SHA-256 verify")
        if checked is not None:
            ok = checked
            verify_kind = "ECC"
        else:
            # SHA-256 fallback path.  No recorded hash → skip (don't
            # silently pass: integrity is unknown).
            expected = get_iso_sha256_for_label(conn, vol.label)
            if not expected:
                logger.info(
                    f"  {vol.label}: no recorded SHA-256 and no usable "
                    f"ECC tool — skipped"
                )
                continue
            ok = verify_iso_sha256(iso_path, expected)
            verify_kind = "SHA-256"
        # #1183: an ISO image check, never a disc's verify result; #1202:
        # the ISO's file name only.
        add_event(conn, vol.volume_id, "CONDITION_CHECK",
                  detail=iso_check_detail(ok, f"batch, {verify_kind}",
                                          iso_path.name))

        if ok:
            # A passing ISO check leaves a BURNED volume BURNED: VERIFIED
            # means a disc was read back (#906).
            passed_count += 1
            logger.info(f"  {vol.label}: PASS")
        else:
            failed_count += 1
            logger.info(f"  {vol.label}: FAIL")

    logger.info(f"Verification complete: {passed_count} passed, {failed_count} failed, "
                f"{len(candidates) - passed_count - failed_count} skipped")
    if passed_count == 0 and failed_count == 0:
        logger.warning("No volumes were actually verified (all skipped).")
        logger.info(_no_disc_read(read_discs, discs="the discs"))
        return 1
    # #1005: every PASS and FAIL above is an ISO image's, not a disc's.
    logger.info(_no_disc_read(
        read_discs, "the ISO images in the staging area", "the discs",
    ))
    return 1 if failed_count > 0 else 0


def _verify_all_disc(
    conn: sqlite3.Connection, args: argparse.Namespace, device: str,
) -> int:
    """Re-verify every in-service disc, one at a time (FMA-05).

    Iterates ACTIVE discs of BURNED/VERIFIED volumes (optionally
    filtered to --location), prompting the owner to insert each
    disc.  A PASS stamps ``last_verified_at`` on the disc's row (committed
    atomically with its VERIFY_PASS event and the volume's new status); a FAIL records VERIFY_FAIL
    and leaves the stamp untouched; a wrong disc in the drive records
    nothing (FMA-03: owner error is not evidence).
    """
    from lcsas.db.lifecycle import VolumeLifecycle
    from lcsas.db.pack_copies import STAYING_SQL
    from lcsas.db.volume_copies import touch_last_verified
    from lcsas.db.volume_events import add_event

    params: tuple[Any, ...] = ()
    where = f"vc.status = 'ACTIVE' AND v.status IN {STAYING_SQL}"
    if args.location:
        where += " AND vc.location = ?"
        params = (args.location,)
    rows = conn.execute(
        f"SELECT vc.id, vc.volume_id, vc.location, v.label "
        f"FROM volume_copies vc JOIN volumes v USING (volume_id) "
        f"WHERE {where} ORDER BY vc.location, v.label, vc.id",
        params,
    ).fetchall()
    if not rows:
        logger.info("No discs in service to verify.")
        return 0

    logger.info(f"Re-verifying {len(rows)} disc(s) on {device}")
    # Two discs of one volume carry the same label: which one is read is
    # the owner's word, so the question names the place, and the disc
    # number where the place holds two.  One place's discs come together.
    at_place = Counter((r["volume_id"], r["location"]) for r in rows)
    results: list[tuple[str, str, str]] = []
    quit_early = False
    no_terminal = False
    for row in rows:
        label, location = row["label"], row["location"]
        number = (f" (disc number {row['id']})"
                  if at_place[row["volume_id"], location] > 1 else "")
        shown = f"{location}{number}"
        if quit_early:
            results.append((label, shown, "SKIPPED"))
            continue
        try:
            answer = input(
                f"Insert disc {label} kept at {shown} and press Enter "
                f"(s = skip, q = quit): "
            ).strip().lower()
        except EOFError:
            answer = "q"
            no_terminal = True
        if answer == "q":
            quit_early = True
            results.append((label, shown, "SKIPPED"))
            continue
        if answer == "s":
            results.append((label, shown, "SKIPPED"))
            continue
        outcome = _check_disc_for_volume(
            conn, row["volume_id"], label, device,
        )
        if outcome == "PASS":
            # The stamp, the event and the status commit together.
            touch_last_verified(conn, row["volume_id"], location,
                                disc_number=row["id"], commit=False)
            add_event(conn, row["volume_id"], "VERIFY_PASS",
                      location=location, detail="Batch disc verify",
                      disc_id=row["id"], commit=False)
            # The lifecycle reads the status afresh: an earlier disc of
            # the same volume may already have promoted it in this run.
            promoted = VolumeLifecycle(conn).disc_check_passed(
                row["volume_id"],
            )
            conn.commit()
            logger.info(f"  Stamped last_verified_at on the disc at {location}")
            if promoted is not None:
                logger.info(f"Volume {label}: promoted BURNED → VERIFIED")
            results.append((label, shown, "PASS"))
        elif outcome in ("FAIL", "UNREADABLE"):
            detail = "Batch disc verify"
            if outcome == "UNREADABLE":
                detail += ": the disc's Volume ID could not be read"
            add_event(conn, row["volume_id"], "VERIFY_FAIL",
                      location=location, detail=detail, disc_id=row["id"])
            results.append((label, shown, outcome))
        elif outcome == "NO_DISC":
            # #1084: nothing could be read, so nothing is recorded, but the
            # disc the owner asked for was not verified: never a quiet
            # SKIPPED that lets the batch exit 0.
            results.append((label, shown, "NOT READ"))
        else:
            # WRONG_DISC: nothing recorded; the disc stays unverified.
            results.append((label, shown, "SKIPPED"))

    logger.info("Batch disc verification results:")
    for label, location, outcome in results:
        logger.info(f"  {label:<25} {location:<15} {outcome}")
    n_pass = sum(1 for r in results if r[2] == "PASS")
    n_fail = sum(1 for r in results if r[2] == "FAIL")
    n_unreadable = sum(1 for r in results if r[2] == "UNREADABLE")
    n_not_read = sum(1 for r in results if r[2] == "NOT READ")
    extra = "".join(
        f", {n} {what}" for n, what in ((n_unreadable, "unreadable"),
                                        (n_not_read, "not read")) if n
    )
    logger.info(
        f"Verification complete: {n_pass} passed, {n_fail} failed, "
        f"{len(results) - n_pass - n_fail - n_unreadable - n_not_read} "
        f"skipped{extra}"
    )
    if n_unreadable:
        logger.error(
            f"{n_unreadable} disc(s) could not be read: see UNREADABLE above."
        )
    if n_not_read:
        logger.error(
            f"{n_not_read} disc(s) were not read: the drive held no written "
            f"disc.  Run the check again for them."
        )
    if n_fail or n_unreadable or n_not_read:
        return 1
    if n_pass == 0:
        logger.warning("No discs were actually verified (all skipped).")
        if no_terminal:
            # #1009: plain `verify --all` checked the ISO images before
            # rc15, unattended; now it asks for each disc.
            logger.error(
                "No terminal to answer the prompts, so no disc was read.  "
                "To check the ISO images instead, which asks nothing: "
                "'lcsas verify --all --iso'."
            )
        return 1
    return 0
