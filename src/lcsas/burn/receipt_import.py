"""Importing burn receipts into the catalog (#969).

``lcsas catalog import-receipts`` records the discs of remote burns
(``burn-iso --emit-receipt``) and replays the receipts ``lcsas burn``
keeps beside the catalog onto a rebuilt one.  :class:`ReceiptImport`
holds the rules; the command reads its options and says the totals.

A receipt for a volume with no verified disc yet (STAGING, BURNING or
BURNED; #670) moves the volume on:

- verify_passed=true  → VERIFIED (+ mark_closed, VERIFY_PASS).  The
  receipt's iso_sha256 must match the ISO recorded at staging, unless
  allow_unhashed (#669).
- verify_passed=false → back to STAGING, VERIFY_FAIL event (#483, as
  burn_session does: the packs go back to the unarchived pool, and
  ``lcsas stage --for-location`` stages them again, #671)
- verify_passed=null  → BURNED (burn-iso --no-verify: a disc exists but
  was never read back, so it is not VERIFIED)

Already-VERIFIED volumes (re-burn to a new location) keep their status.

A disc is recorded for every receipt except verify_passed=false: a disc
that failed verification is not recorded (BURN-05, as burn_session does),
so that location still needs the volume.  A re-burn that failed gets a
VERIFY_FAIL_REBURN event instead (#514).  A failing receipt of a check
that burned nothing (``burn-iso --verify-only``, the yearly read-back)
is about the disc in service at its location: a VERIFY_FAIL against that
disc, as ``verify --mark-failed`` records it (#1318).

A receipt for a volume of a burn session whose stage was killed (no
session.json in its staging folder, #862) is refused, as ``burn``
refuses the session (#1318).

Every receipt that cannot be imported is refused with a message, the
others are still imported (#669).  A receipt imported before is skipped
as "already imported", and an old receipt never brings back a disc
recorded lost or destroyed (#666).
"""

from __future__ import annotations

import enum
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from lcsas.burn.receipt import (
    InvalidReceiptError,
    ReceiptFile,
    durable_name_of,
    read_receipt,
)
from lcsas.db.volume_iso import fill_volume_iso, volume_iso
from lcsas.log import get_logger

if TYPE_CHECKING:
    from collections.abc import Sequence

    from lcsas.db.models import Volume, VolumeCopy

logger = get_logger()


class Imported(enum.Enum):
    """What :meth:`ReceiptImport.import_file` did with one receipt."""

    #: A disc was recorded (verify_passed true or null).
    DISC = "disc recorded"
    #: The disc failed verification: recorded as such, with no disc.
    FAILED_DISC = "failed disc recorded"
    #: Imported before; nothing changed.
    ALREADY = "already imported"
    #: A newer disc at the location was kept (#754).
    SUPERSEDED = "superseded"
    #: Refused, with a message saying why.
    REFUSED = "refused"


@dataclass(frozen=True)
class ImportOptions:
    """The overrides of ``catalog import-receipts``."""

    #: --allow-unhashed: a passing receipt that cannot be matched to the
    #: staged ISO may still make the volume VERIFIED (#669).
    allow_unhashed: bool = False
    #: --allow-other-location: a first disc at another location than the
    #: one the volume was staged for (#669).
    allow_other_location: bool = False
    #: --allow-incomplete-staging: a disc of a volume whose staging never
    #: finished (#665).
    allow_incomplete_staging: bool = False
    #: --media-batch, cleaned (#1097); "" for none.
    media_batch: str = ""


def _check_only_time(receipt_file: str | Path) -> tuple[bool, float] | None:
    """For the receipt of a check that burned nothing (``burn-iso
    --verify-only``): the key its run sorts it by, ``(its check time
    cannot be read, the check time)``, so that a receipt with no
    readable time comes last.  None for any other receipt, and for a
    file that is no receipt (its import says so, in its place)."""
    from lcsas.utils.timestamps import parse_utc

    try:
        receipt = read_receipt(receipt_file)
    except InvalidReceiptError:
        return None
    if receipt.raw.get("verify_only") is not True:
        return None
    when = parse_utc(receipt.burn_date)
    return (when is None, when.timestamp() if when is not None else 0.0)


