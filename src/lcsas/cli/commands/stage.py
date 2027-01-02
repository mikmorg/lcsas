"""``lcsas stage``."""

from __future__ import annotations

import argparse
import sqlite3
from typing import TYPE_CHECKING, Any

from lcsas.cli.common import (
    _load_config_opt,
    _log_no_config,
    _open_catalog,
    _resolve_repo_names_to_ids,
    _typed_globals,
    _validate_config_or_exit,
    unknown_location_message,
)
from lcsas.config.restage import ANY_LOCATION, stage_command
from lcsas.exceptions import InputError, UsageError
from lcsas.log import get_logger
from lcsas.utils.sizes import size_text

if TYPE_CHECKING:
    from lcsas.config.settings import CollectionConfig, LCSASConfig
    from lcsas.config.table_join import TableJoin

logger = get_logger()


def _sync_mirrors_before_stage(
    conn: sqlite3.Connection,
    repo_ids: list[str] | None,
    *,
    dry_run: bool,
    config: LCSASConfig | None = None,
) -> bool:
    """Register unscanned mirror packs before staging (#656).

    Returns False (stage must stop) when a mirror could not be read
    completely: unscanned packs may hide behind the unreadable paths.
    """
    from lcsas.packs.stage_sync import sync_unscanned_packs

    sync = sync_unscanned_packs(conn, repo_ids, dry_run=dry_run,
                                config=config)
    if sync.incomplete:
        for name, errors in sync.incomplete.items():
            logger.error(
                "Could not read the whole mirror of repository '%s' "
                "(%d unreadable path(s), first: %s).",
                name, len(errors), errors[0],
            )
        logger.error(
            "Refusing to stage: the mirror may hold pack files that are not "
            "in the catalog. Fix the mount or permissions, run 'lcsas scan', "
            "then stage again."
        )
        return False
    for name, count in sync.unscanned.items():
        if dry_run:
            logger.info(
                "[DRY RUN] Repository '%s': %d pack file(s) in the mirror are "
                "not in the catalog yet. A real stage registers them first, "
                "as 'lcsas scan' does; this plan leaves them out.",
                name, count,
            )
        else:
            logger.info(
                "Repository '%s': registered %d pack file(s) from the mirror "
                "that were not in the catalog yet (as 'lcsas scan' does).",
                name, count,
            )
    for name, count in sync.missing_from_mirror.items():
        logger.warning(
            "Repository '%s': %d pack(s) in the catalog are no longer in the "
            "mirror. Run 'lcsas scan' to record prunes.", name, count,
        )
    return True


def named_collection(config: LCSASConfig, name: str) -> CollectionConfig:
    """The ``[collections.<name>]`` table *name*; raises InputError when
    there is none."""
    collection = config.collections.get(name)
    if collection is None:
        known = ", ".join(sorted(config.collections)) or "none"
        raise InputError(
            f"Unknown collection '{name}': the config has no "
            f"[collections.{name}] table (its collections: {known})."
        )
    return collection


def _stage_collection_and_fill(
    args: argparse.Namespace, config: LCSASConfig,
) -> tuple[CollectionConfig | None, float]:
    """The ``--collection`` table and the minimum fill in effect (#701).

    ``--min-fill`` overrides the collection's ``min_fill_pct``.  Raises
    ValueError for an unknown collection, a flag the collection already
    sets, a collection repository without a readable password file, or a
    minimum fill outside 0-100.
    """
    from lcsas.config.settings import collection_password_errors

    collection = None
    name = getattr(args, "collection", None)
    if name:
        clash = [
            flag for flag, given in (
                ("--repo", getattr(args, "repo", None) is not None),
                ("--for-location", bool(getattr(args, "for_location", None))),
                ("--media-type", bool(getattr(args, "media", None))),
            ) if given
        ]
        if clash:
            raise UsageError(
                f"--collection {name} sets the repositories, the location "
                f"and the media type; do not also pass {', '.join(clash)}."
            )
        collection = named_collection(config, name)
        problems = collection_password_errors(config, [name])
        if problems:
            raise InputError("; ".join(problems))
    min_fill = getattr(args, "min_fill", None)
    if min_fill is None:
        return collection, collection.min_fill_pct if collection else 0.0
    if not 0 <= min_fill <= 100:
        raise UsageError(f"--min-fill must be between 0 and 100, not {min_fill:g}")
    return collection, float(min_fill)


