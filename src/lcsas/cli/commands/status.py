"""``lcsas status``."""

from __future__ import annotations

import argparse
import json
import sqlite3
from typing import TYPE_CHECKING, Any, NamedTuple

from lcsas.burn.next_step import (
    ANY_LOCATION,
    BurnPlan,
    RefusalKind,
    StagedBeforeSplit,
    burn_plans,
    off_disc_clause,
    plan_burn,
    reburn_hint,
    replacement_hint,
    stageable_pack_count,
    staged_for_unknown_burn_text,
)
from lcsas.cli.common import (
    _load_config_opt,
    _oldest_pack_text,
    _open_catalog,
    _resolve_db_path,
    _size_text,
    _typed_globals,
    estate_card_reminder,
)
from lcsas.config.restage import (
    next_stage_command,
    restage_command,
    stage_command,
)
from lcsas.constants import SESSION_CLEANED
from lcsas.db.first_disc import staged_for_unknown_ids
from lcsas.log import get_logger, log_to_stderr

if TYPE_CHECKING:
    from pathlib import Path

    from lcsas.config.settings import LCSASConfig
    from lcsas.config.table_join import TableJoin
    from lcsas.db.models import Pack, Volume
    from lcsas.db.password_state import PasswordChange, SplitDate
    from lcsas.db.volume_copies import LostDisc

logger = get_logger()

#: The refusals of a stage that did not finish (#665, #862): when
#: ``status`` warns of that session as INCOMPLETE or killed, the warning
#: gives the fix already, so the refusal gets no second warning.
_STAGE_REFUSALS = frozenset({RefusalKind.STAGE_INCOMPLETE,
                             RefusalKind.STAGE_UNFINISHED})


def _print_stale_copies(conn: sqlite3.Connection, older_than_days: int) -> int:
    """Report ACTIVE discs overdue for re-verification (FMA-05)."""
    from datetime import UTC, datetime

    from lcsas.db.volume_copies import find_stale_copies
    from lcsas.utils.timestamps import parse_utc

    stale = find_stale_copies(conn, older_than_days)
    if not stale:
        logger.info(
            f"All ACTIVE discs verified within the last "
            f"{older_than_days} days."
        )
        return 0
    now = datetime.now(UTC)
    logger.info(
        f"{len(stale)} disc(s) not verified in the last "
        f"{older_than_days} days:"
    )
    for label, location, last_verified_at in stale:
        when = parse_utc(last_verified_at)
        if last_verified_at is None:
            age = "never verified"
        elif when is None:
            age = f"unreadable date ({last_verified_at})"
        else:
            days = (now - when).days
            age = f"{days} days ago ({when.date().isoformat()})"
        logger.info(f"  {label:<25} {location:<15} {age}")
    logger.info("Re-verify with: lcsas verify --all --disc")
    return 0


def _print_media_batch(conn: sqlite3.Connection, media_batch: str) -> int:
    """List every disc from one media batch (#1097): after a read error,
    the discs that may be failing too ("Discs from the same media batch
    may be failing together", DISC_CARE.txt)."""
    from lcsas.db.volume_copies import (
        clean_media_batch,
        disc_status_word,
        discs_from_media_batch,
        media_batches,
    )

    try:
        name = clean_media_batch(media_batch)
    except ValueError as exc:
        logger.error("%s", exc)
        return 1
    discs = discs_from_media_batch(conn, name)
    if not discs:
        known = media_batches(conn)
        logger.error(f"No disc is recorded from media batch '{name}'.")
        if known:
            logger.info("Media batches recorded: " + ", ".join(
                f"{b} ({n} disc(s))" for b, n in known))
        else:
            logger.info(
                "No disc has a media batch recorded yet. Record one with "
                "--media-batch on lcsas burn, catalog import-receipts or "
                "verify --disc.")
        return 1
    in_service = [d for _lbl, d in discs if d.status == "ACTIVE"]
    logger.info(
        f"{len(discs)} disc(s) from media batch {name}, "
        f"{len(in_service)} in service:"
    )
    for label, d in discs:
        word = disc_status_word(conn, d)
        verified = (d.last_verified_at or "never")[:10]
        logger.info(f"  {label:<25} {d.location:<15} {word:<11} "
                    f"last verified {verified}")
    if in_service:
        logger.info(
            "Read each disc in service back with: lcsas verify LABEL "
            "--disc --location LOCATION. After a read error, re-burn the "
            "data onto fresh discs: lcsas consolidate --all (see "
            "docs/guides/occasional-tasks.md).")
    return 0


def _print_redundancy_report(conn: sqlite3.Connection, min_copies: int) -> int:
    """Blast-radius view: under-replicated packs grouped by volume (FMA-08).

    Answers "which discs are single points of failure, and for how much
    data?" from the catalog alone.  Per-volume detail (repositories, snapshots)
    lives in ``lcsas volume impact <LABEL>``.
    """
    from lcsas.db.queries import (
        get_live_volumes_for_packs,
        get_lost_volume_ids,
        get_redundancy_report,
        volume_display_status,
    )
    from lcsas.db.volume_copies import get_copies_for_volume

    under = get_redundancy_report(conn, min_copies=min_copies)
    if not under:
        logger.info(
            f"All packs have at least {min_copies} live cop(ies) — no "
            f"single disc is a point of failure at this threshold."
        )
        return 0

    live_map = get_live_volumes_for_packs(conn, [p.pack_id for p in under])
    lost_ids = get_lost_volume_ids(conn)

    by_volume: dict[int, list[Pack]] = {}
    vol_info: dict[int, Volume] = {}
    on_no_disc: list[Pack] = []
    for p in under:
        holders = live_map.get(p.pack_id, [])
        if not holders:
            on_no_disc.append(p)
            continue
        for v in holders:
            vol_info[v.volume_id] = v
            by_volume.setdefault(v.volume_id, []).append(p)

    total_bytes = sum(p.size_bytes for p in under)
    logger.info(
        f"{len(under)} pack(s) ({total_bytes / 1e9:.2f} GB) have fewer "
        f"than {min_copies} live cop(ies):"
    )
    for vol_id in sorted(by_volume, key=lambda v: vol_info[v].label):
        v = vol_info[vol_id]
        packs = by_volume[vol_id]
        sole = [p for p in packs if len(live_map[p.pack_id]) == 1]
        locs = sorted({c.location for c in get_copies_for_volume(conn, vol_id)})
        loc_str = ", ".join(locs) if locs else "<no ACTIVE disc recorded>"
        logger.info("")
        shown = volume_display_status(v, lost_ids)
        logger.info(f"  {v.label}  [{shown}]  ACTIVE discs at: {loc_str}")
        if sole:
            sole_bytes = sum(p.size_bytes for p in sole)
            logger.info(
                f"    only durable holder of {len(sole)} pack(s) "
                f"({sole_bytes / 1e9:.2f} GB) — lose every disc of this "
                f"volume and they are gone"
            )
        if len(packs) > len(sole):
            logger.info(
                f"    plus {len(packs) - len(sole)} under-replicated "
                f"pack(s) shared with other discs"
            )
    if on_no_disc:
        logger.warning(
            "WARNING: %d pack(s) (%.2f GB) are on NO disc at all — see "
            "the unarchived/staged buckets in 'lcsas status'.",
            len(on_no_disc),
            sum(p.size_bytes for p in on_no_disc) / 1e9,
        )
    logger.info("")
    logger.info("Per-volume blast radius: lcsas volume impact <LABEL>")
    return 0


#: The location of a failure that recorded none (before schema v12).
UNKNOWN_LOCATION = "<unknown>"


class ReburnNeed(NamedTuple):
    """A location where a volume's newest disc check failed
    (:func:`_reburn_needs`)."""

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


