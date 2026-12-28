"""``lcsas catalog``: import-receipts, validate, reconcile, rebuild."""

from __future__ import annotations

import argparse
import os
import shlex
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING

from lcsas.cli.common import (
    _confirm,
    _load_config_opt,
    _log_no_config,
    _open_catalog,
    _resolve_db_path,
    _resolve_lock_timeout,
)
from lcsas.log import get_logger
from lcsas.utils.sizes import size_text

if TYPE_CHECKING:
    from lcsas.config.settings import LCSASConfig
    from lcsas.config.table_join import TableJoin

logger = get_logger()


def cmd_catalog_import(args: argparse.Namespace) -> int:
    """Import burn receipts from remote burns
    (:class:`~lcsas.burn.receipt_import.ReceiptImport` holds the rules).

    Every receipt that cannot be imported is refused with a message, the
    others are still imported, and the exit code is non-zero (#669).  A
    receipt imported before is skipped as "already imported" (exit 0).
    """
    from lcsas.burn.receipt_import import Imported, ImportOptions, ReceiptImport

    config = _load_config_opt(args)
    if config is None:
        _log_no_config("catalog import-receipts")
        return 1
    media_batch = ""
    if getattr(args, "media_batch", None) is not None:
        from lcsas.db.volume_copies import clean_media_batch
        try:
            media_batch = clean_media_batch(args.media_batch)
        except ValueError as exc:
            logger.error("%s Nothing was imported.", exc)
            return 2
    options = ImportOptions(
        allow_unhashed=bool(getattr(args, "allow_unhashed", False)),
        allow_other_location=bool(getattr(args, "allow_other_location",
                                          False)),
        allow_incomplete_staging=bool(getattr(args,
                                              "allow_incomplete_staging",
                                              False)),
        media_batch=media_batch,
    )

    counts = dict.fromkeys(Imported, 0)
    with _open_catalog(args, config) as conn:
        run = ReceiptImport(conn, options)
        # #1318: in the order given, the checks of discs burned earlier
        # (verify-only) after the receipts of the burns.
        for done in run.import_files(list(args.receipt_files)):
            counts[done] += 1
        # #968: leave what a local burn leaves: the session's status, and
        # a durable receipt beside the catalog.
        run.finish(_resolve_db_path(args, config).parent / "receipts")

    imported = counts[Imported.DISC] + counts[Imported.FAILED_DISC]
    batch_discs = counts[Imported.DISC] - run.unmarked if media_batch else 0
    already = counts[Imported.ALREADY]
    superseded = counts[Imported.SUPERSEDED]
    refused = counts[Imported.REFUSED]
    logger.info(f"Imported {imported} receipt(s).")
    if batch_discs:
        logger.info(f"Recorded media batch {media_batch} on {batch_discs} "
                    "disc(s).")
    if already:
        logger.info(f"Skipped {already} receipt(s) that were already imported.")
    if superseded:
        logger.info(
            f"Kept the newer disc record for {superseded} receipt(s) of a "
            "disc that was burned again at the same location since."
        )
    if refused:
        logger.error(
            f"Rejected {refused} receipt(s); see the messages above.  "
            + ("The other receipts were imported." if imported
               else "No other disc was recorded." if superseded
               else "Nothing was imported.")
        )
        return 1
    return 0