def _failed_check_date(
    conn: sqlite3.Connection, volume_id: int, location: str,
    discs: Sequence[VolumeCopy], checked_at: str,
) -> str:
    """The date of the VERIFY_FAIL event for a check of *discs* (the
    discs of the volume in service at *location*) made at *checked_at*
    (#1318): *checked_at*, unless a pass that the check came after is
    dated later, then now.

    ``status`` takes the newest check event of a disc as its result.  A
    receipt's failing check is dated when the disc was read
    (*checked_at*, #1233), but the VERIFY_PASS of a passing receipt is
    dated when it was imported.  So when the receipt of the burn and
    the receipt of a later failing read-back are imported together (the
    kept receipts replayed onto a rebuilt catalog, or the first receipt
    imported late), the pass was dated after the failure it came before,
    and the failed disc counted as passed.  ``last_verified_at`` holds
    when a disc was last read and passed: only when that is after
    *checked_at* for every disc is a later-dated pass really later.
    """
    from lcsas.db.volume_events import event_now
    from lcsas.utils.timestamps import parse_utc

    when = parse_utc(checked_at)
    if when is None:
        return checked_at

    def passed_since(disc: VolumeCopy) -> bool:
        last = parse_utc(disc.last_verified_at)
        return last is not None and last > when

    if discs and all(passed_since(d) for d in discs):
        return checked_at
    row = conn.execute(
        "SELECT event_date FROM volume_events WHERE volume_id = ? "
        "AND event_type = 'VERIFY_PASS' "
        "AND (location = ? OR location IS NULL) "
        "ORDER BY julianday(event_date) DESC LIMIT 1",
        (volume_id, location)).fetchone()
    newest = parse_utc(row[0]) if row is not None else None
    return (event_now(conn, volume_id)
            if newest is not None and newest >= when else checked_at)


def _passed_check_date(
    conn: sqlite3.Connection, disc: VolumeCopy, checked_at: str,
) -> str:
    """The date of the VERIFY_PASS event for a check of *disc* made at
    *checked_at*: now, as an import dates a pass, unless a failed check of
    it is newer, then *checked_at*, so that the failure still counts.

    A failure is as old as its event, or as the "(checked DATE)" in its
    detail when :func:`_failed_check_date` had to date it later."""
    from lcsas.db.volume_events import event_now
    from lcsas.utils.timestamps import parse_utc

    when = parse_utc(checked_at)
    if when is None:
        return event_now(conn, disc.volume_id)
    for row in conn.execute(
            "SELECT event_date, detail FROM volume_events "
            "WHERE volume_id = ? AND event_type = 'VERIFY_FAIL' "
            "AND (disc_id = ? OR (disc_id IS NULL "
            "AND (location = ? OR location IS NULL)))",
            (disc.volume_id, disc.id, disc.location)):
        said = re.search(r"\(checked ([^)]+)\)$", str(row["detail"] or ""))
        failed = parse_utc(said.group(1) if said else row["event_date"])
        if failed is not None and failed > when:
            return checked_at
    return event_now(conn, disc.volume_id)


def _burned_before_stage(burn_date: object, staged_at: object) -> str:
    """The warning for a receipt whose *burn_date* is before its volume
    was staged, *staged_at* (#1334): the clock of the computer that
    burned the disc was behind.  "" otherwise.  The dates of a receipt
    are recorded as it gives them, so an older check may look newer."""
    from lcsas.utils.timestamps import parse_utc

    burned, staged = parse_utc(burn_date), parse_utc(staged_at)
    if burned is None or staged is None or staged - burned < timedelta(
            minutes=1):
        return ""
    return (
        f"it is dated {burned.isoformat()[:19].replace('T', ' ')}, before "
        f"its volume was staged "
        f"({staged.isoformat()[:19].replace('T', ' ')}). The clock of the "
        f"computer that burned the disc was wrong then: set it before the "
        f"next burn. The date was recorded as the receipt gives it.")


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


def _check_again(places: Sequence[str]) -> str:
    """How to check a disc again from its receipt when it is at another
    place than the receipt says, one of *places* (#1216)."""
    where = places[0] if len(places) == 1 else "<its place>"
    return (
        f"Check the disc again and say where it is kept now: 'lcsas "
        f"burn-iso <receipt> --verify-only --location {where} "
        f"--allow-other-location --emit-receipt <folder>', then import the "
        f"receipt that writes.")


def _timestamp(value: object) -> float | None:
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


