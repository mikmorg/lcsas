"""``lcsas volume show`` and ``lcsas volume impact``."""

from __future__ import annotations

import argparse
import sqlite3
from typing import TYPE_CHECKING

from lcsas.cli.commands.copy import _print_lost_volume_packs
from lcsas.cli.common import _load_config_opt, _open_catalog
from lcsas.log import get_logger
from lcsas.utils.sizes import size_text

if TYPE_CHECKING:
    from lcsas.db.models import Pack

logger = get_logger()


def _print_snapshot_impact(
    conn: sqlite3.Connection,
    config: object | None,
    at_risk_by_repo: dict[str, set[str]],
    repo_names: dict[str, str],
) -> None:
    """List snapshots that reference at-risk packs (FMA-08 phase 2).

    Snapshot→pack mapping needs the live mirror and the repository
    password: the snapshot trees are walked with the Python reader, once
    per repository (``snapshot_packs``, the walk ``restore plan`` uses,
    #948); the catalog alone cannot provide it.  Every missing
    prerequisite degrades to a message — never an error — because the
    pack-level report already printed is complete catalog-only truth.
    """
    from lcsas.config.settings import LCSASConfig
    from lcsas.db.snapshots import list_snapshots
    from lcsas.packs.snapshot_coverage import SnapshotPacksError, snapshot_packs

    degrade = ("snapshot impact needs the live mirror — pack-level "
               "report above is catalog-only")

    if not isinstance(config, LCSASConfig):
        logger.warning("%s (pass --config).", degrade)
        return

    from lcsas.config.table_join import Reads, TableJoin

    # #997: each [repos.<name>] table joins its catalog repository as in
    # 'scan' (the config join: mirror path, then name, then key file,
    # #687/#982); the table name may differ from the catalog name.
    join = TableJoin.of(conn, config, reads=Reads.KEY_FILES)

    logger.info("")
    for repo_id in sorted(at_risk_by_repo, key=lambda r: repo_names.get(r, r)):
        at_risk_shas = at_risk_by_repo[repo_id]
        name = repo_names.get(repo_id, repo_id)
        repo_cfg = join.table(repo_id)
        if repo_cfg is None or repo_cfg.password_file is None:
            logger.warning(
                "repository %s: %s (repository or password_file missing from "
                "--config).", name, degrade,
            )
            continue
        if not repo_cfg.mirror_path.is_dir():
            logger.warning(
                "repository %s: %s (mirror not mounted at %s).",
                name, degrade, repo_cfg.mirror_path,
            )
            continue
        snaps = list_snapshots(conn, repo_id=repo_id)
        if not snaps:
            logger.warning(
                "repository %s: no snapshots registered in the catalog — run "
                "'lcsas scan' first.", name,
            )
            continue
        try:
            walked = {
                s.snapshot_id: s for s in snapshot_packs(
                    repo_cfg.mirror_path, repo_cfg.password_file)
            }
        except SnapshotPacksError as exc:
            logger.warning(
                "repository %s: cannot tell which snapshots are affected: %s",
                name, exc,
            )
            continue
        affected = []
        unchecked = 0
        for snap in snaps:
            found = walked.get(snap.snapshot_id)
            if found is None:
                unchecked += 1
                logger.warning(
                    "repository %s snapshot %s: not in the mirror — cannot tell "
                    "whether it is affected.", name, snap.snapshot_id,
                )
                continue
            if at_risk_shas & found.packs:
                affected.append(snap)
            elif found.unreadable:
                # Some of its trees could not be read: its pack list may
                # be short, so "not affected" is not known.
                unchecked += 1
                logger.warning(
                    "repository %s snapshot %s: %d of its trees or blobs cannot be "
                    "read in the mirror — cannot tell whether it is "
                    "affected.", name, snap.snapshot_id, len(found.unreadable),
                )
        if not affected:
            if unchecked:
                logger.warning(
                    "repository %s: no snapshot that could be checked references "
                    "an at-risk pack; %d could not be checked.",
                    name, unchecked,
                )
            else:
                logger.info(
                    "repository %s: no snapshot references an at-risk pack.", name
                )
            continue
        logger.warning(
            "repository %s: %d snapshot(s) would become unrestorable:",
            name, len(affected),
        )
        for snap in affected:
            logger.warning(
                "  %s  %s  paths=%s",
                snap.snapshot_id, snap.timestamp or "<no timestamp>",
                snap.paths,
            )
        if unchecked:
            logger.warning(
                "repository %s: %d more snapshot(s) could not be checked.",
                name, unchecked,
            )


