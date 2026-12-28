"""``lcsas repo``: add, list, retire, activate, remove."""

from __future__ import annotations

import argparse
from typing import TYPE_CHECKING, Any

from lcsas.cli.common import (
    _config_if_loadable,
    _confirm,
    _open_catalog,
    _resolve_db_path,
    estate_card_reminder,
)
from lcsas.log import get_logger

if TYPE_CHECKING:
    import sqlite3
    from pathlib import Path

    from lcsas.config.settings import LCSASConfig, RepositoryConfig
    from lcsas.config.table_join import TableJoin
    from lcsas.db.models import Repository

logger = get_logger()


def cmd_repo_add(args: argparse.Namespace) -> int:
    """Register a new repository."""
    from lcsas.db.repos import register_repo
    from lcsas.utils.fs import read_repo_key_ids
    from lcsas.utils.labels import generate_uuid

    # #968: a mistyped or unmounted path registered silently.  Checked
    # before the catalog is opened, so a refusal creates nothing.
    if not (args.mirror_path / "config").is_file() and not getattr(
            args, "force", False):
        logger.error(
            f"{args.mirror_path} holds no rustic repository (no "
            f"'config' file). Nothing was registered. Check the path (is the "
            f"mirror mounted?), or pass --force to register it anyway."
        )
        return 1

    with _open_catalog(args) as conn:
        repo_id = generate_uuid()
        mirror = args.mirror_path.resolve()

        # Auto-detect the key ID from the repository's keys/ dir.  An
        # unreadable keys/ raises (as on master), never a blank key id:
        # a blank one skips the #962 and copy checks below and the #956
        # password-change check in stage for good.
        key_ids = read_repo_key_ids(mirror)
        encryption_key_id = key_ids[0] if key_ids else ""

        # #962: a retired repository is not registered again: its id is on
        # its discs, and a new id would burn every pack a second time.
        # encryption_key_id holds the first key file name `repo add` saw in
        # the mirror's keys/, so a mirror holding that key is that
        # repository, wherever it now lives and whatever it is called (its
        # recorded mirror path stands in when either side has no key).
        from lcsas.config.table_join import Reads, TableJoin
        from lcsas.db.repos import (
            REPO_STATUS_RETIRED,
            holds_recorded_key,
            list_repos,
            same_mirror_path,
        )

        # Advisory only: a config that is absent or does not load says
        # nothing here or below, and the registration stands.
        config = _config_if_loadable(args)
        table_path = _table_path_of(config, mirror)
        # The catalog may record this mirror as it was typed or as its
        # table names it (a symlink), not only resolved (#1217).
        here = [mirror, args.mirror_path.absolute(),
                *([table_path] if table_path is not None else [])]

        def at_mirror(r: Repository) -> bool:
            return bool(r.mirror_path) and any(
                same_mirror_path(r.mirror_path, p) for p in here)

        existing_repos = list_repos(conn)
        for existing in existing_repos:
            if existing.status != REPO_STATUS_RETIRED:
                continue
            if existing.encryption_key_id and key_ids:
                same_repo = holds_recorded_key(existing, key_ids)
            else:
                same_repo = at_mirror(existing)
            if same_repo:
                # #1156: the word --repo finds it by (its catalog ID when
                # another repository's table has its name).
                word = TableJoin.of(
                    conn, config, reads=Reads.NONE,
                ).ref(existing.repo_id)
                logger.error(
                    f"The mirror {mirror} is the retired repository "
                    f"'{existing.name}' (id: {existing.repo_id}, mirror: "
                    f"{existing.mirror_path}). Its packs are on discs under "
                    f"that id, so it is not registered again under a new "
                    f"one. Nothing was registered. To back it up again, run "
                    f"`lcsas repo activate {word}`; if its mirror "
                    f"has moved, set mirror_path of its [repos] table to "
                    f"where it is now, then run `lcsas scan`."
                )
                return 1

        # #685: names and mirror paths must be unique.  The schema has no
        # UNIQUE index on either (v10 is burned on discs), so check here:
        # a second 'photos' made every later `--repo photos` ambiguous.
        for existing in existing_repos:
            if existing.name == args.name:
                clash = f"name '{args.name}'"
            elif existing.name.lower() == args.name.lower():
                # #1217: a table or a --repo word is also found ignoring
                # case, so the two would be mistaken for each other.
                clash = (f"name '{existing.name}', which differs from "
                         f"'{args.name}' only by case,")
            elif at_mirror(existing):
                clash = f"mirror path {mirror}"
            else:
                continue
            logger.error(
                f"A repository with the {clash} is already registered: "
                f"'{existing.name}' (id: {existing.repo_id}, mirror: "
                f"{existing.mirror_path}). Nothing was registered. Use "
                f"another name, or `lcsas repo list` to see the existing "
                f"repositories."
            )
            return 1

        # #1166 review: nor is a registered repository registered again
        # under a new id when its recorded mirror path is blank (a
        # catalog rebuilt from discs) or elsewhere: a mirror holding its
        # recorded key file is that repository (or a copy of it, which is
        # not supported either: docs/workflows/multi-tenant.md).
        held = [r for r in existing_repos
                if r.status != REPO_STATUS_RETIRED
                and holds_recorded_key(r, key_ids)]
        if held:
            _refuse_registered_key(args, conn, mirror, held)
            return 1

        repo = register_repo(
            conn,
            repo_id=repo_id,
            name=args.name,
            # #1217: as its table names it, which is what scan would
            # record: the commands that compare paths as text only (repo
            # retire, --repo) then find the table before the first scan.
            mirror_path=str(table_path or mirror),
            encryption_key_id=encryption_key_id,
        )
        join = (None if config is None else
                TableJoin.of(conn, config, reads=Reads.PATHS))
    logger.info(f"Registered repository '{args.name}' (id: {repo_id})")
    if join is not None and config is not None:
        _warn_if_not_in_config(join, repo)
        # #1032 Q7: the estate card lists the backup sets.
        _remind_password_card(args, config, join.table(repo_id))
    logger.info(estate_card_reminder(args, f"so it names set {args.name}"))
    return 0


