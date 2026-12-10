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
from lcsas.log import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

    from lcsas.config.settings import LCSASConfig
    from lcsas.db.models import Pack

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


def _print_lost_volume_packs(
    conn: sqlite3.Connection,
    label: str,
    volume_id: int,
    *,
    limit: int | None = _LOST_PACK_LIST_LIMIT,
) -> None:
    """Tell the owner what a lost volume leaves on no disc (Q33).

    Two groups, by repository: packs now only in the mirror (the next
    ``lcsas stage`` burns them again) and, loudly, packs pruned from the
    mirror too, which neither the mirror nor any disc in service holds.
    """
    from lcsas.db.queries import get_lost_volume_packs
    from lcsas.db.repos import REPO_STATUS_RETIRED, list_repos

    left = get_lost_volume_packs(conn, volume_id)
    repos = list_repos(conn)
    repo_names = {r.repo_id: r.name for r in repos}
    # #1020: a stage never burns a retired repository's packs again;
    # _warn_retired_on_no_disc says what became of them.
    retired = {r.repo_id for r in repos if r.status == REPO_STATUS_RETIRED}
    mirror_only = [p for p in left.mirror_only if p.repo_id not in retired]

    def by_repo(packs: list[Pack]) -> dict[str, list[Pack]]:
        groups: dict[str, list[Pack]] = {}
        for p in packs:
            groups.setdefault(repo_names.get(p.repo_id, p.repo_id), []).append(p)
        return groups

    if not mirror_only and not left.gone:
        if left.mirror_only:
            return
        logger.info(
            "  Every pack on %s is also on another volume in service; "
            "nothing needs burning again.", label,
        )
        return

    if mirror_only:
        logger.warning(
            "  %d pack(s) (%.2f GB) from %s are now on no disc in service, "
            "only in the mirror. The next 'lcsas stage' will burn them "
            "again onto a new volume:",
            len(mirror_only),
            sum(p.size_bytes for p in mirror_only) / 1e9,
            label,
        )
        for repo, packs in sorted(by_repo(mirror_only).items()):
            logger.warning(
                "    repository %s: %d pack(s) (%.2f GB)",
                repo, len(packs), sum(p.size_bytes for p in packs) / 1e9,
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
    """
    from lcsas.db.queries import get_lost_volume_ids
    from lcsas.db.volume_copies import deprecate_copy, destroy_copy
    from lcsas.db.volumes import get_volume_by_label

    config = _load_config_opt(args)
    db_path = _resolve_db_path(args, config)
    lost = args.copy_command == "destroy" and getattr(args, "lost", False)

    with _open_catalog(args, db_path=db_path) as conn:
        vol = get_volume_by_label(conn, args.volume_label)
        if vol is None:
            logger.error(f"Volume '{args.volume_label}' not found.")
            return 1
        if args.copy_command == "reinstate":
            return _reinstate(conn, vol.volume_id, args)
        # Warn on the change to lost, not only on auto-deprecation: a lost
        # volume that regained a disc before #726 stayed DEPRECATED, so
        # losing that disc again demotes nothing but makes the volume lost
        # once more.  Since #726 a regained disc puts the volume back in
        # service, and losing it again demotes it.
        was_lost = vol.volume_id in get_lost_volume_ids(conn)
        if not getattr(args, "yes", False):
            if lost:
                answer = _confirm_lost(conn, vol.volume_id,
                                       args.volume_label, args.location)
            else:
                # #1096: the last disc in service makes the volume lost:
                # ask, as --lost does.
                answer = _confirm_last_disc(
                    conn, vol.volume_id, args.volume_label, args.location,
                    deprecate=args.copy_command == "deprecate",
                )
            if answer is not None:
                return answer
        try:
            if args.copy_command == "deprecate":
                demoted = deprecate_copy(conn, vol.volume_id, args.location)
                recorded = "DEPRECATED (out of service)"
            else:
                demoted = destroy_copy(
                    conn, vol.volume_id, args.location, lost=lost,
                )
                recorded = "lost (disc status DESTROYED)" if lost else "DESTROYED"
        except ValueError as exc:
            logger.error(str(exc))
            return 1
        logger.info(
            f"Recorded the disc of {args.volume_label} at {args.location} "
            f"as {recorded}."
        )
        if lost:
            logger.warning(
                "A lost disc may be in a stranger's hands. Like every data "
                "disc, it carries the disc catalog in plain text and every "
                "repository's locked key files, so whoever has it can try "
                "to guess your passwords offline. Only a strong password "
                "protects the data on it. See docs/DISC_CONFIDENTIALITY.md."
            )
        now_lost = vol.volume_id in get_lost_volume_ids(conn)
        if demoted or (now_lost and not was_lost):
            logger.warning(
                "WARNING: %s is now a lost volume: no disc of it is left in "
                "service. The catalog records it as DEPRECATED; 'lcsas "
                "status' shows it as LOST.",
                args.volume_label,
            )
            _print_lost_volume_packs(conn, args.volume_label, vol.volume_id)
            _warn_retired_on_no_disc(conn, config, vol.volume_id)
            logger.info(
                "  To also bring %s back up to date, run: "
                "lcsas stage --for-location %s",
                args.location, args.location,
            )
        else:
            # #968: another disc keeps the volume in service, so a plain
            # stage has nothing to do; only --for-location burns its packs
            # again for this location.
            from lcsas.db.queries import get_packs_missing_at_location

            behind = get_packs_missing_at_location(conn, args.location)
            if behind:
                logger.info(
                    "  %s now lacks %d pack(s) that discs elsewhere hold. "
                    "A plain 'lcsas stage' does not burn them again; to "
                    "bring %s back up to date, run: "
                    "lcsas stage --for-location %s",
                    args.location, len(behind), args.location, args.location,
                )
                _say_retired_not_burned(conn, behind)
    return 0


def _confirm_lost(
    conn: sqlite3.Connection, volume_id: int, label: str, location: str,
) -> int | None:
    """Ask before recording a disc as lost (owner 2026-12-01, #1032).

    Returns None to go on, or the exit code: 0 when the owner cancels,
    1 when there is no terminal to ask on (``--yes`` confirms without
    one).  A location with no disc of the volume is left to
    ``destroy_copy``, which says so, before anything is asked.
    """
    row = conn.execute(
        "SELECT 1 FROM volume_copies WHERE volume_id = ? AND location = ?",
        (volume_id, location),
    ).fetchone()
    if row is None:
        return None
    others = int(conn.execute(
        "SELECT COUNT(*) FROM volume_copies WHERE volume_id = ? "
        "AND location != ? AND status = 'ACTIVE'",
        (volume_id, location),
    ).fetchone()[0])
    last = ("" if others else
            f" It is the last disc of {label} in service, so {label} becomes "
            f"a lost volume and the next 'lcsas stage' puts its packs on a "
            f"new volume.")
    logger.warning(
        "This records the disc of %s at %s as lost (disc status "
        "DESTROYED).%s If it turns up later, 'lcsas disc reinstate %s %s' "
        "puts it back in service.",
        label, location, last, label, location,
    )
    return _ask("Type 'yes' to record it as lost, or anything else "
                "to cancel: ")


def _confirm_last_disc(
    conn: sqlite3.Connection, volume_id: int, label: str, location: str,
    *, deprecate: bool,
) -> int | None:
    """Ask before ``disc destroy``/``disc deprecate`` takes a volume's
    last disc in service out of service (#1096).

    Neither can be undone, and the volume then becomes a lost volume.
    With another disc in service, or for a volume consolidation already
    superseded, nothing is asked.  Returns None to go
    on, or the exit code, as :func:`_confirm_lost` does.
    """
    row = conn.execute(
        "SELECT status FROM volume_copies WHERE volume_id = ? "
        "AND location = ?",
        (volume_id, location),
    ).fetchone()
    if row is None or str(row[0]) != "ACTIVE":
        return None  # deprecate_copy/destroy_copy say what is wrong
    others = int(conn.execute(
        "SELECT COUNT(*) FROM volume_copies WHERE volume_id = ? "
        "AND location != ? AND status = 'ACTIVE'",
        (volume_id, location),
    ).fetchone()[0])
    if others:
        return None
    # Only a volume that would become a lost volume: not one already
    # superseded by consolidation (ADR 0003), whose discs may go quietly.
    from lcsas.db.queries import DURABLE_VOLUME_STATUSES, deprecated_by_loss

    status = conn.execute(
        "SELECT status FROM volumes WHERE volume_id = ?", (volume_id,),
    ).fetchone()
    if (status is None or (str(status[0]) not in DURABLE_VOLUME_STATUSES
                           and not deprecated_by_loss(conn, volume_id))):
        return None
    recorded = "DEPRECATED (out of service)" if deprecate else "DESTROYED"
    logger.warning(
        "This records the disc of %s at %s as %s. It is the last disc of %s "
        "in service, so %s becomes a lost volume and the next 'lcsas stage' "
        "puts its packs on a new volume. If this is a mistake, 'lcsas disc "
        "reinstate %s %s' puts the disc back in service.",
        label, location, recorded, label, label, label, location,
    )
    return _ask("Type 'yes' to record it, or anything else to cancel: ")


def _reinstate(
    conn: sqlite3.Connection, volume_id: int, args: argparse.Namespace,
) -> int:
    """``lcsas disc reinstate LABEL LOCATION``: put a deprecated,
    destroyed or lost disc back in service (#1097): a disc found again,
    or a mistyped ``disc deprecate``/``disc destroy``.

    Asks first, unless ``--yes``: the catalog then relies on a disc it
    had given up, and a lost volume stops being burned again.
    """
    from lcsas.db.queries import get_lost_volume_ids
    from lcsas.db.volume_copies import (
        disc_status_word,
        get_copy_at_location,
        reinstate_copy,
    )

    label, location = args.volume_label, args.location
    disc = get_copy_at_location(conn, volume_id, location)
    if (disc is not None and disc.status != "ACTIVE"
            and not getattr(args, "yes", False)):
        was = disc_status_word(conn, volume_id, location, disc.status)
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
        was, revived = reinstate_copy(conn, volume_id, location)
    except ValueError as exc:
        logger.error("%s. Nothing was recorded.", exc)
        return 1
    logger.info(f"Recorded the disc of {label} at {location} as in service "
                f"again (it was {was}).")
    # A lost volume coming back is announced by disc_back_in_service.
    del revived
    logger.info(f"Read it back with: lcsas verify {label} --disc --location "
                f"{location}")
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
    from lcsas.db.queries import get_lost_volume_packs
    from lcsas.db.repos import REPO_STATUS_RETIRED, list_repos

    left = get_lost_volume_packs(conn, volume_id)
    for repo in list_repos(conn):
        if repo.status != REPO_STATUS_RETIRED:
            continue
        k = sum(1 for p in left.mirror_only if p.repo_id == repo.repo_id)
        if k:
            logger.warning(
                "WARNING: %d pack(s) of retired repository '%s' are now on "
                "no disc in service. %s", k, repo.name,
                retired_mirror_line(config, repo),
            )
