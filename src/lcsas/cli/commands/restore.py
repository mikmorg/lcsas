"""``lcsas restore``: plan, exec, standalone.

The handlers parse arguments, open the catalog and print.  The restore
itself is in :mod:`lcsas.restore.orchestrator`.
"""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

from lcsas.cli.common import (
    _load_config_opt,
    _log_no_config,
    _open_catalog,
    _validate_config_or_exit,
)
from lcsas.log import get_logger
from lcsas.restore.orchestrator import (
    PlannedRestore,
    plan_restore,
    prepare_restore,
    restore_from_disc,
    run_restore,
)

logger = get_logger()


def cmd_restore_plan(args: argparse.Namespace) -> int:
    """Generate a restore pick list for a snapshot."""
    config = _load_config_opt(args)
    if config is None:
        _log_no_config("restore plan")
        return 1
    if not _validate_config_or_exit(config, skip_staging=True):
        return 1
    with _open_catalog(args, config, mode="read") as conn:
        planned = plan_restore(
            config, conn, repo_name=args.repo, snapshot_id=args.snapshot_id,
        )
    if planned is None:
        return 1
    return _log_pick_list(args, planned)


def _log_pick_list(args: argparse.Namespace, planned: PlannedRestore) -> int:
    """Print the ``restore plan`` pick list; 1 when packs are missing."""
    pick_list = planned.pick_list
    resolved = planned.plan.snapshot_id
    asked = (f" ({args.snapshot_id})"
             if args.snapshot_id != resolved else "")
    logger.info(f"Restore Pick List for snapshot {resolved}{asked}")
    logger.info(f"  Repository: {args.repo}")
    logger.info(f"  Required packs: {len(planned.plan.required_pack_hashes)}")
    logger.info("")

    if pick_list.volumes:
        for label, sources in sorted(pick_list.volumes.items()):
            total = sum(s.pack.size_bytes for s in sources)
            also_on = sorted({
                alt for s in sources for alt in s.alternates if alt != label
            })
            also = f"  also on: {', '.join(also_on)}" if also_on else ""
            logger.info(f"  {label:<30} {len(sources):>4} packs  "
                       f"({total / (1024 * 1024):.1f} MB){also}")
        logger.info("")
        logger.info(f"  Total: {pick_list.total_packs} packs across "
                   f"{len(pick_list.volumes)} volumes "
                   f"({pick_list.total_bytes / (1024 * 1024):.1f} MB)")

    if pick_list.deprecated_disc_labels:
        logger.warning(
            "\n  WARNING: %d pack(s) are only available on DEPRECATED or "
            "DESTROYED volumes. These discs may still be physically "
            "retrievable if you have kept them.",
            sum(len(v) for v in pick_list.deprecated_disc_labels.values()),
        )
        for label, hashes in sorted(pick_list.deprecated_disc_labels.items()):
            logger.warning(
                "    %s  (%d pack(s))", label, len(hashes)
            )
        logger.warning(
            "  If you can locate these discs, mount them and re-run restore."
        )

    for label, hashes in sorted(pick_list.unconfirmed_volume_labels.items()):
        logger.warning(
            "\n  WARNING: volume %s was staged but has no record of ever "
            "being burned. If you cannot find this disc, it may never have "
            "existed. The %d pack(s) it lists may only exist on the "
            "mirror.",
            label, len(hashes),
        )

    if pick_list.missing_packs:
        logger.error(
            "\n  ERROR: %d pack(s) required for this snapshot are not found in "
            "any archived volume. Restore is impossible without these packs.",
            len(pick_list.missing_packs),
        )
        for sha in pick_list.missing_packs[:10]:
            logger.error(f"    missing: {sha}")
        if len(pick_list.missing_packs) > 10:
            logger.error(
                "    ... and %d more missing packs",
                len(pick_list.missing_packs) - 10,
            )
        logger.error(
            "  If discs are physically present but not yet scanned, run "
            "`lcsas catalog validate /mnt/disc` to check each disc."
        )
        return 1

    return 0


def cmd_restore_exec(args: argparse.Namespace) -> int:
    """Execute a restore operation."""
    config = _load_config_opt(args)
    if config is None:
        _log_no_config("restore exec")
        return 1
    if not _validate_config_or_exit(config, skip_staging=True):
        return 1
    with _open_catalog(args, config, mode="read") as conn:
        planned = prepare_restore(
            config, conn,
            repo_name=args.repo,
            snapshot_id=args.snapshot_id,
            password_file=args.password_file,
        )
    if planned is None:
        return 1

    return run_restore(
        planned,
        staging_path=config.staging_path,
        snapshot_id=args.snapshot_id,
        target_path=args.restore_folder,
        password_file=args.password_file,
        cache_dir=args.cache_dir,
        volume_dir=args.volume_dir,
        # Only the interactive path reads --iso-dir.
        iso_dir=getattr(args, "iso_dir", None),
        skip_verify=args.skip_verify,
    )


def _label_key(label: str) -> tuple[int, int]:
    """Order volume labels by age, as ``label_key`` in ``restore.sh`` does.

    The second-to-last ``_`` token is the year and the last the disc's
    number, so ``LCSAS_CD700_2026_0002`` is newer than
    ``LCSAS_CD700_2025_0019``.  A label of another shape counts as the
    oldest.
    """
    parts = label.split("_")
    if len(parts) >= 3 and all(
        t.isascii() and t.isdigit() and len(t) <= 9 for t in parts[-2:]
    ):
        return int(parts[-2]), int(parts[-1])
    return 0, 0


