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
    _oldest_text,
    _open_catalog,
    _resolve_db_path,
    _typed_globals,
    estate_card_reminder,
)
from lcsas.config.restage import (
    next_stage_command,
    restage_command,
    sets_of,
    stage_command,
)
from lcsas.constants import PACK_WAIT_DAYS, SESSION_CLEANED, SESSION_PARTIAL
from lcsas.db.disc_failures import UNKNOWN_LOCATION, ReburnNeed
from lcsas.db.disc_failures import reburn_needs as _reburn_needs
from lcsas.db.first_disc import staged_for_unknown_ids
from lcsas.log import get_logger, log_to_stderr
from lcsas.utils.sizes import size_text
from lcsas.utils.timestamps import days_since_oldest

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from pathlib import Path

    from lcsas.config.settings import LCSASConfig
    from lcsas.config.table_join import TableJoin
    from lcsas.db.models import Pack, Volume
    from lcsas.db.password_state import (
        OldPasswordLocation,
        PasswordChange,
        SplitDate,
    )
    from lcsas.db.queries import RetiredUnburned
    from lcsas.db.snapshots import NewestBackup
    from lcsas.db.volume_copies import LostDisc

logger = get_logger()

#: The refusals of a stage that did not finish (#665, #862): when
#: ``status`` warns of that session as INCOMPLETE or killed, the warning
#: gives the fix already, so the refusal gets no second warning.
_STAGE_REFUSALS = frozenset({RefusalKind.STAGE_INCOMPLETE,
                             RefusalKind.STAGE_UNFINISHED})


#: #1216: the yearly check on a computer with a drive and no catalog.
_CHECK_ELSEWHERE = (
    "on a computer with a drive and no catalog: 'lcsas burn-iso <receipt> "
    "--verify-only --emit-receipt <folder>' with each disc's burn receipt, "
    "then import here the receipts it writes ('lcsas catalog "
    "import-receipts <receipt files>')."
)


class ReadBackDays(NamedTuple):
    """How long a disc may go unread before ``status`` says so."""

    #: Where no collection sets another time, or ``--older-than-days``.
    default: int
    #: Location -> its own time (``verify_days``, #1302); empty with
    #: ``--older-than-days``, which holds for every location.
    at: dict[str, int]

    @property
    def text(self) -> str:
        """"365 days", or "365 days (1095 days at Offsite_Safe)"."""
        other = ", ".join(f"{days} days at {place}"
                          for place, days in sorted(self.at.items())
                          if days != self.default)
        return f"{self.default} days" + (f" ({other})" if other else "")


def _read_back_days(
    typed: int | None, config: LCSASConfig | None,
) -> ReadBackDays:
    """The limits in effect; *typed* is ``--older-than-days``."""
    from lcsas.config.settings import DEFAULT_VERIFY_DAYS, verify_days_at

    if typed is not None:
        return ReadBackDays(typed, {})
    return ReadBackDays(DEFAULT_VERIFY_DAYS, verify_days_at(config))


def _print_stale_copies(conn: sqlite3.Connection, limit: ReadBackDays) -> int:
    """Report ACTIVE discs overdue for re-verification (FMA-05)."""
    from datetime import UTC, datetime

    from lcsas.db.volume_copies import find_stale_copies
    from lcsas.utils.timestamps import is_ahead, parse_utc

    stale = find_stale_copies(conn, limit.default, days_at=limit.at)
    if not stale:
        logger.info(
            f"All ACTIVE discs verified within the last {limit.text}."
        )
        return 0
    now = datetime.now(UTC)
    logger.info(
        f"{len(stale)} disc(s) not verified in the last {limit.text}:"
    )
    for label, location, last_verified_at in stale:
        when = parse_utc(last_verified_at)
        if last_verified_at is None:
            age = "never verified"
        elif when is None:
            age = f"unreadable date ({last_verified_at})"
        elif is_ahead(last_verified_at, now):
            age = (f"on a date in the future ({when.date().isoformat()}): "
                   f"a computer's clock was wrong")
        else:
            days = (now - when).days
            age = f"{days} days ago ({when.date().isoformat()})"
        logger.info(f"  {label:<25} {location:<15} {age}")
    logger.info("Re-verify with: lcsas verify --all --disc")
    logger.info(f"Or {_CHECK_ELSEWHERE}")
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
        return 2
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
        f"{len(under)} pack(s) ({size_text(total_bytes)}) have fewer "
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
                f"({size_text(sole_bytes)}) — lose every disc of this "
                f"volume and they are gone"
            )
        if len(packs) > len(sole):
            logger.info(
                f"    plus {len(packs) - len(sole)} under-replicated "
                f"pack(s) shared with other discs"
            )
    if on_no_disc:
        logger.warning(
            "WARNING: %d pack(s) (%s) are on NO disc at all — see "
            "the unarchived/staged buckets in 'lcsas status'.",
            len(on_no_disc),
            size_text(sum(p.size_bytes for p in on_no_disc)),
        )
    logger.info("")
    logger.info("Per-volume blast radius: lcsas volume impact <LABEL>")
    return 0