def _stage_max_volumes(
    args: argparse.Namespace, collection: CollectionConfig | None,
) -> int | None:
    """The ``--max-volumes`` in effect (#965): the flag, else the
    collection's ``max_volumes``, else None (the whole plan).  Raises
    ValueError below 1."""
    max_volumes = getattr(args, "max_volumes", None)
    if max_volumes is None:
        return collection.max_volumes if collection else None
    if max_volumes < 1:
        raise UsageError(f"--max-volumes must be 1 or more, not {max_volumes}")
    return int(max_volumes)


def _stage_fill(
    args: argparse.Namespace, config: LCSASConfig,
    collection: CollectionConfig | None,
) -> bool:
    """Whether the last volume is filled with extra copies (#1322):
    ``--fill``/``--no-fill``, else the collection's ``fill_last_volume``,
    else that of ``[defaults]``."""
    typed: bool | None = getattr(args, "fill", None)
    if typed is not None:
        return typed
    if collection is not None and collection.fill_last_volume is not None:
        return collection.fill_last_volume
    return config.fill_last_volume


def _stage_again_command(
    args: argparse.Namespace, collection: CollectionConfig | None,
) -> str:
    """The command that runs this stage again (#1312), for the messages
    that name it: a last volume left out for its fill, the next round
    of ``--max-volumes``.  The collection, or the flags that choose the
    packs and the media type, and the ``--min-fill``,
    ``--max-volumes`` and ``--fill``/``--no-fill`` typed; never
    ``--partial`` or ``--dry-run``."""
    words = ["lcsas stage"]
    if collection is not None:
        words.append(f"--collection {collection.name}")
    else:
        if getattr(args, "for_location", None):
            words.append(f"--for-location {args.for_location}")
        if getattr(args, "repo", None):
            words.append("--repo " + " ".join(args.repo))
        if getattr(args, "media", None):
            words.append(f"--media-type {args.media}")
    min_fill = getattr(args, "min_fill", None)
    if min_fill is not None:
        words.append(f"--min-fill {min_fill:g}")
    max_volumes = getattr(args, "max_volumes", None)
    if max_volumes is not None:
        words.append(f"--max-volumes {max_volumes}")
    fill = getattr(args, "fill", None)
    if fill is not None:
        words.append("--fill" if fill else "--no-fill")
    return " ".join(words)


def _collection_catalog_check(
    conn: sqlite3.Connection,
    config: LCSASConfig,
    collection: CollectionConfig,
    join: TableJoin | None = None,
) -> tuple[list[str], list[str]]:
    """Catalog repo_ids of *collection*'s repositories, and its problems (#701).

    *join* is the config join at ``Reads.PATHS`` when the caller has one
    (``config check`` checks every collection on one); else it is made.

    Every repository must be registered and active and the location must
    be registered.  Unlike ``--repo``, a name that does not resolve is an
    error, not a warning: staging four of five repositories would leave
    one silently off the collection's discs.
    """
    from lcsas.config.table_join import Reads, TableJoin
    from lcsas.db.locations import UnknownLocationError, resolve_location

    where = f"collection '{collection.name}'"
    problems: list[str] = []
    try:
        resolve_location(conn, collection.location)
    except UnknownLocationError as exc:
        problems.append(
            f"{where}: {unknown_location_message(exc)} Add it with 'lcsas "
            f"location add {collection.location}'."
        )
    repo_ids: list[str] = []
    # The join stage stages by (Reads.PATHS): a table at a symlink of
    # the mirror path 'repo add' recorded, under another name, is that
    # repository, not "not registered" (#1184 review).
    if join is None:
        join = TableJoin.of(conn, config, reads=Reads.PATHS)
    for name in collection.repos:
        try:
            repo = join.find(name)
        except ValueError as exc:
            problems.append(f"{where}: repository '{name}': {exc}")
            continue
        if repo is None:
            problems.append(
                f"{where}: repository '{name}' is not registered in the catalog. "
                f"Add it with 'lcsas repo add {name} <mirror_path>'."
            )
        elif repo.status != "active":
            problems.append(
                f"{where}: repository '{name}' is {repo.status} in the catalog; "
                f"take it out of the collection or 'lcsas repo activate "
                f"{name}'."
            )
        else:
            repo_ids.append(repo.repo_id)
    return repo_ids, problems


