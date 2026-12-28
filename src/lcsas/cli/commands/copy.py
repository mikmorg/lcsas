"""``lcsas disc``: deprecate, destroy, reinstate."""

from __future__ import annotations

import argparse
import sqlite3
from typing import TYPE_CHECKING

from lcsas.cli.common import (
    _confirm,
    _load_config_opt,
    _open_catalog,
    _resolve_db_path,
)
from lcsas.config.restage import restage_command, sets_of, to_catch_up
from lcsas.log import get_logger
from lcsas.utils.sizes import size_text

if TYPE_CHECKING:
    from collections.abc import Callable

    from lcsas.config.settings import LCSASConfig
    from lcsas.db.models import Pack, VolumeCopy

logger = get_logger()


# How many pack IDs `lcsas disc` lists per group before "... and N more".
_LOST_PACK_LIST_LIMIT = 20


def _log_pack_ids(
    log: Callable[..., None], packs: list[Pack], limit: int | None,
) -> None:
    """Log one pack ID per line, at most *limit* of them (None = all)."""
    shown = packs if limit is None else packs[:limit]
    for p in shown:
        log("      %s", p.sha256)
    if len(packs) > len(shown):
        log("      ... and %d more", len(packs) - len(shown))


def _say_waiting(
    conn: sqlite3.Connection, location: str, volume_id: int | None,
) -> tuple[set[int], set[str]]:
    """#1215: the packs *location* lacks (of *volume_id*, or of any
    volume) that a never-burned volume staged for it holds: name that
    volume and its step.  A stage for *location* leaves them out, so it
    is not the step.  Returns their ``pack_id`` and the volumes' labels."""
    from lcsas.burn.next_step import on_their_way_steps
    from lcsas.db.queries import waiting_packs_of

    packs, sessions = waiting_packs_of(
        conn, None if volume_id is None else [volume_id], location)
    labels = {v for found in sessions.values() for v in found}
    if packs:
        logger.warning(
            "  %s lacks %d pack(s) that are on %s, staged for %s with no "
            "disc recorded yet. A stage for %s leaves them out. %s",
            location, len(packs), ", ".join(sorted(labels)), location,
            location,
            on_their_way_steps(conn, sessions, location),
        )
    return packs, labels


def _print_lost_volume_packs(
    conn: sqlite3.Connection,
    label: str,
    volume_id: int,
    *,
    limit: int | None = _LOST_PACK_LIST_LIMIT,
    location: str | None = None,
) -> None:
    """Tell the owner what a lost volume leaves on no disc (Q33).

    Two groups, by repository: packs now only in the mirror (the next
    ``lcsas stage`` burns them again) and, loudly, packs pruned from the
    mirror too, which neither the mirror nor any disc in service holds.
    Packs that a never-burned volume holds are said apart (#1215): a stage
    leaves them out.  For those staged for *location*,
    :func:`_say_waiting` names the step.
    """
    from lcsas.db.queries import get_lost_volume_packs, waiting_packs_of
    from lcsas.db.repos import REPO_STATUS_RETIRED, list_repos

    left = get_lost_volume_packs(conn, volume_id)
    repos = list_repos(conn)
    repo_names = {r.repo_id: r.name for r in repos}
    # #1020: a stage never burns a retired repository's packs again;
    # _warn_retired_on_no_disc says what became of them.
    retired = {r.repo_id for r in repos if r.status == REPO_STATUS_RETIRED}
    mirror_only = [p for p in left.mirror_only if p.repo_id not in retired]
    here: set[int] = set()
    here_on: set[str] = set()
    if location is not None:
        here, here_on = _say_waiting(conn, location, volume_id)
    anywhere, sessions = waiting_packs_of(conn, [volume_id], None)
    waiting = [p for p in left.mirror_only
               if p.pack_id in anywhere and p.pack_id not in here]
    mirror_only = [p for p in mirror_only if p.pack_id not in anywhere]

    def by_repo(packs: list[Pack]) -> dict[str, list[Pack]]:
        groups: dict[str, list[Pack]] = {}
        for p in packs:
            groups.setdefault(repo_names.get(p.repo_id, p.repo_id), []).append(p)
        return groups

    if waiting:
        labels = sorted({v for found in sessions.values() for v in found}
                        - here_on)
        logger.warning(
            "  %d pack(s) (%s) from %s are now on no disc in service. "
            "A volume not burned yet holds them (%s), so a plain 'lcsas "
            "stage' leaves them out while it waits: 'lcsas status' names "
            "its next step.",
            len(waiting), size_text(sum(p.size_bytes for p in waiting)), label,
            ", ".join(labels),
        )

    if not mirror_only and not left.gone:
        if left.mirror_only or here:
            return
        logger.info(
            "  Every pack on %s is also on another volume in service; "
            "nothing needs burning again.", label,
        )
        return

    if mirror_only:
        logger.warning(
            "  %d pack(s) (%s) from %s are now on no disc in service, "
            "only in the mirror. The next 'lcsas stage' will burn them "
            "again onto a new volume:",
            len(mirror_only),
            size_text(sum(p.size_bytes for p in mirror_only)),
            label,
        )
        for repo, packs in sorted(by_repo(mirror_only).items()):
            logger.warning(
                "    repository %s: %d pack(s) (%s)",
                repo, len(packs), size_text(sum(p.size_bytes for p in packs)),
            )
            _log_pack_ids(logger.warning, packs, limit)

    if left.gone:
        logger.error(
            "DATA LOSS: %d pack(s) from %s were pruned from the mirror and "
            "are on no other volume in service, so neither the mirror nor "
            "any disc in service holds them. An older snapshot that still "
            "needs one (kept only in older disc catalogs) can no longer be "
            "fully restored:",
            len(left.gone), label,
        )
        for repo, packs in sorted(by_repo(left.gone).items()):
            logger.error("    repository %s: %d pack(s)", repo, len(packs))
            _log_pack_ids(logger.error, packs, limit)


