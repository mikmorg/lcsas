"""``lcsas catalog``: import-receipts, validate, reconcile, rebuild."""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING

from lcsas.cli.common import (
    _confirm,
    _load_config_opt,
    _log_no_config,
    _open_catalog,
    _reburn_hint,
    _resolve_db_path,
    _resolve_lock_timeout,
)
from lcsas.log import get_logger

if TYPE_CHECKING:
    from lcsas.db.models import VolumeCopy

logger = get_logger()


def _receipt_verified_at(burn_date: object) -> str:
    """The time a verified receipt's disc was read back, as the UTC ISO-8601
    string ``volume_copies.last_verified_at`` is compared in (#646): the
    receipt's ``burn_date`` (burn-iso verifies straight after burning),
    normalised to UTC with its own precision (to_utc_iso, so it stays the
    receipt's text), or the import time when it is missing or unreadable.
    A time in the future is clamped to now (written by utc_now(), #826)."""
    from lcsas.utils.timestamps import parse_utc, to_utc_iso, utc_now

    now_text = utc_now()
    when = parse_utc(burn_date)
    now = parse_utc(now_text)
    if when is None or now is None or when >= now:
        return now_text
    return to_utc_iso(burn_date) or now_text


def _receipt_timestamp(value: object) -> float | None:
    """A receipt or catalog time as POSIX seconds, or None when it is
    missing or unreadable.  A time without a zone is read as UTC."""
    from datetime import UTC, datetime

    if not isinstance(value, str) or not value.strip():
        return None
    try:
        when = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.timestamp()


def _receipt_already_imported(
    conn: sqlite3.Connection,
    volume_id: int,
    location: str,
    burn_date: str,
    receipt_hash: str,
) -> bool:
    """True when a receipt with this location, burn date and ISO hash was
    imported for the volume before (#666), or was written by a direct
    ``lcsas burn`` on this catalog (#727).

    The BURN_RECEIPT_IMPORTED event records the burn date since #666; for
    receipts imported earlier the disc record's burn date stands in.  A
    direct burn records the disc with the receipt's burn date, and dates
    its verify events (pass or fail) with it, so its receipt matches the
    disc record, or the verify event when the disc failed or a later
    burn at the location replaced the record.  An import dates its own
    events with the import time, so only the burn matches them.
    """
    from lcsas.db.volume_events import get_events_for_volume
    from lcsas.utils.timestamps import same_instant

    # #730: the catalog stores a receipt's burn date in UTC, so a date
    # written with another offset is matched as the same instant.
    for prior in get_events_for_volume(conn, volume_id):
        if (
            prior.event_type in ("VERIFY_PASS", "VERIFY_FAIL",
                                 "VERIFY_FAIL_REBURN")
            and prior.location == location
            and burn_date
            and same_instant(prior.event_date, burn_date)
        ):
            return True
    for prior in get_events_for_volume(conn, volume_id, "BURN_RECEIPT_IMPORTED"):
        if prior.location != location:
            continue
        try:
            detail = json.loads(prior.detail) if prior.detail else {}
        except json.JSONDecodeError:
            continue
        if (
            isinstance(detail, dict)
            and detail.get("burn_date") == burn_date
            and (detail.get("iso_sha256") or "") == receipt_hash
        ):
            return True
    return _receipt_disc(conn, volume_id, location, burn_date,
                         receipt_hash) is not None


def _receipt_disc(
    conn: sqlite3.Connection,
    volume_id: int,
    location: str,
    burn_date: str,
    receipt_hash: str,
) -> VolumeCopy | None:
    """The disc a receipt describes: one of the volume's discs at
    *location* with the receipt's burn date and ISO hash, or None.
    Since schema v11 several discs of a volume may be recorded there
    (#969), deprecated, destroyed or lost ones among them."""
    from lcsas.db.volume_copies import discs_of_volume_at
    from lcsas.utils.timestamps import same_instant

    for copy in discs_of_volume_at(conn, volume_id, location):
        if (same_instant(copy.burn_date, burn_date)
                and (copy.iso_sha256 or "") == receipt_hash):
            return copy
    return None


def _receipt_session(
    conn: sqlite3.Connection, volume_id: int, named: object,
) -> str | None:
    """The burn session a receipt's disc was burned from: the one the
    receipt names when it holds the volume (``burn --session`` receipts
    do; ``burn-iso`` ones may not), else the volume's newest session.

    ``burn-iso --session`` writes what the owner typed, which may be the
    session's staging folder name: its ID with each ``:`` as ``-``
    (#1009).  That form names the session too."""
    rows = [str(r[0]) for r in conn.execute(
        "SELECT sv.session_id FROM session_volumes sv "
        "JOIN burn_sessions bs USING (session_id) WHERE sv.volume_id = ? "
        "ORDER BY julianday(bs.created_at) DESC, sv.rowid DESC",
        (volume_id,),
    )]
    if isinstance(named, str) and named in rows:
        return named
    if isinstance(named, str) and ":" not in named:
        folder_form = [r for r in rows if r.replace(":", "-") == named]
        if len(folder_form) == 1:
            return folder_form[0]
    return rows[0] if rows else None


