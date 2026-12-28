"""``lcsas scan``."""

from __future__ import annotations

import argparse
from typing import TYPE_CHECKING, Any

from lcsas.cli.common import (
    _load_config_opt,
    _log_no_config,
    _open_catalog,
    _validate_config_or_exit,
)
from lcsas.config.restage import next_stage_command
from lcsas.log import get_logger

if TYPE_CHECKING:
    from lcsas.config.table_join import TableJoin

logger = get_logger()

#: #1089 (owner 2026-12-08): a scan that could not see the whole mirror,
#: or that refused to record a mass prune, exits 75 (EX_TEMPFAIL, "try
#: again"), as a catalog lock wait that timed out does.
EXIT_SCAN_RETRY = 75


def cmd_scan(args: argparse.Namespace) -> int:
    """Scan mirrors for new packs and register them in the catalog."""
    import json as _json

    from lcsas.config.table_join import Reads, TableJoin
    from lcsas.db.packs import list_packs
    from lcsas.db.queries import get_archive_status_summary
    from lcsas.db.repos import refresh_mirror_path
    from lcsas.packs.delta import DeltaAnalyzer
    from lcsas.packs.recreated_mirror import recreated_mirror_text
    from lcsas.packs.scanner import scan_mirror_packs

    config = _load_config_opt(args)
    if config is None:
        _log_no_config("scan")
        return 1
    if not _validate_config_or_exit(config, skip_staging=True):
        return 1
    with _open_catalog(args, config) as conn:
        # Config key → catalog repo_id, filled as each repository resolves.
        repos_db: dict[str, str] = {}
        repo_filter = set(args.repo) if args.repo else None
        total_new = 0
        total_scanned = 0
        repos_scanned = 0
        repos_unregistered: list[str] = []
        # #958: tables that may be a catalog repository rebuilt from
        # discs (no mirror path): renamed, never 'repo add'ed.
        repos_rename: list[str] = []
        snapshot_failures: list[str] = []
        repos_damaged: list[str] = []
        # #1089: a scan that could not see the whole mirror, or a prune
        # sync it refused, exits 75 ("try again"): the cron job after a
        # backup is what should notice a half-mounted mirror.
        repos_incomplete: list[str] = []
        repos_prune_refused: list[str] = []
        put_back: list[str] = []  # #1218: "NAME (snapshot ID of DATE)"
        # #1299: tables whose mirror was made again as another repository.
        repos_recreated: list[str] = []

        # An unknown --repo name is a typo, not a skip: scanning the rest and
        # exiting 0 hid it (#516).
        if repo_filter:
            unknown = repo_filter - set(config.repositories.keys())
            if unknown:
                for name in sorted(unknown):
                    logger.error(f"repository '{name}' not found in config.")
                logger.error(
                    "Configured repositories: "
                    f"{', '.join(sorted(config.repositories)) or '(none)'}"
                )
                return 1

        # Table name → catalog repository, by the config join: mirror
        # path, then name (#687), then key file (#982).  Every table is
        # placed before any pack is registered, so a table refused for a
        # clash with another one changes nothing.
        join = TableJoin.of(conn, config, reads=Reads.KEY_FILES)
        repos_refused: list[str] = []
        # #1184: a table never registered with 'repo add' named after
        # --repo is refused before anything is scanned: scanning nothing
        # and exiting 0 hid it, as a typo did (#516).
        if repo_filter:
            unplaced = [t for t in join.unplaced_tables() if t in repo_filter]
            if unplaced:
                rebuilt = _rebuilt_rows(join)
                for table in unplaced:
                    mirror = config.repositories[table].mirror_path
                    logger.error("%s", _rename_sentence(
                        table, rebuilt, _otherwise_add(table, mirror))
                        if rebuilt else join.unplaced_sentence(table))
                logger.error("Nothing was scanned.")
                return 1

        for repo_name, repo_cfg in config.repositories.items():
            if repo_filter and repo_name not in repo_filter:
                continue

            if repo_name in join.refused:
                logger.error("%s", join.refused[repo_name])
                repos_refused.append(repo_name)
                continue
            db_repo = join.repository(repo_name)
            if db_repo is not None and join.evidence(repo_name) == "key file":
                # #982: the catalog keeps its name; the table name is
                # this computer's name for it.
                logger.info(
                    "  [repos.%s] is the catalog repository '%s': its "
                    "mirror holds the key file %s that the catalog "
                    "recorded for it.",
                    repo_name, db_repo.name,
                    db_repo.encryption_key_id[:12],
                )
            db_repo_id = db_repo.repo_id if db_repo is not None else None
            if db_repo_id is None:
                # #958: a catalog rebuilt from discs has no mirror paths,
                # so a table name that differs from the catalog name finds
                # nothing by path or name, and nothing by key id either
                # here.  'repo add' would register the set twice.
                rebuilt = _rebuilt_rows(join)
                if rebuilt:
                    logger.warning("%s", _rename_sentence(
                        repo_name, rebuilt, " Skipping."))
                    repos_rename.append(repo_name)
                else:
                    logger.warning(
                        f"repository '{repo_name}' not registered in the "
                        f"catalog (run 'repo add' first), skipping."
                    )
                repos_unregistered.append(repo_name)
                continue
            mirror_path = repo_cfg.mirror_path
            # #1299: before anything is recorded: a new repository made at
            # the path of a lost mirror is not this one.
            from lcsas.config.settings import collections_listing

            recreated = (None if db_repo is None else recreated_mirror_text(
                conn, db_repo, mirror_path, repo_name,
                join.ref(db_repo.repo_id),
                collections_listing(config, repo_name)))
            if recreated is not None:
                logger.error("%s", recreated)
                repos_recreated.append(repo_name)
                continue
            repos_db[repo_name] = db_repo_id

            # #958: the config owns the mirror's path; the catalog keeps
            # the last one scan saw, for the commands with no config.
            if db_repo is not None and refresh_mirror_path(
                    conn, db_repo, mirror_path):
                logger.info(
                    "  %s: the mirror is at %s (from the config); the "
                    "catalog had %s. Catalog updated.",
                    repo_name, mirror_path,
                    db_repo.mirror_path or "no path (rebuilt from discs)",
                )
            scan_result = scan_mirror_packs(mirror_path)
            packs_on_disk = scan_result.packs
            total_scanned += len(packs_on_disk)
            repos_scanned += 1

            analyzer = DeltaAnalyzer(conn, packs_on_disk, db_repo_id,
                                     mirror_path / "data")
            new_packs = analyzer.register_new_packs()
            # #667: a pack an earlier scan marked pruned but this scan found
            # is in the mirror: back to the active pool.  Like registration,
            # this is additive and safe on an incomplete scan.
            unpruned = analyzer.unprune_found()

            total_new += len(new_packs)

            # Prune sync: detect packs removed by rustic prune (BURN-09:
            # only on a complete scan, and never en masse unconfirmed —
            # registration above is additive and always safe).
            prune_sync = not getattr(args, "no_prune_sync", False)
            # A retired set's mirror may be gone for good (#1051 exempts
            # it at stage too): its scan never asks to be run again.
            retired = db_repo is not None and db_repo.status == "retired"
            retry = repos_incomplete if not retired else []
            if scan_result.errors:
                retry.append(repo_name)
                logger.warning(
                    f"    Scan of {repo_name} was INCOMPLETE "
                    f"({len(scan_result.errors)} unreadable path(s))"
                    + (" — prune-sync skipped for this repository"
                       if prune_sync else "")
                    + ". Fix permissions/mount and re-scan."
                )
            elif not packs_on_disk and list_packs(
                    conn, repo_id=db_repo_id, include_pruned=False):
                # Nothing in the mirror, while the catalog knows packs of
                # it: the mirror is not mounted, or the path is wrong.
                # detect_pruned skips it (and says so); the exit code
                # says so too (#1089).
                retry.append(repo_name)
            if prune_sync and not scan_result.errors:
                pruned = analyzer.detect_pruned()
                if pruned:
                    # #947: a pack the index still lists is damage.
                    live = _live_packs(repo_name, repo_cfg)
                    pruned, damaged = DeltaAnalyzer.split_gone(
                        pruned, live)
                    if damaged:
                        from lcsas.packs.mirror_damage import (
                            damage_message,
                            discs_holding,
                        )
                        logger.error("%s", damage_message(
                            repo_name, discs_holding(
                                conn, [p.sha256 for p in damaged])))
                        repos_damaged.append(repo_name)
                if pruned:
                    from lcsas.db.packs import bulk_mark_pruned
                    active_total = len(list_packs(
                        conn, repo_id=db_repo_id, include_pruned=False,
                    ))
                    if (len(pruned) > max(10, 0.2 * active_total)
                            and not getattr(args, "yes_prune", False)):
                        if not retired:
                            repos_prune_refused.append(repo_name)
                        logger.warning(
                            f"    Refusing to mark {len(pruned)}/{active_total} "
                            f"packs of {repo_name} pruned in one scan — this "
                            f"usually means the mirror is partially "
                            f"unavailable. Re-run with --yes-prune to confirm "
                            f"rustic really pruned them."
                        )
                    else:
                        pruned_ids = [p.pack_id for p in pruned]
                        pruned_bytes = sum(p.size_bytes for p in pruned)
                        marked = bulk_mark_pruned(conn, pruned_ids)
                        logger.info(
                            f"    Pruned packs:   {marked} "
                            f"({pruned_bytes:,} bytes)"
                        )

            # Counted after un-prune and prune-sync, so the number is the
            # one `lcsas stage` will see (#696 item 9).
            unarchived = analyzer.get_unarchived()
            unarchived_bytes = analyzer.get_total_unarchived_bytes()

            logger.info(f"  {repo_name}:")
            logger.info(f"    Packs on disk:  {len(packs_on_disk)}")
            logger.info(f"    Newly registered: {len(new_packs)}")
            if unpruned:
                logger.info(
                    f"    Un-pruned:      {len(unpruned)} (found in the "
                    f"mirror again)"
                )
            logger.info(f"    Unarchived:     {len(unarchived)} ({unarchived_bytes:,} bytes)")

        # Persist snapshots (unless --no-snapshots)
        if not getattr(args, "no_snapshots", False):
            from lcsas.db.models import Snapshot
            from lcsas.db.repos import REPO_STATUS_RETIRED, get_repo
            from lcsas.db.snapshots import (
                bulk_upsert_snapshots,
                delete_blank_snapshots,
                newest_snapshot_gone,
                sync_forgotten_snapshots,
            )
            from lcsas.exceptions import BinaryError
            from lcsas.rustic.wrapper import SubprocessRusticRunner
            from lcsas.utils.subprocess import check_binary_version

            try:
                check_binary_version("rustic", min_version=(0, 9, 0))
            except BinaryError as exc:
                logger.error("%s", exc)
                return 1

            runner = SubprocessRusticRunner(tmpdir=config.staging_path)
            total_snaps = 0
            junk = delete_blank_snapshots(conn)
            if junk:
                logger.info(
                    f"  Removed {junk} snapshot row(s) with an empty id left "
                    "by an earlier scan (#536)."
                )

            for repo_name, repo_cfg in config.repositories.items():
                if repo_filter and repo_name not in repo_filter:
                    continue
                if repo_name in join.refused:
                    continue  # refused above, with its reason
                if repo_cfg.password_file is None:
                    logger.debug(
                        f"  {repo_name}: no password_file configured, "
                        f"skipping snapshot listing"
                    )
                    continue

                if repo_name in repos_recreated:
                    continue  # refused above, with its reason
                repo_id = repos_db.get(repo_name)
                if repo_id is None:
                    logger.warning(
                        f"  {repo_name}: not registered in the catalog, skipping snapshots"
                    )
                    continue

                try:
                    snap_infos = runner.snapshots(
                        repo_path=repo_cfg.mirror_path,
                        password_file=repo_cfg.password_file,
                    )
                except Exception as exc:
                    logger.warning(
                        f"  {repo_name}: snapshot listing failed: {exc}"
                    )
                    snapshot_failures.append(repo_name)
                    continue
                db_snaps = [
                    Snapshot(
                        snapshot_id=si.snapshot_id,
                        repo_id=repo_id,
                        hostname=si.hostname,
                        timestamp=si.timestamp,
                        paths=_json.dumps(si.paths),
                        tags=_json.dumps(si.tags),
                        description="",
                    )
                    for si in snap_infos
                ]
                count = bulk_upsert_snapshots(conn, db_snaps)
                total_snaps += count

                # #824: rows of snapshots rustic no longer lists (rustic
                # forget).  Only after a listing that succeeded; an empty
                # listing against rows in the catalog is more likely a
                # wrong or half-mounted mirror than a forget of everything.
                listed = {si.snapshot_id for si in snap_infos}
                if not listed:
                    (known,) = conn.execute(
                        "SELECT COUNT(*) FROM snapshots WHERE repo_id = ?",
                        (repo_id,),
                    ).fetchone()
                    if known:
                        logger.warning(
                            f"  {repo_name}: rustic listed no snapshots, but "
                            f"the catalog has {known}. Left them as they are; "
                            "check the mirror."
                        )
                        continue
                deleted, noted = sync_forgotten_snapshots(conn, repo_id, listed)
                if deleted:
                    logger.info(
                        f"  {repo_name}: removed {len(deleted)} snapshot "
                        "row(s) no longer in the mirror (on no disc)."
                    )
                if noted:
                    logger.info(
                        f"  {repo_name}: {len(noted)} snapshot(s) are no "
                        "longer in the mirror but a disc may hold them; "
                        "their catalog rows now say so."
                    )
                # #1218: rustic forget keeps the newest snapshot, so a
                # mirror without it was put back from an older copy: the
                # next disc would be the newest, with an older "latest"
                # than the disc before it.  Said at the end of each scan
                # until a newer backup is there.  A retired repository is
                # staged no more.
                gone = newest_snapshot_gone(conn, repo_id)
                if (gone is not None and get_repo(conn, repo_id).status
                        != REPO_STATUS_RETIRED):
                    put_back.append(
                        f"{repo_name} (snapshot {gone[0][:8]} of "
                        f"{gone[1][:10]})")

            if total_snaps:
                logger.info(f"  Snapshots persisted: {total_snaps}")

        from lcsas.db.connection import refresh_statistics
        refresh_statistics(conn)
        summary = get_archive_status_summary(conn)
        from lcsas.burn.next_step import stageable_pack_count
        to_stage = stageable_pack_count(conn)
        # #1009: a repository registered with 'repo add' and no table (or
        # no password_file) is skipped here, and stage refuses it.  A
        # --repo scan names config tables only, so it says nothing.
        # A new join: this scan recorded mirror paths.
        from lcsas.config.mirrors import missing_repo_tables
        paths_join = TableJoin.of(conn, config, reads=Reads.PATHS)
        gaps = [] if repo_filter else missing_repo_tables(paths_join)
        # #1314: with collections, each location that is behind: one can
        # lack packs the other holds, which "on no disc yet" never counts.
        from lcsas.cli.commands.status import locations_behind
        behind = locations_behind(conn, config, paths_join)
        # #1217: a backup into a retired repository: no stage takes it.
        # A --repo scan speaks of the repositories it scanned only.
        from lcsas.db.queries import retired_packs_on_no_disc
        retired_unburned = [
            u.sentence(paths_join.ref(u.repo_id))
            for u in retired_packs_on_no_disc(conn)
            if not repo_filter or u.repo_id in repos_db.values()]

    # #1184: a table no catalog repository is joined to is in no scan
    # and on no disc: said at the end, where it is read, with the command
    # to run, and the exit code says so too (no "Next: stage" line).
    # Each is one of repos_unregistered.  A --repo scan names no other
    # table (one it names was refused above), so it says nothing, as for
    # the gaps.
    # A table that may be a repository of a catalog rebuilt from discs
    # gets the rename of its warning above first (#958), and 'repo add'
    # only otherwise.
    unplaced = [] if repo_filter else [
        f"[repos.{t}] was not scanned, and no disc holds its backups. If "
        f"it is one of the catalog repositories named above, rename the "
        f"table to its catalog name and scan again."
        f"{_otherwise_add(t, config.repositories[t].mirror_path)}"
        if t in repos_rename else join.unplaced_sentence(t)
        for t in join.unplaced_tables()]

    # Count what was scanned, not what is configured (#516).
    skipped = ""
    if repos_unregistered:
        skipped = (f" ({len(repos_unregistered)} skipped, not registered: "
                   f"{', '.join(repos_unregistered)})")
    logger.info(f"\nTotal scanned: {total_scanned} packs across "
               f"{repos_scanned} repository(ies){skipped}")
    if snapshot_failures:
        # Pack registration succeeded, but the catalog's snapshots of
        # these repositories are stale: said at the end, where it is
        # read, and the exit code says so too (#968).
        logger.error(
            f"Snapshot listing failed for: {', '.join(snapshot_failures)} "
            "(packs were still registered; see the warnings above)."
        )
    logger.info(f"New packs registered: {total_new}")
    logger.info(f"Archive: {summary['total']} total, "
               f"{summary['archived']} archived, "
               f"{summary['staged']} staged, "
               f"{summary['unarchived']} unarchived")
    for sentence in unplaced:
        logger.error("%s", sentence)
    if put_back:
        logger.warning(
            "WARNING: the newest snapshot is no longer in the mirror of: %s. "
            "Was the mirror put back from an older copy? A disc staged now "
            "would be your newest disc with an older backup than one you may "
            "have. Run a backup, then 'lcsas scan' again, before you stage.",
            ", ".join(put_back),
        )
    for sentence in retired_unburned:
        logger.warning("WARNING: %s", sentence)
    if repos_damaged:
        # #947: scan found a problem the owner must act on.
        logger.error(
            "The mirror of %s is damaged (see above); its lost packs were "
            "NOT recorded as pruned.", ", ".join(repos_damaged),
        )
        return 1
    if repos_refused:
        # #982: a table that could be either of two repositories.
        logger.error(
            "Not scanned, which catalog repository it is was not clear "
            "(see above): %s.",
            ", ".join(f"[repos.{n}]" for n in repos_refused),
        )
        return 1
    if repos_recreated:
        logger.error(
            "Not scanned, the mirror holds another repository (see above): "
            "%s.", ", ".join(f"[repos.{n}]" for n in repos_recreated),
        )
        return 1
    if snapshot_failures:
        return 1
    # #1184: an unplaced table exits 1, but the closing lines below (the
    # 75 lines, or else the gap warnings) are said all the same: a gap on
    # a table's old name may be the fix.
    if repos_incomplete or repos_prune_refused:
        # #1089 (owner 2026-12-08): exit 75, EX_TEMPFAIL, and no "Next:
        # stage" line: what is staged now may lack what the mirror holds.
        if repos_incomplete:
            logger.error(
                "The scan of %s was incomplete: part of the mirror could "
                "not be read (see above). Mount the mirror (or fix its "
                "permissions) and scan again.", ", ".join(repos_incomplete),
            )
        if repos_prune_refused:
            logger.error(
                "Packs of %s are gone from the mirror and were NOT recorded "
                "as pruned (see above). If the mirror is only partly "
                "mounted, mount it and scan again; if rustic really pruned "
                "them, scan again with --yes-prune.",
                ", ".join(repos_prune_refused),
            )
        return 1 if unplaced else EXIT_SCAN_RETRY
    for gap in gaps:
        logger.warning(
            "WARNING: %s, so %s. %s\nThen run 'lcsas scan' again: "
            "'lcsas stage' refuses to stage until then.",
            gap.what(),
            f"repository '{gap.name}' was not scanned" if gap.table is None
            else "its snapshots were not listed",
            gap.fix(),
        )
    if gaps or unplaced:
        return 1 if unplaced else 0
    if put_back:
        return 0  # no "Next: stage" line: a backup comes first
    # #1314: one line for each location that is behind; they cover the
    # packs on no disc yet (each collection that lists their repository
    # lacks them).
    for late in behind:
        logger.info("Next: %s", late.text)
    if to_stage and not behind:
        # #1009: the next step.
        logger.info(
            f"Next: stage the {to_stage} pack(s) that are on no disc yet "
            f"with '{next_stage_command()}', then burn."
        )
    return 0