def _for_location_check(conn: sqlite3.Connection, location: str) -> str | None:
    """The error for a ``--for-location`` that is not registered, or None.

    Worded like :func:`_collection_catalog_check`, plus the registered
    locations: a typo must not stage discs for a place that does not
    exist.
    """
    from lcsas.db.locations import (
        UnknownLocationError,
        list_locations,
        resolve_location,
    )

    try:
        resolve_location(conn, location)
    except UnknownLocationError as exc:
        known = [loc.name for loc in list_locations(conn)]
        return (
            f"--for-location: {unknown_location_message(exc, known)} Add it "
            f"with 'lcsas location add {location}'."
        )
    return None


def _warn_no_collection(
    config: LCSASConfig, for_location: str | None,
    repos: list[str] | None = None,
) -> None:
    """#1299: a stage without ``--collection`` while the config has
    collections leaves out what the collection sets; say so, with the
    command that applies it.  A location no collection keeps discs at
    says nothing, nor (#1302) does a stage of *repos* (``--repo``) that
    none of that location's collections lists: theirs never takes them."""
    where = for_location or config.default_location
    owned = sorted(c.name for c in config.collections.values()
                   if c.location == where)
    if not config.collections or (for_location is not None and not owned):
        return
    if (for_location is not None and repos
            and all(word in config.repositories for word in repos)
            and not any(set(repos) & set(config.collections[name].repos)
                        for name in owned)):
        return
    logger.warning(
        "WARNING: this stage uses no collection, so the media type, the "
        "repositories and the minimum fill of [collections.%s] do not "
        "apply. To use them, run: %s",
        "], [collections.".join(owned or sorted(config.collections)),
        stage_command(where if owned else ANY_LOCATION),
    )