def _snapshot_names(disc: Path, repo_dirs: tuple[str, ...]) -> set[str] | None:
    """The names of a repository's snapshot files on the disc at *disc*.

    The repository's metadata is ``metadata/<repo_id>/``, or
    ``metadata/<name>/`` for a repository whose id is its name, as
    ``restore_from_disc`` finds it (*repo_dirs* holds both).  None when
    the disc has no such folder, or no ``snapshots/`` in it, or it cannot
    be read.
    """
    for name in repo_dirs:
        meta = disc / "metadata" / name
        if meta.is_dir():
            try:
                return {p.name for p in (meta / "snapshots").iterdir()}
            except OSError:
                return None
    return None


def _newer_disc_under(
    disc: Path, volume_dir: Path, catalog: Path | None, repo: str | None,
) -> tuple[str, str] | None:
    """A disc under *volume_dir* that knows a newer backup than *disc*
    does (#1006).

    Returns ``(its label, disc's label)`` when a disc under *volume_dir*
    (the folder itself, or one of its sub-folders) has a later label than
    *disc* and carries, for the repository being restored, at least one
    snapshot file that *disc* lacks; else None.

    The label alone is too wide a rule: the discs of one burn session
    carry the same snapshot list, so the lower label of a session is as
    good as the higher.  A later disc from which a snapshot was only
    removed (a forget) knows nothing new either.  A later disc without
    the repository's metadata is not counted: the repository was retired
    before it, and *disc* may be its last.

    Labels are read from each disc's ``volume_info.json``, never from a
    folder name.  Whatever cannot be read (no label, no catalog, no one
    repository to pick, no snapshot list on *disc*) gives None:
    ``restore_from_disc`` then reports it in its own words, as before.
    A later disc whose snapshot list cannot be read is not counted.
    """
    from lcsas.db.disc_catalog import open_disc_catalog
    from lcsas.db.rebuild import _disc_label
    from lcsas.exceptions import CatalogError

    label = _disc_label(disc)
    if label is None:
        return None
    try:
        folders = [volume_dir, *sorted(volume_dir.iterdir())]
    except OSError:
        return None
    newer: list[tuple[str, Path]] = []
    for folder in folders:
        other = _disc_label(folder)
        if other is not None and _label_key(other) > _label_key(label):
            newer.append((other, folder))
    if not newer:
        return None
    newer.sort(key=lambda found: _label_key(found[0]), reverse=True)

    try:
        conn = open_disc_catalog(catalog or disc / "catalog.db")
    except (CatalogError, OSError, sqlite3.Error):
        return None
    try:
        rows = conn.execute("SELECT repo_id, name FROM repositories").fetchall()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if repo:
        rows = [r for r in rows if r["name"] == repo]
    if len(rows) != 1:
        return None
    repo_dirs = (str(rows[0]["repo_id"]), str(rows[0]["name"]))
    known = _snapshot_names(disc, repo_dirs)
    if known is None:
        return None
    for other, folder in newer:
        theirs = _snapshot_names(folder, repo_dirs)
        if theirs is not None and theirs - known:
            return other, label
    return None


def cmd_restore_from_disc(args: argparse.Namespace) -> int:
    """Restore from optical discs without a config file or mirror.

    Reads ``catalog.db`` and repository metadata directly from a mounted
    or extracted disc.  No ``--config``, local mirror, or master
    catalog required — everything needed is embedded on each disc.

    Typical usage::

        lcsas restore from-disc /mnt/disc1 ~/restored/ \\
            --password-file ~/secret.key

    The restore is done by the Python reader (tier 3), which looks for
    each pack on the disc given and under ``--volume-dir``, and asks for
    a further disc at the terminal when neither has it (#948).

    For scripted restores with pre-extracted discs::

        lcsas restore from-disc /tmp/disc1 ~/restored/ \\
            --password-file ~/secret.key \\
            --volume-dir /tmp/extracted_discs/

    The snapshot list comes from the disc given, so that disc should be
    the newest one.  When the latest backup is wanted (no ``--snapshot``)
    and a later disc under ``--volume-dir`` carries a snapshot of the
    repository that the disc given lacks, the command stops with exit
    code 2 before anything is restored (#1006): it would restore an
    older backup as the newest.
    """
    if args.snapshot == "latest" and args.volume_dir is not None:
        newer = _newer_disc_under(
            args.disc, args.volume_dir, args.catalog, args.repo,
        )
        if newer is not None:
            logger.error(
                f"{newer[0]} under --volume-dir is a newer disc than "
                f"{newer[1]} and knows a backup that {newer[1]} does not. "
                "The newest disc knows the latest backup: pass it as the "
                "disc. To restore an older backup on purpose, name it "
                "with --snapshot."
            )
            return 2
    return restore_from_disc(
        args.disc,
        args.restore_folder,
        args.password_file,
        catalog=args.catalog,
        repo=args.repo,
        snapshot=args.snapshot,
        cache_dir=args.cache_dir,
        volume_dir=args.volume_dir,
        skip_verify=args.skip_verify,
    )