def cmd_catalog_validate(args: argparse.Namespace) -> int:
    """Check a mounted disc: its catalog, its manifest and its data files
    must agree (#963)."""
    from lcsas.db.disc_catalog import DiscCatalogError
    from lcsas.db.verify import validate_disc

    disc_path = args.disc
    if not disc_path.is_dir():
        logger.error("Disc path does not exist or is not a directory: %s", disc_path)
        return 1

    logger.info("Validating disc at: %s", disc_path)
    try:
        result = validate_disc(disc_path, content=getattr(args, "content", False))
    except (FileNotFoundError, ValueError, DiscCatalogError) as exc:
        logger.error("%s", exc)
        logger.error("Catalog validation FAILED: the disc catalog was not checked.")
        return 1

    logger.info("Volume label   : %s", result.volume_label or "(unknown)")
    logger.info("Catalog schema : v%s", result.catalog_version)
    logger.info("Catalog packs  : %d", result.catalog_pack_count)
    logger.info("Manifest packs : %d", result.manifest_pack_count)
    logger.info("Disc packs     : %d", result.disc_pack_count)

    for problem in result.problems:
        logger.error("%s", problem)

    if result.not_in_catalog:
        logger.error(
            "%d pack(s) in volume_info.json's manifest but NOT placed on this "
            "volume by the disc catalog:", len(result.not_in_catalog),
        )
        for sha in result.not_in_catalog:
            logger.error("  NOT IN CATALOG : %s", sha)

    if result.not_in_manifest:
        logger.error(
            "%d pack(s) placed on this volume by the disc catalog but NOT in "
            "volume_info.json's manifest:", len(result.not_in_manifest),
        )
        for sha in result.not_in_manifest:
            logger.error("  NOT IN MANIFEST: %s", sha)

    if result.missing_from_disc:
        logger.error(
            "%d pack(s) listed for this disc but MISSING from data/:",
            len(result.missing_from_disc),
        )
        for sha in result.missing_from_disc:
            logger.error("  MISSING: %s", sha)

    if result.orphaned_on_disc:
        logger.warning(
            "%d pack file(s) on disc but listed in neither the catalog nor "
            "the manifest (orphaned):",
            len(result.orphaned_on_disc),
        )
        for sha in result.orphaned_on_disc:
            logger.warning("  ORPHAN : %s", sha)

    if result.corrupt_on_disc:
        logger.error(
            "%d pack file(s) on disc are CORRUPT "
            "(content does not match the pack ID in the filename):",
            len(result.corrupt_on_disc),
        )
        for sha in result.corrupt_on_disc:
            logger.error("  CORRUPT: %s", sha)

    if result.ok:
        logger.info(
            "Catalog validation PASSED — the disc catalog, the manifest and "
            "the data files agree."
        )
        return 0
    logger.error(
        "Catalog validation FAILED — %d missing, %d orphaned, %d corrupt, "
        "%d not in the catalog, %d not in the manifest%s.",
        len(result.missing_from_disc),
        len(result.orphaned_on_disc),
        len(result.corrupt_on_disc),
        len(result.not_in_catalog),
        len(result.not_in_manifest),
        f", {len(result.problems)} other" if result.problems else "",
    )
    return 1