#: How long ``status`` waits for a mirror's ``keys/`` to answer (#427): a
#: stale NFS/CIFS mount blocks a stat() for the mount's timeout.  The
#: meta build's probe bound (``lcsas.meta.builder._MIRROR_PROBE_TIMEOUT_S``).
MIRROR_PROBE_TIMEOUT_S = 5.0


def _old_password_locations(
    conn: sqlite3.Connection, join: TableJoin | None,
    changed: Collection[PasswordChange],
) -> list[OldPasswordLocation]:
    """:func:`~lcsas.db.password_state.old_password_locations`, less the
    repositories in *changed*: their password changed again and nothing was
    staged since, which has a warning of its own."""
    from lcsas.db.password_state import old_password_locations

    said = {c.name for c in changed}
    names = {} if join is None else join.config_names()
    return [o for o in old_password_locations(conn, names)
            if o.name not in said]


def _old_password_text(old: OldPasswordLocation) -> str:
    """The warning for one location with no disc staged since the change was
    recorded (#1302).  The catalog holds that date, not which key files a
    disc carries: one staged while both were in the mirror opens with both
    passwords.  So it says "may"."""
    from lcsas.db.password_state import KEEP_OLD_PASSWORD

    stage = restage_command(
        old.location, None if old.table is None else {old.table})
    return (
        f"the discs at {old.location} may open only with the old password of "
        f"'{old.name}': every disc kept there was staged before the change "
        f"was recorded ({old.changed_at[:10]}). Run '{stage}' and burn the "
        f"new volume for {old.location}; if there is nothing to stage, do it "
        f"after the next backup and 'lcsas scan'. A META disc made since the "
        f"change opens with the new password too. {KEEP_OLD_PASSWORD}"
    )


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


#: The most volumes ``status`` prints one line each for (#1225): with
#: more it prints counts, and the volumes that need something.
VOLUMES_LISTED = 30