def cmd_copy(args: argparse.Namespace) -> int:
    """Record a disc as deprecated, destroyed or lost (BURN-10, Q33, Q38).

    This is the supported way to tell the catalog a disc is gone.  When
    a volume's last in-service disc is gone the volume becomes a lost
    volume: the catalog records it as DEPRECATED (no LOST status exists,
    ADR 0003), so the redundancy report and the deprecation guard stop
    counting it, and its packs re-enter the next ``lcsas stage``.  The
    owner is told which packs that is, and which are gone for good.

    A disc is named by its volume's label and its location, and by its
    disc number (``--disc-number``) when the volume has several discs
    there that the command could mean (schema v11, #969).  The label
    ``LCSAS_META`` names a meta disc (#1009).
    """
    from lcsas.db.meta_discs import META_LABEL
    from lcsas.db.queries import get_lost_volume_ids
    from lcsas.db.volume_copies import (
        DiscChoiceError,
        deprecate_copy,
        destroy_copy,
        disc_to_deprecate,
        disc_to_destroy,
    )
    from lcsas.db.volumes import get_volume_by_label

    config = _load_config_opt(args)
    db_path = _resolve_db_path(args, config)
    lost = args.disc_command == "destroy" and getattr(args, "lost", False)
    number = getattr(args, "disc_number", None)

    with _open_catalog(args, db_path=db_path) as conn:
        if args.volume_label == META_LABEL:
            return _meta_disc_fate(conn, args, lost=lost)
        vol = get_volume_by_label(conn, args.volume_label)
        if vol is None:
            logger.error(f"Volume '{args.volume_label}' not found.")
            return 1
        if args.disc_command == "reinstate":
            return _reinstate(conn, vol.volume_id, args)
        pick = (disc_to_deprecate if args.disc_command == "deprecate"
                else disc_to_destroy)
        try:
            disc = pick(conn, vol.volume_id, args.location, number)
        except DiscChoiceError as exc:
            logger.error(f"{str(exc).rstrip('.')}. Nothing was recorded.")
            return 1
        # Warn on the change to lost, not only on auto-deprecation: a lost
        # volume that regained a disc before #726 stayed DEPRECATED, so
        # losing that disc again demotes nothing but makes the volume lost
        # once more.  Since #726 a regained disc puts the volume back in
        # service, and losing it again demotes it.
        was_lost = vol.volume_id in get_lost_volume_ids(conn)
        if not getattr(args, "yes", False):
            if lost:
                answer = _confirm_lost(conn, disc, args.volume_label)
            else:
                # #1096: the last disc in service makes the volume lost:
                # ask, as --lost does.
                answer = _confirm_last_disc(
                    conn, disc, args.volume_label,
                    deprecate=args.disc_command == "deprecate",
                )
            if answer is not None:
                return answer
        try:
            if args.disc_command == "deprecate":
                demoted = deprecate_copy(conn, vol.volume_id, args.location,
                                         disc_number=disc.id)
                recorded = "DEPRECATED (out of service)"
            else:
                demoted = destroy_copy(
                    conn, vol.volume_id, args.location, lost=lost,
                    disc_number=disc.id,
                )
                recorded = "lost (disc status DESTROYED)" if lost else "DESTROYED"
        except ValueError as exc:
            logger.error(str(exc))
            return 1
        # The disc number only when another disc of the volume is there.
        which = (f" (disc number {disc.number})"
                 if _disc_flag(conn, vol.volume_id, args.location, disc.id)
                 else "")
        logger.info(
            f"Recorded the disc of {args.volume_label} at {args.location}"
            f"{which} as {recorded}."
        )
        if lost:
            logger.warning(_LOST_DISC_WARNING)
        if lost and getattr(args, "yes", False):
            # The question says this; with --yes nothing was asked.
            flag = _disc_flag(conn, vol.volume_id, args.location, disc.id)
            logger.info(
                f"If it turns up, put it back in service with: lcsas disc "
                f"reinstate {args.volume_label} {args.location}{flag}"
            )
        now_lost = vol.volume_id in get_lost_volume_ids(conn)
        and_then = ", burn it, then run: "
        if demoted or (now_lost and not was_lost):
            logger.warning(
                "WARNING: %s is now a lost volume: no disc of it is left in "
                "service. The catalog records it as DEPRECATED; 'lcsas "
                "status' shows it as LOST.",
                args.volume_label,
            )
            _print_lost_volume_packs(conn, args.volume_label, vol.volume_id,
                                     location=args.location)
            _warn_retired_on_no_disc(conn, config, vol.volume_id)
            from lcsas.db.queries import (
                get_packs_missing_at_location,
                volume_packs_missing_at,
                waiting_packs_of,
            )

            # #1215: not when all it lacks of them waits to be burned:
            # that stage would take nothing.
            on_way, _sessions = waiting_packs_of(
                conn, [vol.volume_id], args.location)
            if not on_way or volume_packs_missing_at(
                    conn, [vol.volume_id], args.location, leave_out=on_way):
                # #1302: the sets of this volume, and the others that the
                # location is behind by.
                all_on_way, _all = waiting_packs_of(conn, None, args.location)
                _packs, sets = to_catch_up(
                    conn, args.location, args.volume_label,
                    [p for p in get_packs_missing_at_location(
                        conn, args.location) if p.pack_id not in all_on_way])
                if sets is not None:
                    sets |= sets_of(conn, [args.volume_label]) or frozenset()
                logger.info(
                    "  To also bring %s back up to date, run: "
                    "%s",
                    args.location,
                    restage_command(args.location, sets, between=and_then),
                )
        else:
            # #968: another disc keeps the volume in service, so a plain
            # stage has nothing to do; only --for-location burns its packs
            # again for this location.
            from lcsas.db.queries import get_packs_missing_at_location

            behind = get_packs_missing_at_location(conn, args.location)
            if behind:
                # #1215: what waits to be burned there no stage takes.
                on_way, _on = _say_waiting(conn, args.location, None)
                # #1302: count what the command below stages.
                behind, sets = to_catch_up(
                    conn, args.location, args.volume_label,
                    [p for p in behind if p.pack_id not in on_way])
            if behind:
                logger.info(
                    "  %s now lacks %d pack(s) that discs elsewhere hold. "
                    "A plain 'lcsas stage' does not burn them again; to "
                    "bring %s back up to date, run: "
                    "%s",
                    args.location, len(behind), args.location,
                    restage_command(args.location, sets, between=and_then),
                )
                _say_retired_not_burned(conn, behind)
    return 0