def _after_receipts_imported(
    conn: sqlite3.Connection,
    recorded: list[tuple[int, Path, dict[str, object], bool]],
    receipts_dir: Path,
) -> None:
    """What a local burn leaves that an import of its receipts did not
    (#968).

    - The burn session's status: PARTIAL when a disc of it failed
      verification in this import, else COMPLETE once every volume of it
      has a disc in service (a session with receipts still to come stays
      STAGED).  A CLEANED session stays CLEANED.
    - A durable copy of each imported receipt in ``<catalog dir>/receipts``,
      named as the local burn names its own, so ``catalog import-receipts
      <catalog dir>/receipts/*.json`` replays it onto a rebuilt catalog.
      A receipt imported from there is not copied onto itself.
    """
    import os

    from lcsas.constants import SESSION_CLEANED
    from lcsas.db.sessions import get_session, update_session_status
    from lcsas.utils.labels import file_name_part

    failed_in: dict[str, bool] = {}
    for volume_id, source, receipt, failed in recorded:
        session_id = _receipt_session(conn, volume_id, receipt.get("session_id"))
        if session_id is None:
            continue
        failed_in[session_id] = failed_in.get(session_id, False) or failed

        label = str(receipt["volume_label"])
        location = str(receipt["location"])
        target = receipts_dir / (
            f"{session_id.replace(':', '-')}_{label}_"
            f"{file_name_part(location)}.json"
        )
        if target.exists() and target.resolve() == source.resolve():
            continue
        receipts_dir.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            json.dump({**receipt, "session_id": session_id}, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        logger.info(
            f"Burn receipt: {target} — print it and file it with the disc."
        )

    for session_id, failed in sorted(failed_in.items()):
        if get_session(conn, session_id).status == SESSION_CLEANED:
            continue
        if failed:
            update_session_status(conn, session_id, "PARTIAL")
            continue
        (without,) = conn.execute(
            "SELECT COUNT(*) FROM session_volumes sv WHERE sv.session_id = ? "
            "AND NOT EXISTS (SELECT 1 FROM volume_copies vc WHERE "
            "vc.volume_id = sv.volume_id AND vc.status = 'ACTIVE')",
            (session_id,),
        ).fetchone()
        if without == 0:
            update_session_status(conn, session_id, "COMPLETE")


def cmd_catalog_import(args: argparse.Namespace) -> int:
    """Import burn receipts from remote burns.

    A receipt for a volume with no verified disc yet (STAGING, BURNING or
    BURNED; #670) moves the volume on:
      - verify_passed=true  → VERIFIED (+ mark_closed, VERIFY_PASS).  The
        receipt's iso_sha256 must match the ISO recorded at staging, unless
        --allow-unhashed (#669).
      - verify_passed=false → back to STAGING, VERIFY_FAIL event (#483, as
        burn_session does: the packs go back to the unarchived pool, and
        ``lcsas stage --for-location`` stages them again, #671)
      - verify_passed=null  → BURNED (burn-iso --no-verify: a disc exists
        but was never read back, so it is not VERIFIED)
    Already-VERIFIED volumes (re-burn to a new location) keep their status.

    A disc is recorded for every receipt except verify_passed=false: a disc
    that failed verification is not recorded (BURN-05, as burn_session does),
    so that location still needs the volume.  A re-burn that failed gets a
    VERIFY_FAIL_REBURN event instead (#514).

    Every receipt that cannot be imported is refused with a message, the
    others are still imported, and the exit code is non-zero (#669).  A
    receipt imported before is skipped as "already imported" (exit 0), and
    an old receipt never brings back a disc recorded lost or destroyed
    (#666).
    """
    from lcsas.db.first_disc import (
        needs_first_disc,
        stage_unfinished,
        staged_elsewhere,
    )
    from lcsas.db.lifecycle import VolumeLifecycle
    from lcsas.db.locations import (
        UnknownLocationError,
        list_locations,
        resolve_location,
    )
    from lcsas.db.sessions import get_staged_iso
    from lcsas.db.volume_copies import (
        get_copy_at_location,
        get_disc_retired_at,
    )
    from lcsas.db.volume_events import add_event, get_events_for_volume
    from lcsas.db.volumes import get_volume_by_label

    config = _load_config_opt(args)
    if config is None:
        _log_no_config("catalog import-receipts")
        return 1
    allow_unhashed = bool(getattr(args, "allow_unhashed", False))
    allow_other_location = bool(getattr(args, "allow_other_location", False))
    allow_incomplete = bool(getattr(args, "allow_incomplete_staging", False))
    media_batch = ""
    if getattr(args, "media_batch", None) is not None:
        from lcsas.db.volume_copies import clean_media_batch
        try:
            media_batch = clean_media_batch(args.media_batch)
        except ValueError as exc:
            logger.error("%s Nothing was imported.", exc)
            return 1
    batch_discs = 0
    absent = object()

    refused = 0
    already = 0
    imported = 0
    superseded = 0
    recorded: list[tuple[int, Path, dict[str, object], bool]] = []
    with _open_catalog(args, config) as conn:
        for receipt_file in args.receipt_files:
            # A receipt that cannot be imported is refused with a message
            # and the import goes on (#522); the exit code says so (#669).
            # ValueError covers JSONDecodeError and the UnicodeDecodeError of
            # a non-UTF-8 file (e.g. UTF-16 from a PowerShell `>` redirect).
            try:
                with open(receipt_file, encoding="utf-8") as f:
                    receipt = json.load(f)
            except (ValueError, OSError) as e:
                logger.warning(
                    f"Failed to read receipt '{receipt_file}': {e} "
                    "(a receipt must be a UTF-8 JSON file), skipping."
                )
                refused += 1
                continue
            if not isinstance(receipt, dict):
                logger.warning(
                    f"Receipt '{receipt_file}' is not a JSON object "
                    f"(got {type(receipt).__name__}), skipping."
                )
                refused += 1
                continue

            # Validate required receipt fields
            missing = [k for k in ("volume_label", "location") if k not in receipt]
            if missing:
                logger.warning(f"Receipt '{receipt_file}' missing keys: "
                               f"{', '.join(missing)}, skipping.")
                refused += 1
                continue
            bad_fields = [
                k for k in ("volume_label", "location")
                if not isinstance(receipt[k], str) or not receipt[k].strip()
            ]
            raw_size = receipt.get("iso_size_bytes")
            receipt_size: int | None = None
            if raw_size is not None:
                try:
                    if isinstance(raw_size, bool):
                        raise ValueError(raw_size)
                    receipt_size = int(raw_size)
                    if receipt_size < 0:
                        raise ValueError(raw_size)
                except (TypeError, ValueError):
                    bad_fields.append("iso_size_bytes")
            receipt_hash = receipt.get("iso_sha256") or ""
            if not isinstance(receipt_hash, str):
                bad_fields.append("iso_sha256")
            burn_date = receipt.get("burn_date") or ""
            if not isinstance(burn_date, str):
                bad_fields.append("burn_date")
            # #669: verify_passed must be JSON true, false or null.  It used
            # to go through bool(), so the string "false" counted as passed.
            raw_verify = receipt.get("verify_passed", absent)
            if raw_verify is not None and not isinstance(raw_verify, bool):
                bad_fields.append("verify_passed")
            if bad_fields:
                why = ""
                if "verify_passed" in bad_fields:
                    got = ("nothing" if raw_verify is absent
                           else json.dumps(raw_verify))
                    why = (" (verify_passed must be JSON true, false or "
                           f"null; got {got})")
                logger.warning(
                    f"Receipt '{receipt_file}' has invalid "
                    f"{', '.join(bad_fields)}{why}, skipping."
                )
                refused += 1
                continue
            verify_passed = raw_verify is True
            verify_failed = raw_verify is False
            label: str = receipt["volume_label"]
            location: str = receipt["location"]
            name = Path(receipt_file).name

            vol = get_volume_by_label(conn, label)
            if vol is None:
                logger.warning(f"Volume '{label}' not found, skipping.")
                refused += 1
                continue

            # #666: a receipt imported before changes nothing.  In particular
            # it never brings back a disc recorded lost or destroyed since.
            if _receipt_already_imported(
                conn, vol.volume_id, location, burn_date, receipt_hash,
            ):
                copy = (_receipt_disc(conn, vol.volume_id, location,
                                      burn_date, receipt_hash)
                        or get_copy_at_location(conn, vol.volume_id, location))
                if copy is not None and copy.status != "ACTIVE":
                    logger.warning(
                        f"Receipt '{receipt_file}': already imported.  The "
                        f"disc of '{label}' at {location} has since been "
                        f"recorded as {copy.status} (lost, destroyed or out "
                        "of service); it stays so."
                    )
                else:
                    logger.info(f"Receipt '{receipt_file}': already imported.")
                already += 1
                continue

            # #669: the location must be a known one, as for `lcsas burn`;
            # a mistyped name must not become a new location.
            try:
                resolve_location(conn, location)
            except UnknownLocationError as exc:
                known = [loc.name for loc in list_locations(conn)]
                hint = (f" Did you mean: {', '.join(exc.suggestions)}?"
                        if exc.suggestions else "")
                logger.error(
                    f"Receipt '{receipt_file}': unknown location "
                    f"'{location}'.{hint} Known locations: "
                    f"{', '.join(known) if known else '(none)'}.  If the "
                    "disc really is kept there, register it with 'lcsas "
                    f"location add {location}' and import the receipt "
                    "again; skipping."
                )
                refused += 1
                continue

            # #670: STAGING, BURNING and BURNED all have no verified disc yet.
            first_disc = needs_first_disc(vol)

            # #669: the first disc belongs where the volume was staged for.
            # A VERIFIED volume taking a disc elsewhere is the multi-copy
            # path and is not checked.  Older volumes may have no location.
            # The same checks guard burn and verify (db/first_disc.py).
            if staged_elsewhere(vol, location) and not allow_other_location:
                logger.error(
                    f"Receipt '{receipt_file}': '{label}' was staged for "
                    f"location {vol.location}, but the receipt says "
                    f"{location}; skipping.  If the disc really is kept at "
                    f"{location}, import it again with --allow-other-location."
                )
                refused += 1
                continue

            # #665: a volume whose staging never finished (no ISO hash was
            # recorded, so mastering or ECC was cut short) may have been
            # burned from an ISO without RS03 data.  Never record such a
            # disc as good on the receipt's word alone.
            if stage_unfinished(conn, vol) and not allow_incomplete:
                logger.error(
                    f"Receipt '{receipt_file}': the staging of '{label}' did "
                    "not finish (no ISO hash was recorded), so its ISO may "
                    "lack RS03 error correction; skipping.  Abort that burn "
                    "session ('lcsas session abort <session>') and stage "
                    "again.  If you have checked the disc and want it "
                    "recorded anyway, import again with "
                    "--allow-incomplete-staging."
                )
                refused += 1
                continue

            # #644: the receipt must name the ISO that was staged.  burn-iso
            # hashes whatever file it is given on the burning machine, so an
            # ISO damaged or swapped on its way there would otherwise burn,
            # pass its own verify, and import as VERIFIED.
            staged = get_staged_iso(conn, vol.volume_id)
            hash_mismatch = False
            unchecked = ""
            if staged is None:
                unchecked = f"no ISO hash was recorded when '{label}' was staged"
            elif not receipt_hash:
                unchecked = "the receipt carries no iso_sha256"
            else:
                staged_hash, staged_size = staged
                if receipt_hash != staged_hash:
                    logger.error(
                        f"Receipt '{receipt_file}' iso_sha256 {receipt_hash} "
                        f"does not match the ISO staged for volume "
                        f"'{label}' ({staged_hash}): the "
                        "disc was burned from a different or damaged copy "
                        "of the ISO; rejecting.  Copy the ISO again, check "
                        "it with sha256sum, and re-burn."
                    )
                    hash_mismatch = True
                elif (
                    receipt_size is not None and staged_size is not None
                    and receipt_size != staged_size
                ):
                    logger.error(
                        f"Receipt '{receipt_file}' iso_size_bytes "
                        f"{receipt_size} does not match the ISO staged for "
                        f"volume '{label}' ({staged_size} bytes); rejecting."
                    )
                    hash_mismatch = True
            # Issue #18: receipt-vs-prior-receipt hash check. If a previous
            # BURN_RECEIPT_IMPORTED event for this volume recorded an
            # iso_sha256, the new receipt's iso_sha256 must match. Mismatch
            # means the receipt is for a different physical ISO (swapped /
            # tampered / re-mastered) — reject without writing anything.
            if receipt_hash and not hash_mismatch:
                for prior in get_events_for_volume(
                    conn, vol.volume_id, "BURN_RECEIPT_IMPORTED"
                ):
                    try:
                        prior_detail = (
                            json.loads(prior.detail) if prior.detail else {}
                        )
                    except json.JSONDecodeError:
                        continue
                    prior_hash = prior_detail.get("iso_sha256") or ""
                    if prior_hash and prior_hash != receipt_hash:
                        logger.error(
                            f"Receipt '{receipt_file}' iso_sha256 "
                            f"{receipt_hash} does not match previously "
                            f"recorded hash {prior_hash} for volume "
                            f"'{label}'; rejecting."
                        )
                        hash_mismatch = True
                        break
            if hash_mismatch:
                refused += 1
                continue
            if unchecked:
                # #669: a volume becomes VERIFIED from a receipt only when
                # the receipt proves its disc holds the staged ISO.
                if first_disc and verify_passed and not allow_unhashed:
                    logger.error(
                        f"Receipt '{receipt_file}': {unchecked}, so the disc "
                        f"cannot be matched to the ISO staged for '{label}'; "
                        "skipping.  Check the disc against the staged ISO "
                        "(sha256sum), then import the receipt again with "
                        "--allow-unhashed."
                    )
                    refused += 1
                    continue
                logger.warning(
                    f"Receipt '{receipt_file}': {unchecked}; the check "
                    f"against the ISO staged for '{label}' was SKIPPED."
                )

            # #666: never turn a disc recorded lost, destroyed or out of
            # service back into an in-service one, unless this receipt is
            # for a disc burned after that was recorded (a real re-burn).
            old_copy = get_copy_at_location(conn, vol.volume_id, location)
            if (
                old_copy is not None and old_copy.status != "ACTIVE"
                and not verify_failed
            ):
                retired = (get_disc_retired_at(conn, vol.volume_id, location)
                           or old_copy.burn_date)
                retired_ts = _receipt_timestamp(retired)
                burn_ts = _receipt_timestamp(burn_date)
                if retired_ts is None or burn_ts is None or burn_ts <= retired_ts:
                    logger.warning(
                        f"Receipt '{receipt_file}': the disc of '{label}' at "
                        f"{location} was recorded as {old_copy.status} "
                        f"({retired or 'date unknown'}), and this receipt's "
                        f"burn date ({burn_date or 'none'}) is not later.  "
                        f"It stays {old_copy.status}; skipping."
                    )
                    refused += 1
                    continue

            # Issue #18: persist receipt provenance (iso_sha256, session_id,
            # device, pack_ids) on the master catalog as a
            # BURN_RECEIPT_IMPORTED audit event, so later "which device
            # burned this?" and "does the disc hash match the recorded one?"
            # queries can be answered from the catalog alone.  burn_date
            # lets a later import see that the receipt was imported (#666).
            provenance = {
                "iso_sha256": receipt_hash,
                "burn_date": burn_date,
                "session_id": receipt.get("session_id") or "",
                "device": receipt.get("device") or "",
                # pack_ids is emitted by the session-based burn path but NOT
                # by standalone `burn-iso` (documented limitation — see
                # docs/workflows/burn-iso-portable.md). Persist verbatim so
                # whichever path produced the receipt is preserved.
                "pack_ids": list(receipt.get("pack_ids") or []),
                "receipt_file": name,
                "verify_passed": raw_verify,
            }
            # #734: how the disc was checked.  `burn-iso` receipts carry
            # the hash read back from the disc (#664, null when nothing
            # was read) and whether the run only checked a disc burned
            # earlier (#673).  Session-burn receipts carry neither; the
            # keys are then left out.
            if "device_sha256" in receipt:
                dev_hash = receipt.get("device_sha256")
                provenance["device_sha256"] = (
                    str(dev_hash) if dev_hash is not None else None
                )
            if isinstance(receipt.get("verify_only"), bool):
                provenance["verify_only"] = receipt["verify_only"]

            # #754: the disc in service at this location was burned after
            # this receipt's disc (a re-burn there), so the receipt is for
            # a disc it replaced.  The disc record keeps its newer burn
            # date and verify time; a passing receipt only fills in an ISO
            # hash or size the record lacks (a disc recorded by 'verify
            # --disc --location' after a rebuild has none).  A failing one
            # records no VERIFY_FAIL_REBURN: the newer disc is what is
            # there.  The import event makes a re-run "already imported".
            if old_copy is not None and old_copy.status == "ACTIVE":
                recorded_ts = _receipt_timestamp(old_copy.burn_date)
                burn_ts = _receipt_timestamp(burn_date)
                if (recorded_ts is not None and burn_ts is not None
                        and burn_ts < recorded_ts):
                    filled = ""
                    if not verify_failed and (
                        (receipt_hash and not old_copy.iso_sha256)
                        or (receipt_size is not None
                            and old_copy.iso_size_bytes is None)
                    ):
                        conn.execute(
                            "UPDATE volume_copies SET "
                            "iso_sha256 = CASE WHEN COALESCE(iso_sha256, '') "
                            "= '' THEN ? ELSE iso_sha256 END, "
                            "iso_size_bytes = COALESCE(iso_size_bytes, ?) "
                            "WHERE id = ?",
                            (receipt_hash or None, receipt_size,
                             old_copy.id),
                        )
                        filled = (" Its ISO hash and size were added to the "
                                  "disc record, which lacked them.")
                    logger.warning(
                        f"Receipt '{receipt_file}': the disc of '{label}' "
                        f"at {location} on record was burned "
                        f"{old_copy.burn_date}, after this receipt's disc "
                        f"({burn_date}).  The newer disc record is kept."
                        f"{filled}"
                    )
                    add_event(
                        conn, vol.volume_id, "BURN_RECEIPT_IMPORTED",
                        location=location,
                        detail=json.dumps(provenance),
                        commit=False,
                    )
                    conn.commit()
                    superseded += 1
                    continue

            event_detail = f"Offline burn receipt: {name}"
            lifecycle = VolumeLifecycle(conn)
            if verify_failed:
                # #483: no disc is recorded; a BURNING volume's first disc
                # failing returns it to the status before its burn, so its
                # packs go back to the unarchived pool.  A BURNED volume
                # stays BURNED (#810): a disc of it exists.
                lifecycle.failing_receipt_imported(
                    vol.volume_id, first_disc=first_disc, location=location,
                    detail=event_detail,
                )
                logger.warning(
                    f"Receipt '{receipt_file}': the disc for '{label}' "
                    f"FAILED verification at {location}.  No disc was "
                    "recorded; that location still needs this volume.  "
                    + _reburn_hint(conn, vol.volume_id, location)
                )
            elif verify_passed:
                lifecycle.passing_receipt_imported(
                    vol.volume_id, first_disc=first_disc, location=location,
                    burn_date=burn_date, iso_sha256=receipt_hash or None,
                    iso_size_bytes=receipt_size,
                    # #646: burn-iso read the disc back right after the
                    # burn and compared its SHA-256 with the ISO (#664),
                    # as the direct burn path does, so the disc was
                    # verified then.
                    verified_at=_receipt_verified_at(burn_date),
                    detail=event_detail,
                    media_batch=media_batch,
                )
                batch_discs += bool(media_batch)
            else:
                logger.warning(
                    f"Receipt '{receipt_file}': '{label}' was burned at "
                    f"{location} without verification (burn-iso "
                    "--no-verify).  Recorded, but not as VERIFIED: check "
                    f"it with `lcsas verify {label} --disc`."
                )
                lifecycle.unverified_receipt_imported(
                    vol.volume_id, location=location, burn_date=burn_date,
                    iso_sha256=receipt_hash or None,
                    iso_size_bytes=receipt_size,
                    media_batch=media_batch,
                )
                batch_discs += bool(media_batch)

            add_event(
                conn, vol.volume_id, "BURN_RECEIPT_IMPORTED",
                location=location,
                detail=json.dumps(provenance),
                commit=False,
            )
            conn.commit()
            imported += 1
            recorded.append((vol.volume_id, Path(receipt_file), receipt,
                             verify_failed))

        # #968: leave what a local burn leaves: the session's status, and
        # a durable receipt beside the catalog.
        _after_receipts_imported(
            conn, recorded, _resolve_db_path(args, config).parent / "receipts",
        )

    logger.info(f"Imported {imported} receipt(s).")
    if batch_discs:
        logger.info(f"Recorded media batch {media_batch} on {batch_discs} "
                    "disc(s).")
    if already:
        logger.info(f"Skipped {already} receipt(s) that were already imported.")
    if superseded:
        logger.info(
            f"Kept the newer disc record for {superseded} receipt(s) of a "
            "disc that was burned again at the same location since."
        )
    if refused:
        logger.error(
            f"Rejected {refused} receipt(s); see the messages above.  The "
            "other receipts were imported."
        )
        return 1
    return 0


def cmd_catalog_validate(args: argparse.Namespace) -> int:
    """Check a mounted disc: its catalog, its manifest and its data files
    must agree (#963)."""
    from lcsas.db.disc_catalog import DiscCatalogError
    from lcsas.db.verify import validate_disc

    disc_path = args.disc
    if not disc_path.is_dir():
        logger.error("Disc path does not exist or is not a directory: %s", disc_path)
        return 1

    logger.info("Validating disc at: %s", disc_path)
    try:
        result = validate_disc(disc_path, content=getattr(args, "content", False))
    except (FileNotFoundError, ValueError, DiscCatalogError) as exc:
        logger.error("%s", exc)
        logger.error("Catalog validation FAILED: the disc catalog was not checked.")
        return 1

    logger.info("Volume label   : %s", result.volume_label or "(unknown)")
    logger.info("Catalog schema : v%s", result.catalog_version)
    logger.info("Catalog packs  : %d", result.catalog_pack_count)
    logger.info("Manifest packs : %d", result.manifest_pack_count)
    logger.info("Disc packs     : %d", result.disc_pack_count)

    for problem in result.problems:
        logger.error("%s", problem)

    if result.not_in_catalog:
        logger.error(
            "%d pack(s) in volume_info.json's manifest but NOT placed on this "
            "volume by the disc catalog:", len(result.not_in_catalog),
        )
        for sha in result.not_in_catalog:
            logger.error("  NOT IN CATALOG : %s", sha)

    if result.not_in_manifest:
        logger.error(
            "%d pack(s) placed on this volume by the disc catalog but NOT in "
            "volume_info.json's manifest:", len(result.not_in_manifest),
        )
        for sha in result.not_in_manifest:
            logger.error("  NOT IN MANIFEST: %s", sha)

    if result.missing_from_disc:
        logger.error(
            "%d pack(s) listed for this disc but MISSING from data/:",
            len(result.missing_from_disc),
        )
        for sha in result.missing_from_disc:
            logger.error("  MISSING: %s", sha)

    if result.orphaned_on_disc:
        logger.warning(
            "%d pack file(s) on disc but listed in neither the catalog nor "
            "the manifest (orphaned):",
            len(result.orphaned_on_disc),
        )
        for sha in result.orphaned_on_disc:
            logger.warning("  ORPHAN : %s", sha)

    if result.corrupt_on_disc:
        logger.error(
            "%d pack file(s) on disc are CORRUPT "
            "(content does not match the pack ID in the filename):",
            len(result.corrupt_on_disc),
        )
        for sha in result.corrupt_on_disc:
            logger.error("  CORRUPT: %s", sha)

    if result.ok:
        logger.info(
            "Catalog validation PASSED — the disc catalog, the manifest and "
            "the data files agree."
        )
        return 0
    logger.error(
        "Catalog validation FAILED — %d missing, %d orphaned, %d corrupt, "
        "%d not in the catalog, %d not in the manifest%s.",
        len(result.missing_from_disc),
        len(result.orphaned_on_disc),
        len(result.corrupt_on_disc),
        len(result.not_in_catalog),
        len(result.not_in_manifest),
        f", {len(result.problems)} other" if result.problems else "",
    )
    return 1


def cmd_catalog_reconcile(args: argparse.Namespace) -> int:
    """Report and optionally repair catalog/physical-state disagreements.

    Two checks (FMA-01):

    1. Ghost volumes — STAGING/BURNING with zero ``volume_copies`` rows,
       older than the cutoff.  These claim packs but correspond to no
       disc at all; restore pick lists offer them by label and an heir
       would hunt for a disc that never existed.  ``--fix`` deletes them
       (the migration path for catalogs predating the FMA-01 semantics).
    2. Durable volumes without an ACTIVE disc — status says a disc exists
       but no disc record backs it.  Report-only.
    """
    from lcsas.db.lifecycle import VolumeLifecycle
    from lcsas.db.models import Volume
    from lcsas.db.queries import (
        get_durable_volumes_without_active_copies,
        get_ghost_volumes,
        get_lost_volume_ids,
        get_volume_pack_stats_by_repo,
        volume_display_status,
    )
    from lcsas.db.sessions import staged_iso_present

    config = _load_config_opt(args)
    db_path = _resolve_db_path(args, config)
    include_waiting = getattr(args, "include_waiting", False)

    with _open_catalog(args, db_path=db_path) as conn:
        lifecycle = VolumeLifecycle(conn)
        candidates = get_ghost_volumes(conn, args.older_than_hours)
        # #746: a volume with no disc record whose events show a good disc
        # of it was burned (the #737 check session abort and stage --clean
        # use) is a burned volume, not a ghost.  Never deleted, even with
        # --include-waiting; its disc just needs recording.
        burned_unrecorded: list[tuple[Volume, str]] = []
        for v in candidates:
            evidence = lifecycle.burn_evidence(v.volume_id)
            if evidence is not None:
                burned_unrecorded.append((v, evidence))
        if burned_unrecorded:
            kept_ids = {v.volume_id for v, _why in burned_unrecorded}
            candidates = [v for v in candidates
                          if v.volume_id not in kept_ids]
            logger.warning(
                "%d volume(s) have no disc recorded, but a disc of each was "
                "burned; they are not ghosts and --fix never deletes them:",
                len(burned_unrecorded),
            )
            for v, why in burned_unrecorded:
                logger.warning("  %s  (status=%s, but %s)", v.label, v.status,
                               why)
            logger.warning(
                "  For each disc you hold, put it in the drive and run "
                "'lcsas verify <label> --disc --location <where it is "
                "kept>', or import its burn receipt with 'lcsas catalog "
                "import-receipts'."
            )

        # #758: a volume a catalog rebuild brought in with no record of
        # whether it was burned may have a disc.  Never deleted here, even
        # with --include-waiting; 'session abort --never-burned' is the
        # owner's way to say it never was.
        unknown = [v for v in candidates
                   if lifecycle.burn_unknown(v.volume_id)]
        if unknown:
            unknown_ids = {v.volume_id for v in unknown}
            candidates = [v for v in candidates
                          if v.volume_id not in unknown_ids]
            logger.warning(
                "%d volume(s) come from a catalog rebuilt from discs, and no "
                "disc it read shows whether they were burned; they are not "
                "ghosts and --fix never deletes them:", len(unknown),
            )
            for v in unknown:
                logger.warning("  %s  (status=%s)", v.label, v.status)
            logger.warning(
                "  For each disc you hold, put it in the drive and run "
                "'lcsas verify <label> --disc --location <where it is "
                "kept>', or import its burn receipt with 'lcsas catalog "
                "import-receipts'. If you are sure a volume was never "
                "burned, 'lcsas session abort --volume <label> "
                "--never-burned' deletes it."
            )

        # #647: a never-burned volume whose staged ISO still exists is
        # waiting to be burned (possibly on another machine, with its
        # receipt still to come), not a ghost.  --fix leaves it alone
        # unless --include-waiting.
        waiting = [v for v in candidates if staged_iso_present(conn, v.volume_id)]
        if waiting:
            logger.info(
                "%d volume(s) older than %dh are waiting to be burned "
                "(their staged ISOs still exist); not treated as ghosts%s:",
                len(waiting), args.older_than_hours,
                "" if include_waiting else " (--include-waiting to include them)",
            )
            for v in waiting:
                logger.info("  %s  (status=%s, created %s)",
                            v.label, v.status, v.created_at)
        ghosts = candidates if include_waiting else [
            v for v in candidates if v not in waiting
        ]
        drifted = get_durable_volumes_without_active_copies(conn)

        if drifted:
            logger.warning(
                "%d volume(s) have a durable status but no ACTIVE disc "
                "recorded (status/disc drift — investigate, not auto-fixed):",
                len(drifted),
            )
            lost_ids = get_lost_volume_ids(conn)
            for v in drifted:
                # Q33: one with disc records, none in service, is lost.
                shown = volume_display_status(v, lost_ids)
                recorded = f" (recorded as {v.status})" if shown != v.status else ""
                logger.warning("  %s  status=%s%s  location=%s",
                               v.label, shown, recorded, v.location)

        if not ghosts:
            logger.info(
                "Catalog reconcile: no ghost volumes found "
                "(STAGING/BURNING, zero copies, older than %dh).",
                args.older_than_hours,
            )
            return 0

        logger.warning(
            "%d ghost volume(s) — staged but with no record of ever being "
            "burned. Their packs are NOT on any disc:",
            len(ghosts),
        )
        ghost_pack_total = 0
        ghost_byte_total = 0
        for v in ghosts:
            stats = get_volume_pack_stats_by_repo(conn, v.volume_id)
            n_packs = sum(c for _r, c, _b in stats)
            n_bytes = sum(b for _r, _c, b in stats)
            ghost_pack_total += n_packs
            ghost_byte_total += n_bytes
            per_repo = "; ".join(
                f"{repo}: {c} pack(s), {b:,} bytes" for repo, c, b in stats
            ) or "no packs"
            logger.warning(
                "  %s  (status=%s, created %s) — %s",
                v.label, v.status, v.created_at, per_repo,
            )

        if not args.fix:
            logger.warning(
                "Run 'lcsas catalog reconcile --fix' to delete these "
                "volumes and return %d pack(s) (%s bytes) to the "
                "unarchived pool.",
                ghost_pack_total, f"{ghost_byte_total:,}",
            )
            return 1

        if not args.yes:
            try:
                confirmed = _confirm(
                    f"Delete {len(ghosts)} ghost volume(s) and return "
                    f"their packs to the unarchived pool? A burn receipt "
                    f"for a deleted volume can no longer be imported, and "
                    f"any of their ISOs left in the staging area are "
                    f"orphaned. Type 'yes' to confirm: "
                )
            except EOFError:
                logger.error(
                    "No terminal available for confirmation — re-run with "
                    "--yes to confirm non-interactively."
                )
                return 1
            if not confirmed:
                # #1096: a cancel is the owner's choice, not a failure:
                # exit 0, as every other cancel does.
                logger.info("Reconcile canceled — no changes made.")
                return 0

        ghost_ids = [v.volume_id for v in ghosts]
        placeholders = ",".join("?" for _ in ghost_ids)
        reclaimed = conn.execute(
            f"SELECT COUNT(DISTINCT pack_id) FROM volume_packs "
            f"WHERE volume_id IN ({placeholders})",
            ghost_ids,
        ).fetchone()[0]
        for v in ghosts:
            logger.info("Deleting ghost volume %s", v.label)
            lifecycle.never_burned_deleted(v.volume_id)
        logger.info(
            "Deleted %d ghost volume(s); %d pack(s) returned to the "
            "unarchived pool (re-run 'lcsas stage' to re-select them).",
            len(ghosts), int(reclaimed),
        )
    return 0


def _warn_unrecorded_splits(args: argparse.Namespace, output_db: Path) -> None:
    """Say how to record an existing password split again (#963, L8).

    A split made after the newest disc was staged is on no disc, so the
    rebuilt catalog has no record of it, and ``stage`` refuses while
    lcsas.toml says the password is split.  Splitting again would void
    the share cards already handed out; ``password split
    --record-existing`` records the existing split from one card.  Needs
    ``--config`` to know which repositories are split.
    """
    from lcsas.cli.common import _config_mirror
    from lcsas.db.key_escrow import get_split_for_repo
    from lcsas.db.repos import resolve_repo

    config = _load_config_opt(args)
    if config is None or not output_db.is_file():
        return
    split_repos = [n for n in sorted(config.repositories)
                   if config.repo_split(n)[0]]
    if not split_repos:
        return
    conn = sqlite3.connect(output_db)
    conn.row_factory = sqlite3.Row
    try:
        for name in split_repos:
            try:
                repo = resolve_repo(conn, name, _config_mirror(config, name))
            except ValueError:
                continue
            if repo is None or get_split_for_repo(conn, repo.repo_id) is not None:
                continue
            _, k, n = config.repo_split(name)
            logger.warning(
                "The rebuilt catalog records no password split for '%s', but "
                "lcsas.toml says its password is split %d-of-%d: no disc read "
                "carries the record (the split was made after the newest of "
                "them), and 'lcsas stage' refuses until it is recorded. If "
                "its share cards were handed out, record that split again "
                "from one card, which makes no new shares: lcsas --config "
                "... password split --repo %s --record-existing --share-file "
                "<card>.", name, k, n, name,
            )
    except sqlite3.Error:
        return
    finally:
        conn.close()


def cmd_catalog_rebuild(args: argparse.Namespace) -> int:
    """Rebuild the master catalog by merging disc catalogs."""
    from lcsas.db.rebuild import rebuild_catalog

    disc_dirs = [Path(d) for d in args.disc_dirs]
    output_db = args.output

    # Basic sanity checks
    bad = [str(d) for d in disc_dirs if not d.is_dir()]
    if bad:
        for b in bad:
            logger.error("Not a directory (disc not mounted?): %s", b)
        return 1

    logger.info(
        "Rebuilding catalog from %d disc(s) → %s", len(disc_dirs), output_db
    )
    # #1093: the output may be the live master catalog: the merge holds
    # its catalog lock, waiting up to --lock-timeout like other writers.
    result = rebuild_catalog(
        disc_dirs, output_db, lock_timeout=_resolve_lock_timeout(args))

    logger.info("Discs processed  : %d", result.discs_processed)
    if result.discs_skipped:
        logger.warning("Discs skipped    : %d (see errors above)", result.discs_skipped)
    logger.info("Repositories     : %d new", result.repositories_merged)
    logger.info("Volumes          : %d new", result.volumes_merged)
    logger.info("Packs            : %d new", result.packs_merged)
    logger.info("Snapshots        : %d new", result.snapshots_merged)
    logger.info("Password splits  : %d recorded", result.splits_merged)

    # #957: a disc knows the last label number of its own burn session,
    # not of sessions staged after it.  Say where numbering continues, so
    # an owner holding a newer disc reads it before staging.
    if result.label_mark:
        seen = (f" ({result.label_mark_label})"
                if result.label_mark_label else "")
        logger.info(
            "Labels continue after number %04d%s, the highest number any "
            "disc read here knows. If you hold a disc with a higher number, "
            "read it too before staging.", result.label_mark, seen,
        )

    # FMA-06: mixed-age disc boxes carry conflicting catalog views; the
    # merge keeps the freshest one and explains what it overrode here.
    if result.warnings:
        logger.warning("Rebuild produced %d warning(s):", len(result.warnings))
        for warning in result.warnings:
            logger.warning("  %s", warning)

    # #678: a disc cannot record its own burn, so the newest burn
    # session's volumes come back with no disc record.  Their discs were
    # read, so the rebuild marked them BURNED; where each disc is kept
    # and its verify must be entered again.
    if result.needs_verify:
        logger.warning(
            "%d volume(s) were marked BURNED because their own disc was "
            "read, but no disc records where they are kept or that they "
            "were verified: %s",
            len(result.needs_verify), ", ".join(result.needs_verify),
        )
        logger.warning(
            "For each disc of them you hold, put it in the drive and run "
            "(against the rebuilt catalog, --catalog %s):", output_db,
        )
        for label in result.needs_verify:
            logger.warning(
                "  lcsas verify %s --disc --location <where it is kept>",
                label,
            )
        logger.warning(
            "That records the disc at its location and marks the volume "
            "VERIFIED. Until then, 'lcsas session abort' and 'lcsas stage "
            "--clean' refuse their burn session, so it keeps its ISOs."
        )

    # #758: volumes staged before a disc that was read, whose own disc
    # was not read: nothing shows whether they were burned.
    if result.burn_unknown:
        logger.warning(
            "%d volume(s) are STAGING with no disc recorded, and no disc "
            "that was read shows whether they were burned: %s",
            len(result.burn_unknown), ", ".join(result.burn_unknown),
        )
        logger.warning(
            "For each disc of them you hold, run 'lcsas verify <label> "
            "--disc --location <where it is kept>' (or import its burn "
            "receipt). 'lcsas session abort', 'lcsas stage --clean' and "
            "'lcsas catalog reconcile --fix' never delete them; if you are "
            "sure one was never burned, 'lcsas session abort --volume "
            "<label> --never-burned' deletes it."
        )

    # #963 (L8): a split made after the newest disc read is on no disc.
    _warn_unrecorded_splits(args, output_db)

    # #963: what a catalog rebuilt from discs cannot know.
    if result.as_of:
        logger.warning(
            "This catalog is as of %s, the date of the newest disc read "
            "(%s). It cannot know what happened after: discs destroyed, "
            "lost, moved, or burned later for another location. Record those "
            "again ('lcsas disc destroy <label> <location>' with --lost for a "
            "lost disc, 'lcsas location move <label> --from <old> --to <new>', "
            "'lcsas verify <label> --disc --location <where it is kept>'). "
            "Until then 'lcsas location list' can show a location behind by "
            "discs it already holds: check what each location holds before "
            "burning copies.",
            result.as_of, result.newest_disc,
        )

    if result.errors:
        logger.error("Rebuild completed with %d error(s):", len(result.errors))
        for err in result.errors:
            logger.error("  %s", err)
        return 1

    logger.info("Catalog rebuild complete: %s", output_db)
    return 0


def cmd_catalog_backup(args: argparse.Namespace) -> int:
    """``lcsas catalog backup DEST``: a consistent copy of the master
    catalog, safe while cron runs other commands (#1097).

    The copy is taken under the catalog lock, held shared, with SQLite's
    online backup API (:func:`lcsas.db.backup.backup_catalog`).  The
    catalog is not migrated: a backup only reads it.
    """
    from lcsas.cli.common import _open_existing_catalog, _resolve_lock_timeout
    from lcsas.db.backup import CatalogBackupError, backup_catalog

    config = _load_config_opt(args)
    db_path = _resolve_db_path(args, config)
    # A missing or mistyped catalog is refused here: opening it under the
    # lock would create an empty one.
    _open_existing_catalog(db_path).close()
    try:
        made = backup_catalog(
            db_path, args.dest, force=args.force,
            timeout=_resolve_lock_timeout(args),
        )
    except CatalogBackupError as exc:
        logger.error(str(exc))
        return 1
    logger.info(
        "Backed up the master catalog %s to %s (%d volume(s), %d disc "
        "record(s), %.1f MB).",
        db_path, made.dest, made.volumes, made.discs, made.size_bytes / 1e6,
    )
    logger.info(
        "To use it, copy it back over the catalog while nothing else uses "
        "the catalog. Anything recorded after this backup must then be "
        "recorded again."
    )
    return 0