def _reburn_needs(conn: sqlite3.Connection) -> list[ReburnNeed]:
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

    def all_passed_since(vid: int, seq: int, at: str | None) -> bool:
        """Every disc of the volume in service (at *at*, or anywhere)
        passed a check after event *seq* (#1183): a failure that names
        no disc is then cleared."""
        held = [(d, loc) for d, (v, loc, status) in discs.items()
                if v == vid and status == "ACTIVE"
                and (at is None or loc == at)]
        return bool(held) and all(
            max(disc_passed.get(d, -1), place_passed.get((vid, loc), -1))
            > seq for d, loc in held)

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
                for p in get_unarchived_or_missing_at_location(conn, loc)
                if p.repo_id not in retired
            }
        return bool(packs) and not packs & missing_at[loc]

    found: dict[tuple[str, str, int | None, bool], ReburnNeed] = {}
    for disc_id, (event_type, label) in by_disc.items():
        if event_type == passed:
            continue
        vid, loc, status = discs[disc_id]
        if status == "ACTIVE":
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
    return sorted(found.values(),
                  key=lambda n: (n.label, n.location, n.replacement_failed,
                                 n.disc_number or 0))


#: How long ``status`` waits for a mirror's ``keys/`` to answer (#427): a
#: stale NFS/CIFS mount blocks a stat() for the mount's timeout.  The
#: meta build's probe bound (``lcsas.meta.builder._MIRROR_PROBE_TIMEOUT_S``).
MIRROR_PROBE_TIMEOUT_S = 5.0


def _password_changes(
    conn: sqlite3.Connection, config: LCSASConfig | None,
) -> list[PasswordChange]:
    """The repositories whose recorded key file is no longer in their
    mirror (#1003): the test ``stage`` makes (#956), read-only.

    It holds from the password change until the next stage that stages a
    volume (not split) or the next ``password split`` (split), which
    record the new key file.  A mirror that cannot be placed or read says
    nothing.

    Pre-tag D4-2 (#427): a retired repository is skipped, and its mirror
    is not touched.  Each other mirror is placed without touching the
    file system, and its ``keys/`` is probed with a time bound
    (:data:`MIRROR_PROBE_TIMEOUT_S`) before it is read; one that does not
    answer in time says nothing, so a stale mount cannot hang ``status``
    (``keys="active"``).
    """
    from lcsas.config.table_join import Reads, TableJoin
    from lcsas.db.password_state import password_states

    # The config join, reading nothing: a resolve() would be a stat()
    # of every mirror.
    join = TableJoin.of(conn, config, reads=Reads.NONE)
    return password_states(
        conn, config, join, keys="active",
        probe_timeout=MIRROR_PROBE_TIMEOUT_S,
    ).password_changes()


class SplitDrift(NamedTuple):
    """An active repository whose split in lcsas.toml disagrees with the
    catalog's record (split drift, #1160 fork 2): *repository* is its
    catalog name (else its ID), *text* the sentence ``stage`` refuses
    with, its commands as the owner typed them."""

    repository: str
    text: str


def _status_join(
    conn: sqlite3.Connection, config: LCSASConfig | None,
) -> TableJoin | None:
    """The config join ``status`` reads the tables by; None without a
    config.

    The join at ``Reads.NONE`` reads nothing (#427), but it cannot tell
    a table never registered with 'repo add' from one at a symlink of
    the mirror path 'repo add' recorded: it leaves both unplaced.  Only
    when it leaves one unplaced is a join at ``Reads.PATHS`` made, the
    one 'config check' and 'stage' trust, with one time bound
    (:data:`MIRROR_PROBE_TIMEOUT_S`) for every probe of a mirror before
    it is resolved.  A retired repository's mirror is not touched
    (pre-tag D4-2).
    """
    from lcsas.config.table_join import Reads, TableJoin

    if config is None:
        return None
    join = TableJoin.of(conn, config, reads=Reads.NONE)
    if not join.unplaced_tables():
        return join
    return TableJoin.of(conn, config, reads=Reads.PATHS,
                        probe_timeout=MIRROR_PROBE_TIMEOUT_S)


def _split_drift(
    conn: sqlite3.Connection, config: LCSASConfig | None,
    join: TableJoin | None, commands: str,
) -> list[SplitDrift]:
    """The split drift of each active repository, by the repository's
    name (#1160 fork 2): the sentence the next ``stage`` refuses with
    (#1157), which the estate card prints too.  *join*: the join of
    :func:`_status_join`, so a table at a symlink of its mirror path is
    the table of its repository, as ``stage`` finds it (#1212).
    *commands*: the ``--config``/``--catalog`` the owner typed, so each
    command in it runs as printed.

    None without a config, and none on a catalog older than schema v9:
    with no ``key_escrow`` table the discs state the config's split, so
    nothing disagrees.  While a mirror did not answer, or the join
    refuses a table or leaves one unplaced, whether a repository with no
    table placed on it has one is not known (the table may be its own;
    ``stage`` refuses the table first): its split is not compared with
    ``[defaults]``, and nothing is said of it, as ``catalog rebuild``
    says nothing of it either.
    """
    from lcsas.db.password_state import password_states

    if config is None or join is None:
        return []
    drifts = password_states(conn, config, join).drifts()
    if (join.unanswered or join.undecided or join.refused
            or join.unplaced_tables()):
        drifts = [d for d in drifts if d.key is not None]
    return [SplitDrift(d.name, d.message(commands)) for d in drifts]


class UnregisteredTable(NamedTuple):
    """A repository table no catalog repository is joined to (#1184), or
    one whose join could not be decided (*say* is then the reason,
    :meth:`TableJoin.unknown_reason`; *silent* the mirrors that were
    probed and did not answer; *checked* False when the time bound ran
    out before it was probed)."""

    table: str
    mirror: str
    say: str
    scan_first: bool = False
    silent: tuple[str, ...] = ()
    checked: bool = True


def _unregistered_tables(
    config: LCSASConfig | None, join: TableJoin | None,
) -> tuple[list[UnregisteredTable], list[UnregisteredTable]]:
    """The repository tables no catalog repository is joined to (#1184):
    never registered with 'repo add', so in no scan and on no disc; and
    the tables that could not be told apart from them because a mirror
    did not answer in time.  *join*: the join of :func:`_status_join`,
    which reads the mirror paths only when the join that reads nothing
    leaves a table unplaced: none is unplaced otherwise.
    """
    from lcsas.config.table_join import Reads

    if config is None or join is None or join.reads < Reads.PATHS:
        return [], []

    def mirror(t: str) -> str:
        return str(config.repositories[t].mirror_path)

    unplaced = [UnregisteredTable(t, mirror(t), join.unplaced_sentence(t),
                                  join.scan_first(t))
                for t in join.unplaced_tables()]
    unknown = sorted(t for t in {*join.unanswered, *join.undecided}
                     if t not in join.refused
                     and join.repository(t) is None)
    unchecked = [UnregisteredTable(
        t, mirror(t), join.unknown_reason(t) or "",
        silent=((mirror(t),) if t in join.unanswered
                else tuple(join.undecided.get(t, ()))),
        checked=t not in join.out_of_time) for t in unknown]
    return unplaced, unchecked


def _where(locations: list[str]) -> str:
    """Where a volume's discs in service are: ``Home_Shelf x2,
    Offsite_Safe`` (#969: several may be at one location)."""
    counts: dict[str, int] = {}
    for loc in locations:
        counts[loc] = counts.get(loc, 0) + 1
    return ", ".join(loc if n == 1 else f"{loc} x{n}"
                     for loc, n in counts.items())


# Version of the `lcsas status --json` document.  Bump it when a field
# changes meaning or is removed; adding a field does not need a bump.
STATUS_JSON_FORMAT = 1