_LOST_DISC_WARNING = (
    "A lost disc may be in a stranger's hands. Like every data "
    "disc, it carries the disc catalog in plain text and every "
    "repository's locked key files, so whoever has it can try "
    "to guess your passwords offline. Only a strong password "
    "protects the data on it. See docs/DISC_CONFIDENTIALITY.md."
)


def _disc_flag(conn: sqlite3.Connection, volume_id: int, location: str,
               disc_number: int) -> str:
    """`` --disc-number N`` when the volume has another disc recorded at
    *location*, so that a command printed for the owner names this one."""
    from lcsas.db.volume_copies import discs_of_volume_at

    if len(discs_of_volume_at(conn, volume_id, location)) > 1:
        return f" --disc-number {disc_number}"
    return ""


def _other_discs_in_service(conn: sqlite3.Connection, disc: VolumeCopy) -> int:
    """How many other discs of *disc*'s volume are in service, anywhere."""
    return int(conn.execute(
        "SELECT COUNT(*) FROM volume_copies WHERE volume_id = ? "
        "AND id != ? AND status = 'ACTIVE'",
        (disc.volume_id, disc.id),
    ).fetchone()[0])


def _after_the_loss(conn: sqlite3.Connection, volume_id: int) -> str:
    """What becomes of a volume's packs when its last disc goes, for the
    question before it is recorded: the next stage burns them again, but
    not those a volume waiting to be burned holds already (#1215)."""
    from lcsas.db.queries import waiting_packs_of

    stage = "the next 'lcsas stage' puts its packs on a new volume"
    packs, sessions = waiting_packs_of(conn, [volume_id], None)
    if not packs:
        return stage
    labels = sorted(v for found in sessions.values() for v in found)
    return (f"{stage}, except {len(packs)} that {', '.join(labels)}, not "
            f"burned yet, holds already")