def cmd_stage(args: argparse.Namespace) -> int:
    """Stage ISOs for deferred burning."""
    from lcsas.burn.orchestrator import BurnOrchestrator
    from lcsas.config.media import MediaType
    from lcsas.config.settings import allow_unverified_formats
    from lcsas.ecc.dvdisaster import SubprocessDVDisasterRunner
    from lcsas.iso.xorriso import SubprocessXorrisoRunner

    config = _load_config_opt(args)
    if config is None:
        _log_no_config("stage")
        return 1
    config = allow_unverified_formats(
        config, getattr(args, "allow_unverified_repo_format", False))
    if not _validate_config_or_exit(config):
        return 1
    try:
        collection, min_fill = _stage_collection_and_fill(args, config)
        max_volumes = _stage_max_volumes(args, collection)
    except UsageError as e:
        logger.error("%s", e)
        return 2
    except ValueError as e:
        logger.error("%s", e)
        return 1

    # No signal handler here: Ctrl-C raises KeyboardInterrupt, which
    # stage() already catches to delete a half-built volume (#699).
    with _open_catalog(args, config, reads_mirrors=not args.clean) as conn:
        dry_run = getattr(args, "dry_run", False)
        if args.clean:
            from lcsas.burn.clean import SessionCleaner
            from lcsas.db.sessions import resolve_session_id

            session_ref = args.session or "latest"
            try:
                # #968: name the session cleaned, not "latest".
                session_id = resolve_session_id(conn, session_ref)
                # #1085: --dry-run shows what would be deleted.  #1208:
                # never an abort; 'session abort' asks first.
                SessionCleaner(conn).clean_session(session_id, dry_run=dry_run)
            except ValueError as e:
                logger.error("%s", e)
                return 1
            if not dry_run:
                logger.info(f"Cleaned session: {session_id}")
            return 0
        orch = BurnOrchestrator(
            config, conn,
            SubprocessXorrisoRunner(tmpdir=config.staging_path),
            SubprocessDVDisasterRunner(tmpdir=config.staging_path),
            allow_escrow_drift=getattr(args, "allow_escrow_drift", False),
            allow_low_redundancy=getattr(
                args, "allow_low_redundancy", False,
            ),
            allow_no_password_hint=getattr(
                args, "allow_no_password_hint", False,
            ),
        )

        # #1085: --session only means something with --clean.
        if args.session is not None:
            logger.warning(
                "--session is ignored without --clean (it names the "
                "session that --clean removes).",
            )

        # #1009, #960: no disc with a placeholder on it, nor without a
        # password hint unless the owner says so.
        from lcsas.config.owner_text import PrintedOn, require_owner_text
        require_owner_text(
            config, PrintedOn.DATA_DISC,
            allow_no_password_hint=getattr(
                args, "allow_no_password_hint", False),
        )

        media_type = None
        media_types = None
        if args.media:
            try:
                media_type = MediaType[args.media]
            except KeyError:
                valid = ", ".join(m.name for m in MediaType)
                logger.error(f"Unknown media type '{args.media}'. "
                             f"Valid types: {valid}")
                return 2
            if config.metadata_reserve_bytes >= media_type.usable_bytes:
                logger.error(
                    f"--media-type {media_type.name}: metadata_reserve_mb "
                    f"({config.metadata_reserve_bytes / 1_048_576:g}) leaves "
                    f"no space on it for backups "
                    f"({media_type.usable_bytes:,} bytes). Nothing was "
                    f"staged.")
                return 1

        for_location = args.for_location
        repo_ids: list[str] | None
        if collection is not None:
            # #701: the collection sets the location, the media type
            # and the repositories; each must exist in the catalog.
            repo_ids, problems = _collection_catalog_check(
                conn, config, collection,
            )
            if problems:
                for problem in problems:
                    logger.error("%s", problem)
                return 1
            for_location = collection.location
            # #1312: a list of disc types: the volumes are planned on
            # the largest, the last one on the smallest that holds it.
            if collection.media_types:
                media_types = list(collection.media_types)
            else:
                media_type = collection.media_type
        else:
            if for_location is not None:
                location_problem = _for_location_check(conn, for_location)
                if location_problem is not None:
                    logger.error("%s", location_problem)
                    return 1
            _warn_no_collection(config, for_location, args.repo)
            try:
                repo_ids = _resolve_repo_names_to_ids(
                    conn, args.repo, config,
                )
            except ValueError as e:
                logger.error(str(e))
                return 1

        # #1184: a table never registered with 'repo add' is on no disc.
        # Said last, with the command to run, and the registered sets are
        # staged all the same (a collection that names it was refused
        # above).  The join stage itself makes (Reads.PATHS), so a table
        # at a symlink of a registered mirror is not named.  A --repo
        # stage names only its tables, as a --repo scan does.
        unregistered: list[str] = []
        if not getattr(args, "repo", None):
            from lcsas.config.table_join import Reads, TableJoin
            join = TableJoin.of(conn, config, reads=Reads.PATHS)
            unregistered = [join.unplaced_sentence(t)
                            for t in join.unplaced_tables()]

        try:
            sessions_before = _session_ids(conn)
            from lcsas.burn.orchestrator import (
                NothingToStageError,
                StagedForUnknownError,
            )
            from lcsas.db.password_state import SplitDriftError
            try:
                # #1180: a catalog older than discs burned from it stops the
                # stage before the scan; stage() checks again for the API.
                orch.refuse_catalog_behind_receipts()
                # Q6 (rc14): an active repository's unreadable mirror stops
                # the stage before the catalog is touched; stage() checks
                # again for the API (consolidate --execute).
                orch.check_active_mirrors()
                # #656: a disc carries each mirror's snapshots as they are
                # now, so the catalog must know every pack file in the
                # mirrors first.
                if not _sync_mirrors_before_stage(
                    conn, repo_ids, dry_run=getattr(args, "dry_run", False),
                    config=config,
                ):
                    return 1
                result = orch.stage(
                    media_type=media_type,
                    for_location=for_location,
                    repo_ids=repo_ids,
                    dry_run=getattr(args, "dry_run", False),
                    min_fill_pct=min_fill,
                    partial=getattr(args, "partial", False),
                    max_volumes=max_volumes,
                    media_types=media_types,
                    again=_stage_again_command(args, collection),
                    collection=collection.name if collection else None,
                    fill_last_volume=_stage_fill(args, config, collection),
                )
            except KeyboardInterrupt:
                # #968: stage() names the volumes it kept; with none kept,
                # and before the session existed, nothing said so.
                after = _session_ids(conn)
                if after is not None and sessions_before is not None \
                        and after <= sessions_before:
                    logger.error("Interrupted: nothing was staged.")
                raise
            except SplitDriftError as e:
                logger.error("%s", e)
                logger.error(
                    "Refusing to stage. Pass --allow-split-drift to override "
                    "(discs may print wrong share instructions)."
                )
                return 1
            except NothingToStageError as e:
                # #1221: nothing new is no failure, whatever a cron job
                # reads.  Packs that wait on volumes staged earlier are:
                # the location lacks them, and the owner has a step to do.
                if not e.up_to_date:
                    raise
                logger.info("%s", e)
                return 0
            except StagedForUnknownError as e:
                # #1204: the commands it names read the archive typed.
                from lcsas.burn.next_step import staged_for_unknown_stage_text

                logger.error("%s", staged_for_unknown_stage_text(
                    conn, e.sessions, e.location, _typed_globals(args)))
                return 1

            if getattr(args, "dry_run", False):
                return 0
            if result.session_id == "":
                # #701: the only volume was below the minimum fill; stage()
                # said so.  Not an error: the packs wait for more data.
                return 0

            logger.info(f"Session: {result.session_id}")
            logger.info(f"Staged {len(result.manifests)} volume(s):")
            # #1312: each volume's own media type: the last may be on a
            # smaller one, and the burn needs that blank.
            for m in result.manifests:
                iso_size = m.iso_path.stat().st_size if m.iso_path and m.iso_path.exists() else 0
                extra = len(m.extra_copies)
                logger.info(
                    "  %s  (%s, %d packs%s) on %s",
                    m.iso_path, size_text(iso_size),
                    len(m.selected_packs) - extra,
                    (f" + {extra} extra cop{'y' if extra == 1 else 'ies'}"
                     if extra else ""),
                    m.media_type.name,
                )
            if result.extra_copies is not None:
                logger.info(
                    "Extra copies on %s: %s '--no-fill' stages without them.",
                    result.manifests[-1].volume_label,
                    result.extra_copies.describe())
            logger.info(f"Manifest: {result.staging_dir / 'session.json'}")
            logger.info(
                "To burn on another computer with 'lcsas burn-iso', copy "
                "each ISO with the .iso.staged file beside it: it holds the "
                "ISO's hash and location."
            )
            _report_snapshot_coverage(result)
            # #1009: the next step, as the full command.
            from lcsas.burn.next_step import burn_command
            logger.info(
                "Next: burn the discs with: %s",
                burn_command(result.session_id,
                             for_location or config.default_location),
            )
        finally:
            # Last, where it is read, whatever the stage did: a
            # refusal does not swallow it.
            _warn_unregistered(unregistered)
    return 0