def _table_path_of(
    config: LCSASConfig | None, mirror: Path,
) -> Path | None:
    """The ``mirror_path`` of the one repository table whose mirror is the
    resolved path *mirror*; None when none is, or more than one."""
    from lcsas.config.table_join import resolved_path

    if config is None:
        return None
    found = [cfg.mirror_path for cfg in config.repositories.values()
             if resolved_path(cfg.mirror_path) == mirror]
    return found[0] if len(found) == 1 else None


def _refuse_registered_key(
    args: argparse.Namespace, conn: sqlite3.Connection, mirror: Path,
    held: list[Repository],
) -> None:
    """``repo add`` of a mirror holding the recorded key file of the
    active repositories *held*: name them, and how a table is joined to
    one (a scan by its key files, or a table named after it), unless a
    table already is."""
    from lcsas.config.table_join import Reads, TableJoin

    join = TableJoin.of(conn, _config_if_loadable(args), reads=Reads.NONE)
    each = " and ".join(
        f"'{r.name}' (id: {r.repo_id}, mirror: "
        f"{r.mirror_path or 'none recorded'})" for r in held)
    tables = [cfg.name for r in held
              if (cfg := join.table(r.repo_id)) is not None]
    if len(held) == 1 and tables:
        join_it = f" Its table in lcsas.toml is [repos.{tables[0]}]."
    else:
        word = join.ref(held[0].repo_id) if len(held) == 1 else "<its name>"
        join_it = (f" To join a [repos.<name>] table with this mirror to "
                   f"it, run 'lcsas scan' (it joins the table by its key "
                   f"files), or name the table [repos.{word}].")
    logger.error(
        f"The mirror {mirror} holds the key file the catalog records for "
        f"repository {each}, so it is that repository (or a copy of it), "
        f"and it is not registered again under a new id. Nothing was "
        f"registered.{join_it}"
    )


def _remind_password_card(
    args: argparse.Namespace, config: LCSASConfig, cfg: Any,
) -> None:
    """#1009: nothing said that a new repository's password needs a card.
    Only when lcsas.toml has its table (*cfg*, from the config join)
    with a password_file: without them both card commands refuse, and
    the warning above says what to add first."""
    from lcsas.cli.common import password_card_reminder

    if cfg is None or cfg.password_file is None:
        return
    split, _k, _n = config.repo_split(cfg.name)
    logger.info(password_card_reminder(args, cfg.name, split))