def _confirm_lost(
    conn: sqlite3.Connection, disc: VolumeCopy, label: str,
) -> int | None:
    """Ask before recording a disc as lost (owner 2026-12-01, #1032).

    Returns None to go on, or the exit code: 0 when the owner cancels,
    1 when there is no terminal to ask on (``--yes`` confirms without
    one).
    """
    location = disc.location
    last = ("" if (disc.status != "ACTIVE"
                   or _other_discs_in_service(conn, disc)) else
            f" It is the last disc of {label} in service, so {label} becomes "
            f"a lost volume and {_after_the_loss(conn, disc.volume_id)}.")
    flag = _disc_flag(conn, disc.volume_id, location, disc.id)
    logger.warning(
        "This records the disc of %s at %s as lost (disc status "
        "DESTROYED).%s If it turns up later, 'lcsas disc reinstate %s %s%s' "
        "puts it back in service.",
        label, location, last, label, location, flag,
    )
    return _ask("Type 'yes' to record it as lost, or anything else "
                "to cancel: ")


def _confirm_last_disc(
    conn: sqlite3.Connection, disc: VolumeCopy, label: str,
    *, deprecate: bool,
) -> int | None:
    """Ask before ``disc destroy``/``disc deprecate`` takes a volume's
    last disc in service out of service (#1096).

    The volume then becomes a lost volume.  With another disc in
    service, or for a volume consolidation already superseded, nothing
    is asked.  Returns None to go on, or the exit code, as
    :func:`_confirm_lost` does.
    """
    if disc.status != "ACTIVE" or _other_discs_in_service(conn, disc):
        return None  # not the last disc in service
    volume_id, location = disc.volume_id, disc.location
    # Only a volume that would become a lost volume: not one already
    # superseded by consolidation (ADR 0003), whose discs may go quietly.
    from lcsas.db.pack_copies import DURABLE_VOLUME_STATUSES
    from lcsas.db.queries import deprecated_by_loss

    status = conn.execute(
        "SELECT status FROM volumes WHERE volume_id = ?", (volume_id,),
    ).fetchone()
    if (status is None or (str(status[0]) not in DURABLE_VOLUME_STATUSES
                           and not deprecated_by_loss(conn, volume_id))):
        return None
    recorded = "DEPRECATED (out of service)" if deprecate else "DESTROYED"
    flag = _disc_flag(conn, volume_id, location, disc.id)
    logger.warning(
        "This records the disc of %s at %s as %s. It is the last disc of %s "
        "in service, so %s becomes a lost volume and %s. If this is a "
        "mistake, 'lcsas disc reinstate %s %s%s' puts the disc back in "
        "service.",
        label, location, recorded, label, label,
        _after_the_loss(conn, volume_id), label, location, flag,
    )
    return _ask("Type 'yes' to record it, or anything else to cancel: ")


