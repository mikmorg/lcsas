"""``lcsas config check``."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
from typing import TYPE_CHECKING

from lcsas.cli.commands.stage import _collection_catalog_check
from lcsas.cli.common import (
    _load_config_opt,
    _log_no_config,
    _no_catalog_hint,
    _open_catalog,
    _resolve_db_path,
)
from lcsas.log import get_logger

if TYPE_CHECKING:
    from lcsas.config.settings import LCSASConfig
    from lcsas.config.table_join import TableJoin
    from lcsas.db.models import Repository

logger = get_logger()


def cmd_config_check(args: argparse.Namespace) -> int:
    """Validate a TOML configuration file."""
    import tomllib

    from lcsas.config.settings import (
        password_files_in_mirrors,
        unknown_toml_keys,
        validate_config,
    )

    config = _load_config_opt(args)
    if config is None:
        _log_no_config("config check")
        return 1
    errors = validate_config(config)
    # #1200: the commands that put mirrors on discs refuse this; the
    # check reports it as an error too.
    errors.extend(password_files_in_mirrors(config))
    # Every other command only warns about an unknown key, so a typo never
    # blocks it; the check is where a typo must not read as "valid" (#515).
    # load_config has already printed each one as a warning.
    with open(args.config, "rb") as f:
        raw = tomllib.load(f)
        if unknown_toml_keys(raw):
            errors.append(
                "unknown sections or keys (listed above): fix the typo or "
                "remove them"
            )
    if config.collections:
        errors.extend(_config_check_collections(args, config))
    defaults = raw.get("defaults")
    errors.extend(_config_check_default_location(
        args, config,
        explicit=isinstance(defaults, dict) and "location" in defaults,
    ))
    _warn_repo_names(args, config)
    errors.extend(_config_check_repo_tables(args, config))
    # #960, #1009: the owner text goes on every disc; meet each problem
    # here, not at the first stage.
    from lcsas.config.owner_text import owner_text_report
    report = owner_text_report(config)
    errors.extend(report.errors)
    for warning in report.warnings:
        logger.warning("%s", warning)

    if not errors:
        if not config.repositories:
            logger.warning(
                "No repositories configured yet: add a [repos.<name>] "
                "section with a mirror_path."
            )
        logger.info("Configuration is valid.")
        return 0

    for err in errors:
        logger.error(f"  {err}")
    return 1


def _config_check_default_location(
    args: argparse.Namespace, config: LCSASConfig, *, explicit: bool,
) -> list[str]:
    """``config check`` error for a ``[defaults] location`` the catalog
    does not know (#968): after ``location rename``, plain ``stage`` still
    stages for the old name and ``burn`` refuses it.  A default the config
    does not set (an install that stages by collection only) gets a
    warning instead.  Not checked when there is no catalog yet; the
    catalog is never created here."""
    from lcsas.db.locations import list_locations
    from lcsas.exceptions import CatalogError

    db_path = _resolve_db_path(args, config)
    try:
        with _open_catalog(args, mode="read", db_path=db_path) as conn:
            known = [loc.name for loc in list_locations(conn)]
    except CatalogError:
        return []
    name = config.default_location
    if name in known:
        return []
    registered = ", ".join(known) if known else "none"
    if not explicit:
        logger.warning(
            "The config sets no [defaults] location, so plain 'lcsas "
            "stage' and 'lcsas burn' use %s, which is not a registered "
            "location (registered: %s).", name, registered,
        )
        return []
    return [
        f"[defaults] location '{name}' is not a registered location "
        f"(registered: {registered}). If it was renamed, change the "
        f"config to the new name; otherwise register it with 'lcsas "
        f"location add {name}'."
    ]


def _warn_repo_names(args: argparse.Namespace, config: LCSASConfig) -> None:
    """Warn for a ``[repos.X]`` table whose mirror the catalog registered
    under another name (#968).

    New discs name a backup set by its config key, while the catalog and
    the discs already burned keep the name it was registered under: a
    table renamed in the config only splits one set into two names.  A
    warning, not an error: a key that differs from the catalog name is
    resolved by its mirror path on purpose (#687).  Nothing to check
    without a catalog.
    """
    from lcsas.config.table_join import Reads, TableJoin
    from lcsas.exceptions import CatalogError

    if not config.repositories:
        return
    db_path = _resolve_db_path(args, config)
    if not db_path.exists():
        return
    try:
        with _open_catalog(args, mode="read", db_path=db_path) as conn:
            join = TableJoin.of(conn, config, reads=Reads.NONE)
    except CatalogError:
        return  # no catalog yet, or one the collections check reports
    for key, repo_cfg in config.repositories.items():
        if key in join.refused:
            continue  # _config_check_repo_tables reports it
        repo = join.repository(key)
        if repo is not None and _name_clash(join, key, repo) is not None:
            continue  # _config_check_repo_tables reports it (#1186)
        if (repo is not None and repo.name != key
                and join.evidence(key) == "mirror path"):
            logger.warning(
                f"[repos.{key}]: its mirror {repo_cfg.mirror_path} is "
                f"registered in the catalog as '{repo.name}'. New discs "
                f"name the backup set '{key}' while the catalog and the "
                f"discs already burned name it '{repo.name}'. If the "
                f"table was renamed, rename it back to "
                f"[repos.{repo.name}]."
            )


def _name_clash(
    join: TableJoin, table: str, repo: Repository,
) -> Repository | None:
    """Another catalog repository whose catalog name is *table*, the
    name of the table joined to *repo* by its mirror path; None when
    there is none (#1186).  (The key-file step runs only in ``scan``,
    which then records the table's mirror path.)  The discs and the estate
    card name a backup set by its table name, so the two would share
    one name: the table kept after a retired repository's name, its
    mirror now a new repository's, is the way in.  A retired repository
    is named by its catalog name (RETIRED_SETS.txt, the retired lists);
    an active one with a table of its own by that table's name, so it is
    no clash."""
    from lcsas.db.repos import REPO_STATUS_RETIRED

    if join.evidence(table) != "mirror path":
        return None
    if repo.name == table:
        return None
    others = [r for r in join.repositories
              if r.name == table and r.repo_id != repo.repo_id
              and (r.status == REPO_STATUS_RETIRED
                   or join.table(r.repo_id) is None)]
    return others[0] if others else None


def _unplaced_table_error(join: TableJoin, table: str, mirror: str) -> str:
    """``config check``'s error for a table no catalog repository is
    joined to: it was never registered with ``repo add`` (#1184).  Scan
    skips it, so no disc holds it.  The table name is free for ``repo
    add``: a catalog name or ID equal to it would have placed or refused
    the table.  The scan is offered first only while a catalog repository
    that no table is joined to records a key file
    (:func:`~lcsas.config.table_join.scan_may_join`): a table renamed in a
    catalog rebuilt from discs is joined by its key files only at the
    scan.  A new mirror whose ``repo add`` was forgotten gets none."""
    from lcsas.config.table_join import NEW_SET_IF, scan_may_join, scan_sentence

    holders = set(join.config_names())
    scan = (f" {scan_sentence(f'its mirror {mirror}')}"
            if scan_may_join(join.repositories, holders) else "")
    return (
        f"[repos.{table}]: no catalog repository is joined to it (none has "
        f"its mirror path {mirror}, its name or its catalog ID), so 'lcsas "
        f"scan' and 'lcsas stage' leave it out: no disc holds its backups "
        f"or lists it.{scan} I{NEW_SET_IF[1:]}, register it with 'lcsas "
        f"repo add {table} {mirror}'."
    )


def _config_check_repo_tables(
    args: argparse.Namespace, config: LCSASConfig,
) -> list[str]:
    """``config check`` errors for a catalog repository the config has no
    ``[repos.<name>]`` table for, or no password_file in it (#1009): scan
    skips it and stage refuses it, so the config is not valid.  With
    ``allow_unverified_repo_format`` stage goes on, so only a warning.
    Retired repositories are left out.  A table the config join refuses
    is an error too: stage and meta build refuse it (#1160 decision 4).
    So is a table no catalog repository is joined to (never registered
    with ``repo add``, #1184: no disc holds it), and a table whose name is
    another catalog repository's (#1186: two backup sets with one name).
    Nothing to check without a catalog; the catalog is never created
    here."""
    from lcsas.config.mirrors import missing_repo_tables
    from lcsas.config.table_join import Reads, TableJoin
    from lcsas.exceptions import CatalogError

    db_path = _resolve_db_path(args, config)
    if not db_path.exists():
        return []
    try:
        with _open_catalog(args, mode="read", db_path=db_path) as conn:
            join = TableJoin.of(conn, config, reads=Reads.PATHS)
    except CatalogError:
        return []  # a damaged catalog: other checks report it
    gaps = missing_repo_tables(join)
    errors: list[str] = [join.refused[t] for t in sorted(join.refused)]
    errors += [_unplaced_table_error(
                   join, t, str(config.repositories[t].mirror_path))
               for t in join.unplaced_tables()]
    for table in sorted(config.repositories):
        repo = join.repository(table) if table not in join.refused else None
        other = (_name_clash(join, table, repo) if repo is not None
                 else None)
        if repo is not None and other is not None:
            errors.append(
                f"[repos.{table}] is catalog repository '{repo.name}' "
                f"({repo.repo_id}), joined by its {join.evidence(table)}, "
                f"but its name is the name of {other.status} catalog "
                f"repository '{other.name}' ({other.repo_id}): new discs "
                f"and the estate card would name two backup sets "
                f"'{table}'. Rename the table to [repos.{repo.name}].")
    for gap in gaps:
        base = (f"repository '{gap.name}' is registered in the catalog, "
                f"but {gap.what()}")
        if config.allow_unverified_repo_format:
            logger.warning(
                "%s: allow_unverified_repo_format is set, so 'lcsas stage' "
                "stages it without checking it. %s", base, gap.fix())
        else:
            errors.append(f"{base}: 'lcsas stage' refuses to stage. "
                          f"{gap.fix()}")
    return errors


def _config_check_collections(
    args: argparse.Namespace, config: LCSASConfig,
) -> list[str]:
    """``config check`` errors for the ``[collections.*]`` tables (#701).

    The loader has already checked that each collection names only
    configured repositories.  This adds the password files and, when the
    catalog exists, that each location and repository is registered.
    The catalog is never created here.
    """
    from lcsas.config.settings import collection_password_errors
    from lcsas.exceptions import CatalogError, CatalogUnreadableError

    errors = collection_password_errors(config)
    db_path = _resolve_db_path(args, config)
    with ExitStack() as stack:
        try:
            conn = stack.enter_context(
                _open_catalog(args, mode="read", db_path=db_path)
            )
        except CatalogUnreadableError as e:  # #968: there, but damaged
            return [*errors, str(e)]
        except CatalogError as e:
            # Pre-tag D4-4: the hint every other command gives (#1004): a
            # lost master catalog is rebuilt from the discs, not init'ed.
            logger.warning(
                "No catalog at %s: the collections' locations and "
                "repositories are not checked against it. Run this check "
                "again once the catalog is there.\nHint: %s", db_path,
                e.recovery_hint or _no_catalog_hint(db_path),
            )
            return errors
        for coll in config.collections.values():
            errors.extend(_collection_catalog_check(conn, config, coll)[1])
    return errors