def _warn_if_not_in_config(join: TableJoin, repo: Repository) -> None:
    """#1009: a repository the config does not name is skipped by scan,
    and stage stops on it; say so when it is registered."""
    from lcsas.config.mirrors import missing_repo_table

    gap = missing_repo_table(join, repo)
    if gap is None:
        return
    until = ("Until then 'lcsas scan' skips it, and 'lcsas stage' refuses "
             "to stage" if gap.table is None else
             "Until then 'lcsas stage' refuses to stage")
    logger.warning(
        "%s. %s\n%s: it cannot check which of its snapshots have all "
        "their packs on discs.", gap.what(), gap.fix(), until,
    )


def cmd_repo_list(args: argparse.Namespace) -> int:
    """List registered repositories."""
    from lcsas.config.table_join import Reads, TableJoin
    from lcsas.db.repos import list_repos

    with _open_catalog(args, mode="read") as conn:
        repos = list_repos(conn)
        if not repos:
            logger.info("No repositories registered.")
            return 0
        join = TableJoin.of(conn, _config_if_loadable(args), reads=Reads.NONE)

    for repo in repos:
        logger.info(
            f"  {repo.name:<20} {repo.status:<8} {repo.repo_id}  "
            f"{repo.mirror_path}"
        )
        # #701: the folders lcsas.toml says are backed up into it.
        sources = _config_sources(join, repo)
        if sources:
            logger.info(f"    sources: {', '.join(sources)}")
    return 0


def _config_sources(join: TableJoin, repo: Repository) -> tuple[str, ...]:
    """The ``sources`` of the repository table of catalog *repo* (the
    config join, :meth:`TableJoin.table`)."""
    cfg = join.table(repo.repo_id)
    return cfg.sources if cfg is not None else ()


def _cmd_repo_set_status(
    args: argparse.Namespace, status: str
) -> tuple[int, Repository | None, bool, TableJoin | None]:
    """Shared implementation of `repo retire` / `repo activate` (#437).

    No confirmation prompt: unlike `repo remove --force`, which destroys
    pack and snapshot history, this only flips a flag and is reversible
    with the opposite verb.

    Returns ``(exit_code, repo, changed, join)``; *repo* is None when the
    repository could not be resolved, so callers can base follow-up
    advice on it without resolving it again.  *changed* is False when
    the repository already had *status*.  *join* is the config join
    made before the status changed (None when the word was not found),
    so ``repo retire`` can say which table it had while it was active.

    The word is found on the config join (:meth:`TableJoin.find`): a
    table name means its table's repository (#1160 decision 5), and a
    table named after a retired repository is refused (decision 13), so
    a retired repository is reached by its catalog ID.
    """
    from lcsas.config.table_join import Reads, TableJoin
    from lcsas.db.repos import REPO_STATUS_ACTIVE, set_repo_status

    db_path = _resolve_db_path(args)
    # _open_catalog's write mode (not mode="read"): a
    # v9 catalog has no `status` column yet, so it must be migrated before
    # the UPDATE — otherwise this would fail on exactly the catalogs that
    # most need retiring.
    with _open_catalog(args, db_path=db_path) as conn:
        join = TableJoin.of(conn, _config_if_loadable(args), reads=Reads.NONE)
        try:
            repo = join.find(args.repo_id)
        except ValueError as exc:
            logger.error(str(exc))
            return 1, None, False, None
        if repo is None:
            logger.error(f"Repository '{args.repo_id}' not found.")
            return 1, None, False, None
        if repo.status == status:
            logger.info(
                f"Repository '{repo.name}' ({repo.repo_id}) is already "
                f"{status}."
            )
            return 0, repo, False, join
        # #1156 review: the table named by the word must not hold another
        # repository's key files; and once active, the row is joined by
        # its name to the table of that name, unless that table's mirror
        # path places it on another row: that table must not hold
        # another repository's key file either (#1166 review).  Checked
        # before the status changes.
        doubt = None
        if status == REPO_STATUS_ACTIVE:
            doubt = (join.mirror_doubt(args.repo_id, repo)
                     or join.activation_doubt(repo))
        if doubt is not None:
            logger.error("%s Nothing was activated.", doubt)
            return 1, None, False, None
        repo = set_repo_status(conn, repo.repo_id, status)

    logger.info(f"Repository '{repo.name}' ({repo.repo_id}) is now {status}.")
    return 0, repo, True, join