def _when(value: str | None) -> str:
    """A catalog time to the minute, in UTC; as recorded when it cannot
    be read."""
    from lcsas.utils.timestamps import parse_utc

    when = parse_utc(value)
    return f"{when:%Y-%m-%d %H:%M}" if when is not None else str(value or "-")


def cmd_volume_show(args: argparse.Namespace) -> int:
    """What the catalog knows of one volume (#1222): what it is, each of
    its discs, and every event recorded about it, the newest first."""
    from lcsas.db.first_disc import staged_first_for
    from lcsas.db.meta_discs import META_LABEL
    from lcsas.db.queries import get_lost_volume_ids, volume_display_status
    from lcsas.db.sessions import sessions_of_volume
    from lcsas.db.volume_copies import disc_status_word, get_copies_for_volume
    from lcsas.db.volume_events import get_events_for_volume
    from lcsas.db.volumes import get_volume_by_label

    config = _load_config_opt(args)
    with _open_catalog(args, config, mode="read") as conn:
        vol = get_volume_by_label(conn, args.volume_label)
        if vol is None:
            if args.volume_label == META_LABEL:
                logger.error(
                    f"{META_LABEL} is the label of the META discs, which are "
                    f"not volumes: the catalog keeps no events of them. "
                    f"'lcsas location discs LOCATION' lists the ones kept at "
                    f"a location.")
            else:
                logger.error(f"Volume '{args.volume_label}' not found.")
            return 1

        shown = volume_display_status(vol, get_lost_volume_ids(conn))
        logger.info(f"Volume {vol.label}")
        logger.info(f"  status:      {shown}")
        logger.info(f"  media type:  {vol.media_type}")
        logger.info(
            f"  staged for:  {staged_first_for(conn, vol) or 'not recorded'}")
        for session in sessions_of_volume(conn, vol.volume_id):
            logger.info(f"  session:     {session.session_id} "
                        f"[{session.status}]")

        logger.info("")
        discs = get_copies_for_volume(conn, vol.volume_id, active_only=False)
        if not discs:
            logger.info("No disc of this volume is recorded.")
        else:
            logger.info("Discs:")
            logger.info(f"  {'DISC':>5}  {'STATUS':<11} {'LOCATION':<20} "
                        f"{'BURNED':<10}  {'LAST READ':<10}  MEDIA BATCH")
            for d in discs:
                logger.info(
                    f"  {d.number:>5}  {disc_status_word(conn, d):<11} "
                    f"{d.location:<20} {(d.burn_date or '')[:10]:<10}  "
                    f"{(d.last_verified_at or 'never')[:10]:<10}  "
                    f"{d.media_serial or '-'}"
                )

        logger.info("")
        events = get_events_for_volume(conn, vol.volume_id)
        if not events:
            logger.info("No event is recorded.")
            return 0
        logger.info("Events, the newest first (times in UTC):")
        for e in events:
            about = [f"disc {e.disc_id}"] if e.disc_id is not None else []
            if e.location:
                about.append(f"at {e.location}")
            where = f"  ({' '.join(about)})" if about else ""
            detail = " ".join(e.detail.split())
            logger.info(f"  {_when(e.event_date)}  {e.event_type}{where}"
                        f"{':  ' + detail if detail else ''}")
    return 0