def cmd_catalog_reconcile(args: argparse.Namespace) -> int:
    """Report and optionally repair catalog/physical-state disagreements.

    Three checks (FMA-01, #1215):

    1. Ghost volumes — STAGING/BURNING with zero ``volume_copies`` rows,
       older than the cutoff.  These claim packs but correspond to no
       disc at all; restore pick lists offer them by label and an heir
       would hunt for a disc that never existed.  ``--fix`` deletes them
       (the migration path for catalogs predating the FMA-01 semantics).
    2. Durable volumes without an ACTIVE disc — status says a disc exists
       but no disc record backs it.  Report-only.
    3. Volumes left CONSOLIDATING by a consolidation none of whose new
       volumes is left.  ``--fix`` returns them to VERIFIED: nothing is
       deleted, so it asks only when there are ghosts to delete too.
    """
    from lcsas.db.lifecycle import VolumeLifecycle
    from lcsas.db.models import Volume
    from lcsas.db.queries import (
        get_durable_volumes_without_active_copies,
        get_ghost_volumes,
        get_lost_volume_ids,
        get_volume_pack_stats_by_repo,
        volume_display_status,
    )
    from lcsas.db.sessions import staged_iso_present

    config = _load_config_opt(args)
    db_path = _resolve_db_path(args, config)
    include_waiting = getattr(args, "include_waiting", False)

    with _open_catalog(args, db_path=db_path) as conn:
        lifecycle = VolumeLifecycle(conn)
        candidates = get_ghost_volumes(conn, args.older_than_hours)
        # #746: a volume with no disc record whose events show a good disc
        # of it was burned (the #737 check session abort and stage --clean
        # use) is a burned volume, not a ghost.  Never deleted, even with
        # --include-waiting; its disc just needs recording.
        burned_unrecorded: list[tuple[Volume, str]] = []
        for v in candidates:
            evidence = lifecycle.burn_evidence(v.volume_id)
            if evidence is not None:
                burned_unrecorded.append((v, evidence))
        if burned_unrecorded:
            kept_ids = {v.volume_id for v, _why in burned_unrecorded}
            candidates = [v for v in candidates
                          if v.volume_id not in kept_ids]
            logger.warning(
                "%d volume(s) have no disc recorded, but a disc of each was "
                "burned; they are not ghosts and --fix never deletes them:",
                len(burned_unrecorded),
            )
            for v, why in burned_unrecorded:
                logger.warning("  %s  (status=%s, but %s)", v.label, v.status,
                               why)
            logger.warning(
                "  For each disc you hold, put it in the drive and run "
                "'lcsas verify <label> --disc --location <where it is "
                "kept>', or import its burn receipt with 'lcsas catalog "
                "import-receipts'."
            )

        # #758: a volume a catalog rebuild brought in with no record of
        # whether it was burned may have a disc.  Never deleted here, even
        # with --include-waiting; 'session abort --never-burned' is the
        # owner's way to say it never was.
        unknown = [v for v in candidates
                   if lifecycle.burn_unknown(v.volume_id)]
        if unknown:
            unknown_ids = {v.volume_id for v in unknown}
            candidates = [v for v in candidates
                          if v.volume_id not in unknown_ids]
            logger.warning(
                "%d volume(s) come from a catalog rebuilt from discs, and no "
                "disc it read shows whether they were burned; they are not "
                "ghosts and --fix never deletes them:", len(unknown),
            )
            for v in unknown:
                logger.warning("  %s  (status=%s)", v.label, v.status)
            logger.warning(
                "  For each disc you hold, put it in the drive and run "
                "'lcsas verify <label> --disc --location <where it is "
                "kept>', or import its burn receipt with 'lcsas catalog "
                "import-receipts'. If you are sure a volume was never "
                "burned, 'lcsas session abort --volume <label> "
                "--never-burned' deletes it."
            )

        # #647: a never-burned volume whose staged ISO still exists is
        # waiting to be burned (possibly on another machine, with its
        # receipt still to come), not a ghost.  --fix leaves it alone
        # unless --include-waiting.
        waiting = [v for v in candidates if staged_iso_present(conn, v.volume_id)]
        if waiting:
            logger.info(
                "%d volume(s) older than %dh are waiting to be burned "
                "(their staged ISOs still exist); not treated as ghosts%s:",
                len(waiting), args.older_than_hours,
                "" if include_waiting else " (--include-waiting to include them)",
            )
            for v in waiting:
                logger.info("  %s  (status=%s, created %s)",
                            v.label, v.status, v.created_at)
        ghosts = candidates if include_waiting else [
            v for v in candidates if v not in waiting
        ]
        # #1318: a ghost that a disc in service at the same location
        # names is kept unless the owner says so: deleting it leaves that
        # disc listing backups the location cannot restore.
        from lcsas.burn.clean import half_burned, half_burned_refusal

        held_back = False
        if ghosts and not getattr(args, "allow_incomplete_location", False):
            ghost_ids = [v.volume_id for v in ghosts]
            kept = {label for case in half_burned(conn, ghost_ids)
                    for label in case.waiting}
            if kept:
                held_back = True
                logger.warning("%s", half_burned_refusal(conn, ghost_ids))
                ghosts = [v for v in ghosts if v.label not in kept]
        drifted = get_durable_volumes_without_active_copies(conn)

        if drifted:
            logger.warning(
                "%d volume(s) have a durable status but no disc in "
                "service recorded (status/disc drift — investigate, not auto-fixed):",
                len(drifted),
            )
            lost_ids = get_lost_volume_ids(conn)
            for v in drifted:
                # Q33: one with disc records, none in service, is lost.
                shown = volume_display_status(v, lost_ids)
                recorded = f" (recorded as {v.status})" if shown != v.status else ""
                logger.warning("  %s  status=%s%s  location=%s",
                               v.label, shown, recorded, v.location)

        from lcsas.consolidate.merger import (
            release_emptied_sessions,
            sessions_of,
            stranded_consolidations,
        )

        stranded = stranded_consolidations(conn)
        if stranded:
            labels = sorted(v for found in stranded.values() for v in found)
            logger.warning(
                "%d volume(s) are still CONSOLIDATING, but the "
                "consolidation they are part of has no new volume left, so "
                "nothing will finish it: %s.", len(labels), ", ".join(labels),
            )
            if args.fix and not ghosts:
                released = release_emptied_sessions(conn, stranded)
                logger.info(
                    "Returned %d consolidation source volume(s) to "
                    "VERIFIED: %s", len(released), ", ".join(released),
                )
            elif args.fix:
                # With the deletion below, so that a cancel changes nothing.
                logger.warning("--fix also returns them to VERIFIED.")
            else:
                held_back = True
                logger.warning(
                    "Run 'lcsas catalog reconcile --fix' to return them to "
                    "VERIFIED; their discs stay in service.")

        if not ghosts and held_back:
            return 1  # said above: the owner has a step to take
        if not ghosts:
            logger.info(
                "Catalog reconcile: no ghost volumes found "
                "(STAGING/BURNING, zero copies, older than %dh).",
                args.older_than_hours,
            )
            return 0

        logger.warning(
            "%d ghost volume(s) — staged but with no record of ever being "
            "burned, so no disc of them holds their packs:",
            len(ghosts),
        )
        # #1322: not their extra copies, which another volume holds.
        from lcsas.db.pack_copies import packs_released
        ghost_pack_total, ghost_byte_total = packs_released(
            conn, [v.volume_id for v in ghosts])
        for v in ghosts:
            stats = get_volume_pack_stats_by_repo(conn, v.volume_id)
            per_repo = "; ".join(
                f"{repo}: {c} pack(s), {b:,} bytes" for repo, c, b in stats
            ) or "no packs"
            logger.warning(
                "  %s  (status=%s, created %s) — %s",
                v.label, v.status, v.created_at, per_repo,
            )
        # #1299: before the question: a deleted volume takes no receipt.
        logger.warning(
            "If any of them was burned on another computer, import its "
            "receipt first ('lcsas catalog import-receipts <receipt "
            "files>'): --fix deletes the volume, and its receipt is then "
            "refused.")
        # #1231: a ghost staged beside volumes that were burned is named
        # in their discs' pack lists; said before the question.
        from lcsas.burn.clean import burned_siblings_warning
        lists_warning = burned_siblings_warning(
            conn, [v.volume_id for v in ghosts])
        if lists_warning:
            logger.warning("%s", lists_warning)

        if not args.fix:
            logger.warning(
                "Run 'lcsas catalog reconcile --fix' to delete these "
                "volumes and return %d pack(s) (%s bytes) to the "
                "unarchived pool.",
                ghost_pack_total, f"{ghost_byte_total:,}",
            )
            return 1

        if not args.yes:
            try:
                confirmed = _confirm(
                    f"Delete {len(ghosts)} ghost volume(s) and return "
                    f"their packs to the unarchived pool? A burn receipt "
                    f"for a deleted volume can no longer be imported, and "
                    f"any of their ISOs left in the staging area are "
                    f"orphaned. Type 'yes' to confirm: "
                )
            except EOFError:
                logger.error(
                    "No terminal available for confirmation — re-run with "
                    "--yes to confirm non-interactively."
                )
                return 1
            if not confirmed:
                # #1096: a cancel is the owner's choice, not a failure:
                # exit 0, as every other cancel does.
                logger.info("Reconcile canceled — no changes made.")
                return 0

        sessions = sessions_of(conn, [v.volume_id for v in ghosts])
        for v in ghosts:
            logger.info("Deleting ghost volume %s", v.label)
            lifecycle.never_burned_deleted(v.volume_id)
        released = release_emptied_sessions(
            conn, sorted({*sessions, *stranded}))
        if released:
            logger.info(
                "Returned %d consolidation source volume(s) to VERIFIED: %s",
                len(released), ", ".join(released),
            )
        logger.info(
            "Deleted %d ghost volume(s); %d pack(s) returned to the "
            "unarchived pool (re-run 'lcsas stage' to re-select them).",
            len(ghosts), ghost_pack_total,
        )
    return 0