def _warn_if_still_in_config(
    repo: Repository, cfg: RepositoryConfig | None, refused: bool = False,
) -> None:
    """Warn when a just-retired repository is still a live ``[repos.*]`` block.

    Retirement is a CATALOG fact; mirror-existence validation is a CONFIG
    one (``validate_config`` in config/settings.py makes a missing
    ``mirror_path`` a hard error, and scan/burn/verify/status gate on it
    via ``_validate_config_or_exit``).  So an owner who follows the
    meta-build key gate's advice — "`lcsas repo retire <repo>` if a mirror
    is gone for good" — gets a clean `meta build` and then walks into a
    hard config error on their next `scan`, because the dead mirror is
    still listed in lcsas.toml.  Close that loop here, where the owner
    actually is, rather than leaving it to be discovered mid-restore.

    *cfg* is its table on the config join made before the retirement
    (:meth:`TableJoin.table`), else the refused table that has its name
    (:meth:`TableJoin.named_table`), never a table of another repository
    that only shares its catalog name (#1156); None (no config, or one
    that does not load) says nothing: a successful retirement is never
    turned into a failure.  *refused*: the join refuses *cfg* now that
    the repository is retired (decision 13: it had its name only).
    """
    if cfg is None:
        return
    repo_name, table = repo.name, cfg.name
    mirror = cfg.mirror_path
    try:
        gone = not mirror.exists()
    except OSError:
        gone = True
    if gone:
        logger.warning(
            "Repository '%s' is still listed as [repos.%s] in your config, "
            "and its mirror %s is not there. Retirement is recorded in the "
            "catalog, not the config: until you remove that table, 'lcsas "
            "scan' and 'lcsas stage' fail with "
            "'mirror_path does not exist'.",
            repo_name, table, mirror,
        )
        return
    if refused:
        scan = (f" If its mirror {mirror} holds the key files of "
                f"'{repo_name}', 'lcsas scan' instead joins the table to it "
                f"by them and records its mirror path."
                if repo.encryption_key_id else "")
        # Activating it again is the line before (its word).  No 'repo
        # add' way out: the block was joined to this set by its name
        # until now, so it is this set's (#1166 review).
        logger.warning(
            "Its [repos.%s] table has its name, but no mirror path or "
            "catalog ID joins it to it, and a retired repository is never "
            "joined to a table by its name alone, so 'lcsas stage' and "
            "'lcsas meta build' refuse while the table is there.%s To keep "
            "it retired, remove the table.",
            table, scan,
        )
        return
    logger.info(
        "Its [repos.%s] table can stay in your config while you keep the "
        "mirror. If you delete the mirror, remove that table too: 'lcsas "
        "scan' and 'lcsas stage' fail with "
        "'mirror_path does not exist' while it names a mirror that is gone.",
        table,
    )


def cmd_repo_retire(args: argparse.Namespace) -> int:
    """Mark a repository retired: no longer backed up, its discs kept
    (#437)."""
    from lcsas.db.repos import REPO_STATUS_RETIRED

    rc, repo, changed, join = _cmd_repo_set_status(args, REPO_STATUS_RETIRED)
    if rc == 0:
        # #1156, decision 13: the word that finds it again once retired
        # (its catalog ID when a table has its name), on the join as it
        # is after the retirement; its table, on the join from before.
        after = (join.with_status(repo.repo_id, REPO_STATUS_RETIRED)
                 if repo is not None and join is not None else None)
        word = (after.ref(repo.repo_id)
                if repo is not None and after is not None else args.repo_id)
        logger.info(
            "Its packs, snapshots and discs are untouched: retirement "
            "records that it is no longer backed up, and a stage never "
            "burns it again. Re-enable with `lcsas repo activate %s`.",
            word,
        )
        if repo is not None:
            repo_name = repo.name
            # #959: the sentence every later disc and the estate card print.
            from lcsas.db.repos import retired_backup_sets
            with _open_catalog(args, mode="read",
                               db_path=_resolve_db_path(args)) as conn:
                for rs in retired_backup_sets(conn):
                    if rs.repo_id == repo.repo_id:
                        logger.info("Later discs and the estate card say: %s",
                                    rs.sentence())
                        _warn_retired_lacking(conn, rs.repo_id, word)
            cfg = (join.table(repo.repo_id) or join.named_table(repo.repo_id)
                   if join is not None else None)
            _warn_if_still_in_config(
                repo, cfg, refused=(after is not None and cfg is not None
                                    and cfg.name in after.refused))
            # #1009, #1032 Q7: the estate card names the retired sets.
            if changed:
                logger.info(estate_card_reminder(
                    args, f"so it says set {repo_name} is retired"))
    return rc