def _log_volumes(
    volumes: list[Volume], *, lost_ids: Collection[int],
    to_replace: Collection[int],
    disc_locations: dict[int, list[str]], unknown_ids: Collection[int],
    failed_labels: Collection[str], list_all: bool, command: str,
) -> None:
    """``status``'s volume table: a line for each volume, up to
    :data:`VOLUMES_LISTED` of them or with *list_all* (``--volumes``).

    With more (#1225: 500 lines at the size LCSAS is made for), the
    counts by status and of the discs by location, then only the volumes
    that need something: one that is not VERIFIED, has no disc in
    service, or whose disc failed its check (*failed_labels*).  A
    deprecated volume needs nothing: its packs are on newer ones.  Nor
    does a lost one, but for those in *to_replace*
    (:func:`~lcsas.db.queries.lost_volumes_to_replace`): it stays LOST
    after its packs are burned again.
    *command* lists them all.
    """
    from lcsas.db.queries import volume_display_status

    def line(v: Volume) -> str:
        shown = volume_display_status(v, lost_ids)
        where = _where(disc_locations.get(v.volume_id, []))
        if not where and v.volume_id in unknown_ids:
            # #1204: rc7 or older recorded the [defaults] location.
            where = "(for a location not known)"
        elif not where:
            where = (f"(for {v.location})" if v.status in ("STAGING", "BURNING")
                     else "(no disc in service)")
        return f"  {v.label:<25} {v.media_type:<10} {shown:<10} {where}"

    # Q33: a lost volume (no disc left in service) is recorded as
    # DEPRECATED but shown as LOST.
    lost_note = f" ({len(lost_ids)} lost)" if lost_ids else ""
    logger.info(f"Volumes: {len(volumes)} total{lost_note}")
    if list_all or len(volumes) <= VOLUMES_LISTED:
        for v in volumes:
            logger.info("%s", line(v))
        return
    by_status: dict[str, int] = {}
    discs_at: dict[str, int] = {}
    wanting = []
    for v in volumes:
        shown = volume_display_status(v, lost_ids)
        by_status[shown] = by_status.get(shown, 0) + 1
        places = disc_locations.get(v.volume_id, [])
        for place in places:
            discs_at[place] = discs_at.get(place, 0) + 1
        if v.volume_id in lost_ids:
            needs = v.volume_id in to_replace or v.label in failed_labels
        else:
            needs = shown not in ("DEPRECATED", "DESTROYED") and (
                shown != "VERIFIED" or not places
                or v.label in failed_labels)
        if needs:
            wanting.append(v)
    logger.info("  By status: %s", ", ".join(
        f"{n} {name}" for name, n in sorted(by_status.items())))
    logger.info("  Discs in service: %s", ", ".join(
        f"{n} at {name}" for name, n in sorted(discs_at.items())) or "none")
    if wanting:
        logger.info("  Volumes that need something (%d):", len(wanting))
        for v in wanting:
            logger.info("%s", line(v))
    logger.info("  To list every volume: %s", command)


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
    read_back: ReadBackDays,
    stage_running: dict[str, Any] | None = None,
    password_changed: list[PasswordChange] | None = None,
    old_password: Sequence[OldPasswordLocation] = (),
    meta_discs: list[dict[str, Any]] | None = None,
    split_late: list[StagedBeforeSplit] | None = None,
    split_drift: list[SplitDrift] | None = None,
    unregistered: list[UnregisteredTable] | None = None,
    unchecked: list[UnregisteredTable] | None = None,
    staged_for_unknown: set[int] | None = None,
    lost_discs: Collection[LostDisc] = (),
    packs_to_stage: int = 0,
    estate_card_out_of_date: str | None = None,
    retired_unburned: Collection[RetiredUnburned] = (),
    newest: Collection[NewestBackup] = (),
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

    ``old_password_only`` (#1302) lists each location that keeps discs of
    a repository whose password was changed, and none made since the
    change was recorded: ``{repository, location, changed_on}``.  Its
    discs may open only with the old password: one staged while both key
    files were in the mirror opens with either.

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

    ``packs_to_stage`` is how many packs are on no disc and on no staged
    volume, as the text's "Next:" line counts them, and
    ``estate_card_out_of_date`` the text's sentence about the printed
    estate card, or null (#1227).

    ``newest_backups`` has one entry per active repository: when its
    newest snapshot was taken and how many days ago, both null when no
    snapshot is recorded.  As of the last ``lcsas scan``: a script that
    watches a backup job reads ``age_days``.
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
                        "older_than_days": read_back.default,
                        # #1302: the locations with a time of their own.
                        "older_than_days_at": dict(read_back.at)},
        "stage_running": stage_running,
        "password_changed": [
            {"repository": c.name,
             "split_on": (None if c.split_on is None
                          else _split_on_json(c.split_on))}
            for c in password_changed or []
        ],
        "old_password_only": [
            {"repository": o.name, "location": o.location,
             "changed_on": o.changed_at[:10]}
            for o in old_password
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
        # #1009: the discs recorded as lost and not back in service.
        "lost_discs": [
            {"label": d.label, "location": d.location,
             "disc_number": d.disc_number}
            for d in lost_discs
        ],
        # #1227: what the text's closing lines say.
        "packs_to_stage": packs_to_stage,
        # #1217: no stage takes these until 'repo activate'.
        "retired_packs_on_no_disc": [
            {"repository": u.name, "packs": u.packs, "bytes": u.size_bytes}
            for u in retired_unburned
        ],
        "estate_card_out_of_date": estate_card_out_of_date,
        "newest_backups": [
            {"repository": b.name, "taken_at": b.taken_at,
             "age_days": b.age_days()}
            for b in newest
        ],
    }


def _newest_backups_line(newest: Collection[NewestBackup]) -> str | None:
    """The text's line on the newest backup of each repository, or None
    when there is no active repository."""
    if not newest:
        return None
    parts = []
    for b in newest:
        days = b.age_days()
        if b.taken_at is None or days is None:
            parts.append(f"{b.name} none recorded")
            continue
        ago = ("today" if days == 0
               else f"{days} day{'s' if days != 1 else ''} ago")
        parts.append(f"{b.name} {b.taken_at[:10]} ({ago})")
    return f"Newest backup at the last scan: {', '.join(parts)}"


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


def _one_location_packs(
    conn: sqlite3.Connection, config: LCSASConfig | None,
    join: TableJoin | None,
) -> list[Pack]:
    """The packs with two or more discs, all at one location, that are
    meant to be at a second one too.

    With collections: those of a repository that collections of two or
    more locations list.  Without: every one, once the archive keeps
    discs at two or more locations.  An archive, or a repository, kept
    at one place on purpose is not named at every ``status``."""
    from lcsas.db.queries import get_one_location_packs

    packs = get_one_location_packs(conn)
    if not packs:
        return []
    if config is None or not config.collections:
        (places,) = conn.execute(
            "SELECT COUNT(DISTINCT location) FROM volume_copies "
            "WHERE status = 'ACTIVE'").fetchone()
        return packs if places > 1 else []
    if join is None:
        return []
    listed: dict[str, set[str]] = {}
    for collection in config.collections.values():
        for name in collection.repos:
            try:
                repo = join.find(name)
            except ValueError:
                continue
            if repo is not None:
                listed.setdefault(repo.repo_id, set()).add(
                    collection.location)
    return [p for p in packs if len(listed.get(p.repo_id, ())) > 1]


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
    #: How long the oldest was recorded ago (None unknown).
    oldest_days: int | None = None

    @property
    def overdue(self) -> bool:
        """#1302: the oldest waited longer than a pack should."""
        return (self.oldest_days or 0) > PACK_WAIT_DAYS

    def log(self) -> None:
        """Print :attr:`text`: the next step, or a warning when it is
        overdue."""
        if self.overdue:
            logger.warning("WARNING: %s", self.text)
        else:
            logger.info("Next: %s", self.text)

    @property
    def text(self) -> str:
        """The line ``status`` and ``scan`` print for it."""
        since = f", the oldest {self.oldest}" if self.oldest else ""
        tail = (" With its minimum fill the stage may keep a part-full "
                "last volume for next time; add --partial to stage it now."
                if self.min_fill else "")
        if self.overdue:
            tail = (f" The oldest is more than {PACK_WAIT_DAYS} days old, "
                    f"so do not wait for more data: "
                    + ("--partial stages the last disc however full it is."
                       if self.min_fill else "stage and burn them now."))
        partial = " --partial" if self.overdue and self.min_fill else ""
        return (
            f"{self.location} is behind: {self.packs} pack(s) "
            f"({size_text(self.size_bytes)}) of collection "
            f"'{self.collection}' are on no disc there{since}. Until they "
            f"are, the discs at {self.location} do not restore the newest "
            f"backup. Stage them with 'lcsas stage --collection "
            f"{self.collection}{partial}', then burn.{tail}"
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
                collection.min_fill_pct > 0,
                days_since_oldest(p.created_at for p in packs)))
    return found