def _status_json(
    conn: sqlite3.Connection,
    *,
    summary: dict[str, Any],
    volumes: list[Any],
    shown_status: dict[int, str],
    disc_locations: dict[int, list[str]],
    waiting: list[Any],
    incomplete: list[str],
    incomplete_sessions: list[str],
    ghost_labels: list[str],
    burned_unrecorded: list[str],
    burn_unknown: list[str],
    partial_sessions: list[str],
    needs_reburn: list[ReburnNeed],
    single_disc_packs: int,
    stale_count: int,
    older_than_days: int,
    stage_running: dict[str, Any] | None = None,
    password_changed: list[PasswordChange] | None = None,
    meta_discs: list[dict[str, Any]] | None = None,
    split_late: list[StagedBeforeSplit] | None = None,
    split_drift: list[SplitDrift] | None = None,
    unregistered: list[UnregisteredTable] | None = None,
    unchecked: list[UnregisteredTable] | None = None,
    staged_for_unknown: set[int] | None = None,
) -> dict[str, Any]:
    """The ``lcsas status --json`` document (#701).

    The same facts as the text summary.  ``locations`` has one entry per
    registered location (and per location a waiting volume was staged
    for): its disc count, the volumes waiting to be burned for it and the
    volumes that need a re-burn there.

    ``ghosts`` lists only never-burned volumes whose ISO is gone (what
    ``catalog reconcile --fix`` deletes).  ``burned_unrecorded`` (#751)
    lists volumes that were burned but have no disc recorded, and
    ``burn_unknown`` (#758) those a catalog rebuild left with no record
    of whether they were burned; ``reconcile --fix`` deletes neither.

    ``incomplete`` lists the volumes and sessions whose stage did not
    finish, never to be burned: an ISO never finished (#665), or a
    session folder with no session.json, left by a stage killed hard
    (#862).

    ``password_changed`` (#1003) lists the repositories whose recorded
    key file is no longer in the mirror, with the date of the recorded
    split (null when the password is not split).  An empty list does not
    say that every disc opens with today's passwords.

    ``split_drift`` (#1160 fork 2) lists each active repository whose
    split in lcsas.toml disagrees with the catalog's record, as
    ``{repository, text}``: *text* is the sentence the text output's
    warning gives, and the next ``stage`` refuses with.

    ``staged_before_split`` (#1144) lists the burn sessions waiting to be
    burned that were staged before a repository's password was split:
    the text output's warning, and what ``burn`` refuses.  #1147: then
    the sessions whose burned volumes' ISOs are kept and predate a split
    (``burn`` refuses to burn them again).  #1150: one entry per
    session; a session with volumes of both kinds has its labels merged.

    ``unregistered_tables`` (#1184) lists the ``[repos.<name>]`` tables
    no catalog repository is joined to (never registered with ``repo
    add``): no scan or stage takes them, so no disc holds them.  Each
    has its table name and mirror path; ``repo add <table> <mirror>``
    registers it.  ``scan_first`` is true when ``lcsas scan`` may join
    it by its key files to a catalog repository first (a table renamed
    in a catalog rebuilt from discs): then it may be registered after
    all.  ``unchecked_tables`` lists the tables that could not be told
    apart from those, as a mirror did not answer in time
    (``did_not_answer``: only mirrors probed that did not answer;
    ``checked`` false when the time bound ran out before the table was
    probed; ``reason`` the clause the text output gives).

    ``staged_for`` is null, and the label is in ``staged_for_unknown``,
    for a volume waiting for its first disc that LCSAS v1.0.0-rc7 or
    older staged: those recorded the ``[defaults]`` location whatever
    ``--for-location`` named (#1204), so it is waiting for no location.
    """
    from lcsas.db.locations import list_locations

    locations: dict[str, dict[str, Any]] = {
        loc.name: {"discs": 0, "waiting": [], "needs_reburn": []}
        for loc in list_locations(conn)
    }

    def at(name: str) -> dict[str, Any]:
        return locations.setdefault(
            name, {"discs": 0, "waiting": [], "needs_reburn": []},
        )

    for locs in disc_locations.values():
        for name in locs:
            at(name)["discs"] += 1
    # #1204: a volume staged by rc7 or older is for no known location.
    unknown = staged_for_unknown or set()
    for v in waiting:
        if v.volume_id in unknown:
            continue
        row = conn.execute(
            "SELECT sv.session_id FROM session_volumes sv "
            "JOIN burn_sessions bs USING (session_id) "
            "WHERE sv.volume_id = ? "
            "ORDER BY julianday(bs.created_at) DESC, sv.rowid DESC LIMIT 1",
            (v.volume_id,),
        ).fetchone()
        at(v.location)["waiting"].append({
            "label": v.label,
            "media_type": v.media_type,
            "data_bytes": v.used_bytes,
            "session_id": None if row is None else str(row["session_id"]),
        })
    reburn = []
    # One entry per place, and one more for a failed replacement burn
    # there (#1207): the disc there did not fail, so the location's own
    # list leaves it out; a real failure there is listed as well.
    for label, loc, has_disc, replacement in sorted(
            {(n.label, n.location, n.has_disc, n.replacement_failed)
             for n in needs_reburn}):
        known = loc != UNKNOWN_LOCATION
        names = at(loc)["needs_reburn"] if known else []
        if known and not replacement and label not in names:
            names.append(label)
        reburn.append({"label": label, "location": loc if known else None,
                       "disc_at_location": has_disc,
                       "replacement_failed": replacement})
    return {
        "format": STATUS_JSON_FORMAT,
        "packs": dict(summary),
        "volumes": [
            {
                "label": v.label,
                "media_type": v.media_type,
                "status": shown_status[v.volume_id],
                "discs_at": disc_locations.get(v.volume_id, []),
                "staged_for": (v.location if v.status in ("STAGING", "BURNING")
                               and v.volume_id not in unknown else None),
            }
            for v in volumes
        ],
        "staged_for_unknown": sorted(v.label for v in volumes
                                     if v.volume_id in unknown),
        "locations": locations,
        "waiting": [v.label for v in waiting],
        "incomplete": {"labels": incomplete, "sessions": incomplete_sessions},
        "ghosts": ghost_labels,
        "burned_unrecorded": burned_unrecorded,
        "burn_unknown": burn_unknown,
        "partial_sessions": partial_sessions,
        "needs_reburn": reburn,
        "single_disc_packs": single_disc_packs,
        "stale_discs": {"count": stale_count,
                        "older_than_days": older_than_days},
        "stage_running": stage_running,
        "password_changed": [
            {"repository": c.name,
             "split_on": (None if c.split_on is None
                          else _split_on_json(c.split_on))}
            for c in password_changed or []
        ],
        # #1009: the meta discs in service; null on a catalog older than
        # schema v11, which cannot record them.
        "meta_discs": meta_discs,
        # #1144: the "staged before the password ... was split" warning.
        "staged_before_split": _staged_before_split(split_late or []),
        # #1160 fork 2: the split drift 'stage' refuses with.
        "split_drift": [{"repository": d.repository, "text": d.text}
                        for d in split_drift or []],
        "unregistered_tables": [
            {"table": u.table, "mirror_path": u.mirror,
             "scan_first": u.scan_first}
            for u in unregistered or []
        ],
        "unchecked_tables": [
            {"table": u.table, "mirror_path": u.mirror,
             "did_not_answer": list(u.silent), "checked": u.checked,
             "reason": u.say}
            for u in unchecked or []
        ],
    }


def _staged_before_split(
    split_late: list[StagedBeforeSplit],
) -> list[dict[str, Any]]:
    """``status --json``'s ``staged_before_split``: one entry per burn
    session (#1150), in the order the text warns of them.

    A session with both burned and never-burned volumes has two warnings
    in the text; its entry merges their labels and repositories, with
    the newest split's date.
    """
    merged: dict[str, dict[str, Any]] = {}
    newest: dict[str, SplitDate] = {}
    for f in split_late:
        sid = f.session_id
        entry = merged.setdefault(sid, {
            "session_id": sid, "labels": [], "repositories": [],
            "split_on": None,
        })
        entry["labels"] = sorted({*entry["labels"], *f.labels})
        entry["repositories"] = sorted({*entry["repositories"],
                                        *f.repositories})
        newest[sid] = max(newest.get(sid, f.split_on), f.split_on)
        entry["split_on"] = _split_on_json(newest[sid])
    return list(merged.values())


