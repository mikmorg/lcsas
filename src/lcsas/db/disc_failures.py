"""Which discs failed their newest check (BURN-05, #671, #1183, #1207).

One rule for every caller: ``lcsas status`` lists the places that need a
re-burn (:func:`reburn_needs`), and the counts of copies at a location
take the same discs as not good (:func:`failed_discs`, #1322).
"""

from __future__ import annotations

import sqlite3
from typing import NamedTuple

#: The location of a failure that recorded none (before schema v12).
UNKNOWN_LOCATION = "<unknown>"


class ReburnNeed(NamedTuple):
    """A location where a volume's newest disc check failed
    (:func:`reburn_needs`)."""

    label: str
    #: :data:`UNKNOWN_LOCATION` when the failure recorded none.
    location: str
    #: A disc of the volume is in service there: the one that failed, or
    #: (a failure that names no disc) any.
    has_disc: bool
    #: The failed disc's number, when it names one and another disc of
    #: the volume is in service there too.
    disc_number: int | None = None
    #: Not a failure of a disc there: a burn whose new disc failed and
    #: was not recorded, while a disc of the volume stays in service
    #: there (#1207).  A place can have this entry and a real failure.
    replacement_failed: bool = False


def reburn_needs(conn: sqlite3.Connection) -> list[ReburnNeed]:
    """Every place where a volume's newest disc check failed (BURN-05,
    #671), disc by disc (#1183).

    Only VERIFY_PASS, VERIFY_FAIL and VERIFY_FAIL_REBURN count; an ISO
    image check is no disc check (a CONDITION_CHECK since schema v12;
    before, a VERIFY_* with no location and an ``ISO verify:`` detail,
    which is left out too).

    - A check that names its disc (``disc_id``, schema v12) is about that
      disc: a later pass of the same disc clears it, a pass of another
      disc does not.  While that disc is in service the volume needs a
      re-burn there.  Once it is out of service, as below for a failure
      with no disc there.
    - A check that names no disc (written before v12, or a burn whose
      new disc failed and was not recorded) is about its location: a
      later pass there that names no disc either clears it, as does a
      pass since of every disc in service there; a pass at another
      location does not.  One with no location either is taken to be at
      the one location where the volume has discs in service, when
      there is one; else it is cleared by a later pass that names no
      location either, or once every disc of the volume in service has
      passed since.
    - A burn whose new disc failed while a disc of the volume is in
      service there (a ``VERIFY_FAIL_REBURN``, and the read-back's
      ``VERIFY_FAIL`` of the same date: ``failed_replacement_sql``, the
      test ``why_disc_not_passed`` uses) says nothing about that disc
      (#1207): it is left out of the rules above, so an earlier failure
      there stays the result.  It is listed on its own, as a failed
      replacement, while the burn session's ISO is in the staging area,
      to burn it again, until a disc of the volume there passes a check
      since; not at all once the ISO is gone.

    Once the remedy is done -- the volume's packs were staged again for
    that location (``stage --for-location``) or are on another disc there
    -- a location with no disc of it in service needs nothing more from
    it and it is not listed.  A retired repository's packs do not keep it
    listed (#1318): no stage burns them again, so the re-burn was asked
    for good; what the location lacks of a retired set is said apart
    (:func:`~lcsas.db.queries.retired_packs_missing`).
    """
    return _newest_failures(conn)[0]


def failed_discs(conn: sqlite3.Connection) -> frozenset[int]:
    """The discs in service whose newest check failed (#1322), by disc
    number (``volume_copies.id``): those :func:`reburn_needs` lists as
    failed, not a second rule.

    A failure that names no disc, at a place with several discs of the
    volume, may be about any of them that did not pass since: all of
    those are given.  One whose location is not known either, with discs
    at several places, points at no disc.
    """
    return _newest_failures(conn)[1]