def _warn_unrecorded_splits(args: argparse.Namespace, output_db: Path) -> None:
    """Say how to record an existing password split again (#963, L8).

    A split made after the newest disc was staged is on no disc, so the
    rebuilt catalog has no record of it, and ``stage`` refuses while
    lcsas.toml says the password is split: the ``unrecorded`` split
    drift of an active repository, which ``stage`` refuses whether or
    not it has packs to stage (#1157).  Splitting again would void the
    share cards already handed out; ``password split --record-existing``
    records the existing split from one card.  Each active repository
    with that drift gets the warning once, named by its table (else its
    catalog name), in that order; a split table the config join refuses
    gets :func:`_warn_refused_split_table`.  While the join refuses a
    table or leaves one unplaced, a repository with no table placed on
    it gets no warning from ``[defaults]``: the table may well be its
    own, so ``[defaults]``' split could be the wrong one, and the name
    may be one ``--repo`` cannot use.  Needs ``--config`` to know which
    repositories are split.
    """
    from lcsas.config.table_join import Reads, TableJoin
    from lcsas.db.password_state import password_states

    config = _load_config_opt(args)
    if config is None or not output_db.is_file():
        return
    if not config.key_split and not any(
            config.repo_split(n)[0] for n in config.repositories):
        return
    conn = sqlite3.connect(output_db)
    conn.row_factory = sqlite3.Row
    try:
        join = TableJoin.of(conn, config, reads=Reads.NONE)
        states = password_states(conn, config, join)
        # (sort name, refused table's refusal or None, drift's K, N)
        said: list[tuple[str, ValueError | None, int, int]] = []
        for name in sorted(config.repositories):
            if not config.repo_split(name)[0]:
                continue
            try:
                join.find(name)
            except ValueError as exc:
                said.append((name, exc, 0, 0))
        # A refused or unplaced table may be the one a repository with
        # no table placed on it really has: say nothing from [defaults].
        tables_in_doubt = bool(join.refused) or bool(join.unplaced_tables())
        named: set[str] = set()
        for state in states:
            drift = state.drift
            if drift is None or drift.kind != "unrecorded":
                continue
            if drift.key is None and tables_in_doubt:
                continue
            label = drift.key or drift.name
            if label in named:
                continue
            named.add(label)
            said.append((label, None, drift.k, drift.n))
        for name, refusal, k, n in sorted(said, key=lambda s: s[0]):
            if refusal is not None:
                _warn_refused_split_table(conn, join, config, name, refusal)
                continue
            logger.warning(
                "The rebuilt catalog records no password split for '%s', but "
                "lcsas.toml says its password is split %d-of-%d: no disc read "
                "carries the record (the split was made after the newest of "
                "them), and 'lcsas stage' refuses until it is recorded. If "
                "its share cards were handed out, record that split again "
                "from one card, which makes no new shares: lcsas --config "
                "... password split --repo %s --record-existing --share-file "
                "<card>.", name, k, n, name,
            )
    except sqlite3.Error:
        return
    finally:
        conn.close()


