"""``lcsas restore``: plan, exec, standalone.

The handlers parse arguments, open the catalog and print.  The restore
itself is in :mod:`lcsas.restore.orchestrator`.
"""

from __future__ import annotations

import argparse
import builtins
import os
import re
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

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
from lcsas.utils.sizes import size_text

if TYPE_CHECKING:
    from lcsas.config.settings import LCSASConfig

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
        from lcsas.db.queries import get_lost_volume_ids
        from lcsas.db.volumes import get_volume_by_label
        lost_ids = get_lost_volume_ids(conn)
        shown: dict[str, str] = {}
        for label in planned.pick_list.deprecated_disc_labels:
            vol = get_volume_by_label(conn, label)
            if vol is not None:
                shown[label] = ("LOST" if vol.volume_id in lost_ids
                                else vol.status)
        where = _disc_locations(conn, [
            *planned.pick_list.volumes,
            *planned.pick_list.deprecated_disc_labels,
        ])
    return _log_pick_list(args, planned, shown, where)


def _disc_locations(
    conn: sqlite3.Connection, labels: list[str],
) -> dict[str, str]:
    """Where each volume's discs are kept, as ``restore plan`` prints it
    (#1009): the locations of its discs in service, else of its
    deprecated discs (a deprecated disc still exists and can be read).
    A volume with neither is left out."""
    from lcsas.db.volume_copies import get_copies_for_volume
    from lcsas.db.volumes import get_volume_by_label

    where: dict[str, str] = {}
    for label in labels:
        vol = get_volume_by_label(conn, label)
        if vol is None:
            continue
        discs = get_copies_for_volume(conn, vol.volume_id, active_only=False)
        in_service = sorted({d.location for d in discs if d.status == "ACTIVE"})
        deprecated = sorted({d.location for d in discs
                             if d.status == "DEPRECATED"})
        if in_service:
            where[label] = f"at {', '.join(in_service)}"
        elif deprecated:
            where[label] = f"deprecated disc at {', '.join(deprecated)}"
    return where


def _in_mirror(mirror: Path, pack_id: str) -> bool:
    """True when the pack file is in the mirror (``data/<2>/<id>``)."""
    data = mirror / "data"
    return ((data / pack_id[:2] / pack_id).is_file()
            or (data / pack_id).is_file())