def _rebuilt_rows(join: TableJoin) -> list[str]:
    """The catalog names of the active repositories with no mirror path
    that no table is joined to (a catalog rebuilt from discs, #958).  A
    retired one is none: disc catalogs blank every mirror path, and a
    table named after a retired repository is refused (#1160 decision
    13), so renaming a table to it is no way out."""
    from lcsas.db.repos import REPO_STATUS_RETIRED

    placed_ids = set(join.config_names())
    return [r.name for r in join.repositories
            if not r.mirror_path and r.repo_id not in placed_ids
            and r.status != REPO_STATUS_RETIRED]


def _otherwise_add(table: str, mirror: object) -> str:
    """The way out for a table that is none of the rebuilt repositories:
    a repository the catalog does not have yet."""
    return (f" Otherwise, if it is a repository the catalog does not have "
            f"yet, register it with 'lcsas repo add {table} {mirror}'.")


def _rename_sentence(table: str, rebuilt: list[str], end: str) -> str:
    """#958: a table name that differs from the catalog name finds
    nothing by path or name in a catalog rebuilt from discs, and nothing
    by key id either here.  'repo add' would register the set twice.
    *end* closes it (" Skipping.", or the way out for a new set)."""
    return (
        f"repository '{table}' is not in the catalog by that name, and the "
        f"catalog has no mirror path for "
        f"{', '.join(repr(n) for n in rebuilt)} (a catalog rebuilt from "
        f"discs), nor a key id that is in this mirror's keys/. If "
        f"[repos.{table}] is one of them, rename the [repos.{table}] table "
        f"to its catalog name and scan again; do not 'repo add' it.{end}"
    )


def _live_packs(repo_name: str, repo_cfg: Any) -> set[str] | None:
    """The pack IDs the mirror's index lists as live, or None (#947).

    None when the check cannot run (no password_file, or the index
    cannot be read): every gone pack then counts as pruned, as before,
    and the log says the check was skipped.
    """
    from lcsas.packs.mirror_damage import live_pack_ids

    password_file = repo_cfg.password_file
    if password_file is None or not password_file.is_file():
        logger.warning(
            f"    {repo_name}: no password_file, so packs gone from the "
            "mirror could not be checked against its index (damage or "
            "prune); they count as pruned."
        )
        return None
    try:
        return live_pack_ids(repo_cfg.mirror_path, password_file)
    except Exception as exc:  # noqa: BLE001 - any reader failure: skip the check
        logger.warning(
            f"    {repo_name}: could not read the mirror's index ({exc}), so "
            "packs gone from the mirror could not be checked for damage; "
            "they count as pruned."
        )
        return None