def _warn_refused_split_table(
    conn: sqlite3.Connection, join: TableJoin, config: LCSASConfig,
    name: str, refusal: ValueError,
) -> None:
    """:func:`_warn_unrecorded_splits` for a split table the config join
    refuses.  One named after a single retired repository (#1160
    decision 13) is joined first (a scan, while its key files are
    unread, joins it to whichever repository they are, of any status;
    ``repo activate`` if it is the retired one, as its line says); then,
    once it is joined to that repository, its split is recorded by the
    table's name, as the record reads K and N from that table.  If the
    scan joins it to another repository, that one's own split (from its
    own cards) is the one to record."""
    from lcsas.config.table_join import SCAN_IF
    from lcsas.db.password_state import password_states

    rows = join.named_rows(name)
    if len(rows) != 1:
        logger.warning(
            "lcsas.toml says the password of [repos.%s] is split, but "
            "whether the rebuilt catalog records that split is not "
            "checked: %s", name, refusal)
        return
    repo = rows[0]
    if password_states(conn).record_for(repo.repo_id) is not None:
        return
    _, k, n = config.repo_split(name)
    scan = SCAN_IF if join.named_scan(name) else ""
    logger.warning(
        "The rebuilt catalog records no password split for retired "
        "repository '%s' (%s), but lcsas.toml says the password of "
        "[repos.%s], the table with its name, is split %d-of-%d: no disc "
        "read carries the record (the split was made after the newest of "
        "them). A retired repository is never joined to a table by its "
        "name alone, so the split cannot be recorded by that name. Join "
        "the table first: %sif it is that retired repository, 'lcsas repo "
        "activate %s' joins it to back it up again. If the table is then "
        "joined to '%s' (%s) and its share cards were handed out, record "
        "that split again from one of its cards, which makes no new "
        "shares: lcsas --config ... password split --repo %s "
        "--record-existing --share-file <card>. If the scan joins it to "
        "another repository instead, that repository's own split, from "
        "its own cards, is what to record if the catalog lacks it.",
        repo.name, repo.repo_id, name, k, n, scan, repo.repo_id,
        repo.name, repo.repo_id, name,
    )