def _split_on_json(made: SplitDate) -> str:
    """``split_on`` in ``status --json``: ``YYYY-MM-DD``, or ``unknown``
    for a split recorded from a card that prints no date (#1159)."""
    return "unknown" if made.precision == "unknown" else made.day_text


def _partial_step(conn: sqlite3.Connection, session_id: str) -> str:
    """The step a PARTIAL session's warning names: burn it again, or,
    when ``burn`` refuses that, the refusal's fix (a split's, #1150, or
    any other: O1 fork 1)."""
    plan = plan_burn(conn, session_id, ANY_LOCATION)
    if plan.refused:
        return plan.next_step
    return f"Re-run: {plan.command}"


def _outside_collections(
    config: LCSASConfig | None, join: TableJoin | None,
) -> list[str]:
    """#1318: the tables no collection lists, less the retired
    repositories' (a collection must not list one)."""
    if config is None or join is None:
        return []
    from lcsas.config.settings import tables_in_no_collection

    found = []
    for name in tables_in_no_collection(config):
        try:
            repo = join.find(name)
        except ValueError:
            repo = None
        if repo is None or repo.status == "active":
            found.append(name)
    return found


class LocationBehind(NamedTuple):
    """#1314: a collection's location that lacks packs a stage for it
    would take now."""

    collection: str
    location: str
    packs: int
    size_bytes: int
    #: :func:`~lcsas.cli.common._oldest_pack_text` of them ("" unknown).
    oldest: str
    #: The collection has a minimum fill: a stage may keep a part-full
    #: last volume for next time.
    min_fill: bool

    @property
    def text(self) -> str:
        """The line ``status`` and ``scan`` print for it."""
        since = f", the oldest {self.oldest}" if self.oldest else ""
        tail = (" With its minimum fill the stage may keep a part-full "
                "last volume for next time; add --partial to stage it now."
                if self.min_fill else "")
        return (
            f"{self.location} is behind: {self.packs} pack(s) "
            f"({_size_text(self.size_bytes)}) of collection "
            f"'{self.collection}' are on no disc there{since}. Until they "
            f"are, the discs at {self.location} do not restore the newest "
            f"backup. Stage them with 'lcsas stage --collection "
            f"{self.collection}', then burn.{tail}"
        )


def locations_behind(
    conn: sqlite3.Connection, config: LCSASConfig | None,
    join: TableJoin | None = None,
) -> list[LocationBehind]:
    """#1314: each collection whose location lacks packs, by collection
    name; empty without collections.

    ``status`` counted only the packs on no volume anywhere.  With two
    collections one location can lack packs the other holds: ``status``
    then ended "Nothing waits to be staged or burned" and ``scan`` named
    no next step, while that location's discs did not restore the newest
    backup.  The packs counted are the ones ``lcsas stage --collection
    NAME`` takes now, by the stage's own rule
    (:func:`~lcsas.db.queries.get_unarchived_or_missing_at_location`,
    the collection's active repositories): never the packs of a volume
    staged for the location that waits for its disc (the burn is named
    for those), so the line never sends the owner to "No packs need
    staging."  A collection ``config check`` finds a problem with is
    left out: the stage would refuse it, and ``config check`` says why.
    """
    if config is None or not config.collections:
        return []
    from lcsas.cli.commands.stage import _collection_catalog_check
    from lcsas.db.queries import get_unarchived_or_missing_at_location

    found = []
    for name, collection in sorted(config.collections.items()):
        try:
            repo_ids, problems = _collection_catalog_check(
                conn, config, collection, join)
        except (OSError, ValueError):
            continue
        if problems or not repo_ids:
            continue
        wanted = set(repo_ids)
        packs = [p for p in get_unarchived_or_missing_at_location(
            conn, collection.location) if p.repo_id in wanted]
        if packs:
            found.append(LocationBehind(
                name, collection.location, len(packs),
                sum(p.size_bytes for p in packs), _oldest_pack_text(packs),
                collection.min_fill_pct > 0))
    return found


def _single_disc_burn(
    single_disc_packs: list[Pack],
    live_map: dict[int, list[Volume]],
    anywhere: list[BurnPlan],
) -> bool:
    """Whether the single-disc warning may name a burn of a kept session.

    False only when every kept session holding a volume of those packs
    is one ``burn`` refuses (staged before a password split, #1150); its
    own warning gives the fix.  With no such session the line is as it
    always was: it names the burn only for when the ISOs are kept.
    *anywhere* are the burn plans of the sessions that keep ISOs, at a
    location not named yet.
    """
    labels = {v.label for p in single_disc_packs
              for v in live_map.get(p.pack_id, [])}
    holders = [plan for plan in anywhere if labels & set(plan.kept)]
    return not holders or any(not plan.split_refused for plan in holders)


class _LostDiscs(NamedTuple):
    """The discs recorded as lost, and what their locations lack now."""

    #: Every lost disc not back in service.
    discs: list[LostDisc]
    #: location -> how many packs of its lost discs' volumes no disc in
    #: service there holds (only locations that lack some).  #1318: not
    #: a retired repository's packs, which no stage gives back.
    lacking: dict[str, int]
    #: A location lacks packs of a retired repository because of them.
    retired_lacking: bool = False


def _lost_discs(conn: sqlite3.Connection) -> _LostDiscs:
    """#1009: the lost discs ``status`` names, and per location the packs
    of them it lacks."""
    from lcsas.db.queries import volume_packs_missing_at
    from lcsas.db.volume_copies import lost_discs

    found = lost_discs(conn)
    by_location: dict[str, list[int]] = {}
    for d in found:
        by_location.setdefault(d.location, []).append(d.volume_id)
    # #1318: not a retired repository's packs: no stage gives them back.
    lacking = {
        loc: n for loc, vids in sorted(by_location.items())
        if (n := volume_packs_missing_at(conn, vids, loc, live_only=True))
    }
    retired_lacking = any(
        volume_packs_missing_at(conn, vids, loc)
        > lacking.get(loc, 0) for loc, vids in by_location.items())
    return _LostDiscs(list(found), lacking, retired_lacking)


def _log_lost_discs(lost: _LostDiscs) -> None:
    """``status``'s line for discs recorded as lost (#1009): a warning
    while a location lacks packs because of them, with the step that
    gives them back; else one plain line, as the loss stays a fact."""
    if not lost.discs:
        return
    # The disc number only where another disc of the volume is recorded
    # at the same place (schema v11): the reinstate step needs it there.
    discs = ", ".join(
        f"{d.label} at {d.location}"
        + (f" (disc number {d.disc_number})" if d.needs_number else "")
        for d in lost.discs)
    number = (" (adding --disc-number N for a disc named by its number)"
              if any(d.needs_number for d in lost.discs) else "")
    if not lost.lacking:
        logger.info(
            "Discs recorded as lost (whereabouts unknown): %s. Every pack "
            "on them %sis on another disc in service at the same location.",
            discs,
            # #1318: the retired set's packs have a line of their own.
            "that a stage can burn again " if lost.retired_lacking else "",
        )
        return
    steps = "; ".join(
        f"{loc} lacks {n} of their pack(s): run '{restage_command(loc)}' "
        f"and burn the new volume"
        for loc, n in lost.lacking.items()
    )
    logger.warning(
        "WARNING: %d disc(s) recorded as lost (whereabouts unknown): %s. "
        "%s. If a lost disc turns up, put it back in service with 'lcsas "
        "disc reinstate <label> <location>'%s.",
        len(lost.discs), discs, steps, number,
    )