def _warn_unregistered(sentences: list[str]) -> None:
    """#1184: one WARNING line for each table never registered with 'repo
    add', at the end of the stage's output, where it is read."""
    for sentence in sentences:
        logger.warning("WARNING: %s", sentence)


def _session_ids(conn: Any) -> set[str] | None:
    """Every burn session id in the catalog, or None when it cannot be
    read (only used to word an interrupt, #968)."""
    import sqlite3

    try:
        return {str(r[0]) for r in conn.execute(
            "SELECT session_id FROM burn_sessions")}
    except sqlite3.Error:
        return None


def _report_snapshot_coverage(result: Any) -> None:
    """#657: say which snapshots these discs do NOT carry, and why.

    A snapshot goes on a disc only when every pack it needs is on a
    burned disc or on this session's discs.  The rest wait for a later
    disc; until then the newest snapshot on the discs is older than the
    newest backup.  A stage that would leave a snapshot off for good,
    because its packs wait on another session's volumes, is refused
    before this point (#946); what is left here are packs this stage did
    not take (``--min-fill``, ``--max-volumes``, ``--repo``), which a
    later ``lcsas stage`` stages, and packs of a retired repository,
    which none does (#1217).
    """
    left_out_at = getattr(result, "snapshots_left_out_at", {})
    retired: frozenset[str] = getattr(
        result, "snapshots_left_out_retired", frozenset())
    for repo_name, snaps in sorted(result.snapshots_left_out.items()):
        at = left_out_at.get(repo_name)
        if at is not None:
            # #1292: only the discs at the stage's location counted.
            _report_left_out_at(repo_name, snaps, at)
            continue
        logger.warning(
            "Repository '%s': %d snapshot(s) are NOT on these discs, "
            "because some of their packs are not on any disc yet:",
            repo_name, len(snaps),
        )
        for snap in snaps:
            logger.warning(
                "  %s  %s  (%d pack(s) not on a disc)",
                snap.snapshot_id[:8], snap.time, snap.missing_packs,
            )
        if repo_name in retired:
            logger.warning(
                "  '%s' is retired: no stage takes its packs, so no later "
                "disc carries these snapshots either. To burn them, run "
                "'lcsas repo activate %s', stage and burn, then run 'lcsas "
                "repo retire %s' again.", repo_name, repo_name, repo_name,
            )
            continue
        logger.warning(
            "  Their packs are not staged yet (held back by --min-fill or "
            "--max-volumes, or not selected by --repo); a later 'lcsas "
            "stage' stages them, and its discs carry these snapshots."
        )
    for repo_name, reason in sorted(result.snapshots_unchecked.items()):
        logger.warning(
            "Repository '%s': could not check which snapshots are fully on "
            "discs (%s); every snapshot in its mirror when this stage "
            "began was copied to these discs.",
            repo_name, reason,
        )
    _report_source_gaps(getattr(result, "snapshot_source_gaps", {}))