def _newest_failures(
    conn: sqlite3.Connection,
) -> tuple[list[ReburnNeed], frozenset[int]]:
    """:func:`reburn_needs` and :func:`failed_discs`, from one reading of
    the events."""
    from lcsas.db.queries import get_unarchived_or_missing_at_location
    from lcsas.db.sessions import retained_iso_session
    from lcsas.db.volume_events import (
        failed_replacement_sql,
        has_disc_column,
        is_legacy_iso_check,
    )

    named = "e.disc_id" if has_disc_column(conn) else "NULL"
    discs: dict[int, tuple[int, str, str]] = {
        int(r[0]): (int(r[1]), str(r[2]), str(r[3]))
        for r in conn.execute(
            "SELECT id, volume_id, location, status FROM volume_copies")
    }
    in_service: dict[tuple[int, str], int] = {}
    places: dict[int, set[str]] = {}
    for vid, loc, status in discs.values():
        if status == "ACTIVE":
            in_service[(vid, loc)] = in_service.get((vid, loc), 0) + 1
            places.setdefault(vid, set()).add(loc)

    passed = "VERIFY_PASS"
    by_disc: dict[int, tuple[str, str]] = {}
    # (event type, label, its place in the event order)
    by_place: dict[tuple[int, str], tuple[str, str, int]] = {}
    # The newest pass of each disc, and of each place by a check that
    # named no disc, by its place in the event order.
    disc_passed: dict[int, int] = {}
    place_passed: dict[tuple[int, str], int] = {}
    # A failure with no location and no disc, where the volume has discs
    # in service at several places (or none): (its order, label).
    unknown: dict[int, tuple[int, str]] = {}
    # The newest failed replacement burn at each place where a disc of
    # the volume is in service (#1207): (its order, label).
    replacements: dict[tuple[int, str], tuple[int, str]] = {}
    for seq, row in enumerate(conn.execute(
        f"""SELECT e.volume_id, e.location, e.event_type, e.detail,
                  {named} AS disc_id, v.label,
                  {failed_replacement_sql("e")} AS replacement
           FROM volume_events e JOIN volumes v USING (volume_id)
           WHERE e.event_type IN ('VERIFY_PASS', 'VERIFY_FAIL',
                                  'VERIFY_FAIL_REBURN')
           ORDER BY julianday(e.event_date), e.event_id"""
    )):
        vid, loc = int(row["volume_id"]), row["location"]
        event_type, label = str(row["event_type"]), str(row["label"])
        if is_legacy_iso_check(loc, row["detail"]):
            continue
        disc_id = row["disc_id"]
        if disc_id is not None and int(disc_id) in discs:
            by_disc[int(disc_id)] = (event_type, label)
            if event_type == passed:
                disc_passed[int(disc_id)] = seq
            continue
        if (event_type != passed and row["replacement"]
                and loc is not None and (vid, loc) in in_service):
            # #1207: about a disc never recorded, not the one there.
            replacements[(vid, loc)] = (seq, label)
            continue
        if loc is None and len(places.get(vid, ())) == 1:
            (loc,) = places[vid]
        if loc is None:
            if event_type == passed:
                unknown.pop(vid, None)
            else:
                unknown[vid] = (seq, label)
            continue
        by_place[(vid, loc)] = (event_type, label, seq)
        if event_type == passed:
            place_passed[(vid, loc)] = seq

    def not_passed_since(
        vid: int, seq: int, at: str | None,
    ) -> set[int] | None:
        """The discs of the volume in service (at *at*, or anywhere) that
        passed no check after event *seq*; None when it has none there."""
        held = [(d, loc) for d, (v, loc, status) in discs.items()
                if v == vid and status == "ACTIVE"
                and (at is None or loc == at)]
        if not held:
            return None
        return {d for d, loc in held
                if max(disc_passed.get(d, -1),
                       place_passed.get((vid, loc), -1)) <= seq}

    def all_passed_since(vid: int, seq: int, at: str | None) -> bool:
        """Every such disc passed a check after event *seq* (#1183): a
        failure that names no disc is then cleared."""
        return not_passed_since(vid, seq, at) == set()

    for vid, (seq, label) in unknown.items():
        if not all_passed_since(vid, seq, None):
            by_place[(vid, UNKNOWN_LOCATION)] = ("VERIFY_FAIL", label, seq)

    missing_at: dict[str, set[int]] = {}
    retired = {str(r[0]) for r in conn.execute(
        "SELECT repo_id FROM repositories WHERE status = 'retired'")}

    def remedied(vid: int, loc: str) -> bool:
        """The packs of the volume that a stage can burn again (not a
        retired repository's, #1318) are all held at *loc* again."""
        packs = {int(r[0]) for r in conn.execute(
            "SELECT pack_id FROM volume_packs WHERE volume_id = ?", (vid,)
        )}
        if loc not in missing_at:
            missing_at[loc] = {
                p.pack_id
                for p in get_unarchived_or_missing_at_location(
                    # #1216: the failed volume holds its packs while its
                    # ISO is kept, which is no remedy yet.
                    conn, loc, failed_hold=False)
                if p.repo_id not in retired
            }
        return bool(packs) and not packs & missing_at[loc]

    found: dict[tuple[str, str, int | None, bool], ReburnNeed] = {}
    failed: set[int] = set()
    for disc_id, (event_type, label) in by_disc.items():
        if event_type == passed:
            continue
        vid, loc, status = discs[disc_id]
        if status == "ACTIVE":
            failed.add(disc_id)
            number = disc_id if in_service[(vid, loc)] > 1 else None
            found[(label, loc, number, False)] = ReburnNeed(
                label, loc, True, number)
        elif (vid, loc) not in in_service and not remedied(vid, loc):
            # The failed disc is out of service and nothing replaced it.
            found.setdefault((label, loc, None, False),
                             ReburnNeed(label, loc, False))
    for (vid, loc), (event_type, label, seq) in by_place.items():
        if event_type == passed:
            continue
        if loc != UNKNOWN_LOCATION and all_passed_since(vid, seq, loc):
            continue
        if loc == UNKNOWN_LOCATION:
            found[(label, loc, None, False)] = ReburnNeed(label, loc, False)
            continue
        has_disc = (vid, loc) in in_service
        if not has_disc and remedied(vid, loc):
            continue
        failed |= not_passed_since(vid, seq, loc) or set()
        need = ReburnNeed(label, loc, has_disc)
        # A failed disc named above says more than this.
        known = found.get((label, loc, None, False))
        if known is None or (need.has_disc and not known.has_disc):
            found[(label, loc, None, False)] = need
    for (vid, loc), (seq, label) in replacements.items():
        # #1207: shown while there is an ISO to burn again, until a disc
        # of the volume there (the one kept, or a new one) passes.
        if retained_iso_session(conn, vid) is None:
            continue
        if place_passed.get((vid, loc), -1) > seq or any(
                disc_passed.get(d, -1) > seq
                for d, (v, at, status) in discs.items()
                if v == vid and at == loc and status == "ACTIVE"):
            continue
        found[(label, loc, None, True)] = ReburnNeed(
            label, loc, True, replacement_failed=True)
    needs = sorted(found.values(),
                   key=lambda n: (n.label, n.location, n.replacement_failed,
                                  n.disc_number or 0))
    return needs, frozenset(failed)