def cmd_catalog_rebuild(args: argparse.Namespace) -> int:
    """Rebuild the master catalog by merging disc catalogs."""
    from lcsas.db.rebuild import rebuild_catalog

    disc_dirs = [Path(d) for d in args.disc_dirs]
    output_db = args.output

    # Basic sanity checks
    bad = [str(d) for d in disc_dirs if not d.is_dir()]
    if bad:
        for b in bad:
            logger.error("Not a directory (disc not mounted?): %s", b)
        return 1

    logger.info(
        "Rebuilding catalog from %d disc(s) → %s", len(disc_dirs), output_db
    )
    # #1093: the output may be the live master catalog: the merge holds
    # its catalog lock, waiting up to --lock-timeout like other writers.
    result = rebuild_catalog(
        disc_dirs, output_db, lock_timeout=_resolve_lock_timeout(args))

    logger.info("Discs processed  : %d", result.discs_processed)
    if result.discs_skipped:
        logger.warning("Discs skipped    : %d (see errors above)", result.discs_skipped)
    logger.info("Repositories     : %d new", result.repositories_merged)
    logger.info("Volumes          : %d new", result.volumes_merged)
    logger.info("Packs            : %d new", result.packs_merged)
    logger.info("Snapshots        : %d new", result.snapshots_merged)
    logger.info("Password splits  : %d recorded", result.splits_merged)

    # #957: a disc knows the last label number of its own burn session,
    # not of sessions staged after it.  Say where numbering continues, so
    # an owner holding a newer disc reads it before staging.  #1181: a
    # rebuild refuses an output that holds records, so the newer disc is
    # read in a new rebuild, once this catalog is moved aside.  The discs
    # are named by label: with one drive, the folders read are one mount
    # point, holding another disc by now.  #1318: "at any location": with
    # a collection for each location the newest disc may be at the other.
    if result.label_mark:
        from lcsas.db.rebuild import ONE_DRIVE_STEPS

        seen = (f" ({result.label_mark_label})"
                if result.label_mark_label else "")
        name = output_db.name
        logger.info(
            "Labels continue after number %04d%s, the highest number any "
            "disc read here knows (discs read: %s). If you hold a disc with "
            "a higher number, at any location, rebuild again from it before "
            "staging: move "
            "%s, %s-wal and %s-shm (those that are there) out of %s, then "
            "%s", result.label_mark, seen,
            ", ".join(sorted(result.discs_read)), name, name, name,
            output_db.parent,
            ONE_DRIVE_STEPS.format(output=shlex.quote(str(output_db))),
        )

    # FMA-06: mixed-age disc boxes carry conflicting catalog views; the
    # merge keeps the freshest one and explains what it overrode here.
    if result.warnings:
        logger.warning("Rebuild produced %d warning(s):", len(result.warnings))
        for warning in result.warnings:
            logger.warning("  %s", warning)

    # #678: a disc cannot record its own burn, so the newest burn
    # session's volumes come back with no disc record.  Their discs were
    # read, so the rebuild marked them BURNED; where each disc is kept
    # and its verify must be entered again.
    if result.needs_verify:
        logger.warning(
            "%d volume(s) were marked BURNED because their own disc was "
            "read, but no disc records where they are kept or that they "
            "were verified: %s",
            len(result.needs_verify), ", ".join(result.needs_verify),
        )
        logger.warning(
            "For each disc of them you hold, put it in the drive and run:"
        )
        for label in result.needs_verify:
            logger.warning(
                "  lcsas --catalog %s verify %s --disc --location <where "
                "it is kept>", shlex.quote(str(output_db)), label,
            )
        logger.warning(
            "That records the disc at its location and marks the volume "
            "VERIFIED. Until then, 'lcsas session abort' and 'lcsas stage "
            "--clean' refuse their burn session, so it keeps its ISOs."
        )

    # #758: volumes staged before a disc that was read, whose own disc
    # was not read: nothing shows whether they were burned.
    if result.burn_unknown:
        logger.warning(
            "%d volume(s) are STAGING with no disc recorded, and no disc "
            "that was read shows whether they were burned: %s",
            len(result.burn_unknown), ", ".join(result.burn_unknown),
        )
        logger.warning(
            "For each disc of them you hold, put it in the drive and run "
            "(or import its burn receipt):"
        )
        for label in result.burn_unknown:
            logger.warning(
                "  lcsas --catalog %s verify %s --disc --location <where "
                "it is kept>", shlex.quote(str(output_db)), label,
            )
        logger.warning(
            "'lcsas session abort', 'lcsas stage --clean' and 'lcsas "
            "catalog reconcile --fix' never delete them; if you are sure "
            "one was never burned, 'lcsas session abort --volume <label> "
            "--never-burned' deletes it."
        )

    # #963 (L8): a split made after the newest disc read is on no disc.
    _warn_unrecorded_splits(args, output_db)

    # #963: what a catalog rebuilt from discs cannot know.
    if result.as_of:
        logger.warning(
            "This catalog is as of %s, the date of the newest disc read "
            "(%s). It cannot know what happened after: discs destroyed, "
            "lost, moved, or burned later for another location. Record those "
            "again ('lcsas disc destroy <label> <location>' with --lost for a "
            "lost disc, 'lcsas location move <label> --from <old> --to <new>', "
            "'lcsas verify <label> --disc --location <where it is kept>'). "
            "Until then 'lcsas location list' can show a location behind by "
            "discs it already holds: check what each location holds before "
            "burning copies.",
            result.as_of, result.newest_disc,
        )

    if result.errors:
        logger.error("Rebuild completed with %d error(s):", len(result.errors))
        for err in result.errors:
            logger.error("  %s", err)
        if result.discs_processed:
            # #1181: the output now holds records, so a rebuild into it
            # is refused; a re-run starts from a new file.
            name = output_db.name
            logger.error(
                "The catalog at %s holds only what the other discs gave. "
                "To rebuild with a disc named above, move %s, %s-wal and "
                "%s-shm (those that are there) out of %s (a partial "
                "rebuild: you may delete them instead), then run the "
                "rebuild again with every disc.",
                output_db, name, name, name, output_db.parent,
            )
        return 1

    logger.info("Catalog rebuild complete: %s", output_db)
    return 0