def _single_disc_burn(
    labels: Collection[str], anywhere: list[BurnPlan],
) -> bool:
    """Whether the single-disc warning may name a burn of a kept session.
    *labels* are the volumes that hold the packs on only one disc.

    False only when every kept session holding a volume of those packs
    is one ``burn`` refuses (staged before a password split, #1150); its
    own warning gives the fix.  With no such session the line is as it
    always was: it names the burn only for when the ISOs are kept.
    *anywhere* are the burn plans of the sessions that keep ISOs, at a
    location not named yet.
    """
    holders = [plan for plan in anywhere if set(labels) & set(plan.kept)]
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
    #: #1215: location -> how many more it lacks that never-burned volumes
    #: staged for it hold, and the step for those volumes.
    waiting: dict[str, tuple[int, str]] = {}
    #: location -> the stage that gives them back.
    again: dict[str, str] = {}


def _lost_discs(
    conn: sqlite3.Connection, running: dict[str, Any] | None = None,
) -> _LostDiscs:
    """#1009: the lost discs ``status`` names, and per location the packs
    of them it lacks.  *running* is the stage running now
    (:func:`_running_stage`): its volumes are being made, so no step is
    named for them (#968)."""
    from lcsas.burn.next_step import on_their_way_steps
    from lcsas.db.queries import volume_packs_missing_at, waiting_packs_of
    from lcsas.db.volume_copies import lost_discs

    found = lost_discs(conn)
    by_location: dict[str, list[int]] = {}
    again: dict[str, str] = {}
    for d in found:
        by_location.setdefault(d.location, []).append(d.volume_id)
    lacking: dict[str, int] = {}
    waiting: dict[str, tuple[int, str]] = {}
    retired_lacking = False
    for loc, vids in sorted(by_location.items()):
        # #1215: a stage leaves out what a waiting volume holds.
        on_way, sessions = waiting_packs_of(conn, vids, loc)
        if on_way:
            steps = []
            now = "" if running is None else str(running["session_id"])
            if now in sessions:
                del sessions[now]
                steps.append("the stage running now is making a volume of "
                             "them; burn it when the stage has finished.")
            if sessions:
                steps.append(on_their_way_steps(conn, sessions, loc))
            waiting[loc] = (len(on_way), " ".join(steps))
        # #1318: not a retired repository's packs: no stage gives them
        # back.
        live = volume_packs_missing_at(conn, vids, loc, live_only=True,
                                       leave_out=on_way)
        if live:
            lacking[loc] = live
            again[loc] = restage_command(loc, sets_of(
                conn, {d.label for d in found if d.location == loc}))
        if volume_packs_missing_at(conn, vids, loc, leave_out=on_way) > live:
            retired_lacking = True
    return _LostDiscs(list(found), lacking, retired_lacking, waiting,
                      again)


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
    if not lost.lacking and not lost.waiting:
        logger.info(
            "Discs recorded as lost (whereabouts unknown): %s. Every pack "
            "on them %sis on another disc in service at the same location.",
            discs,
            # #1318: the retired set's packs have a line of their own.
            "that a stage can burn again " if lost.retired_lacking else "",
        )
        return
    steps = "; ".join(
        f"{loc} lacks {n} of their pack(s): run '{lost.again[loc]}' "
        f"and burn the new volume"
        for loc, n in lost.lacking.items()
    )
    on_way = ". ".join(
        f"{loc} lacks {n} {'more ' if loc in lost.lacking else ''}of their "
        f"pack(s) that are staged for it already: {step.rstrip('.')}"
        for loc, (n, step) in lost.waiting.items()
    )
    steps = ". ".join(part for part in (steps, on_way) if part)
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
    with log_to_stderr():
        return _cmd_status(args)


