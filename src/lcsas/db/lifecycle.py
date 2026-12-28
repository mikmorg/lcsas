"""Volume lifecycle: every status change of a volume, by event (#892).

A caller says what happened (a burn started, a disc check passed, the
last disc was lost) and :class:`VolumeLifecycle` decides the status
change, writes it with its ``Status changed`` note, and records the disc
and the volume events that belong to that event.  The status graph, the
burn-evidence rule and the rule for which volumes may be deleted live
here, so a rule change is made in one place.  The table in
``tests/unit/test_volume_lifecycle_table.py`` (#891) pins what every event
does from every start state.

No method commits unless its docstring says so: its writes share the
caller's transaction, as the calls they replace did.

A lost volume is DEPRECATED with the cause ``last-disc-lost``; there is no
LOST status (ADR 0003).  The cause, the burn session a volume is
consolidated into and "burn state unknown" are columns written with the
status, in one UPDATE (:func:`_write_status`, schema v13, #1334).  The notes
say the same for people; nothing reads their text.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
from dataclasses import dataclass, field

from lcsas.constants import (
    AUTO_DEPRECATED_NOTE_PREFIX,
    CAUSE_CONSOLIDATED,
    CAUSE_LAST_DISC_LOST,
    REBUILD_UNKNOWN_NOTE_PREFIX,
    STATUS_BURNED,
    STATUS_BURNING,
    STATUS_CONSOLIDATING,
    STATUS_DEPRECATED,
    STATUS_DESTROYED,
    STATUS_STAGING,
    STATUS_VERIFIED,
)
from lcsas.db.models import Volume
from lcsas.db.old_catalogs import keeps_facts_in_notes, note_facts
from lcsas.db.pack_copies import STAYING_SQL
from lcsas.db.volume_events import add_event
from lcsas.db.volumes import (
    check_deprecation_safe,
    get_volume_by_id,
    mark_closed,
)
from lcsas.exceptions import DeprecationRefusedError, InputError
from lcsas.utils.timestamps import utc_now

_logger = logging.getLogger(__name__)


# The status graph: each key maps to the set of statuses a volume may
# move to from that one.  Private: callers send events, and the events
# below are the only writers of volumes.status (#892).
#
# DESTROYED is not in it (#907): no command writes the volume-wide
# DESTROYED status ("destroy" is the disc-level 'disc destroy').  It stays
# a valid value in the volumes.status CHECK constraint, which needs no
# migration: the tier-1 reader filters on it (db/schema.py
# TIER1_REQUIRED_VOLUME_STATUS), and an old catalog, or a catalog rebuilt
# from an old disc catalog, may still hold it.  A volume that is DESTROYED
# has no key here, so _update_status refuses every change of it.
_TRANSITIONS: dict[str, set[str]] = {
    # A never-burned volume is deleted or staged again, never deprecated
    # (#905): no command deletes a DEPRECATED volume, so it would stay in
    # the catalog for good.
    STATUS_STAGING:         {STATUS_BURNING},
    STATUS_BURNING:         {STATUS_BURNED, STATUS_VERIFIED, STATUS_STAGING},
    # A BURNED volume never goes back to BURNING or STAGING (#810): a
    # disc of it exists (a catalog rebuilt from discs records the newest
    # ones as BURNED with no disc row), and STAGING would let 'session
    # abort' or 'reconcile --fix' delete it.  'burn --session' burns a
    # BURNED volume without leaving BURNED, then makes it VERIFIED.
    STATUS_BURNED:          {STATUS_VERIFIED},
    STATUS_VERIFIED:        {STATUS_DEPRECATED, STATUS_CONSOLIDATING},
    STATUS_CONSOLIDATING:   {STATUS_DEPRECATED, STATUS_VERIFIED},
    STATUS_DEPRECATED:      set(),
}


def _at_risk_text(label: str, count: int) -> str:
    """The refusal for a volume *count* of whose packs are on no other
    in-service volume (``check_deprecation_safe``)."""
    return (f"Cannot deprecate volume {label}: {count} of its pack(s) are "
            f"on no other in-service volume; burn and verify the volume(s) "
            f"they were consolidated onto first.")


def _write_status(
    conn: sqlite3.Connection,
    volume_id: int,
    status: str,
    *,
    cause: str | None = None,
    session: str | None = None,
) -> None:
    """Write a volume's status and, in the same UPDATE, what belongs to it:
    *cause*, why it is DEPRECATED; *session*, the burn session it is
    CONSOLIDATING into; ``verified_at`` when it becomes VERIFIED.  A status
    either does not belong to clears it, and a volume that was burned is no
    longer of unknown burn state."""
    conn.execute(
        """UPDATE volumes SET status = :status,
               deprecated_cause = :cause,
               consolidation_session = :session,
               burn_unknown = CASE WHEN :status IN ('STAGING', 'BURNING')
                                   THEN burn_unknown ELSE 0 END,
               verified_at = COALESCE(:verified_at, verified_at)
           WHERE volume_id = :volume_id""",
        {"status": status, "cause": cause, "session": session,
         "verified_at": utc_now() if status == STATUS_VERIFIED else None,
         "volume_id": volume_id})


def _update_status(
    conn: sqlite3.Connection,
    volume_id: int,
    status: str,
    *,
    commit: bool = True,
    session: str | None = None,
) -> None:
    """Update the status of a volume along the status graph.

    Refuses a change the graph does not have (``InputError``).  DEPRECATED
    is reached here only by consolidation, and says so.  *session* is the
    burn session of a volume that becomes CONSOLIDATING.
    """
    volume = get_volume_by_id(conn, volume_id)
    current = volume.status

    allowed = _TRANSITIONS.get(current, set())
    if status not in allowed:
        raise InputError(
            f"Invalid status transition for {volume.label}: "
            f"{current} → {status} (allowed: {sorted(allowed)})"
        )
    # Safety check: refuse DEPRECATED if packs would become unreplicated.
    # Use a savepoint for write-lock protection (nests safely in outer transactions).
    if status == "DEPRECATED":
        # Outside a transaction a SAVEPOINT opens one and its RELEASE
        # commits it, so the change would be committed at once, before
        # the caller's commit (or rollback: 'consolidate --deprecate'
        # of several volumes is all or nothing, #905).
        if not conn.in_transaction:
            conn.execute("BEGIN")
        conn.execute("SAVEPOINT deprecate_check")
        try:
            at_risk = check_deprecation_safe(conn, volume_id)
            if at_risk:
                conn.execute("ROLLBACK TO deprecate_check")
                raise InputError(_at_risk_text(volume.label, len(at_risk)))
            _write_status(conn, volume_id, status, cause=CAUSE_CONSOLIDATED)
            conn.execute("RELEASE deprecate_check")
            _note_status_change(conn, volume_id, current, status)
            if commit:
                conn.commit()
        except Exception:
            with contextlib.suppress(Exception):
                conn.execute("ROLLBACK TO deprecate_check")
            raise
        return

    _write_status(conn, volume_id, status, session=session)
    _note_status_change(conn, volume_id, current, status)

    if commit:
        conn.commit()


def _note_status_change(
    conn: sqlite3.Connection, volume_id: int, old: str, new: str,
    *, location: str | None = None, why: str = "",
) -> None:
    """The NOTE of a status change: for people in its text, and in
    ``from_status`` and ``to_status`` for this module."""
    add_event(
        conn, volume_id, "NOTE", location=location,
        detail=f"Status changed: {old} → {new}{why}",
        status_change=(old, new), commit=False,
    )


def _status_changes(
    conn: sqlite3.Connection, volume_id: int,
) -> list[tuple[str, str]]:
    """Every status change recorded for the volume, ``(from, to)``, the
    oldest first."""
    if keeps_facts_in_notes(conn):
        return note_facts(conn, volume_id).changes_of.get(volume_id, [])
    return [(str(r[0]), str(r[1])) for r in conn.execute(
        """SELECT from_status, to_status FROM volume_events
           WHERE volume_id = ? AND to_status IS NOT NULL
           ORDER BY julianday(event_date), event_id""", (volume_id,))]


def _status_before_burning(conn: sqlite3.Connection, volume_id: int) -> str:
    """The status a BURNING volume had before its burn started (#810).

    A burn killed outright (power loss, ``kill -9``) leaves its volume
    BURNING; the status it came from is only in the record of that change
    (:func:`_status_changes`).
    Returns ``BURNED`` when the newest change to BURNING was from BURNED (an
    older LCSAS moved a BURNED volume to BURNING for its burn), else
    ``STAGING``, also when there is no record.
    """
    came_from = [old for old, new in _status_changes(conn, volume_id)
                 if new == STATUS_BURNING]
    if came_from and came_from[-1] == STATUS_BURNED:
        return STATUS_BURNED
    return STATUS_STAGING


def _delete_volume(conn: sqlite3.Connection, volume_id: int) -> None:
    """Delete a volume (and cascade via FK if enabled). Use with caution.

    session_volumes has a FK to volumes WITHOUT ON DELETE CASCADE, so its
    rows must be removed explicitly or the volume delete fails under
    PRAGMA foreign_keys=ON.
    """
    conn.execute("DELETE FROM session_volumes WHERE volume_id = ?", (volume_id,))
    conn.execute("DELETE FROM volume_packs WHERE volume_id = ?", (volume_id,))
    conn.execute("DELETE FROM volumes WHERE volume_id = ?", (volume_id,))
    conn.commit()


def _burn_evidence(conn: sqlite3.Connection, volume_id: int) -> str | None:
    """Why the volume's events say a good disc of it was burned, or None.

    The one check that ``session abort``, ``stage --clean`` (#737) and
    ``catalog reconcile --fix`` (#746) use before deleting a volume with
    no disc record: a volume it names was burned, and is never deleted.

    Only events that a never-burned volume, or one whose only disc
    failed verification (#483), cannot carry count:

    - ``VERIFY_PASS`` at a location: a disc was read back at that
      location.  An ISO image check is a ``CONDITION_CHECK`` since
      schema v12 (before, a VERIFY_PASS with no location), so it does
      not count.  Before v12 ``lcsas verify <label> --disc`` recorded no
      location either (#1183); its default detail "Disc verify" counts.
    - ``BURN_RECEIPT_IMPORTED``, unless its receipt says the disc
      failed verification (``verify_passed`` false).
    - ``LOCATION_MOVE``: a recorded disc was moved.
    - ``VERIFY_FAIL_REBURN``: written only when an earlier disc of
      the volume was recorded.
    - A status note saying the volume was BURNED or VERIFIED when a
      burn of it started (#904,
      :func:`_status_before_burning`).  An LCSAS from
      before #810 (rc1 to rc9, the rc7 install among them) moved a
      BURNED volume to BURNING for its burn, writing the note "Status
      changed: BURNED → BURNING"; a burn killed then leaves the volume
      BURNING, and that note is its only record of the disc.
    - Any other status note out of BURNED or VERIFIED, at any point in
      the volume's history (#912, :func:`_left_burned_or_verified`):
      rc1 to rc9 also demoted a BURNED volume whose burn failed
      (BURNED → BURNING → STAGING), so a later burn from STAGING hides
      the note above, and rc8 and rc9 set a BURNED volume STAGING when
      a failing receipt was imported.  No such note is excepted, not
      even one a failing receipt import wrote (owner decision on #912).

    ``VERIFY_FAIL`` alone is not evidence: such a volume goes back
    to STAGING and is re-staged or aborted (BURN-05, #483).
    """
    rows = conn.execute(
        """SELECT event_type, location, detail FROM volume_events
           WHERE volume_id = ?
             AND event_type IN ('VERIFY_PASS', 'BURN_RECEIPT_IMPORTED',
                                'LOCATION_MOVE', 'VERIFY_FAIL_REBURN')
           ORDER BY julianday(event_date), event_id""",
        (volume_id,),
    ).fetchall()
    for event_type, location, detail in rows:
        where = f" at {location}" if location else ""
        if event_type == "VERIFY_PASS":
            if location or detail == "Disc verify":
                return f"a disc of it passed verification{where}"
        elif event_type == "BURN_RECEIPT_IMPORTED":
            if _receipt(detail).get("verify_passed") is not False:
                return f"a burn receipt of it was imported{where}"
        elif event_type == "LOCATION_MOVE":
            return f"a disc of it was moved{where}"
        else:
            return f"a disc of it was burned again{where}"
    before = _status_before_burning(conn, volume_id)
    if before in (STATUS_BURNED, STATUS_VERIFIED):
        return f"it was {before} when a burn of it started"
    return _left_burned_or_verified(conn, volume_id)


def _receipt(detail: str | None) -> dict[str, object]:
    """The receipt provenance a ``BURN_RECEIPT_IMPORTED`` event holds,
    or ``{}`` when its detail is not a JSON object."""
    try:
        receipt = json.loads(detail or "{}")
    except ValueError:
        return {}
    return receipt if isinstance(receipt, dict) else {}


def _left_burned_or_verified(
    conn: sqlite3.Connection, volume_id: int,
) -> str | None:
    """Why a status note says the volume was BURNED or VERIFIED, or None
    (#912).  Every such note counts, however old; the newest gives the
    reason.

    The notes older LCSAS versions left that only this rule sees:

    - "Status changed: BURNED → BURNING" followed, after the burn failed
      or was stopped, by "BURNING → STAGING" (rc1 to rc9, until #810):
      a later burn from STAGING then writes a newer "→ BURNING" note,
      which hides the first from :func:`_status_before_burning`.
    - "Status changed: BURNED → STAGING".  Its only writer in rc1 to rc9
      was ``catalog import-receipts`` from c5b3338 (rc8, rc9) until #810
      (7935657, rc10), for a receipt with ``verify_passed`` false for a
      BURNED volume with no disc recorded.  It wrote, in one transaction
      under the catalog lock: the note (``update_status``), then
      ``VERIFY_FAIL`` at the receipt's location ("Offline burn receipt:
      <file name>"), then ``BURN_RECEIPT_IMPORTED`` at that location
      (``"receipt_file": "<file name>"``, ``"verify_passed": false``),
      each event with its own ``datetime.now()``.  rc2 to rc7 changed no
      status for a failing receipt, rc1 recorded its disc, and every
      burn went BURNED → BURNING first.

    That failing receipt does not except its note (owner decision on
    #912).  The note was first meant to be excepted, so that a volume
    whose only disc failed verification stays deletable (#483).  But the
    receipt says only that its own disc failed, not why the volume was
    BURNED before it: a catalog rebuild that read a disc of it, with no
    note, looks the same.  The exception would have let every real
    "BURNED → STAGING" note be deleted, which is the gap #912 closes.
    The residual: a volume whose only disc failed and that carries such
    a note (an rc8/rc9 failing receipt, or an rc1 burn that left it
    BURNED after a failed verify and was then burned again) is never
    deleted by ``session abort``, ``stage --clean`` or ``catalog
    reconcile --fix``; the remedy is to burn it again, which makes a new
    disc of it.
    """
    reason = None
    for status, new_status in _status_changes(conn, volume_id):
        if status not in (STATUS_BURNED, STATUS_VERIFIED):
            continue
        if new_status == STATUS_BURNING:
            # Not the newest change to BURNING: _burn_evidence reads that
            # one first.
            reason = f"it was {status} when an earlier burn of it started"
        else:
            reason = f"it was {status} before it was set to {new_status}"
    return reason


def _rebuild_burn_unknown(conn: sqlite3.Connection, volume_id: int) -> bool:
    """True when nobody knows whether a disc of the volume was burned.

    A catalog rebuilt from discs knows a volume of a newer burn session
    only from the disc catalogs of discs staged after it, all copied
    before that volume was burned.  Unless its own disc was read
    (``db/rebuild.py`` then marks it BURNED), it comes back STAGING with
    no disc record and no events, which is how a never-burned volume
    looks.  The rebuild marks each such volume (``volumes.burn_unknown``,
    :meth:`VolumeLifecycle.burn_state_not_known`).

    True while that holds: the volume is STAGING or BURNING, has the
    mark, no ``volume_copies`` row and no :func:`_burn_evidence`.
    Recording its disc ends it.  ``session abort``, ``stage --clean``
    and ``catalog reconcile --fix`` never delete such a volume unless
    the owner confirms it was never burned (``--never-burned``).
    """
    if keeps_facts_in_notes(conn):
        marked = volume_id in note_facts(conn, volume_id).burn_unknown
    else:
        marked = conn.execute(
            "SELECT 1 FROM volumes WHERE volume_id = ? AND burn_unknown = 1",
            (volume_id,)).fetchone() is not None
    return (
        marked
        and conn.execute(
            """SELECT 1 FROM volumes v
               WHERE v.volume_id = ?
                 AND v.status IN ('STAGING', 'BURNING')
                 AND NOT EXISTS (SELECT 1 FROM volume_copies vc
                                 WHERE vc.volume_id = v.volume_id)""",
            (volume_id,)).fetchone() is not None
        and _burn_evidence(conn, volume_id) is None)


@dataclass(frozen=True)
class Burn:
    """A burn of one volume in progress: what :meth:`VolumeLifecycle.
    burn_started` decided, which the burn's outcome event needs."""

    volume_id: int
    # VERIFIED, or a lost volume (#726): the burn adds a disc and keeps
    # the status.
    reburn: bool
    # A never-burned volume, moved to BURNING; it goes back to STAGING if
    # the burn fails (#483) or is stopped (#668).
    marked_burning: bool


@dataclass(frozen=True)
class Refusal:
    """Why a volume may not be deleted (:meth:`VolumeLifecycle.may_delete`).

    *kind* is one of ``"status"`` (not STAGING or BURNING), ``"disc"`` (a
    disc of it is recorded), ``"burned"`` (an event says a good disc of it
    was burned; *evidence* says which) and ``"burn unknown"`` (a catalog
    rebuild does not know whether it was burned, #758)."""

    kind: str
    status: str
    evidence: str | None = None


@dataclass
class DeprecationShortfall:
    """What stands between a volume and its deprecation by consolidation
    (:func:`deprecation_shortfall`).  Nothing does when every field is
    empty."""

    #: How many of its packs are on no other in-service volume
    #: (``check_deprecation_safe``, the shared replica rule).
    at_risk: int = 0
    #: How many of its packs are on no disc of another volume that passed
    #: (:func:`~lcsas.db.volume_copies.why_disc_not_passed`), anywhere.
    unsafe_packs: int = 0
    #: The discs to read back first: (label, location, why, disc number),
    #: sorted.  The location is None for a volume with no disc recorded
    #: at all; the disc number is given only when another disc of that
    #: volume is in service at that location too.
    to_verify: list[tuple[str, str | None, str, int | None]] = field(
        default_factory=list)
    #: Location of an in-service disc of the volume -> the IDs of its
    #: packs no other in-service disc there holds.
    fewer_locations: dict[str, list[int]] = field(default_factory=dict)
    #: Location -> the other volumes that hold the packs it would lose,
    #: by ID.
    successors: dict[str, list[int]] = field(default_factory=dict)


def deprecation_shortfall(
    conn: sqlite3.Connection, volume_id: int,
) -> DeprecationShortfall:
    """Why the volume's discs may not be retired yet (#1178, #1179).

    Read-only.  For its packs that are not pruned (the consolidation's
    active packs), the other volumes that hold them are the BURNED or
    VERIFIED ones with a disc in service, or with no disc recorded
    (legacy), as in ``check_deprecation_safe``.  Then:

    - every pack must be on a disc of one of them that passed its check
      (:func:`~lcsas.db.volume_copies.why_disc_not_passed`): a disc
      never read back, one whose last check failed, one put back in
      service since, and a volume with no disc recorded do not count;
    - at each location where the volume has a disc in service, every
      pack must be on such a disc kept there too.  A pack there only on
      discs that have not passed needs them verified; a pack on no other
      disc there is one that location would no longer hold
      (*fewer_locations*).
    """
    from lcsas.db.volume_copies import (
        get_copies_for_volume,
        why_disc_not_passed,
    )

    result = DeprecationShortfall(
        at_risk=len(check_deprecation_safe(conn, volume_id)))
    packs = [int(r[0]) for r in conn.execute(
        """SELECT vp.pack_id FROM volume_packs vp
           JOIN packs p ON p.pack_id = vp.pack_id
           WHERE vp.volume_id = ? AND p.is_pruned = 0
           ORDER BY vp.pack_id""", (volume_id,))]
    holders: dict[int, set[int]] = {}
    labels: dict[int, str] = {}
    for pack_id, vid, label in conn.execute(
        f"""SELECT vp.pack_id, v.volume_id, v.label
           FROM volume_packs vp
           JOIN packs p ON p.pack_id = vp.pack_id
           JOIN volume_packs vp2 ON vp2.pack_id = vp.pack_id
           JOIN volumes v ON v.volume_id = vp2.volume_id
           WHERE vp.volume_id = ? AND p.is_pruned = 0
             AND vp2.volume_id != vp.volume_id
             AND v.status IN {STAYING_SQL}""", (volume_id,)):
        holders.setdefault(int(pack_id), set()).add(int(vid))
        labels[int(vid)] = str(label)
    # Each holder's discs in service: (location, why it has not passed,
    # disc number when another of its discs is in service there too).
    discs: dict[int, list[tuple[str, str | None, int | None]]] = {}
    for vid in sorted(labels):
        recorded = get_copies_for_volume(conn, vid, active_only=False)
        in_service = [d for d in recorded if d.status == "ACTIVE"]
        if recorded and not in_service:
            continue  # a lost volume holds nothing
        where = [d.location for d in in_service]
        discs[vid] = [(d.location, why_disc_not_passed(conn, d),
                       d.id if where.count(d.location) > 1 else None)
                      for d in in_service]
    to_verify: set[tuple[str, str | None, str, int | None]] = set()
    unsafe: set[int] = set()
    successors: dict[str, set[int]] = {}

    def held(pack_id: int, location: str | None) -> bool:
        """Whether a disc of another volume holds the pack (at
        *location*, or anywhere).  When none that passed does, the discs
        that have not passed go on the list."""
        found = [(vid, loc, why, number)
                 for vid in holders.get(pack_id, ()) if vid in discs
                 for loc, why, number in discs[vid]
                 if location is None or loc == location]
        if any(why is None for _v, _l, why, _n in found):
            return True
        if location is None:
            unsafe.add(pack_id)
        if found:
            to_verify.update((labels[vid], loc, str(why), number)
                             for vid, loc, why, number in found)
        elif location is None:
            # Volumes with no disc recorded hold it, if any do.
            to_verify.update((labels[vid], None,
                              "no disc of it is recorded", None)
                             for vid in holders.get(pack_id, ())
                             if vid in discs and not discs[vid])
        return bool(found)

    for pack_id in packs:
        held(pack_id, None)
    for location in sorted({d.location
                            for d in get_copies_for_volume(conn, volume_id)}):
        for pack_id in packs:
            if not held(pack_id, location):
                result.fewer_locations.setdefault(location, []).append(
                    pack_id)
                successors.setdefault(location, set()).update(
                    v for v in holders.get(pack_id, ()) if v in discs)
    result.unsafe_packs = len(unsafe & set(holders))
    result.to_verify = sorted(
        to_verify, key=lambda t: (t[0], t[1] or "", t[3] or 0, t[2]))
    result.successors = {loc: sorted(vids)
                         for loc, vids in successors.items()}
    return result


def _disc_args(location: str | None, number: int | None) -> str:
    """``--location L [--disc-number N]`` for a command naming a disc."""
    return (f"--location {location or 'NAME'}"
            + (f" --disc-number {number}" if number is not None else ""))


def _verify_first_text(label: str, short: DeprecationShortfall) -> str:
    """The refusal for a volume whose packs rely on discs that have not
    passed: it names each disc and the check to run, and what to do
    with a disc that fails again (#1233)."""
    seen = []
    commands = []
    bad = []
    for disc_label, location, why, number in short.to_verify:
        where = f" at {location}" if location else ""
        if number is not None:
            where += f", disc number {number}"
        seen.append(f"{disc_label}{where} ({why})")
        command = (f"'lcsas verify {disc_label} --disc "
                   f"{_disc_args(location, number)}'")
        if command not in commands:
            commands.append(command)
        if why == "its last check failed" and location is not None:
            tail = f" --disc-number {number}" if number is not None else ""
            bad.append(f"'lcsas disc deprecate {disc_label} {location}"
                       f"{tail}'")
    text = (f"Cannot deprecate volume {label}: discs of other volumes that "
            f"hold its packs have not passed a check since they were "
            f"burned: {', '.join(seen)}.")
    if short.unsafe_packs:
        text += (f" {short.unsafe_packs} of its pack(s) are on no other "
                 f"disc that passed.")
    text += f" Read each back first: {', '.join(commands)}"
    if any(location is None for _l, location, _w, _n in short.to_verify):
        text += " (NAME: where that disc is kept; a passing check records it)"
    if bad:
        text += (f". A disc that fails again is bad: record it with "
                 f"{', '.join(bad)}, then burn it again ('lcsas status' "
                 f"says how)")
    return text + "."


def stage_back_text(locations: list[str]) -> str:
    """How packs a location no longer holds after ``consolidate
    --deprecate --allow-fewer-locations`` are put back there (#1233):
    with the sources deprecated, ``stage --for-location`` counts them as
    missing there.  Before, it stages nothing (the CONSOLIDATING sources
    still count as holding them)."""
    commands = ", ".join(f"'lcsas stage --for-location {loc}'"
                         for loc in locations)
    return (f"{commands} and a burn put them back afterwards; keep the old "
            f"discs there until then")


def _fewer_locations_text(
    conn: sqlite3.Connection, label: str, short: DeprecationShortfall,
) -> str:
    """The refusal for a volume whose deprecation would leave a location
    where it has a disc with none of some of its packs: what to burn
    there first, or the flag that allows it and how to undo it."""
    from lcsas.burn.next_step import plan_burn
    from lcsas.db.sessions import retained_iso_session

    where = ", ".join(f"{len(packs)} at {loc}"
                      for loc, packs in short.fewer_locations.items())
    commands: list[str] = []
    fixes: list[str] = []
    for location, vids in short.successors.items():
        for vid in vids:
            session = retained_iso_session(conn, vid)
            if session is None:
                continue
            # #1147: never a burn that 'burn' refuses: the fix of its
            # refusal instead (a split's, or any other: O1 fork 1), as
            # reburn_hint gives.  Not --reburn: the volume has no disc in
            # service there (a disc there would be in to_verify, not here).
            plan = plan_burn(conn, session, location)
            if plan.refused:
                if plan.next_step not in fixes:
                    fixes.append(plan.next_step)
            elif f"'{plan.command}'" not in commands:
                commands.append(f"'{plan.command}'")
    text = (
        f"Cannot deprecate volume {label}: no other disc in service at the "
        f"same location holds some of its packs ({where}), so retiring its "
        f"disc(s) there would leave that location without them. "
    )
    if commands:
        text += f"Burn the new volume(s) there first: {', '.join(commands)}. "
    if fixes:
        # Each fix is sentences of its own, ending with a full stop.
        text += (f"{'Another' if commands else 'A'} burn of the new "
                 f"volume(s) there is refused. {' '.join(fixes)} ")
    if not commands and not fixes:
        text += ("No ISO image of the volume(s) holding them is left in "
                 "the staging area to burn a disc there from. ")
    again = ("Or, to deprecate it without that burn, run the same command "
             "again" if fixes else "Or run it again")
    return text + (
        f"{again} with --allow-fewer-locations: "
        f"{stage_back_text(list(short.fewer_locations))}.")


class VolumeLifecycle:
    """The status changes of the volumes in one catalog, by event."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    # -----------------------------------------------------------------
    # Staging
    # -----------------------------------------------------------------

    def stage_failed(self, volume_id: int) -> None:
        """A stage could not finish the volume it was making (mastering,
        ECC or re-mastering failed): delete it, so its packs go back to the
        unarchived pool.  Nothing is checked: the stage made the volume and
        nothing else has seen it.  Commits."""
        _delete_volume(self._conn, volume_id)

    # -----------------------------------------------------------------
    # Burning
    # -----------------------------------------------------------------

    def burn_started(self, volume_id: int) -> Burn:
        """A burn of the volume starts.

        A never-burned (STAGING) volume becomes BURNING, committed, so a
        burn killed outright is seen by the next one (#668).  A VERIFIED
        or lost volume gets another disc and keeps its status; a BURNED
        one stays BURNED for the whole burn (#810).  Any other status is
        refused (``ValueError``, the reason :meth:`may_burn` gives)."""
        from lcsas.db.queries import deprecated_by_loss

        refusal = self.may_burn(volume_id)
        if refusal is not None:
            raise InputError(refusal)
        vol = get_volume_by_id(self._conn, volume_id)
        reburn = vol.status == STATUS_VERIFIED or (
            vol.status == STATUS_DEPRECATED
            and deprecated_by_loss(self._conn, volume_id)
        )
        marked_burning = not reburn and vol.status != STATUS_BURNED
        if marked_burning:
            _update_status(self._conn, volume_id, STATUS_BURNING, commit=False)
            self._conn.commit()
        return Burn(volume_id, reburn, marked_burning)

    def burn_succeeded(
        self,
        burn: Burn,
        *,
        location: str,
        burn_date: str,
        iso_sha256: str | None,
        iso_size_bytes: int | None,
        verified_at: str | None,
        check_event_id: int | None = None,
    ) -> Volume:
        """The disc was burned and read back: the volume becomes VERIFIED
        and closed (unless it was a re-burn), and the disc is recorded at
        *location* (which puts a lost volume back in service, #726).
        *check_event_id*, the ``VERIFY_PASS`` of its read-back (written
        before the disc was recorded), is given the disc's number
        (#1183)."""
        from lcsas.db.volume_copies import add_volume_copy
        from lcsas.db.volume_events import name_the_disc

        if not burn.reburn:
            _update_status(self._conn, burn.volume_id, STATUS_VERIFIED,
                          commit=False)
            mark_closed(self._conn, burn.volume_id, commit=False)
        disc = add_volume_copy(
            self._conn,
            volume_id=burn.volume_id,
            location=location,
            burn_date=burn_date,
            iso_sha256=iso_sha256,
            iso_size_bytes=iso_size_bytes,
            last_verified_at=verified_at,
            verified=True,
            commit=False,
        )
        if check_event_id is not None:
            name_the_disc(self._conn, check_event_id, disc.id)
        return get_volume_by_id(self._conn, burn.volume_id)

    def burn_failed(
        self, burn: Burn, *, location: str, burn_date: str,
        disc_kept: bool = False,
    ) -> Volume:
        """The burned disc failed its read-back.  No disc is recorded
        (BURN-05).  A never-burned volume goes back to STAGING (#483); a
        re-burned one keeps its status, a BURNED one stays BURNED (#810).

        A re-burn, or a burn where a disc of the volume is in service at
        *location* (*disc_kept*), also gets a ``VERIFY_FAIL_REBURN``
        event: the disc that failed is a new one, never recorded, and
        the disc in service there is unchanged (#1207).  That event, and
        the read-back's VERIFY_FAIL of the same date, say nothing about
        the recorded disc (``status``, :func:`~lcsas.db.volume_copies.
        why_disc_not_passed`).  The event names no disc."""
        if burn.marked_burning:
            _update_status(self._conn, burn.volume_id, STATUS_STAGING,
                          commit=False)
        if burn.reburn or disc_kept:
            add_event(
                self._conn, burn.volume_id, "VERIFY_FAIL_REBURN",
                location=location,
                detail="Post-burn read-back failed on re-burn attempt",
                event_date=burn_date,
                commit=False,
            )
        return get_volume_by_id(self._conn, burn.volume_id)

    def burn_stopped(self, burn: Burn) -> Volume | None:
        """The burn was stopped by an error or Ctrl-C (the caller has
        rolled back what it had not committed): a volume the burn moved to
        BURNING goes back to STAGING, committed (#668).  Returns the volume
        when its status changed; else None, and nothing is read (the
        catalog may be what failed)."""
        if not burn.marked_burning:
            return None
        _update_status(self._conn, burn.volume_id, STATUS_STAGING)
        return get_volume_by_id(self._conn, burn.volume_id)

    def burn_interrupted_recovered(self, volume_id: int) -> Volume:
        """A BURNING volume with no disc recorded, left by a burn killed
        outright, goes back to the status it had before that burn:
        STAGING, or BURNED when an older LCSAS moved a BURNED volume to
        BURNING (#668, #810).  Commits."""
        _update_status(self._conn, volume_id,
                      _status_before_burning(self._conn, volume_id))
        return get_volume_by_id(self._conn, volume_id)

    # -----------------------------------------------------------------
    # Verifying
    # -----------------------------------------------------------------

    def verified_by_hand(
        self,
        volume_id: int,
        *,
        location: str | None,
        record_disc: bool,
        detail: str,
        media_batch: str = "",
        disc_id: int | None = None,
    ) -> Volume:
        """The owner says a disc of the volume passed a check done
        elsewhere (``verify --mark-verified``): STAGING or BURNED becomes
        VERIFIED.  With *record_disc* the disc is recorded at *location*
        (``last_verified_at`` stays NULL: nothing here read it).  The
        volume is closed and a ``VERIFY_PASS`` event written, naming the
        disc recorded, or *disc_id* (#1183).  Commits."""
        from lcsas.db.locations import ensure_location
        from lcsas.db.volume_copies import add_volume_copy

        vol = get_volume_by_id(self._conn, volume_id)
        if vol.status == STATUS_STAGING:
            _update_status(self._conn, volume_id, STATUS_BURNING, commit=False)
        _update_status(self._conn, volume_id, STATUS_VERIFIED, commit=False)
        if record_disc and location:
            ensure_location(self._conn, location, commit=False)
            disc_id = add_volume_copy(
                self._conn, volume_id, location,
                notes="Recorded by verify --mark-verified",
                media_serial=media_batch,
                commit=False,
            ).id
        if vol.closed_at is None:
            mark_closed(self._conn, volume_id, commit=False)
        add_event(
            self._conn, volume_id, "VERIFY_PASS",
            location=location,
            detail=detail,
            disc_id=disc_id,
        )
        return get_volume_by_id(self._conn, volume_id)

    # A check of the staged ISO image (``lcsas verify <label> --iso``,
    # ``verify --all --iso``) changes no status: VERIFIED means a disc of
    # the volume was read back (#906, CONTEXT.md "Verified volume").  It
    # is a CONDITION_CHECK event, never a disc's verify result (#1183).

    def disc_check_passed(
        self, volume_id: int, *, disc_recorded: bool = False,
    ) -> Volume | None:
        """A disc of the volume was identified and read back
        (``verify --disc``, which needs the disc recorded or ``--location``,
        #906): a BURNED volume becomes VERIFIED.  With
        *disc_recorded* (the check recorded that disc, #678), so does a
        STAGING or BURNING one: the same evidence a burn's own check
        gives.  Does not commit: the caller commits the disc, the
        ``VERIFY_PASS`` and this together, so a kill never leaves a
        verified disc on a volume no later check promotes (#1216).
        Returns the volume when its status changed, else None."""
        status = get_volume_by_id(self._conn, volume_id).status
        if status != STATUS_BURNED and not (
                disc_recorded and status in (STATUS_STAGING, STATUS_BURNING)):
            return None
        if status == STATUS_STAGING:
            _update_status(self._conn, volume_id, STATUS_BURNING,
                           commit=False)
        _update_status(self._conn, volume_id, STATUS_VERIFIED, commit=False)
        return get_volume_by_id(self._conn, volume_id)

    # -----------------------------------------------------------------
    # Burn receipts
    # -----------------------------------------------------------------

    def passing_receipt_imported(
        self,
        volume_id: int,
        *,
        first_disc: bool,
        location: str,
        burn_date: str,
        iso_sha256: str | None,
        iso_size_bytes: int | None,
        verified_at: str | None,
        detail: str,
        media_batch: str = "",
    ) -> Volume:
        """A receipt says a disc of the volume was burned and read back at
        *location*.  Its first disc makes the volume VERIFIED and closed.
        A ``VERIFY_PASS`` event is written and the disc recorded; the
        event names the disc (#1183)."""
        from lcsas.db.volume_copies import add_volume_copy
        from lcsas.db.volume_events import name_the_disc

        if first_disc:
            if get_volume_by_id(self._conn, volume_id).status == STATUS_STAGING:
                _update_status(self._conn, volume_id, STATUS_BURNING,
                              commit=False)
            _update_status(self._conn, volume_id, STATUS_VERIFIED,
                          commit=False)
            mark_closed(self._conn, volume_id, commit=False)
        # One VERIFY_PASS per passing disc, as the direct burn writes:
        # `lcsas status` reads the newest verify result at each location
        # (#671).
        check = add_event(self._conn, volume_id, "VERIFY_PASS",
                          location=location, detail=detail, commit=False)
        disc = add_volume_copy(
            self._conn,
            volume_id=volume_id,
            location=location,
            burn_date=burn_date,
            iso_sha256=iso_sha256,
            iso_size_bytes=iso_size_bytes,
            last_verified_at=verified_at,
            media_serial=media_batch,
            commit=False,
        )
        name_the_disc(self._conn, check.event_id, disc.id)
        return get_volume_by_id(self._conn, volume_id)

    def unverified_receipt_imported(
        self,
        volume_id: int,
        *,
        location: str,
        burn_date: str,
        iso_sha256: str | None,
        iso_size_bytes: int | None,
        media_batch: str = "",
    ) -> Volume:
        """A receipt says a disc was burned at *location* without a
        read-back (``burn-iso --no-verify``): a STAGING or BURNING volume
        becomes BURNED, not VERIFIED, and the disc is recorded with no
        ``last_verified_at``."""
        from lcsas.db.volume_copies import add_volume_copy

        status = get_volume_by_id(self._conn, volume_id).status
        if status == STATUS_STAGING:
            _update_status(self._conn, volume_id, STATUS_BURNING, commit=False)
        if status in (STATUS_STAGING, STATUS_BURNING):
            _update_status(self._conn, volume_id, STATUS_BURNED, commit=False)
        add_volume_copy(
            self._conn,
            volume_id=volume_id,
            location=location,
            burn_date=burn_date,
            iso_sha256=iso_sha256,
            iso_size_bytes=iso_size_bytes,
            last_verified_at=None,
            media_serial=media_batch,
            commit=False,
        )
        return get_volume_by_id(self._conn, volume_id)

    def failing_receipt_imported(
        self,
        volume_id: int,
        *,
        first_disc: bool,
        location: str,
        detail: str,
        burn_date: str | None = None,
    ) -> Volume:
        """A receipt says the disc burned at *location* failed its
        read-back.  No disc is recorded.  For the volume's first disc
        (none recorded), a BURNING volume goes back to the status it had
        before its burn and a ``VERIFY_FAIL`` event is written (#483); a
        BURNED one stays BURNED (#810).  Otherwise the event is
        ``VERIFY_FAIL_REBURN``.  The event is dated *burn_date*, when the
        read-back failed, as the direct burn dates it (#727), and as a
        passing receipt's disc is stamped (#1233): a failure imported
        after a later good disc's receipt is then older than that disc's
        check, not newer.  None dates it now."""
        from lcsas.db.volume_copies import get_copies_for_volume

        if first_disc and not get_copies_for_volume(self._conn, volume_id):
            if get_volume_by_id(self._conn, volume_id).status == STATUS_BURNING:
                _update_status(
                    self._conn, volume_id,
                    _status_before_burning(self._conn, volume_id),
                    commit=False,
                )
            add_event(self._conn, volume_id, "VERIFY_FAIL",
                      location=location, detail=detail,
                      event_date=burn_date, commit=False)
        else:
            add_event(self._conn, volume_id, "VERIFY_FAIL_REBURN",
                      location=location, detail=detail,
                      event_date=burn_date, commit=False)
        return get_volume_by_id(self._conn, volume_id)

    # -----------------------------------------------------------------
    # Discs
    # -----------------------------------------------------------------

    def last_disc_lost(
        self, volume_id: int, *, location: str, action: str,
    ) -> Volume | None:
        """A disc of the volume went out of service (*action*: deprecated,
        destroyed or lost) at *location*.  When it was the last in-service
        disc, the volume is a lost volume.  Returns it when it was, else
        None.

        There is no LOST status in the schema (Q33, ADR 0003): a lost
        volume is DEPRECATED with the cause ``last-disc-lost`` written
        here, and owner displays show it as LOST
        (``lcsas.db.queries.get_lost_volume_ids``).

        Replica truth (BURN-10): a volume is a live replica iff it has >=1
        ACTIVE disc — except a volume with zero ``volume_copies`` rows at
        all, which counts by status alone (legacy).  A volume whose disc
        rows exist but none are ACTIVE must therefore lose its durable
        status, or the redundancy report and deprecation guard keep
        treating a destroyed disc as a valid replica.

        Outside the status graph: DEPRECATED is not a legal transition
        from every durable state (e.g. BURNED), and the deprecation-safety
        guard must not veto recording physical reality.  Already
        DEPRECATED or DESTROYED volumes are left alone (never resurrect a
        DESTROYED volume).
        """
        row = self._conn.execute(
            """SELECT COUNT(*) AS total,
                      COALESCE(SUM(CASE WHEN status = 'ACTIVE' THEN 1 ELSE 0 END), 0)
                          AS active
               FROM volume_copies WHERE volume_id = ?""",
            (volume_id,),
        ).fetchone()
        if row["total"] == 0 or row["active"] > 0:
            return None
        if get_volume_by_id(self._conn, volume_id).status in (
                STATUS_DEPRECATED, STATUS_DESTROYED):
            return None
        _write_status(self._conn, volume_id, STATUS_DEPRECATED,
                      cause=CAUSE_LAST_DISC_LOST)
        add_event(
            self._conn, volume_id, "NOTE",
            location=location,
            detail=(
                f"{AUTO_DEPRECATED_NOTE_PREFIX} last in-service disc {action} "
                f"at {location}"
            ),
            commit=False,
        )
        return get_volume_by_id(self._conn, volume_id)

    def disc_back_in_service(
        self, volume_id: int, *, location: str, verified: bool,
    ) -> Volume | None:
        """A disc of the volume is in service at *location* (recorded, or
        read again).  A lost volume (:meth:`last_disc_lost`) is back in
        service: VERIFIED when the disc was verified, else BURNED, as a
        first disc would (#726, #752).  Then the stage pool, the redundancy
        report and the deprecation guard count it again.  A volume
        deprecated by consolidation is left alone
        (``lcsas.db.queries.deprecated_by_loss``).  Returns the volume when
        its status changed, else None.

        Outside the status graph: DEPRECATED → VERIFIED is not a general
        transition, only this one.  The NOTE says why.
        """
        from lcsas.db.queries import deprecated_by_loss

        if not deprecated_by_loss(self._conn, volume_id):
            return None
        status = STATUS_VERIFIED if verified else STATUS_BURNED
        _write_status(self._conn, volume_id, status)
        _note_status_change(
            self._conn, volume_id, STATUS_DEPRECATED, status,
            location=location,
            why=f"; this lost volume has a disc in service again at {location}",
        )
        vol = get_volume_by_id(self._conn, volume_id)
        _logger.info(
            "%s was a lost volume; with its disc at %s it is in service "
            "again (%s).", vol.label, location, status,
        )
        return vol

    # -----------------------------------------------------------------
    # Consolidation
    # -----------------------------------------------------------------

    def consolidation_started(
        self, volume_id: int, *, session_id: str | None = None,
    ) -> Volume:
        """The volume's packs are being consolidated onto a new volume: it
        becomes CONSOLIDATING.  *session_id* is the burn session they were
        staged into, when known: aborting it makes the volume VERIFIED again
        (#677).  A NOTE says so too."""
        _update_status(self._conn, volume_id, STATUS_CONSOLIDATING,
                       session=session_id, commit=False)
        if session_id is not None:
            add_event(self._conn, volume_id, "NOTE",
                      detail=(f"consolidation: packs staged into burn "
                              f"session {session_id}"),
                      commit=False)
        return get_volume_by_id(self._conn, volume_id)

    def consolidation_finished(
        self, volume_id: int, *, allow_fewer_locations: bool = False,
    ) -> Volume:
        """The volume's packs are on another volume: a VERIFIED or
        CONSOLIDATING volume becomes DEPRECATED.  Refused
        (``DeprecationRefusedError``, a ``ValueError``: a one-line reason
        for the owner, nothing written) when the status graph forbids it,
        when a pack would be on no other live volume, when a pack would
        rely on a disc that has not passed its check (#1178, #1179), or
        when a location where the volume has a disc in service would no
        longer hold some of its packs, unless *allow_fewer_locations*
        (#1178; :func:`deprecation_shortfall`).  With it, a NOTE per such
        location records how many packs it no longer holds.  A
        never-burned volume is deleted or staged again, never deprecated
        (#905).

        Its discs in service become deprecated discs (#1009, CONTEXT.md: a
        deprecated disc is one "taken out of service ... because its
        volume has been deprecated"), each with its per-disc fate NOTE,
        written after the ``Status changed`` note.  Not through
        ``deprecate_copy``: its :meth:`last_disc_lost` note would make the
        volume a lost one (ADR 0003)."""
        vol = get_volume_by_id(self._conn, volume_id)
        if STATUS_DEPRECATED not in _TRANSITIONS.get(vol.status, set()):
            why = {
                STATUS_STAGING: (
                    f"it was never burned, so it is not deprecated; delete "
                    f"it with 'lcsas session abort --volume {vol.label}' "
                    f"(its packs go back to the unarchived pool) or burn it"
                ),
                STATUS_BURNED: (
                    f"verify its disc first ('lcsas verify {vol.label} "
                    f"--disc')"
                ),
                STATUS_DEPRECATED: "it is already deprecated",
            }.get(vol.status, "only a VERIFIED or CONSOLIDATING volume is "
                              "deprecated")
            raise DeprecationRefusedError(
                f"Cannot deprecate volume {vol.label}: it is {vol.status}; "
                f"{why}."
            )
        short = deprecation_shortfall(self._conn, volume_id)
        if short.at_risk:
            raise DeprecationRefusedError(
                _at_risk_text(vol.label, short.at_risk))
        if short.to_verify:
            raise DeprecationRefusedError(
                _verify_first_text(vol.label, short))
        if short.fewer_locations and not allow_fewer_locations:
            raise DeprecationRefusedError(
                _fewer_locations_text(self._conn, vol.label, short))
        _update_status(self._conn, volume_id, STATUS_DEPRECATED, commit=False)
        for location, packs in short.fewer_locations.items():
            add_event(
                self._conn, volume_id, "NOTE", location=location,
                detail=(f"Deprecated with --allow-fewer-locations: no other "
                        f"disc in service at {location} holds {len(packs)} "
                        f"of its pack(s); 'lcsas stage --for-location "
                        f"{location}' and a burn put them back"),
                commit=False,
            )
        from lcsas.db.volume_copies import (
            _record_disc_fate,
            get_copies_for_volume,
        )

        # Every disc in service, each with its own fate NOTE (schema
        # v11: one location can hold two discs of the volume).
        in_service = sorted(
            (c for c in get_copies_for_volume(self._conn, volume_id)
             if c.status == "ACTIVE"),
            key=lambda c: (c.location, c.id))
        self._conn.execute(
            "UPDATE volume_copies SET status = 'DEPRECATED' "
            "WHERE volume_id = ? AND status = 'ACTIVE'", (volume_id,))
        for disc in in_service:
            _record_disc_fate(
                self._conn, disc,
                "deprecated (its volume was deprecated by consolidation)",
            )
        return get_volume_by_id(self._conn, volume_id)

    def consolidation_abandoned(self, volume_id: int) -> Volume:
        """The consolidation of the volume will not finish (its session was
        aborted): it goes back to VERIFIED."""
        _update_status(self._conn, volume_id, STATUS_VERIFIED, commit=False)
        return get_volume_by_id(self._conn, volume_id)

    # -----------------------------------------------------------------
    # Deleting
    # -----------------------------------------------------------------

    def may_delete(
        self, volume_id: int, *, never_burned: bool = False,
    ) -> Refusal | None:
        """Whether a never-burned volume may be deleted, so its packs go
        back to the unarchived pool (``session abort``, ``catalog
        reconcile --fix``).

        Only a STAGING or BURNING volume with no disc recorded and no burn
        evidence may; one a catalog rebuild left with no record of whether
        it was burned (#758) only with *never_burned* (the owner confirms
        it never was).  Returns why not, or None."""
        vol = get_volume_by_id(self._conn, volume_id)
        if vol.status not in (STATUS_STAGING, STATUS_BURNING):
            return Refusal("status", vol.status)
        if self._conn.execute(
            "SELECT 1 FROM volume_copies WHERE volume_id = ? LIMIT 1",
            (volume_id,),
        ).fetchone() is not None:
            return Refusal("disc", vol.status)
        evidence = _burn_evidence(self._conn, volume_id)
        if evidence is not None:
            return Refusal("burned", vol.status, evidence)
        if not never_burned and _rebuild_burn_unknown(self._conn, volume_id):
            return Refusal("burn unknown", vol.status)
        return None

    def never_burned_deleted(
        self, volume_id: int, *, never_burned: bool = False,
    ) -> None:
        """Delete a never-burned volume (:meth:`may_delete`); its packs go
        back to the unarchived pool.  Raises ``ValueError`` when it may not
        be deleted.  Commits."""
        refusal = self.may_delete(volume_id, never_burned=never_burned)
        if refusal is not None:
            raise InputError(
                f"{get_volume_by_id(self._conn, volume_id).label} may not "
                f"be deleted ({refusal.kind}: "
                f"{refusal.status})"
            )
        _delete_volume(self._conn, volume_id)

    # -----------------------------------------------------------------
    # Catalog rebuild
    # -----------------------------------------------------------------

    def own_disc_read_in_rebuild(self, volume_id: int) -> None:
        """A catalog rebuild read the volume's own disc: a STAGING or
        BURNING volume becomes BURNED (#678; its disc is not recorded,
        and ``verify --disc --location`` records it).  No note: the
        rebuilt catalog's newest timestamp is its freshness."""
        _write_status(self._conn, volume_id, STATUS_BURNED)

    def burn_state_not_known(self, volume_id: int) -> None:
        """A catalog rebuild brought the volume in STAGING or BURNING with
        no disc record and no burn evidence, and its own disc was not read:
        nobody knows whether it was burned (#758,
        :func:`_rebuild_burn_unknown`).  Marks it, with a NOTE dated when
        the volume was made, never now: a catalog's newest timestamp is its
        freshness, and the note adds no row newer than the discs read.
        Nothing when it is marked already."""
        vol = get_volume_by_id(self._conn, volume_id)
        if self._conn.execute(
            "UPDATE volumes SET burn_unknown = 1 "
            "WHERE volume_id = ? AND burn_unknown = 0", (volume_id,),
        ).rowcount == 0:
            return
        add_event(
            self._conn, volume_id, "NOTE",
            detail=(f"{REBUILD_UNKNOWN_NOTE_PREFIX}: this catalog was "
                    f"rebuilt from discs, and none of them shows whether "
                    f"{vol.label} was burned"),
            event_date=vol.created_at, commit=False,
        )

    # -----------------------------------------------------------------
    # Read-only
    # -----------------------------------------------------------------

    def may_burn(self, volume_id: int) -> str | None:
        """Whether a new disc of the volume may be burned: why not, as one
        line for the owner, or None.

        A STAGING, BURNED or VERIFIED volume, or a lost one (#726), may.
        A CONSOLIDATING, DEPRECATED or DESTROYED one may not (#905): its
        packs are being moved, or are on other volumes, or it is out of
        service.  ``lcsas burn`` asks before its first disc prompt, and
        :meth:`burn_started` refuses with the same reason."""
        from lcsas.db.queries import deprecated_by_loss

        vol = get_volume_by_id(self._conn, volume_id)
        if vol.status in (STATUS_STAGING, STATUS_BURNED, STATUS_VERIFIED):
            return None
        if (vol.status == STATUS_DEPRECATED
                and deprecated_by_loss(self._conn, volume_id)):
            return None
        why = {
            STATUS_BURNING: (
                "a burn of it was interrupted; 'lcsas burn' of its session "
                "resets it"
            ),
            STATUS_CONSOLIDATING: (
                "its packs are being consolidated onto a new volume; burn "
                "that session and run 'lcsas consolidate --deprecate', or "
                "'lcsas session abort' it to make this volume VERIFIED again"
            ),
            STATUS_DEPRECATED: (
                "its packs are on other volumes, so no new disc of it is "
                "burned"
            ),
        }.get(vol.status, "it is out of service, so no new disc of it is "
                          "burned")
        return f"Cannot burn volume {vol.label}: it is {vol.status}; {why}."

    def burn_evidence(self, volume_id: int) -> str | None:
        """Why the volume's events say a good disc of it was burned, or
        None (the check before deleting a volume with no disc record)."""
        return _burn_evidence(self._conn, volume_id)

    def burn_unknown(self, volume_id: int) -> bool:
        """True when a catalog rebuild left the volume with no record of
        whether a disc of it was burned (#758)."""
        return _rebuild_burn_unknown(self._conn, volume_id)