def _running_stage(
    conn: sqlite3.Connection, db_path: Path,
) -> dict[str, Any] | None:
    """The stage running now, or None (#968).

    A stage holds the catalog lock from start to end, and stamps it with
    its command, pid and start time.  Its burn session is the newest one
    created since then; its volumes are those of that session not yet
    burned.  ``consolidate --execute`` stages the same way.
    """
    from datetime import timedelta

    from lcsas.db.connection import catalog_lock_holder
    from lcsas.utils.timestamps import parse_utc

    holder = catalog_lock_holder(db_path)
    if holder is None:
        return None
    cmd = str(holder.get("cmd", ""))
    if cmd.split()[1:2] not in (["stage"], ["consolidate"]):
        return None
    since = parse_utc(holder.get("since"))
    session_id: str | None = None
    labels: list[str] = []
    row = conn.execute(
        "SELECT session_id, created_at FROM burn_sessions "
        "ORDER BY julianday(created_at) DESC, rowid DESC LIMIT 1"
    ).fetchone()
    created = parse_utc(row["created_at"]) if row is not None else None
    if (since is not None and created is not None
            and created >= since - timedelta(seconds=1)):
        session_id = str(row["session_id"])
        labels = [str(r["label"]) for r in conn.execute(
            "SELECT v.label FROM session_volumes sv JOIN volumes v "
            "USING (volume_id) WHERE sv.session_id = ? "
            "AND v.status IN ('STAGING', 'BURNING') ORDER BY v.label",
            (session_id,),
        )]
    when = str(holder.get("since", ""))
    holder_text = f"'{cmd}', pid {holder.get('pid', '?')}"
    if len(when) >= 16:
        holder_text += f", since {when[11:16]}"
    return {"command": cmd, "pid": holder.get("pid"),
            "since": holder.get("since"), "session_id": session_id,
            "labels": labels, "holder": holder_text}


def cmd_status(args: argparse.Namespace) -> int:
    """Show archive status summary (``--json``: one JSON document, #701)."""
    if not getattr(args, "json", False):
        return _cmd_status(args)
    if args.stale_copies or args.redundancy or getattr(args, "media_batch", None):
        logger.error(
            "--json gives the summary only; it cannot be combined with "
            "--stale-discs, --redundancy or --media-batch."
        )
        return 1
    with log_to_stderr():
        return _cmd_status(args)