def _cmd_status(args: argparse.Namespace) -> int:
    from lcsas.burn.orchestrator import unfinished_stage_refusal
    from lcsas.db.lifecycle import VolumeLifecycle
    from lcsas.db.pack_copies import STAYING_SQL, single_disc_packs
    from lcsas.db.password_state import KEEP_OLD_PASSWORD
    from lcsas.db.queries import (
        get_archive_status_summary,
        get_ghost_volumes,
        get_lost_volume_ids,
        lost_volumes_to_replace,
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
        # Pre-tag D4-3: with --catalog the config only adds to the status
        # (the password check, #1003; the collections).  As in rc12, a
        # config that does not load does not stop it.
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
        read_back = _read_back_days(args.older_than_days, config)
        if args.stale_copies:
            return _print_stale_copies(conn, read_back)
        if getattr(args, "media_batch", None) is not None:
            return _print_media_batch(conn, args.media_batch)
        if args.redundancy:
            return _print_redundancy_report(conn, args.min_copies)

        stale_count = len(find_stale_copies(conn, read_back.default,
                                            days_at=read_back.at))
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
        to_replace = lost_volumes_to_replace(conn, lost_ids)
        # #968: a stage running now (it holds the catalog lock) is making
        # its volumes: they are neither incomplete nor killed.
        running = _running_stage(conn, db_path)
        lost = _lost_discs(conn, running)
        # In the JSON only: the lines below name each volume of such a
        # session with its step.
        partial_sessions = [s.session_id for s in list_sessions(
            conn, status_filter=SESSION_PARTIAL)]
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
        # stage again), so the refusal of a session holding one of those
        # volumes gets no second, different line.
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
        restage_steps = {
            (need.label, need.location): restage_command(
                need.location, sets_of(conn, [need.label]))
            for need in reburn_needs if need.has_disc}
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
                f"WHERE v.status IN {STAYING_SQL} AND NOT EXISTS "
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
        # FMA-08: packs that live on exactly one disc.  Those on no disc
        # are in the unarchived/staged buckets above.
        single = single_disc_packs(conn)
        password_changed = _password_changes(conn, config)
        status_join = _status_join(conn, config)
        old_password = _old_password_locations(
            conn, status_join, password_changed)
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
        # needs-re-burn line (its sessions) or the INCOMPLETE and
        # killed-stage warnings (a stage that did not finish, of their
        # sessions).  A session staged by rc7 or
        # older (#1204) keeps its text, which names the location the
        # burn needs: its plan at no location refuses volumes a burn at
        # the right location would skip.
        stage_warned = {*incomplete_sessions, *killed_ids}

        def _gives_its_fix(plan: BurnPlan) -> bool:
            return plan.refused and not (plan.split_refused
                                         or plan.location_unknown)

        refused_fixes = list(dict.fromkeys(
            r.fix for plan, _ in burn_cmds
            if _gives_its_fix(plan) and plan.session_id not in covered_sessions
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
        single_disc_burn = _single_disc_burn(single.labels, anywhere)
        waiting_off_disc = off_disc_clause(conn, waiting) if waiting else ""
        unknown_ids = staged_for_unknown_ids(conn)
        incomplete_off_disc = (off_disc_clause(conn, incomplete)
                               if incomplete else "")
        to_stage = stageable_pack_count(conn, failed_burns=False)
        # #1314: the collections whose location lacks packs.
        behind = locations_behind(conn, config, status_join)
        one_location = _one_location_packs(conn, config, status_join)
        # #1318: the active repositories no collection lists.
        outside = _outside_collections(config, status_join)
        # #1318: what a location that keeps discs lacks of a retired
        # set, said apart from what a stage gives back.
        from lcsas.db.queries import (
            retired_packs_missing,
            retired_packs_on_no_disc,
        )
        from lcsas.db.repos import locations_keeping_discs

        keeping = set(locations_keeping_discs(conn))
        retired_gaps = [g for g in retired_packs_missing(conn)
                        if g.location in keeping]
        # #1217: packs of a retired repository on no disc at all: no
        # stage takes them, and no other line counts them.
        retired_unburned = retired_packs_on_no_disc(conn)
        retired_texts = [
            u.sentence(u.name if status_join is None
                       else status_join.ref(u.repo_id))
            for u in retired_unburned]
        # #1009: how many meta discs are in service, and where.
        from lcsas.db.meta_discs import (
            has_meta_discs_table,
            list_meta_discs,
            meta_disc_summary,
            meta_disc_warnings,
        )

        # LCSAS runs no backup: a job that stopped shows here only.
        from lcsas.db.snapshots import newest_backups

        newest = newest_backups(conn)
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
                partial_sessions=partial_sessions,
                needs_reburn=reburn_needs,
                single_disc_packs=single.packs,
                stale_count=stale_count,
                read_back=read_back,
                stage_running=None if running is None else {
                    k: v for k, v in running.items() if k != "holder"},
                password_changed=password_changed,
                old_password=old_password,
                meta_discs=meta_json,
                split_late=[r.split for r in split_late
                            if r.split is not None],
                split_drift=split_drift,
                unregistered=unregistered,
                unchecked=unchecked,
                staged_for_unknown=unknown_ids,
                lost_discs=lost.discs,
                packs_to_stage=to_stage,
                estate_card_out_of_date=card_line,
                retired_unburned=retired_unburned,
                newest=newest,
            )

    if getattr(args, "json", False):
        print(json.dumps(doc, indent=2, sort_keys=True))
        return 0

    logger.info(f"Packs: {summary['total']} total, "
               f"{summary['archived']} archived, "
               f"{summary['staged']} staged (NOT yet on disc), "
               f"{summary['unarchived']} unarchived, "
               f"{summary['pruned']} pruned")
    newest_line = _newest_backups_line(newest)
    if newest_line is not None:
        logger.info(newest_line)
    _log_volumes(
        volumes, lost_ids=lost_ids, to_replace=to_replace,
        disc_locations=disc_locations,
        unknown_ids=unknown_ids, failed_labels=failed_labels,
        list_all=getattr(args, "volumes", False),
        command=f"lcsas{_typed_globals(args)} status --volumes",
    )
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
    # recorded this goes quiet, and the lines after it (#1302) name each
    # location until it keeps a disc staged since.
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
    for old in old_password:
        logger.warning("WARNING: %s", _old_password_text(old))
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
                restage_steps[(label, loc)],
            )
        else:
            logger.warning(
                "WARNING: %s needs re-burn at %s: its disc failed "
                "verification and no disc of it is recorded there. %s",
                label, loc, reburn_hints[(label, loc)],
            )
    # #1299: how long the second location has lagged.
    oldest_single = _oldest_text([single.oldest] if single.oldest else [])
    # #1318: the stage each line below names does not take a retired
    # repository's packs: say how many of them are such.
    single_tail = (
        (f" The oldest was {oldest_single}." if oldest_single else "")
        + (f" {single.retired} of them are of a retired repository, which "
           f"no stage burns again." if single.retired else ""))
    if single.packs and config is not None and config.collections:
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
            single.packs,
            size_text(single.size_bytes),
            how, single_tail,
        )
    elif single.packs and single_disc_burn:
        logger.warning(
            "WARNING: %d pack(s) (%s) exist on only one disc. To put them "
            "on a second disc at another location: while their burn "
            "session's ISOs are kept, burn the same volumes there with "
            "'lcsas burn --session <id> --location <location>' (the discs "
            "keep their labels); otherwise stage new volumes for it with "
            "'%s' and burn them. 'lcsas "
            "status --redundancy' lists them by volume.%s",
            single.packs,
            size_text(single.size_bytes),
            stage_command(ANY_LOCATION),
            single_tail,
        )
    elif single.packs:
        # #1150: 'burn' refuses every kept session that holds them.
        logger.warning(
            "WARNING: %d pack(s) (%s) exist on only one disc. To put them "
            "on a second disc at another location, stage new volumes for "
            "that location with '%s' and "
            "burn them. Their burn session's ISOs in the staging area were "
            "staged before a password split, so do not burn them again. "
            "'lcsas status --redundancy' lists them by volume.%s",
            single.packs,
            size_text(single.size_bytes),
            stage_command(ANY_LOCATION),
            single_tail,
        )
    if one_location:
        # Two discs, so not in the lines above (#1322: the extra copies
        # on a stage's last disc are at its own location).
        logger.warning(
            "WARNING: %d pack(s) (%s) have two or more discs, but all at "
            "one location: one fire or theft there takes every copy. "
            "'lcsas location list' shows which location lacks packs; the "
            "second place gets them from a stage for it, then a burn.",
            len(one_location),
            size_text(sum(p.size_bytes for p in one_location)),
        )
    if stale_count > 0:
        logger.warning(
            "WARNING: %d disc(s) not verified in the last %s "
            "— run 'lcsas status --stale-discs' to list them and "
            "'lcsas verify --all --disc' to re-verify. Or %s",
            stale_count, read_back.text, _CHECK_ELSEWHERE,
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
    for text in retired_texts:  # #1217
        logger.warning("WARNING: %s", text)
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
        lagging.log()
    if behind or (outside and to_stage):
        pass  # said above
    elif to_stage:
        logger.info(
            "Next: %d pack(s) are on no disc and on no staged volume yet: "
            "stage them with '%s', then burn.", to_stage,
            next_stage_command(),
        )
    elif not (waiting or incomplete or ghost_labels or burned_unrecorded
              or burn_unknown or killed or needs_reburn
              or running or summary["staged"] or unregistered
              or unchecked or retired_unburned):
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
        # On stderr with the line above: they are read together.
        logger.warning("%s", estate_card_reminder(
            args, "so it matches the archive"))
    return 0