def _warn_retired_lacking(conn: Any, repo_id: str, name: str) -> None:
    """#1020: a stage never burns a retired repository again, so say
    which of its packs a location lacks, or no disc holds, while its
    mirror can still burn them."""
    from lcsas.db.queries import (
        DURABLE_VOLUME_STATUSES,
        get_packs_missing_at_location,
    )
    from lcsas.db.repos import locations_keeping_discs

    durable = ", ".join(f"'{s}'" for s in DURABLE_VOLUME_STATUSES)
    lacking = [(loc, k) for loc in locations_keeping_discs(conn)
               if (k := sum(1 for p in get_packs_missing_at_location(conn, loc)
                            if p.repo_id == repo_id))]
    unburned = int(conn.execute(
        f"""SELECT COUNT(*) FROM packs p
           WHERE p.repo_id = ? AND p.is_pruned = 0
             AND NOT EXISTS (
                 SELECT 1 FROM volume_packs vp
                 JOIN volumes v ON v.volume_id = vp.volume_id
                 WHERE vp.pack_id = p.pack_id AND v.status IN ({durable}))""",
        (repo_id,),
    ).fetchone()[0])
    if not lacking and not unburned:
        return
    what = " and ".join(f"{loc} lacks {k}" for loc, k in lacking)
    if what:
        what += " of its pack(s)"
        if unburned:
            what += f"; {unburned} are on no disc"
    else:
        what = f"{unburned} of its pack(s) are on no disc"
    # #1318: with collections, the stage of the location's collection
    # (its media type; --partial past its minimum fill): the set is
    # still in its repos list at this point.
    from lcsas.config.restage import next_stage_command, restage_command

    stages = [f"'{restage_command(loc)}'" for loc, _k in lacking]
    if unburned:
        stages.append(f"'{next_stage_command()}'")
    logger.warning(
        "Before you delete its mirror: %s. A stage never burns a retired "
        "repository again, so burn them now: run 'lcsas repo activate %s', "
        "then %s, burn, then 'lcsas repo retire %s' again.",
        what, name, " and ".join(stages), name,
    )


def cmd_repo_activate(args: argparse.Namespace) -> int:
    """Mark a retired repository active again (#437)."""
    from lcsas.db.repos import REPO_STATUS_ACTIVE

    rc, _repo, _changed, _join = _cmd_repo_set_status(
        args, REPO_STATUS_ACTIVE)
    return rc


def _burned_volume_labels(conn: Any, repo_id: str) -> list[str]:
    """Labels of the burned volumes holding a pack of *repo_id* (#962).

    Pruned packs count: a pack pruned from the mirror is still on its
    discs.  A volume counts as burned once it has left STAGING (a disc may
    exist from BURNING on, and DEPRECATED, CONSOLIDATING and DESTROYED
    volumes were all burned) or once any disc of it is recorded.
    """
    rows = conn.execute(
        """SELECT DISTINCT v.label FROM volumes v
           JOIN volume_packs vp ON vp.volume_id = v.volume_id
           JOIN packs p ON p.pack_id = vp.pack_id
           WHERE p.repo_id = ?
             AND (v.status != 'STAGING'
                  OR EXISTS (SELECT 1 FROM volume_copies c
                             WHERE c.volume_id = v.volume_id))
           ORDER BY v.label""",
        (repo_id,),
    ).fetchall()
    return [str(r[0]) for r in rows]