def _reinstate(
    conn: sqlite3.Connection, volume_id: int, args: argparse.Namespace,
) -> int:
    """``lcsas disc reinstate LABEL LOCATION [--disc-number N]``: put a
    deprecated, destroyed or lost disc back in service (#1097): a disc
    found again, or a mistyped ``disc deprecate``/``disc destroy``.  The
    disc keeps its row and disc number; the volume's events say what it
    was (#1009).

    Asks first, unless ``--yes``: the catalog then relies on a disc it
    had given up, and a lost volume stops being burned again.
    """
    from lcsas.db.queries import get_lost_volume_ids
    from lcsas.db.volume_copies import (
        DiscChoiceError,
        disc_status_word,
        disc_to_reinstate,
        reinstate_copy,
    )

    label, location = args.volume_label, args.location
    try:
        disc = disc_to_reinstate(conn, volume_id, location,
                                 getattr(args, "disc_number", None))
    except DiscChoiceError as exc:
        logger.error("%s. Nothing was recorded.", str(exc).rstrip("."))
        return 1
    if not getattr(args, "yes", False):
        was = disc_status_word(conn, disc)
        lost_volume = ""
        if volume_id in get_lost_volume_ids(conn):
            lost_volume = (
                f" {label} is then no longer a lost volume: the next "
                f"'lcsas stage' does not burn its packs again, and it counts "
                f"as BURNED until a disc of it is read back.")
        out_of_hands = (" A lost disc was out of your hands: read it back "
                        "before you rely on it." if was == "lost" else "")
        logger.warning(
            "This puts the disc of %s at %s back in service; it is recorded "
            "as %s. Do it only if you have the disc there.%s%s",
            label, location, was, lost_volume, out_of_hands,
        )
        answer = _ask("Type 'yes' to put it back in service, or anything "
                      "else to cancel: ")
        if answer is not None:
            return answer
    try:
        was, revived = reinstate_copy(conn, volume_id, location,
                                      disc_number=disc.id)
    except ValueError as exc:
        logger.error("%s. Nothing was recorded.", str(exc).rstrip("."))
        return 1
    logger.info(f"Recorded the disc of {label} at {location} as in service "
                f"again (it was {was}).")
    # A lost volume coming back is announced by disc_back_in_service.
    del revived
    flag = _disc_flag(conn, volume_id, location, disc.id)
    logger.info(f"Read it back with: lcsas verify {label} --disc --location "
                f"{location}{flag}")
    return 0