def _log_pick_list(
    args: argparse.Namespace, planned: PlannedRestore,
    shown: dict[str, str] | None = None,
    where: dict[str, str] | None = None,
) -> int:
    """Print the ``restore plan`` pick list; 1 when packs are missing.

    *shown* is the status to print for each volume with no disc in
    service (LOST for a lost one, Q33).  *where* is where each volume's
    discs are kept (:func:`_disc_locations`, #1009).  A pack on no disc in service
    that is still in the mirror is not lost: the next ``lcsas stage``
    puts it on a new disc (#1009).  Only the rest make a restore from
    discs impossible.
    """
    shown = shown or {}
    where = where or {}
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
            at = f"  {where[label]}" if label in where else ""
            logger.info(f"  {label:<30} {len(sources):>4} packs  "
                       f"({size_text(total)}){at}{also}")
        logger.info("")
        logger.info(f"  Total: {pick_list.total_packs} packs across "
                   f"{len(pick_list.volumes)} volumes "
                   f"({size_text(pick_list.total_bytes)})")

    if pick_list.deprecated_disc_labels:
        logger.warning(
            "\n  WARNING: %d pack(s) are only on volumes with no disc in "
            "service (deprecated, lost or destroyed). If you still have "
            "one of those discs, it can be read.",
            sum(len(v) for v in pick_list.deprecated_disc_labels.values()),
        )
        for label, hashes in sorted(pick_list.deprecated_disc_labels.items()):
            status = f"  [{shown[label]}]" if label in shown else ""
            at = f"  {where[label]}" if label in where else ""
            logger.warning(
                "    %s%s  (%d pack(s))%s", label, status, len(hashes), at,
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
        in_mirror = [sha for sha in pick_list.missing_packs
                     if _in_mirror(planned.mirror_path, sha)]
        kept = set(in_mirror)
        gone = [sha for sha in pick_list.missing_packs if sha not in kept]
        if in_mirror:
            logger.warning(
                "\n  WARNING: %d pack(s) required for this snapshot are on "
                "no disc in service, but are still in the mirror. Put them "
                "on a new disc: run 'lcsas stage', then burn it. Until then "
                "a restore from discs alone lacks them.",
                len(in_mirror),
            )
        if gone:
            logger.error(
                "\n  ERROR: %d pack(s) required for this snapshot are on no "
                "disc in service and not in the mirror. A restore from discs "
                "is impossible without these packs.",
                len(gone),
            )
            for sha in gone[:10]:
                logger.error(f"    missing: {sha}")
            if len(gone) > 10:
                logger.error(
                    "    ... and %d more missing packs", len(gone) - 10,
                )
            logger.error(
                "  If you have a disc the catalog does not record, run "
                "`lcsas catalog validate /mnt/disc` to check it."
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
    password_file = _exec_password_file(config, args)
    if password_file is None:
        return 1
    with _open_catalog(args, config, mode="read") as conn:
        planned = prepare_restore(
            config, conn,
            repo_name=args.repo,
            snapshot_id=args.snapshot_id,
            password_file=password_file,
        )
    if planned is None:
        return 1

    from lcsas.restore.executor import PackCorruptionError
    try:
        return run_restore(
            planned,
            staging_path=config.staging_path,
            snapshot_id=args.snapshot_id,
            target_path=args.restore_folder,
            password_file=password_file,
            cache_dir=args.cache_dir,
            volume_dir=args.volume_dir,
            # Only the interactive path uses --iso-dir, for the repair hint.
            iso_dir=getattr(args, "iso_dir", None),
            skip_verify=args.skip_verify,
            prompt=_disc_checking_prompt(),
        )
    except PackCorruptionError as exc:
        # #1009: one error, not "Unexpected error".
        logger.error("%s", exc)
        logger.error("Nothing was restored.")
        return 1


def _exec_password_file(
    config: LCSASConfig, args: argparse.Namespace,
) -> Path | None:
    """``restore exec``'s password file (#1009): ``--password-file``, else
    the repository's ``password_file`` in lcsas.toml.  None, logged, when
    there is neither."""
    if args.password_file is not None:
        return Path(args.password_file)
    repo_cfg = config.repositories.get(args.repo)
    if repo_cfg is None:
        # prepare_restore's words, said before the catalog is opened.
        logger.error(f"repository '{args.repo}' not found in config.")
        return None
    if repo_cfg.password_file is None:
        logger.error(
            "[repos.%s] in lcsas.toml has no password_file. Name the "
            "password file with --password-file.", args.repo,
        )
        return None
    logger.info("Password file: %s (password_file in [repos.%s])",
                repo_cfg.password_file, args.repo)
    return repo_cfg.password_file


#: The interactive restore's questions for a disc's mount path
#: (``run_restore`` and its retry from alternate discs).
_MOUNT_QUESTION = re.compile(r"Mount (?:disc )?'([^']+)' and enter ")


def _wrong_disc(path: Path, label: str) -> str | None:
    """Why the folder *path* is not the mounted disc *label*, or None.

    A folder holding another disc, or holding no LCSAS disc at all (no
    ``volume_info.json`` and no ``data/`` folder), is a wrong mount path,
    not a disc whose packs failed (#1009).  A folder that does not exist
    is left to the restore, which asks again.
    """
    from lcsas.db.rebuild import disc_label

    if not path.is_dir():
        return None
    found = disc_label(path)
    if found == label:
        return None
    if found is not None:
        return (f"  {path} holds disc {found}, not {label}. Put {label} in "
                f"the drive and give the folder it is mounted on.")
    if (path / "data").is_dir():
        return None
    return (f"  {path} holds no LCSAS disc (no volume_info.json there). "
            f"Give the folder disc {label} is mounted on, for example "
            f"/media/$USER/{label}.")


def _disc_checking_prompt() -> Callable[[str], str]:
    """The terminal prompt for ``restore exec`` (#1009).

    When the restore asks for the mount path of a disc, a folder that is
    not that disc is refused here, and the question asked again, so a
    wrong path is never taken as a disc whose packs all failed.
    ``input`` is looked up at each call (the tests replace it).
    """
    def ask(text: str) -> str:
        match = _MOUNT_QUESTION.search(text)
        while True:
            answer = builtins.input(text)
            if match is None or answer.strip().lower() == "skip":
                return answer
            path = Path(answer.strip())
            if not path.exists():
                # Typed as the messages show it: ~ or /media/$USER/...
                path = Path(os.path.expandvars(os.path.expanduser(str(path))))
                if path.exists():
                    answer = str(path)
            why = _wrong_disc(path, match.group(1))
            if why is None:
                return answer
            logger.info("%s", why)

    return ask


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
    from lcsas.db.rebuild import disc_label
    from lcsas.exceptions import CatalogError

    label = disc_label(disc)
    if label is None:
        return None
    try:
        folders = [volume_dir, *sorted(volume_dir.iterdir())]
    except OSError:
        return None
    newer: list[tuple[str, Path]] = []
    for folder in folders:
        other = disc_label(folder)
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
            --password-file ~/password.txt

    The restore is done by the Python reader (tier 3), which looks for
    each pack on the disc given and under ``--volume-dir``, and asks for
    a further disc at the terminal when neither has it (#948).

    For scripted restores with pre-extracted discs::

        lcsas restore from-disc /tmp/disc1 ~/restored/ \\
            --password-file ~/password.txt \\
            --volume-dir /tmp/extracted_discs/

    The snapshot list comes from the disc given, so that disc should be
    the newest one.  When the latest backup is wanted (no ``--snapshot``)
    and a later disc under ``--volume-dir`` carries a snapshot of the
    repository that the disc given lacks, the command stops with exit
    code 2 before anything is restored (#1006): it would restore an
    older backup as the newest.
    """
    # #1096: 'lcsas --catalog X restore from-disc' named the catalog with
    # the top-level flag (dest db), which from-disc ignored.
    catalog = args.catalog if args.catalog is not None else getattr(
        args, "db", None)
    if args.snapshot == "latest" and args.volume_dir is not None:
        newer = _newer_disc_under(
            args.disc, args.volume_dir, catalog, args.repo,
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
        catalog=catalog,
        repo=args.repo,
        snapshot=args.snapshot,
        cache_dir=args.cache_dir,
        volume_dir=args.volume_dir,
    )