def cmd_catalog_backup(args: argparse.Namespace) -> int:
    """``lcsas catalog backup DEST``: a consistent copy of the master
    catalog, safe while cron runs other commands (#1097).

    The copy is taken under the catalog lock, held shared, with SQLite's
    online backup API (:func:`lcsas.db.backup.backup_catalog`).  The
    catalog is not migrated: a backup only reads it.
    """
    from lcsas.cli.common import _open_existing_catalog, _resolve_lock_timeout
    from lcsas.db.backup import CatalogBackupError, backup_catalog

    config = _load_config_opt(args)
    db_path = _resolve_db_path(args, config)
    # A missing or mistyped catalog is refused here: opening it under the
    # lock would create an empty one.
    _open_existing_catalog(db_path).close()
    try:
        made = backup_catalog(
            db_path, args.dest, force=args.overwrite,
            timeout=_resolve_lock_timeout(args),
        )
    except CatalogBackupError as exc:
        logger.error(str(exc))
        return 1
    logger.info(
        "Backed up the master catalog %s to %s (%d volume(s), %d disc "
        "record(s), %s).",
        db_path, made.dest, made.volumes, made.discs,
        size_text(made.size_bytes),
    )
    # #1205: a -wal left beside the catalog would be applied to the
    # backup put in its place.  #1180: the discs burned after the backup
    # are recorded from their receipts; a backup older than a staged
    # volume is replaced by a rebuild from the newest disc.
    name = db_path.name
    logger.info(
        "To use it, while no LCSAS command runs: move %s, %s-wal and "
        "%s-shm (those that are there) out of %s into another folder (a "
        "%s-wal left there would be applied to the backup), copy the "
        "backup to %s, then record the discs burned since it: lcsas catalog "
        "import-receipts %s%s*.json. If that says a volume's number is "
        "above every label in the catalog, the backup is older than a "
        "staged volume: move it out again and rebuild the catalog from the "
        "newest disc instead (lcsas catalog rebuild <newest disc folder> "
        "--output %s). Anything else recorded after this backup must then "
        "be recorded again.",
        name, name, name, db_path.parent, name, db_path,
        db_path.parent / "receipts", os.sep, db_path,
    )
    return 0