def receipt_already_imported(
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
    burn at the location replaced the record.  An import dates a
    failing receipt's verify event with the receipt's burn date too
    (#1233), so a second import of that receipt matches it here; it
    dates the rest of its events with the import time.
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
    return receipt_disc(conn, volume_id, location, burn_date,
                        receipt_hash) is not None


def receipt_disc(
    conn: sqlite3.Connection,
    volume_id: int,
    location: str,
    burn_date: str,
    receipt_hash: str,
) -> VolumeCopy | None:
    """The disc a receipt describes: one of the volume's discs at
    *location* with the receipt's burn date and ISO hash, or None.  A
    receipt without a hash (an early ``burn-iso``) is told by its date.
    Since schema v11 several discs of a volume may be recorded there
    (#969), deprecated, destroyed or lost ones among them."""
    from lcsas.db.volume_copies import discs_of_volume_at
    from lcsas.utils.timestamps import same_instant

    for copy in discs_of_volume_at(conn, volume_id, location):
        if (same_instant(copy.burn_date, burn_date)
                and receipt_hash in ("", copy.iso_sha256)):
            return copy
    return None


def receipt_session(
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


def killed_stage_of(
    conn: sqlite3.Connection, volume_id: int, named: object,
) -> str | None:
    """The burn session a receipt's disc was burned from, when its stage
    was killed hard (#862, #1318): its staging folder is there and has
    no session.json (:func:`~lcsas.burn.orchestrator.unfinished_stage_refusal`,
    the test ``lcsas burn`` makes).  None when the stage finished, the
    volume is in no session, or the folder is gone (a cleaned session,
    a catalog rebuilt from discs)."""
    from lcsas.burn.orchestrator import unfinished_stage_refusal
    from lcsas.db.sessions import get_session, recorded_path

    session_id = receipt_session(conn, volume_id, named)
    if session_id is None:
        return None
    folder = recorded_path(get_session(conn, session_id).staging_dir)
    if folder is None or unfinished_stage_refusal(folder, session_id) is None:
        return None
    return session_id


def _other_iso(
    receipt_file: object, receipt_hash: str, known_hash: str, label: str,
) -> str:
    """Why a receipt is refused whose ISO is not the one an earlier receipt
    or a disc gave for the volume."""
    return (
        f"Receipt '{receipt_file}' iso_sha256 {receipt_hash} does not match "
        f"previously recorded hash {known_hash} for volume '{label}'; "
        "rejecting.  Find out which ISO is on this disc: read it with "
        "'lcsas burn-iso ISO --verify-only' against the ISO you burned the "
        "volume's other disc from. If it does not match, burn that ISO on a "
        "new disc."
    )


class ReceiptImport:
    """One ``catalog import-receipts`` run on a catalog.

    :meth:`import_files` imports the receipts of the run
    (:meth:`import_file` one of them, and commits it); :meth:`finish`
    then leaves what a local burn leaves.  Messages are logged as each
    receipt is decided.
    """

    def __init__(self, conn: sqlite3.Connection,
                 options: ImportOptions | None = None) -> None:
        self._conn = conn
        self._options = options or ImportOptions()
        #: Passed checks that no disc could be marked with (two or more
        #: discs of the volume at the location).
        self.unmarked = 0
        # (volume_id, receipt file, receipt, failed, a later check of a
        # recorded disc that passed, the volume had a disc recorded there
        # before) of each import.
        self._recorded: list[
            tuple[int, Path, ReceiptFile, bool, bool, bool]] = []
        # #1152: the volume labels of the receipts refused, but for a
        # refusal whose message ends with the split's fix (#1265: the
        # warning would otherwise say to do that fix, then its own).
        self._refused: set[str] = set()
        # #1265: the refusal of the receipt being imported ended with the
        # split's fix.
        self._split_fix_said = False

    def import_files(
        self, receipt_files: Sequence[str | Path],
    ) -> list[Imported]:
        """Import *receipt_files*; what was done with each, in the order
        given.

        They are imported in the order given, but for the receipts of a
        check that burned nothing (``verify_only``, #1318): those come
        after all the others, in the order of their check times.  A
        check is of a disc burned earlier, so the receipt of that burn,
        when it is in the same run, is imported first, whatever the
        files are called.  Imported first, a failing check found no disc
        in service: it was taken for a failed first disc, and the pass
        of the burn imported after it then looked newer, so ``status``
        listed nothing although the later check had failed.  The outcome
        is now that of the burn's receipt first (:func:`_failed_check_date`
        dates the failure after that pass).
        """
        later: list[tuple[bool, float, int]] = []
        results: dict[int, Imported] = {}
        for index, receipt_file in enumerate(receipt_files):
            when = _check_only_time(receipt_file)
            if when is None:
                results[index] = self.import_file(receipt_file)
            else:
                later.append((*when, index))
        for _undated, _when, index in sorted(later):
            results[index] = self.import_file(receipt_files[index])
        return [results[index] for index in range(len(receipt_files))]

    def import_file(self, receipt_file: str | Path) -> Imported:
        """Import the receipt file *receipt_file*.

        A receipt that cannot be imported is refused with a message and
        the run goes on (#522); :attr:`Imported.REFUSED` says so (#669).
        """
        try:
            receipt = read_receipt(receipt_file)
        except InvalidReceiptError as e:
            logger.warning(str(e))
            return Imported.REFUSED
        self._split_fix_said = False
        result = self._import(receipt_file, receipt)
        if result is Imported.REFUSED and not self._split_fix_said:
            self._refused.add(receipt.volume_label)
        return result

    def _import(
        self, receipt_file: str | Path, receipt: ReceiptFile,
    ) -> Imported:
        from lcsas.burn.next_step import (
            reburn_hint,
            reburn_plan,
            replacement_hint,
        )
        from lcsas.burn.orchestrator import SESSION_MANIFEST
        from lcsas.config.restage import restage_command, sets_of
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
        from lcsas.db.volume_copies import (
            discs_moved_away,
            discs_of_volume_at,
            get_copies_for_volume,
            get_copy_at_location,
            get_disc_retired_at,
        )
        from lcsas.db.volume_events import add_event, get_events_for_volume
        from lcsas.db.volumes import get_volume_by_label
        from lcsas.utils.timestamps import is_ahead

        conn = self._conn
        opts = self._options
        verify_passed = receipt.verify_passed is True
        verify_failed = receipt.verify_passed is False
        label = receipt.volume_label
        location = receipt.location
        receipt_hash = receipt.iso_sha256
        burn_date = receipt.burn_date
        receipt_size = receipt.iso_size_bytes
        name = Path(receipt_file).name
        # burn-iso --verify-only: a disc burned earlier was read.
        check_only = receipt.raw.get("verify_only") is True

        vol = get_volume_by_label(conn, label)
        if vol is None:
            from lcsas.db.label_mark import label_seq, next_label_seq

            seq = label_seq(label)
            if seq is not None and seq >= next_label_seq(conn, ""):
                # #1180: numbered above every label this catalog knows,
                # so the catalog is older than the disc: one copied back
                # from a backup made before the disc was burned.
                logger.warning(
                    f"Volume '{label}' not found, skipping. Its number is "
                    "above every label in this catalog, so the catalog is "
                    "older than that disc (copied back from a backup?). "
                    "Rebuild the catalog from the disc with the highest "
                    "number first, as 'The master catalog is lost' in "
                    "docs/guides/occasional-tasks.md says, then import the "
                    "receipts again.")
            elif seq is not None:
                # #1299: a number this archive gave out: its volume was
                # deleted, so the disc is one the catalog will never know.
                logger.warning(
                    f"Volume '{label}' not found, skipping. This archive "
                    "has given out that label number, so the volume was "
                    "deleted since it was staged ('lcsas session abort' or "
                    "'lcsas catalog reconcile --fix'), or the disc is of "
                    "another archive. If it was deleted, its packs go on a "
                    "volume with a new label, and the disc counts at no "
                    "location: do not keep it with the others. Mark it "
                    "void or destroy it, and delete that copy of the ISO.")
            else:
                logger.warning(f"Volume '{label}' not found, skipping.")
            return Imported.REFUSED

        # #666: a receipt imported before changes nothing.  In particular
        # it never brings back a disc recorded lost or destroyed since.
        if receipt_already_imported(
            conn, vol.volume_id, location, burn_date, receipt_hash,
        ):
            copy = (receipt_disc(conn, vol.volume_id, location,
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
            return Imported.ALREADY

        # #669: the location must be a known one, as for `lcsas burn`;
        # a mistyped name must not become a new location.
        try:
            resolve_location(conn, location)
        except UnknownLocationError as exc:
            known = [loc.name for loc in list_locations(conn)]
            same = [n for n in known if n.casefold() == location.casefold()]
            if same:
                logger.error(
                    f"Receipt '{receipt_file}': the location '{location}' "
                    f"is registered as '{same[0]}'. In the receipt file, "
                    f"change \"location\" to \"{same[0]}\" and import it "
                    "again; skipping."
                )
                return Imported.REFUSED
            hint = (f" Did you mean: {', '.join(exc.suggestions)}?"
                    if exc.suggestions else "")
            held = sorted({d.location for d in get_copies_for_volume(
                conn, vol.volume_id)})
            if check_only and held:
                # #1216: a check from the receipt of the disc's burn
                # names the place by its name then.  Registering that
                # name again would record a disc that does not exist.
                logger.error(
                    f"Receipt '{receipt_file}': unknown location "
                    f"'{location}'.{hint} The disc of '{label}' in service "
                    f"is recorded at {' and at '.join(held)}: the place may "
                    f"have a new name, or the disc was moved.  Nothing was "
                    f"recorded; skipping.  {_check_again(held)}"
                )
                return Imported.REFUSED
            logger.error(
                f"Receipt '{receipt_file}': unknown location "
                f"'{location}'.{hint} Known locations: "
                f"{', '.join(known) if known else '(none)'}.  If the "
                "disc really is kept there, register it with 'lcsas "
                f"location add {location}' and import the receipt "
                "again; skipping."
            )
            return Imported.REFUSED

        # #670: STAGING, BURNING and BURNED all have no verified disc yet.
        first_disc = needs_first_disc(vol)

        # #669: the first disc belongs where the volume was staged for.
        # A VERIFIED volume taking a disc elsewhere is the multi-copy
        # path and is not checked.  Older volumes may have no location,
        # and one staged by rc7 or older no known one (#1204): the
        # receipt names it.  The same checks guard burn and verify (db/first_disc.py).
        if (staged_elsewhere(conn, vol, location)
                and not opts.allow_other_location):
            logger.error(
                f"Receipt '{receipt_file}': '{label}' was staged for "
                f"location {vol.location}, but the receipt says "
                f"{location}; skipping.  If the disc really is kept at "
                f"{location}, import it again with --allow-other-location."
            )
            return Imported.REFUSED

        # #665: a volume whose staging never finished (no ISO hash was
        # recorded, so mastering or ECC was cut short) may have been
        # burned from an ISO without RS03 data.  Never record such a
        # disc as good on the receipt's word alone.
        if (stage_unfinished(conn, vol)
                and not opts.allow_incomplete_staging):
            logger.error(
                f"Receipt '{receipt_file}': the staging of '{label}' did "
                "not finish (no ISO hash was recorded), so its ISO may "
                "lack RS03 error correction; skipping.  Abort that burn "
                "session ('lcsas session abort <session>') and stage "
                "again.  If you have checked the disc and want it "
                "recorded anyway, import again with "
                "--allow-incomplete-staging."
            )
            return Imported.REFUSED

        # #1318: a stage killed hard (#862) leaves the volumes it had
        # finished with an ISO, a hash and no session.json.  'burn'
        # refuses them, and so does burn-iso while the ISO is in its
        # staging folder; a copy burned on another computer reaches the
        # catalog only here.  Its disc lists backups whose packs were
        # planned for volumes never made, so it is not recorded as good.
        killed = (killed_stage_of(conn, vol.volume_id,
                                  receipt.raw.get("session_id"))
                  if first_disc else None)
        if killed is not None and not opts.allow_incomplete_staging:
            logger.error(
                f"Receipt '{receipt_file}': the stage of burn session "
                f"{killed} did not finish (its staging folder has no "
                f"{SESSION_MANIFEST}: the stage was killed), so the disc "
                f"of '{label}' may list backups whose packs are on no "
                "disc; skipping.  Do not keep that disc with the others.  "
                f"Remove the session with 'lcsas session abort {killed}', "
                "then stage and burn again.  If you have checked the disc "
                "and want it recorded anyway, import again with "
                "--allow-incomplete-staging."
            )
            return Imported.REFUSED

        # #644: the receipt must name the ISO that was staged.  burn-iso
        # hashes whatever file it is given on the burning machine, so an
        # ISO damaged or swapped on its way there would otherwise burn,
        # pass its own verify, and import as VERIFIED.
        staged = volume_iso(conn, vol.volume_id)
        hash_mismatch = False
        unchecked = ""
        if staged is None:
            unchecked = f"no ISO hash was recorded when '{label}' was staged"
        elif not receipt_hash:
            unchecked = "the receipt carries no iso_sha256"
        else:
            staged_hash, staged_size = staged.sha256, staged.size_bytes
            if (receipt_hash != staged_hash
                    and not self._staged_here(vol.volume_id)):
                # The hash on record came from a receipt or a disc, not
                # from a stage of this catalog: which of the two ISOs is
                # the right one is not known.
                logger.error(
                    _other_iso(receipt_file, receipt_hash, staged_hash, label))
                hash_mismatch = True
            elif receipt_hash != staged_hash:
                # #1159: never a re-burn that 'burn' refuses as staged
                # before a password split: the split's fix (#1265: after
                # the other volumes' receipts).  Another refusal leaves
                # the sentence as it is (BurnPlan.split_refused).
                again = reburn_plan(conn, vol.volume_id, location)
                self._split_fix_said = (again is not None
                                        and again.split_refused)
                remedy = (again.receipt_step(vol.volume_id)
                          if again is not None and again.split_refused
                          else "Copy the ISO again, check it with sha256sum, "
                               "and re-burn.")
                logger.error(
                    f"Receipt '{receipt_file}' iso_sha256 {receipt_hash} "
                    f"does not match the ISO staged for volume "
                    f"'{label}' ({staged_hash}): the "
                    "disc was burned from a different or damaged copy "
                    f"of the ISO; rejecting.  {remedy}"
                )
                hash_mismatch = True
            elif (
                receipt_size is not None and staged_size is not None
                and receipt_size != staged_size
            ):
                logger.error(
                    f"Receipt '{receipt_file}' iso_size_bytes "
                    f"{receipt_size} does not match the ISO staged for "
                    f"volume '{label}' ({staged_size} bytes), although the "
                    "hash does: the receipt file was changed or damaged; "
                    "rejecting.  Copy it again from the computer that "
                    "burned the disc."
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
                    logger.error(_other_iso(
                        receipt_file, receipt_hash, prior_hash, label))
                    hash_mismatch = True
                    break
        if hash_mismatch:
            return Imported.REFUSED
        if unchecked:
            # #669: a volume becomes VERIFIED from a receipt only when
            # the receipt proves its disc holds the staged ISO.
            if first_disc and verify_passed and not opts.allow_unhashed:
                logger.error(
                    f"Receipt '{receipt_file}': {unchecked}, so the disc "
                    f"cannot be matched to the ISO staged for '{label}'; "
                    "skipping.  Check the disc against the staged ISO "
                    "(sha256sum), then import the receipt again with "
                    "--allow-unhashed."
                )
                return Imported.REFUSED
            logger.warning(
                f"Receipt '{receipt_file}': {unchecked}; the check "
                f"against the ISO staged for '{label}' was SKIPPED."
            )

        # #1216: a check from the receipt of the disc's burn names the
        # place the disc was burned for.  Moved since, the disc is not
        # there: a pass was recorded as a new disc that does not exist,
        # and a failure against none.
        moved = (
            discs_moved_away(conn, vol.volume_id, location)
            if check_only and not opts.allow_other_location
            and not discs_of_volume_at(conn, vol.volume_id, location,
                                       ("ACTIVE",))
            else [])
        if moved:
            places = sorted({d.location for d in moved})
            logger.error(
                f"Receipt '{receipt_file}': no disc of '{label}' is in "
                f"service at {location}: its disc was moved from there to "
                f"{' and '.join(places)}.  Nothing was recorded; skipping.  "
                f"{_check_again(places)}  If the disc you checked is "
                f"another one, kept at {location}, import this receipt "
                f"again with --allow-other-location."
            )
            return Imported.REFUSED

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
            retired_ts = _timestamp(retired)
            burn_ts = _timestamp(burn_date)
            if retired_ts is None or burn_ts is None or burn_ts <= retired_ts:
                logger.warning(
                    f"Receipt '{receipt_file}': the disc of '{label}' at "
                    f"{location} was recorded as {old_copy.status} "
                    f"({retired or 'date unknown'}), and this receipt's "
                    f"burn date ({burn_date or 'none'}) is not later.  "
                    f"It stays {old_copy.status}; skipping."
                )
                return Imported.REFUSED

        provenance = receipt.provenance(name)

        # #754: the disc in service at this location was burned after
        # this receipt's disc (a re-burn there), so the receipt is for
        # a disc it replaced.  The disc record keeps its newer burn
        # date and verify time; a passing receipt only fills in an ISO
        # hash or size the volume lacks (after a rebuild it may).  A failing one
        # records no VERIFY_FAIL_REBURN: the newer disc is what is
        # there.  The import event makes a re-run "already imported".
        # #1216: a burn date in the future (a clock that was ahead) does
        # not show that the recorded disc is the newer one, when the
        # receipt's own date is possible: the receipt counts.
        if old_copy is not None and old_copy.status == "ACTIVE":
            recorded_ts = _timestamp(old_copy.burn_date)
            burn_ts = _timestamp(burn_date)
            no_proof = (is_ahead(old_copy.burn_date)
                        and not is_ahead(burn_date))
            if (recorded_ts is not None and burn_ts is not None
                    and burn_ts < recorded_ts and not no_proof):
                filled = ""
                if not verify_failed and fill_volume_iso(
                        conn, vol.volume_id, receipt_hash, receipt_size):
                    filled = (" The ISO hash and size it gives were added "
                              "to the volume's record, which lacked them.")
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
                return Imported.SUPERSEDED

        event_detail = f"Offline burn receipt: {name}"
        lifecycle = VolumeLifecycle(conn)
        # #1207: a failed re-burn leaves the disc in service there as it is.
        disc_kept = verify_failed and old_copy is not None and (
            old_copy.status == "ACTIVE")
        # #1318: a check of a disc burned earlier (burn-iso --verify-only,
        # the yearly read-back) while a disc of the volume is in service
        # there: it is that disc that passed or failed, not a new one.
        checked = (
            discs_of_volume_at(conn, vol.volume_id, location, ("ACTIVE",))
            if (verify_failed or verify_passed) and check_only
            else [])
        if checked and verify_passed:
            self._record_passed_check(
                vol, checked, receipt_file, event_detail,
                checked_at=_receipt_verified_at(burn_date),
                iso_sha256=receipt_hash or None, iso_size_bytes=receipt_size,
                media_batch=opts.media_batch)
        elif checked:
            # The failure 'verify --mark-failed' records (#1183): against
            # the disc, when the location has one disc of the volume.
            disc = checked[0] if len(checked) == 1 else None
            checked_at = _receipt_verified_at(burn_date)
            dated = _failed_check_date(
                conn, vol.volume_id, location, checked, checked_at)
            add_event(
                conn, vol.volume_id, "VERIFY_FAIL", location=location,
                detail=(event_detail if dated == checked_at else
                        f"{event_detail} (checked {checked_at})"),
                event_date=dated,
                disc_id=disc.id if disc is not None else None,
                commit=False,
            )
            which = (f"disc number {disc.id}" if disc is not None else
                     f"one of its {len(checked)} discs in service there; "
                     "the receipt does not say which")
            logger.warning(
                f"Receipt '{receipt_file}': the check of the disc of "
                f"'{label}' at {location} FAILED (burn-iso --verify-only). "
                f"The failed check was recorded against the disc in "
                f"service at {location} ({which}); 'lcsas status' lists "
                f"it.  If that disc is bad, record it with 'lcsas disc "
                f"deprecate {label} {location}', then stage it again with "
                f"'{restage_command(location, sets_of(conn, [label]))}' "
                f"and burn the new volume.  "
                f"A receipt does not say which disc was in the drive: if "
                f"the disc you checked is not the one kept at {location} "
                f"(a spoiled disc of an earlier attempt that you still "
                f"had), throw that disc away, then check the disc that is "
                f"kept there the same way ('lcsas burn-iso <ISO file> "
                f"--verify-only --location {location} --emit-receipt "
                f"<folder>') and import its receipt: a check that passes "
                f"clears this one."
            )
        elif verify_failed:
            # #483: no disc is recorded; a BURNING volume's first disc
            # failing returns it to the status before its burn, so its
            # packs go back to the unarchived pool.  A BURNED volume
            # stays BURNED (#810): a disc of it exists.
            lifecycle.failing_receipt_imported(
                vol.volume_id, first_disc=first_disc, location=location,
                detail=event_detail,
                # #1233: dated when the read-back failed, the receipt's
                # burn date (burn-iso reads the disc straight after the
                # burn), as a passing receipt's disc is stamped.
                burn_date=_receipt_verified_at(burn_date),
            )
            if disc_kept:
                logger.warning(
                    f"Receipt '{receipt_file}': the new disc for '{label}' "
                    f"FAILED verification at {location} and was not "
                    f"recorded.  The disc of it already recorded at "
                    f"{location} is unchanged and still in service.  "
                    + replacement_hint(conn, vol.volume_id, location,
                                       receipt=True)
                )
            else:
                logger.warning(
                    f"Receipt '{receipt_file}': the disc for '{label}' "
                    f"FAILED verification at {location}.  No disc was "
                    "recorded; that location still needs this volume.  "
                    + reburn_hint(conn, vol.volume_id, location,
                                  receipt=True)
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
                media_batch=opts.media_batch,
            )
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
                media_batch=opts.media_batch,
            )

        add_event(
            conn, vol.volume_id, "BURN_RECEIPT_IMPORTED",
            location=location,
            detail=json.dumps(provenance),
            commit=False,
        )
        conn.commit()
        early = _burned_before_stage(burn_date, vol.created_at)
        if early:
            logger.warning(f"Receipt '{receipt_file}': {early}")
        # No new disc was recorded, whatever the receipt's date says.
        rechecked = bool(checked) and verify_passed
        self._recorded.append((vol.volume_id, Path(receipt_file), receipt,
                               verify_failed, rechecked,
                               old_copy is not None))
        return Imported.FAILED_DISC if verify_failed else Imported.DISC

    def _staged_here(self, volume_id: int) -> bool:
        """True when a burn session of this catalog staged the volume."""
        return self._conn.execute(
            "SELECT 1 FROM session_volumes WHERE volume_id = ? LIMIT 1",
            (volume_id,)).fetchone() is not None

    def _record_passed_check(
        self, vol: Volume, discs: Sequence[VolumeCopy],
        receipt_file: str | Path,
        detail: str, *, checked_at: str, iso_sha256: str | None,
        iso_size_bytes: int | None, media_batch: str,
    ) -> None:
        """A ``burn-iso --verify-only`` that passed, of a disc in service.

        Such a receipt carries the time of the check as its burn date.
        It was recorded as a new disc: the yearly check of the guide put
        the disc's real record out of service as "replaced", with its burn
        date, and where two discs are kept it recorded a third one that
        does not exist.  Now the disc in service there gets the check, as
        ``verify --disc`` gives it.  With two or more there the receipt
        does not say which was read, so none is stamped.  Uncommitted."""
        from lcsas.db.lifecycle import VolumeLifecycle
        from lcsas.db.volume_copies import stamp_disc_read
        from lcsas.db.volume_events import add_event

        conn = self._conn
        location = discs[0].location
        if len(discs) > 1:
            self.unmarked += 1
            logger.warning(
                f"Receipt '{receipt_file}': the check of a disc of "
                f"'{vol.label}' at {location} passed, but {len(discs)} discs "
                f"of it are in service there and a receipt does not say "
                f"which was in the drive. No disc was marked as checked. "
                f"To record it, read the disc on this computer: 'lcsas "
                f"verify {vol.label} --location {location} --disc-number N' "
                f"('lcsas location discs {location}' lists the numbers).")
            return
        [disc] = discs
        fill_volume_iso(conn, vol.volume_id, iso_sha256, iso_size_bytes)
        stamp_disc_read(conn, disc, checked_at, media_batch)
        lifecycle = VolumeLifecycle(conn)
        lifecycle.disc_back_in_service(vol.volume_id, location=location,
                                       verified=True)
        add_event(conn, vol.volume_id, "VERIFY_PASS", location=location,
                  detail=detail, disc_id=disc.id,
                  event_date=_passed_check_date(conn, disc, checked_at),
                  commit=False)
        lifecycle.disc_check_passed(vol.volume_id)
        logger.info(
            f"Receipt '{receipt_file}': the check of the disc of "
            f"'{vol.label}' at {location} passed; recorded on that disc "
            f"(checked {checked_at[:10]}).")

    def finish(self, receipts_dir: Path) -> None:
        """What a local burn leaves that an import of its receipts did
        not (#968).

        A durable copy of each imported receipt in *receipts_dir* (the
        catalog's ``receipts`` folder), named as the local burn names its
        own (a failed disc's with its burn date, so it never replaces a
        good disc's, #1207), so ``catalog import-receipts <catalog
        dir>/receipts/*.json`` replays it onto a rebuilt catalog.  A
        receipt imported from there is not copied onto itself.  The burn
        session's status needs nothing: it is worked out from its volumes
        (:mod:`lcsas.db.sessions`).

        #1152: then a WARNING for the discs recorded here that ``burn``
        would have refused: burned after a password split from a session
        staged before it.  They stay recorded (they exist); the warning
        says to deprecate them and stage the packs again.
        """
        conn = self._conn
        # (session, location) -> [(label, burn date)] of the discs recorded.
        discs_from: dict[tuple[str, str], list[tuple[str, str]]] = {}
        # #1302: the same, but only the labels of the volumes that had no
        # disc recorded there before.
        first_there: dict[tuple[str, str], list[str]] = {}
        for (volume_id, source, receipt, failed, rechecked,
                had_one) in self._recorded:
            session_id = receipt_session(conn, volume_id,
                                         receipt.raw.get("session_id"))
            if session_id is None:
                continue
            if not failed and not rechecked:
                # A failed disc is not recorded; its message already
                # gives the fix of a refused re-burn (reburn_hint).  A
                # yearly read-back that passed carries the date of the
                # check as its burn date: a disc burned before the split
                # looked burned after it, and the warning told the owner
                # to deprecate a good disc.  The disc was judged when it
                # was first recorded.
                discs_from.setdefault(
                    (session_id, receipt.location), [],
                ).append((receipt.volume_label, receipt.burn_date))
                if not had_one:
                    first_there.setdefault(
                        (session_id, receipt.location), [],
                    ).append(receipt.volume_label)

            target = receipts_dir / durable_name_of(
                session_id, receipt.volume_label, receipt.location,
                receipt.verify_passed, receipt.burn_date,
                rechecked=rechecked,
            )
            if target.exists() and target.resolve() == source.resolve():
                continue
            receipt.write_copy(target, session_id)
            # #1318: a receipt is kept as a file, not printed (CONTEXT.md).
            logger.info(
                f"Burn receipt: {target} — a copy kept beside the catalog; "
                f"keep the receipt files on another computer too."
            )

        self._warn_split_after_stage(discs_from)
        self._warn_other_collection(first_there)

    def _warn_other_collection(
        self, first_there: dict[tuple[str, str], list[str]],
    ) -> None:
        """#1302: the first disc of a volume there was recorded at the
        location of another collection than the one it was staged for."""
        from lcsas.burn.next_step import other_collection_text

        for (_session, location), labels in sorted(first_there.items()):
            text = other_collection_text(
                self._conn, sorted(set(labels)), location, recorded=True)
            if text is not None:
                logger.warning("WARNING: %s", text)

    def _warn_split_after_stage(
        self, discs_from: dict[tuple[str, str], list[tuple[str, str]]],
    ) -> None:
        """#1152: warn of the recorded discs whose texts predate a split.

        Said once per session and location, after every receipt is
        imported, so the fix sees the session as it is now (a volume of
        it whose receipt came later in the run is burned too).  The
        session's volumes with no disc recorded whose receipts this run
        refused are named, so the warning's 'session abort' comes after
        their own fix; not one whose refusal already ended with the
        split's fix (#1265), which the warning's own fix covers."""
        from lcsas.burn.next_step import imported_split_warning

        for (session_id, location), discs in sorted(discs_from.items()):
            text = imported_split_warning(
                self._conn, session_id, location, discs, self._refused)
            if text is not None:
                logger.warning("WARNING: %s", text)