def cmd_repo_remove(args: argparse.Namespace) -> int:
    """Delete a repository from the catalog.

    Refused, with or without --force, once any of its packs is on a burned
    volume (#962): its id is on those discs, and a repository added again
    gets a new one, so every pack would be burned a second time under a
    second identity.  `repo retire` is the verb for a repository whose
    mirror is gone for good.  --force is for a repository whose packs are
    on no burned volume, such as one added by mistake.
    """
    from lcsas.config.table_join import Reads, TableJoin
    from lcsas.db.packs import list_packs
    from lcsas.db.repos import delete_repo
    from lcsas.db.snapshots import delete_snapshots_for_repo

    with _open_catalog(args) as conn:
        try:
            join = TableJoin.of(
                conn, _config_if_loadable(args), reads=Reads.NONE,
            )
            repo = join.find(args.repo_id)
        except ValueError as exc:
            logger.error(str(exc))
            return 1
        if repo is None:
            logger.error(f"Repository '{args.repo_id}' not found.")
            return 1
        doubt = join.mirror_doubt(args.repo_id, repo)
        if doubt is not None:
            logger.error("%s Nothing was deleted.", doubt)
            return 1

        burned = _burned_volume_labels(conn, repo.repo_id)
        if burned:
            shown = ", ".join(burned[:5]) + (", ..." if len(burned) > 5 else "")
            logger.error(
                f"Repository '{repo.name}' has packs on {len(burned)} burned "
                f"volume(s) ({shown}). Its catalog ID {repo.repo_id} is on "
                f"those discs, so it cannot be deleted from the catalog: "
                f"added again, it would get a new ID and every pack would be "
                f"burned a second time. Nothing was deleted. If its mirror "
                f"is gone for good, run `lcsas repo retire {repo.name}`, "
                f"which keeps its packs and snapshots."
            )
            return 1

        all_packs = list_packs(conn, repo_id=repo.repo_id, include_pruned=True)
        snap_count = conn.execute(
            "SELECT COUNT(*) FROM snapshots WHERE repo_id = ?",
            (repo.repo_id,),
        ).fetchone()[0]

        if all_packs and not args.force:
            logger.error(
                f"Repository '{repo.name}' has {len(all_packs)} pack(s) in "
                f"the catalog, none on a burned volume. Use --force to "
                f"delete them, its snapshots and the repository from the "
                f"catalog."
            )
            return 1

        if args.force:
            logger.warning("")
            logger.warning(
                "This deletes from the catalog: repository '%s', %d pack(s) "
                "and %d snapshot(s).",
                repo.name, len(all_packs), snap_count,
            )
            # Owner 2026-12-01 (#1032): --yes confirms without a terminal.
            if not getattr(args, "yes", False):
                try:
                    prompt = ("Type 'yes' to confirm deletion, or anything "
                              "else to cancel: ")
                    if not _confirm(prompt):
                        logger.info("Removal canceled.")
                        return 0
                except (EOFError, OSError):
                    logger.error(
                        "No terminal available for confirmation (redirected "
                        "input). Nothing was deleted. Run it from a "
                        "terminal, or add --yes to confirm without one."
                    )
                    return 1

        # Delete packs, snapshots, then the repository itself.  Packs must
        # be removed before the repository to satisfy FK constraints.
        staged: list[tuple[int, str]] = []
        if all_packs:
            # Only staged (never-burned) volumes can hold them here; each
            # one's used_bytes is recomputed once its links are gone.
            staged = [(int(r[0]), str(r[1])) for r in conn.execute(
                "SELECT DISTINCT v.volume_id, v.label FROM volumes v "
                "JOIN volume_packs vp ON vp.volume_id = v.volume_id "
                "JOIN packs p ON p.pack_id = vp.pack_id WHERE p.repo_id = ? "
                "ORDER BY v.label",
                (repo.repo_id,),
            ).fetchall()]
            conn.execute(
                "DELETE FROM volume_packs WHERE pack_id IN "
                "(SELECT pack_id FROM packs WHERE repo_id = ?)",
                (repo.repo_id,),
            )
            conn.execute(
                "DELETE FROM packs WHERE repo_id = ?", (repo.repo_id,)
            )
            from lcsas.db.volumes import update_used_bytes
            for volume_id, _label in staged:
                used = conn.execute(
                    "SELECT COALESCE(SUM(p.size_bytes), 0) FROM volume_packs vp "
                    "JOIN packs p ON p.pack_id = vp.pack_id "
                    "WHERE vp.volume_id = ?",
                    (volume_id,),
                ).fetchone()[0]
                update_used_bytes(conn, volume_id, int(used), commit=False)
        snap_count = delete_snapshots_for_repo(conn, repo.repo_id)
        # #573: the repository's recorded password split goes with it, under
        # its repo_id and under its name (splits recorded before #571).
        from lcsas.db.password_state import set_split
        set_split(conn, repo.repo_id, None, commit=False)
        delete_repo(conn, repo.repo_id)

    logger.info(
        f"Deleted repository '{repo.name}' from the catalog, with "
        f"{len(all_packs)} pack(s) and {snap_count} snapshot(s)."
    )
    if staged:
        logger.warning(
            "The ISO images of staged volume(s) %s still hold its packs. "
            "Run `lcsas session abort <session>` for their burn session and "
            "`lcsas stage` again before burning, or the discs will carry "
            "packs the catalog no longer records.",
            ", ".join(label for _vid, label in staged),
        )
    return 0