def cmd_volume_impact(args: argparse.Namespace) -> int:
    """Blast radius for one volume: what is lost if ALL its discs fail?

    Pack-level (catalog-only) report always prints; ``--snapshots`` adds
    the snapshot-level view when the live mirror is available (FMA-08).
    """
    from datetime import UTC, datetime

    from lcsas.constants import STATUS_DEPRECATED
    from lcsas.db.queries import (
        get_at_risk_packs_for_volume,
        get_lost_volume_ids,
        volume_display_status,
    )
    from lcsas.db.repos import list_repos
    from lcsas.db.volume_copies import get_copies_for_volume
    from lcsas.db.volumes import get_volume_by_label

    config = _load_config_opt(args)
    with _open_catalog(args, config, mode="read") as conn:
        vol = get_volume_by_label(conn, args.volume_label)
        if vol is None:
            logger.error(f"Volume '{args.volume_label}' not found.")
            return 1

        copies = get_copies_for_volume(conn, vol.volume_id, active_only=False)
        at_risk = get_at_risk_packs_for_volume(conn, vol.volume_id)
        repo_names = {r.repo_id: r.name for r in list_repos(conn)}
        lost_ids = get_lost_volume_ids(conn)
        lost = vol.volume_id in lost_ids

        shown = volume_display_status(vol, lost_ids)
        logger.info(f"Volume {vol.label}  [{shown}]  {vol.media_type}")
        if lost:
            logger.warning(
                "  No disc of this volume is left in service: it is a lost "
                "volume (recorded as %s).", vol.status,
            )
        elif not copies:
            logger.info("  No disc of this volume is recorded in the catalog.")
        elif not any(c.status == "ACTIVE" for c in copies):
            logger.info("  No disc of this volume is left in service.")
        from lcsas.utils.timestamps import is_ahead, parse_utc

        now = datetime.now(UTC)
        for c in copies:
            # #730: an older or imported value may have no offset.
            when = parse_utc(c.last_verified_at)
            if when is not None and is_ahead(c.last_verified_at, now):
                age = (f"last verified on a date in the future "
                       f"({when.date().isoformat()}): a computer's clock was "
                       f"wrong")
            elif when is not None:
                days = (now - when).days
                age = (f"last verified {days} day(s) ago "
                       f"({when.date().isoformat()})")
            elif c.last_verified_at:
                age = f"last verified on an unreadable date ({c.last_verified_at})"
            else:
                age = "never verified"
            logger.info(f"  disc at {c.location:<20} [{c.status}]  {age}")

        logger.info("")
        if lost and vol.status == STATUS_DEPRECATED:
            # Already happened: no blast radius left to predict, only
            # what the volume left on no disc (Q33).
            _print_lost_volume_packs(conn, vol.label, vol.volume_id, limit=None)
            return 0
        if lost:
            logger.warning(
                "  The catalog still records it as %s, so its packs still "
                "count as on a disc and 'lcsas stage' will not burn them "
                "again. 'lcsas catalog reconcile' lists this drift.",
                vol.status,
            )
        # #968: a pruned pack is not "live", but losing its last disc
        # still loses it (disc destroy says DATA LOSS): count it apart.
        pruned_only = get_at_risk_packs_for_volume(
            conn, vol.volume_id, pruned=True,
        )
        live = conn.execute(
            "SELECT COUNT(*) FROM volume_packs vp JOIN packs p "
            "USING (pack_id) WHERE vp.volume_id = ? AND p.is_pruned = 0",
            (vol.volume_id,),
        ).fetchone()[0]
        if not at_risk:
            if live:
                logger.info(
                    "Blast radius: NONE — every %spack on this volume is "
                    "also on another live volume.",
                    "live " if pruned_only else "",
                )
            else:
                logger.info(
                    "Blast radius: no live pack — every pack on this "
                    "volume was pruned from the mirror."
                )
        if pruned_only:
            logger.warning(
                "%d pruned pack(s) (%s) on this volume are on no other "
                "volume in service. No snapshot in the mirror needs them, "
                "but an older snapshot kept only in older disc catalogs may: "
                "if every disc of %s fails, it can no longer be fully "
                "restored.",
                len(pruned_only),
                size_text(sum(p.size_bytes for p in pruned_only)), vol.label,
            )
        if not at_risk:
            return 0

        by_repo: dict[str, list[Pack]] = {}
        for p in at_risk:
            by_repo.setdefault(p.repo_id, []).append(p)
        total = sum(p.size_bytes for p in at_risk)
        logger.warning(
            "Blast radius: if every disc of %s fails, %d pack(s) "
            "(%s) become unrestorable:",
            vol.label, len(at_risk), size_text(total),
        )
        for repo_id in sorted(by_repo, key=lambda r: repo_names.get(r, r)):
            packs = by_repo[repo_id]
            logger.warning(
                "  repository %-15s %d pack(s) (%s)",
                repo_names.get(repo_id, repo_id), len(packs),
                size_text(sum(p.size_bytes for p in packs)),
            )

        if args.snapshots:
            _print_snapshot_impact(
                conn, config,
                {rid: {p.sha256 for p in packs}
                 for rid, packs in by_repo.items()},
                repo_names,
            )
    return 0