def _cmd_status(args: argparse.Namespace) -> int:
    from lcsas.burn.orchestrator import unfinished_stage_refusal
    from lcsas.db.lifecycle import VolumeLifecycle
    from lcsas.db.password_state import KEEP_OLD_PASSWORD
    from lcsas.db.queries import (
        get_archive_status_summary,
        get_ghost_volumes,
        get_live_volumes_for_packs,
        get_lost_volume_ids,
        get_redundancy_report,
        volume_display_status,
    )
    from lcsas.db.sessions import (
        list_sessions,
        recorded_path,
        staged_iso_present,
        staging_incomplete,
    )
    from lcsas.db.volume_copies import find_stale_copies
    from lcsas.db.volumes import list_volumes
    from lcsas.exceptions import ConfigError

    doc: dict[str, Any] = {}
    if getattr(args, "db", None):
        # Pre-tag D4-3: with --catalog the config is needed only for the
        # password check (#1003).  As in rc12, a config that does not load
        # does not stop the status; the password check then says nothing.
        try:
            config = _load_config_opt(args)
        except ConfigError as e:
            logger.debug("Config not loaded (%s); the password check is "
                         "left out.", e)
            config = None
    else:
        config = _load_config_opt(args)
    db_path = _resolve_db_path(args, config)
    with _open_catalog(args, mode="read", db_path=db_path) as conn:
        if args.stale_copies:
            return _print_stale_copies(conn, args.older_than_days)
        if getattr(args, "media_batch", None) is not None:
            return _print_media_batch(conn, args.media_batch)
        if args.redundancy:
            return _print_redundancy_report(conn, args.min_copies)

        stale_count = len(find_stale_copies(conn, args.older_than_days))
        summary = get_archive_status_summary(conn)
        # #1044: the printed estate card, checked against what it would
        # print now (needs the config: the card is half config).
        card_line: str | None = None
        if config is not None:
            from lcsas.cli.commands.estate import estate_card_out_of_date
            card_line = estate_card_out_of_date(conn, config, db_path)
        volumes = list_volumes(conn)
        # #643: show where each volume's discs are (its ACTIVE disc
        # records), not volumes.location, which is only the location it
        # was staged for.
        disc_locations: dict[int, list[str]] = {}
        for row in conn.execute(
            "SELECT volume_id, location FROM volume_copies "
            "WHERE status = 'ACTIVE' ORDER BY location"
        ):
            disc_locations.setdefault(row["volume_id"], []).append(row["location"])
        lost_ids = get_lost_volume_ids(conn)
        lost = _lost_discs(conn)
        partial_sessions = list_sessions(conn, status_filter="PARTIAL")
        # #647: never-burned volumes split by whether their ISO is still in
        # the staging area (waiting to be burned) or gone (a ghost).
        # Not the burn plan's Why (lcsas.burn.next_step), on purpose: Why
        # says what one burn of one session does with each volume at one
        # location.  This sorts every never-burned volume of the catalog
        # once, by what the owner should do with it: burned but not
        # recorded (#751), unknown after a rebuild (#758), being staged
        # now (#968), incomplete (#665), killed (#862), needing a re-burn
        # (#671: its disc failed, where Why says RETRY), waiting, or a
        # ghost.
        # BURN-05: a volume whose newest verify result at a location is a
        # failure needs a re-burn there (#671: other events, such as the
        # BURN_RECEIPT_IMPORTED written after a failed receipt, don't count).
        reburn_needs = _reburn_needs(conn)
        needs_reburn = sorted({(n.label, n.location, n.has_disc)
                               for n in reburn_needs})
        failed_labels = {label for label, _, _ in needs_reburn}
        # #728: one next step per failed burn.  The needs-re-burn line
        # names it (burn the session again while its ISO is kept, else
        # stage again), so a PARTIAL session holding one of those volumes
        # gets no second, different line.
        reburn_hints: dict[tuple[str, str], str] = {}
        covered_sessions: set[str] = set()
        for label, loc, has_disc in needs_reburn:
            if has_disc or loc == UNKNOWN_LOCATION:
                continue
            vid = int(conn.execute(
                "SELECT volume_id FROM volumes WHERE label = ?", (label,)
            ).fetchone()[0])
            reburn_hints[(label, loc)] = reburn_hint(conn, vid, loc)
            covered_sessions.update(
                str(r[0]) for r in conn.execute(
                    "SELECT session_id FROM session_volumes "
                    "WHERE volume_id = ?", (vid,),
                )
            )
        # #1207: a re-burn whose new disc failed: the step to try again.
        retry_hints: dict[tuple[str, str], str] = {}
        for need in reburn_needs:
            if need.replacement_failed:
                vid = int(conn.execute(
                    "SELECT volume_id FROM volumes WHERE label = ?",
                    (need.label,),
                ).fetchone()[0])
                retry_hints[(need.label, need.location)] = (
                    replacement_hint(conn, vid, need.location))
        unburned = get_ghost_volumes(conn, older_than_hours=0)
        # #751: a volume with no disc record that was burned is not a
        # ghost: BURNED/VERIFIED with no disc row at all (a catalog rebuilt
        # from discs records the newest discs like this), or STAGING/
        # BURNING with burn evidence (the check reconcile --fix uses).
        burned_unrecorded: list[tuple[str, str]] = [
            (str(r["label"]), f"{r['status']}, but no disc of it is recorded")
            for r in conn.execute(
                "SELECT v.label, v.status FROM volumes v "
                "WHERE v.status IN ('BURNED', 'VERIFIED') AND NOT EXISTS "
                "(SELECT 1 FROM volume_copies vc "
                "WHERE vc.volume_id = v.volume_id) ORDER BY v.label"
            )
        ]
        # #758: one a catalog rebuild left with no record of whether it
        # was burned is not a ghost either: its disc may exist.
        burn_unknown: list[str] = []
        unread = []
        staged_but_burned = False
        lifecycle = VolumeLifecycle(conn)
        for v in unburned:
            why = lifecycle.burn_evidence(v.volume_id)
            if why is not None:
                burned_unrecorded.append((v.label, f"{v.status}, but {why}"))
                staged_but_burned = True
            elif lifecycle.burn_unknown(v.volume_id):
                burn_unknown.append(v.label)
            else:
                unread.append(v)
        burned_unrecorded.sort()
        unburned = unread
        # #968: a stage running now (it holds the catalog lock) is making
        # its volumes: they are neither incomplete nor killed.
        running = _running_stage(conn, db_path)
        if running is not None:
            unburned = [v for v in unburned
                        if v.label not in running["labels"]]
        # #665: a stage that did not finish (no ISO hash recorded) is
        # incomplete, whatever is in the staging area: never burn it.
        incomplete = [v.label for v in unburned
                      if staging_incomplete(conn, v.volume_id)]
        incomplete_sessions = sorted({
            str(r["session_id"]) for r in conn.execute(
                "SELECT sv.session_id FROM session_volumes sv "
                "JOIN volumes v USING (volume_id) WHERE v.label IN "
                f"({','.join('?' * len(incomplete))})",
                incomplete,
            )
        }) if incomplete else []
        unburned = [v for v in unburned if v.label not in incomplete]
        # #862: a stage killed hard leaves a session folder with no
        # session.json, and ISOs that look finished.  burn refuses it;
        # status names it with the way out, never as waiting to be burned
        # (the condition is burn's own: unfinished_stage_refusal).
        # Its volumes the #665 warning names already are left out of it,
        # and a session with no other volume gets no second warning.
        killed: list[tuple[str, list[str]]] = []
        for s in list_sessions(conn):
            if s.status == SESSION_CLEANED:
                continue
            if running is not None and s.session_id == running["session_id"]:
                continue
            session_dir = recorded_path(s.staging_dir)
            if (session_dir is None or unfinished_stage_refusal(
                    session_dir, s.session_id) is None):
                continue
            labels = [str(r["label"]) for r in conn.execute(
                "SELECT v.label FROM session_volumes sv JOIN volumes v "
                "USING (volume_id) WHERE sv.session_id = ? "
                "AND v.status IN ('STAGING', 'BURNING') ORDER BY v.label",
                (s.session_id,),
            ) if str(r["label"]) not in incomplete]
            if labels or s.session_id not in incomplete_sessions:
                killed.append((s.session_id, labels))
        killed_ids = {sid for sid, _ in killed}
        killed_labels = {label for _, labels in killed for label in labels}
        unburned = [v for v in unburned if v.label not in killed_labels]
        with_iso = [v.label for v in unburned if staged_iso_present(conn, v.volume_id)]
        # #671: a volume whose disc failed verification is listed under
        # "needs re-burn", not as waiting to be burned.
        waiting = [label for label in with_iso if label not in failed_labels]
        # #728: nor as a ghost once its ISO is gone: the needs-re-burn
        # line then names the one step (stage it again for the location).
        ghost_labels = [v.label for v in unburned
                        if v.label not in with_iso
                        and v.label not in failed_labels]
        # FMA-08: packs that live on exactly one disc.  Packs in
        # the <2-copies report with at least one live holder are on one
        # disc; zero-holder packs are the unarchived/staged buckets above.
        under = get_redundancy_report(conn, min_copies=2)
        live_map = get_live_volumes_for_packs(conn, [p.pack_id for p in under])
        single_disc_packs = [p for p in under if live_map.get(p.pack_id)]
        password_changed = _password_changes(conn, config)
        status_join = _status_join(conn, config)
        split_drift = _split_drift(conn, config, status_join,
                                   _typed_globals(args))
        unregistered, unchecked = _unregistered_tables(config, status_join)
        # #1009: the next step as a full command, and whether the packs
        # of never-burned volumes are on discs elsewhere.
        # The burn plans of the sessions that wait (at the location their
        # waiting volumes were staged for) or keep ISOs, and of each at a
        # location not named yet (#1147).
        plans = burn_plans(conn)
        # A session that only keeps ISOs is planned there already.
        anywhere = [plan if plan.location == ANY_LOCATION
                    else plan_burn(conn, plan.session_id, ANY_LOCATION)
                    for plan in plans]
        burn_cmds = [
            (plan, [label for label in plan.waiting if label in waiting])
            for plan in plans if plan.waiting
        ]
        burn_cmds = [(plan, labels) for plan, labels in burn_cmds if labels]
        # The never-burned volumes of those sessions that 'burn' refuses as
        # staged before a password split, at their staged-for location;
        split_late = [r for plan, _ in burn_cmds for r in plan.refusals
                      if r.kind is RefusalKind.SPLIT_NEVER_BURNED]
        # #1147: then the kept ISOs of burned volumes, which 'burn' refuses
        # to burn again for the same reason.  One list for the text and
        # the JSON.
        split_late += [r for plan in anywhere for r in plan.refusals
                       if r.kind is RefusalKind.SPLIT_BURNED]
        # #1150: no line names a burn that 'burn' refuses.  A waiting
        # session it refuses is left out of "Burn them with:".  A split's
        # refusal gets its split warning (split_late); any other gets its
        # fix in place of the burn line (owner, 2026-12-18, the O1 S5
        # question), once, and only where no other line gives it: a
        # needs-re-burn line or a PARTIAL session's line (their sessions)
        # or the INCOMPLETE and killed-stage warnings (a stage that did
        # not finish, of their sessions).  A session staged by rc7 or
        # older (#1204) keeps its text, which names the location the
        # burn needs: its plan at no location refuses volumes a burn at
        # the right location would skip.
        said = covered_sessions | {s.session_id for s in partial_sessions}
        stage_warned = {*incomplete_sessions, *killed_ids}

        def _gives_its_fix(plan: BurnPlan) -> bool:
            return plan.refused and not (plan.split_refused
                                         or plan.location_unknown)

        refused_fixes = list(dict.fromkeys(
            r.fix for plan, _ in burn_cmds
            if _gives_its_fix(plan) and plan.session_id not in said
            for r in plan.refusals
            if not (r.kind in _STAGE_REFUSALS
                    and plan.session_id in stage_warned)
        ))
        burn_cmds = [(plan, labels) for plan, labels in burn_cmds
                     if not (plan.split_refused or _gives_its_fix(plan))]
        # #1204: sessions staged by rc7 or older, whose location is not
        # known.  After the #1150 filter: a session a split refuses gets
        # its split warning, never this text.
        unknown_texts = [
            staged_for_unknown_burn_text(conn, plan.session_id, labels,
                                         _typed_globals(args))
            for plan, labels in burn_cmds if plan.location_unknown
        ]
        partial_steps = {
            s.session_id: _partial_step(conn, s.session_id)
            for s in partial_sessions if s.session_id not in covered_sessions
        }
        single_disc_burn = _single_disc_burn(single_disc_packs, live_map,
                                             anywhere)
        waiting_off_disc = off_disc_clause(conn, waiting) if waiting else ""
        unknown_ids = staged_for_unknown_ids(conn)
        incomplete_off_disc = (off_disc_clause(conn, incomplete)
                               if incomplete else "")
        to_stage = stageable_pack_count(conn)
        # #1314: the collections whose location lacks packs.
        behind = locations_behind(conn, config, status_join)
        # #1318: the active repositories no collection lists.
        outside = _outside_collections(config, status_join)
        # #1318: what a location that keeps discs lacks of a retired
        # set, said apart from what a stage gives back.
        from lcsas.db.queries import retired_packs_missing
        from lcsas.db.repos import locations_keeping_discs

        keeping = set(locations_keeping_discs(conn))
        retired_gaps = [g for g in retired_packs_missing(conn)
                        if g.location in keeping]
        retired_ids = {str(r[0]) for r in conn.execute(
            "SELECT repo_id FROM repositories WHERE status = 'retired'")}
        # #1009: how many meta discs are in service, and where.
        from lcsas.db.meta_discs import (
            has_meta_discs_table,
            list_meta_discs,
            meta_disc_summary,
            meta_disc_warnings,
        )

        meta_line = meta_disc_summary(conn)
        # #1318: a location with data discs and no META disc; a META
        # disc of another release than this one.
        from lcsas import __version__

        meta_warnings = meta_disc_warnings(conn, __version__)
        meta_json = ([{"disc_number": m.id, "location": m.location,
                       "burn_date": m.burn_date,
                       "lcsas_version": m.lcsas_version}
                      for m in list_meta_discs(conn, statuses=("ACTIVE",))]
                     if has_meta_discs_table(conn) else None)
        if getattr(args, "json", False):
            doc = _status_json(
                conn,
                summary=summary,
                volumes=volumes,
                shown_status={v.volume_id: volume_display_status(v, lost_ids)
                              for v in volumes},
                disc_locations=disc_locations,
                waiting=[v for v in unburned if v.label in waiting],
                incomplete=sorted({*incomplete, *killed_labels}),
                incomplete_sessions=sorted({*incomplete_sessions, *killed_ids}),
                ghost_labels=ghost_labels,
                burned_unrecorded=[label for label, _ in burned_unrecorded],
                burn_unknown=burn_unknown,
                partial_sessions=[s.session_id for s in partial_sessions],
                needs_reburn=reburn_needs,
                single_disc_packs=len(single_disc_packs),
                stale_count=stale_count,
                older_than_days=args.older_than_days,
                stage_running=None if running is None else {
                    k: v for k, v in running.items() if k != "holder"},
                password_changed=password_changed,
                meta_discs=meta_json,
                split_late=[r.split for r in split_late
                            if r.split is not None],
                split_drift=split_drift,
                unregistered=unregistered,
                unchecked=unchecked,
                staged_for_unknown=unknown_ids,
            )
            doc["lost_discs"] = [
                {"label": d.label, "location": d.location,
                 "disc_number": d.disc_number}
                for d in lost.discs
            ]

    if getattr(args, "json", False):
        print(json.dumps(doc, indent=2, sort_keys=True))
        return 0

    logger.info(f"Packs: {summary['total']} total, "
               f"{summary['archived']} archived, "
               f"{summary['staged']} staged (NOT yet on disc), "
               f"{summary['unarchived']} unarchived, "
               f"{summary['pruned']} pruned")
    # Q33: a lost volume (no disc left in service) is recorded as
    # DEPRECATED but shown as LOST.
    lost_note = f" ({len(lost_ids)} lost)" if lost_ids else ""
    logger.info(f"Volumes: {len(volumes)} total{lost_note}")
    for v in volumes:
        shown = volume_display_status(v, lost_ids)
        where = _where(disc_locations.get(v.volume_id, []))
        if not where and v.volume_id in unknown_ids:
            # #1204: rc7 or older recorded the [defaults] location.
            where = "(for a location not known)"
        elif not where:
            where = (f"(for {v.location})" if v.status in ("STAGING", "BURNING")
                     else "(no disc in service)")
        logger.info(f"  {v.label:<25} {v.media_type:<10} {shown:<10} {where}")
    if meta_line == "none recorded" and not disc_locations:
        pass  # nothing burned yet: no META disc is expected
    elif meta_line == "none recorded":
        logger.info("META discs: none recorded. After burning one, record "
                    "it with 'lcsas meta record --location <where it is "
                    "kept>'.")
    elif meta_line is not None:
        logger.info(f"META discs: {meta_line}")
    for line in meta_warnings:
        logger.warning(line)
    if running is not None:
        making = ""
        if running["session_id"] is not None:
            making = f": burn session {running['session_id']} is being made"
            if running["labels"]:
                making += f" ({', '.join(running['labels'])})"
        logger.info(
            "A stage is running (%s)%s. Do not abort or burn it; run "
            "'lcsas status' again when it has finished.",
            running["holder"], making,
        )
    _log_lost_discs(lost)
    # #1003: only what is true while it shows.  Once the new key file is
    # recorded this goes quiet, whether or not a new disc is burned.
    for change in password_changed:
        if change.split_on is not None:
            logger.warning("WARNING: %s %s", change.split_text(),
                           KEEP_OLD_PASSWORD)
            continue
        logger.warning(
            "WARNING: the password of '%s' changed since its key file was "
            "recorded, and no volume has been staged since: no disc staged "
            "after the change exists yet. If you have not made a new "
            "password card since the change, make one (lcsas password card "
            "--repo %s). %s",
            change.name, change.name, KEEP_OLD_PASSWORD,
        )
    # #1160 fork 2: the next stage refuses while lcsas.toml and the
    # recorded split disagree; say so before it does.
    for drift in split_drift:
        logger.warning("WARNING: %s", drift.text)
    for sid, labels in killed:
        logger.warning(
            "WARNING: the stage of burn session %s did not finish: its "
            "staging folder has no session.json. Do not burn it%s: its "
            "discs could name a snapshot whose packs are on no disc. "
            "Remove it with 'lcsas session abort %s', then run 'lcsas "
            "stage' again.",
            sid, f" ({', '.join(labels)})" if labels else "", sid,
        )
    if incomplete:
        logger.warning(
            "WARNING: %d volume(s) are INCOMPLETE: their staging did not "
            "finish, so their ISOs may lack error-correction data: %s. Do "
            "not burn them. Run 'lcsas session abort <id>' for session %s, "
            "then 'lcsas stage' again. %s",
            len(incomplete), ", ".join(incomplete),
            ", ".join(incomplete_sessions), incomplete_off_disc,
        )
    if waiting:
        logger.warning(
            "WARNING: %d volume(s) are staged and waiting to be burned "
            "(their ISOs are in the staging area): %s. %s",
            len(waiting), ", ".join(waiting), waiting_off_disc,
        )
        if burn_cmds:
            logger.warning("  Burn them with:")
            for plan, _labels in burn_cmds:
                logger.warning("    %s", plan.command)
            logger.warning(
                "  Or burn the ISOs elsewhere with 'lcsas burn-iso "
                "--emit-receipt' and import the receipts with 'lcsas "
                "catalog import-receipts'."
            )
        for fix in refused_fixes:  # the O1 S5 question
            logger.warning("WARNING: %s", fix)
        for text in unknown_texts:  # #1204
            logger.warning("WARNING: %s.", text)
    for late in split_late:  # #1009
        logger.warning("WARNING: %s", late.fix)
    if ghost_labels:
        logger.warning(
            # #1299: discs burned elsewhere leave the same trace here, and
            # a volume --fix deleted cannot take its receipt any more.
            "WARNING: %d volume(s) were staged but no disc of them is "
            "recorded, and their ISOs are gone: %s. If they were burned on "
            "another computer, import their receipts first ('lcsas catalog "
            "import-receipts <receipt files>'). Only if they were never "
            "burned: 'lcsas catalog reconcile --fix' deletes them "
            "from the catalog and returns their packs to the unarchived "
            "pool for the next 'lcsas stage'.",
            len(ghost_labels), ", ".join(ghost_labels),
        )
    if burned_unrecorded:
        logger.warning(
            "WARNING: %d volume(s) were burned, but no disc of them is "
            "recorded: %s. For each disc you hold, put it in the drive and "
            "run 'lcsas verify <label> --disc --location <where it is "
            "kept>', or import its burn receipt with 'lcsas catalog "
            "import-receipts'.",
            len(burned_unrecorded),
            "; ".join(f"{label} ({why})" for label, why in burned_unrecorded),
        )
    if burn_unknown:
        logger.warning(
            "WARNING: %d volume(s) come from a catalog rebuilt from discs, "
            "and no disc it read shows whether they were burned: %s. For "
            "each disc of them you hold, run 'lcsas verify <label> --disc "
            "--location <where it is kept>', or import its burn receipt. If "
            "you are sure one was never burned, 'lcsas session abort "
            "--volume <label> --never-burned' deletes it and returns its "
            "packs to the unarchived pool.",
            len(burn_unknown), ", ".join(burn_unknown),
        )
    # #728: nor for the packs of a failed burn, listed under "needs
    # re-burn" with their step.
    if summary["staged"] > 0 and not (
        with_iso or ghost_labels or incomplete or burn_unknown
        or staged_but_burned or reburn_hints or retry_hints or killed
        or running
    ):
        logger.warning(
            "WARNING: %d pack(s) are staged on volumes that were never "
            "burned. See 'lcsas catalog reconcile'.",
            summary["staged"],
        )
    for s in partial_sessions:
        if s.session_id in covered_sessions:
            continue
        logger.warning(
            "WARNING: session %s is PARTIAL — at least one burn failed "
            "verification and recorded no disc. %s",
            s.session_id, partial_steps[s.session_id],
        )
    for need in reburn_needs:
        label, loc, has_disc = need.label, need.location, need.has_disc
        # #1183: the disc check to run names the place, and the disc
        # when another disc of the volume is in service there.
        number = (f" --disc-number {need.disc_number}"
                  if need.disc_number is not None else "")
        if loc == UNKNOWN_LOCATION:
            logger.warning(
                "WARNING: %s failed verification (no location recorded). "
                "Check its disc with 'lcsas verify %s --location NAME' "
                "(NAME: where it is kept).",
                label, label,
            )
        elif need.replacement_failed:
            logger.warning(
                "WARNING: %s: a new disc burned to replace its disc at %s "
                "failed verification and was not recorded; the disc "
                "recorded there is unchanged. %s This is shown while the "
                "ISO is in the staging area.",
                label, loc, retry_hints[(label, loc)],
            )
        elif has_disc:
            which = ("its disc there" if need.disc_number is None
                     else f"its disc number {need.disc_number} there")
            logger.warning(
                "WARNING: %s needs re-burn at %s: %s failed "
                "verification. Check it with 'lcsas verify %s --location "
                "%s%s'; if it is bad, record it with 'lcsas disc deprecate "
                "%s %s%s', then stage it again with '%s' and burn the new "
                "volume.",
                label, loc, which, label, loc, number, label, loc, number,
                restage_command(loc),
            )
        else:
            logger.warning(
                "WARNING: %s needs re-burn at %s: its disc failed "
                "verification and no disc of it is recorded there. %s",
                label, loc, reburn_hints[(label, loc)],
            )
    # #1299: how long the second location has lagged.
    oldest_single = _oldest_pack_text(single_disc_packs)
    # #1318: the stage each line below names does not take a retired
    # repository's packs: say how many of them are such.
    retired_single = sum(1 for p in single_disc_packs
                         if p.repo_id in retired_ids)
    single_tail = (
        (f" The oldest was {oldest_single}." if oldest_single else "")
        + (f" {retired_single} of them are of a retired repository, which "
           f"no stage burns again." if retired_single else ""))
    if single_disc_packs and config is not None and config.collections:
        # #1314: with collections the same volumes are not burned at the
        # other location: it may keep another media type, other backup
        # sets and a minimum fill.  Each collection is staged by itself.
        # Only a collection whose stage takes packs now is named
        # (:func:`locations_behind`): any other stage answers "No packs
        # need staging" (#1318 item 4).
        if behind:
            how = (
                "so the second disc comes from a stage of the collection "
                "whose location is behind ("
                + " or ".join(f"'lcsas stage --collection {b.collection}'"
                              for b in behind)
                + "), then a burn.")
        else:
            how = (
                "and no collection's stage takes them now: either a "
                "volume with them is staged for another location and waits "
                "for its disc (the burn is named above), or one location "
                "only is to hold them.")
        logger.warning(
            "WARNING: %d pack(s) (%s) exist on only one disc. Each "
            "collection has its own volumes, %s 'lcsas status --redundancy' "
            "lists them by volume.%s",
            len(single_disc_packs),
            _size_text(sum(p.size_bytes for p in single_disc_packs)),
            how, single_tail,
        )
    elif single_disc_packs and single_disc_burn:
        logger.warning(
            "WARNING: %d pack(s) (%s) exist on only one disc. To put them "
            "on a second disc at another location: while their burn "
            "session's ISOs are kept, burn the same volumes there with "
            "'lcsas burn --session <id> --location <location>' (the discs "
            "keep their labels); otherwise stage new volumes for it with "
            "'%s' and burn them. 'lcsas "
            "status --redundancy' lists them by volume.%s",
            len(single_disc_packs),
            _size_text(sum(p.size_bytes for p in single_disc_packs)),
            stage_command(ANY_LOCATION),
            single_tail,
        )
    elif single_disc_packs:
        # #1150: 'burn' refuses every kept session that holds them.
        logger.warning(
            "WARNING: %d pack(s) (%s) exist on only one disc. To put them "
            "on a second disc at another location, stage new volumes for "
            "that location with '%s' and "
            "burn them. Their burn session's ISOs in the staging area were "
            "staged before a password split, so do not burn them again. "
            "'lcsas status --redundancy' lists them by volume.%s",
            len(single_disc_packs),
            _size_text(sum(p.size_bytes for p in single_disc_packs)),
            stage_command(ANY_LOCATION),
            single_tail,
        )
    if stale_count > 0:
        logger.warning(
            "WARNING: %d disc(s) not verified in the last %d "
            "days — run 'lcsas status --stale-discs' to list them and "
            "'lcsas verify --all --disc' to re-verify.",
            stale_count, args.older_than_days,
        )
    # #1184: a table never registered: none of its backups reaches a disc.
    for u in unregistered:
        logger.warning("WARNING: %s", u.say)
    for u in unchecked:
        logger.warning(
            "WARNING: could not tell whether [repos.%s] is registered: %s. "
            "Check that the mirrors are mounted, then run 'lcsas status' "
            "again.", u.table, u.say)
    for gap in retired_gaps:
        # A fact that stays, not a step to take: no WARNING.
        logger.info(
            "%s A stage never burns a retired repository again, so no "
            "new volume gives them back; the estate card says the same.",
            gap.sentence())
    # #1318: a repository no collection lists reaches no disc.
    from lcsas.config.settings import no_collection_warning

    for name in outside:
        logger.warning("WARNING: %s", no_collection_warning(name))
    # #1009: name the next step.  A waiting burn is named above.
    # #1314: with collections, one line for each location that is behind:
    # they cover the packs on no disc at all (every collection that
    # lists their repository lacks them).  The packs of a repository no
    # collection lists have the warning above.
    for lagging in behind:
        logger.info("Next: %s", lagging.text)
    if behind or (outside and to_stage):
        pass  # said above
    elif to_stage:
        logger.info(
            "Next: %d pack(s) are on no disc and on no staged volume yet: "
            "stage them with '%s', then burn.", to_stage,
            next_stage_command(),
        )
    elif not (waiting or incomplete or ghost_labels or burned_unrecorded
              or burn_unknown or killed or needs_reburn or partial_sessions
              or running or summary["staged"] or unregistered
              or unchecked):
        logger.info(
            "Nothing waits to be staged or burned. After the next backup, "
            "run '%s': it registers the new pack files in the "
            "mirrors first.", next_stage_command(),
        )
    if card_line is not None:
        # #1032 Q7/Q11: the reminder 'repo add', 'password split' and
        # 'repo retire' print, again here for an owner who did not print
        # the card then.  Last, as there.
        logger.warning("%s", card_line)
        logger.info("%s", estate_card_reminder(args, "so it matches the archive"))
    return 0