def _report_left_out_at(repo_name: str, snaps: Any, location: str) -> None:
    """#1292: the snapshots a stage for *location* left off its discs.
    Only the discs at *location* count, so the discs kept there restore
    what they carry on their own; the packs may be on discs elsewhere."""
    logger.warning(
        "Repository '%s': %d snapshot(s) are NOT on these discs, "
        "because some of their packs are not on any disc at %s yet:",
        repo_name, len(snaps), location,
    )
    for snap in snaps:
        logger.warning(
            "  %s  %s  (%d pack(s) not on a disc at %s)",
            snap.snapshot_id[:8], snap.time, snap.missing_packs, location,
        )
    logger.warning(
        "  Their packs are not staged for %s yet (held back by --min-fill "
        "or --max-volumes); a later stage for %s stages them, and its "
        "discs carry these snapshots. Discs kept at another location do "
        "not count: the discs at %s restore every snapshot they carry "
        "without them.", location, location, location,
    )


def _report_source_gaps(gaps: Any) -> None:
    """#1191: a backup run that made one snapshot per folder or per
    computer.  The heir's default restore takes the newest snapshot
    only, so it would leave the other folders out.  A warning, not a
    refusal: the discs carry those snapshots too, and a restore that
    names one brings it back.  Paths and hostnames come from the
    snapshots, so control characters are shown as escapes."""
    from lcsas.restore.restic_fallback import visible_text as _visible

    def source(s: Any) -> str:
        paths = ", ".join(_visible(p) for p in s.paths) or "(no paths recorded)"
        return f"{_visible(s.hostname)}: {paths}" if s.hostname else paths

    for repo_name, gap in sorted(gaps.items()):
        logger.warning(
            "WARNING: Repository '%s': snapshots of other folders were made "
            "within a day of the newest snapshot.  The heir's default "
            "restore (\"latest\") brings back the newest snapshot ONLY:",
            repo_name,
        )
        logger.warning("  %s  %s  %s", gap.latest.snapshot_id[:8],
                       _visible(gap.latest.time), source(gap.latest))
        logger.warning("  and NOT these snapshots of other folders:")
        for other in gap.others:
            logger.warning("  %s  %s  %s", other.snapshot_id[:8],
                           _visible(other.time), source(other))
        logger.warning(
            "  Back up all the folders of a repository in ONE snapshot: one "
            "'rustic backup' command with every path (docs/workflows/"
            "backup-and-scan.md, \"One snapshot per backup\").  These discs "
            "are staged anyway; the heir can still restore the others by "
            "giving their snapshot ID."
        )