def _meta_disc_fate(
    conn: sqlite3.Connection, args: argparse.Namespace, *, lost: bool,
) -> int:
    """``lcsas disc deprecate|destroy|reinstate LCSAS_META LOCATION``: the
    fate of a meta disc (#1009), recorded as a data disc's is.  A meta
    disc holds no packs, so no volume becomes lost; it is asked about
    only with ``--lost`` or ``reinstate``, as a data disc is."""
    from lcsas.db.meta_discs import (
        META_LABEL,
        meta_disc_status_word,
        select_meta_disc,
        set_meta_disc_status,
    )
    from lcsas.db.volume_copies import DiscChoiceError

    location = args.location
    where = f"No meta disc recorded at '{location}'"
    prefer: tuple[tuple[str, ...], ...]
    if args.disc_command == "deprecate":
        prefer, status = (("ACTIVE",),), "DEPRECATED"
        where = f"No meta disc in service at '{location}'"
    elif args.disc_command == "destroy":
        # As disc_to_destroy: after a new meta disc is made, the old,
        # deprecated one is mostly what is thrown away.
        prefer, status = (("ACTIVE", "DEPRECATED"), ("DESTROYED",)), "DESTROYED"
    else:
        prefer, status = (("DEPRECATED", "DESTROYED"),), "ACTIVE"
    try:
        disc = select_meta_disc(conn, location,
                                getattr(args, "disc_number", None),
                                prefer=prefer, none_message=where)
    except DiscChoiceError as exc:
        logger.error(f"{str(exc).rstrip('.')}. Nothing was recorded.")
        return 1
    if (lost or status == "ACTIVE") and not getattr(args, "yes", False):
        logger.warning(
            "This records the meta disc at %s (disc number %d, %s) as %s.",
            location, disc.id, meta_disc_status_word(disc),
            "in service" if status == "ACTIVE" else "lost",
        )
        answer = _ask("Type 'yes' to record it, or anything else to "
                      "cancel: ")
        if answer is not None:
            return answer
    set_meta_disc_status(conn, disc, status, lost=lost)
    word = ("in service again" if status == "ACTIVE"
            else "lost" if lost else status.lower())
    logger.info(f"Recorded the {META_LABEL} disc at {location} (disc number "
                f"{disc.id}) as {word}.")
    if lost:
        logger.warning(
            "A lost meta disc may be in a stranger's hands. It carries no "
            "backed-up data and no password, but it does carry every "
            "repository's locked key files, so only a strong password "
            "protects your discs. See docs/DISC_CONFIDENTIALITY.md."
        )
        logger.info(
            f"If it turns up, put it back in service with: lcsas disc "
            f"reinstate {META_LABEL} {location} --disc-number {disc.id}"
        )
    return 0


def _ask(prompt: str) -> int | None:
    """Ask *prompt*: None to go on, 0 when the owner cancels, 1 when
    there is no terminal to ask on (``--yes`` confirms without one)."""
    try:
        if not _confirm(prompt):
            logger.info("Canceled: nothing was recorded.")
            return 0
    except (EOFError, OSError):
        logger.error(
            "No terminal available for confirmation (redirected input). "
            "Nothing was recorded. Run it from a terminal, or add --yes to "
            "record it without asking."
        )
        return 1
    return None


def _say_retired_not_burned(conn: sqlite3.Connection, behind: list[Pack]) -> None:
    """#1020: of the packs a location lacks, those of a retired
    repository are not burned again by ``stage --for-location``."""
    from lcsas.db.repos import retired_backup_sets

    for rs in retired_backup_sets(conn):
        k = sum(1 for p in behind if p.repo_id == rs.repo_id)
        if k and rs.last_label is not None:
            logger.info(
                "  That stage does not burn retired repository '%s' again: "
                "%d of those pack(s) are its, and they stay on the discs %s.",
                rs.name, k, rs.where(),
            )


def _warn_retired_on_no_disc(
    conn: sqlite3.Connection, config: LCSASConfig | None, volume_id: int,
) -> None:
    """#1020: a lost volume left packs of a retired repository on no disc
    in service.  A stage does not burn them again."""
    from lcsas.config.mirrors import retired_mirror_line
    from lcsas.config.table_join import Reads, TableJoin
    from lcsas.db.queries import get_lost_volume_packs, waiting_packs_of
    from lcsas.db.repos import REPO_STATUS_RETIRED

    left = get_lost_volume_packs(conn, volume_id)
    # #1215: a volume waiting to be burned gives those back.
    on_way, _sessions = waiting_packs_of(conn, [volume_id], None)
    join = TableJoin.of(conn, config, reads=Reads.PATHS)
    for repo in join.repositories:
        if repo.status != REPO_STATUS_RETIRED:
            continue
        k = sum(1 for p in left.mirror_only
                if p.repo_id == repo.repo_id and p.pack_id not in on_way)
        if k:
            logger.warning(
                "WARNING: %d pack(s) of retired repository '%s' are now on "
                "no disc in service. %s", k, repo.name,
                retired_mirror_line(join, repo),
            )
