"""``lcsas config check``."""

from __future__ import annotations

import argparse
import stat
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
    from pathlib import Path

    from lcsas.config.settings import LCSASConfig
    from lcsas.config.table_join import TableJoin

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
    for name, cfg in sorted(config.repositories.items()):
        exposed = _others_can_read(cfg.password_file)
        if exposed is not None:
            logger.warning(
                "WARNING: repository '%s': other users of this computer can "
                "read its password file %s (mode %s). A password cannot be "
                "changed on discs already burned. Run: chmod 600 %s",
                name, cfg.password_file, exposed, cfg.password_file,
            )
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
    else:
        errors.extend(_config_check_catalog_file(args, config))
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


def _config_check_catalog_file(
    args: argparse.Namespace, config: LCSASConfig,
) -> list[str]:
    """``config check`` error for a catalog file that is damaged or no
    catalog (#1221).  :func:`_config_check_collections` says it for a
    config with collections; the other checks skip such a catalog.
    Nothing to say while there is no catalog; none is created here."""
    from lcsas.exceptions import CatalogError, CatalogUnreadableError

    try:
        with _open_catalog(args, mode="read",
                           db_path=_resolve_db_path(args, config)):
            return []
    except CatalogUnreadableError as e:
        return [str(e)]
    except CatalogError:
        return _no_catalog_in(_resolve_db_path(args, config))


def _no_catalog_in(db_path: Path) -> list[str]:
    """The error for a file at the catalog's path that opens as no
    catalog: an empty one, or another program's database (#1221).  None
    when no file is there."""
    if not db_path.is_file():
        return []
    return [f"The file at the catalog's path, {db_path}, is not an LCSAS "
            f"catalog: it is empty, another program's, or too old. If the "
            f"catalog is somewhere else, correct 'catalog' under [paths]."]


def _folders_above(path: Path) -> list[Path]:
    return list(path.parents)


def _others_can_read(path: Path | None) -> str | None:
    """The mode of the password file *path* ("0644") when its group or
    every user of this computer can read it, else None (#1299).

    A folder above it that the same users cannot enter protects it.  A
    file that is not there, or cannot be looked at, is reported by the
    checks that read it."""
    if path is None:
        return None
    try:
        real = path.resolve()
        mode = stat.S_IMODE(real.stat().st_mode)
        folders = [p.stat().st_mode for p in _folders_above(real)]
    except OSError:
        return None
    for read, enter in ((stat.S_IRGRP, stat.S_IXGRP),
                        (stat.S_IROTH, stat.S_IXOTH)):
        if mode & read and all(m & enter for m in folders):
            return f"{mode:04o}"
    return None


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
        if repo is not None and join.name_clash(key) is not None:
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
    errors += [join.unplaced_sentence(t) for t in join.unplaced_tables()]
    # #1186; stage, consolidate --execute and meta build refuse the same
    # (TableJoin.refuse_any, #1287).
    errors += [sentence for _t, sentence in join.name_clashes()]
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
    from lcsas.config.settings import (
        collection_password_errors,
        no_collection_warning,
        tables_in_no_collection,
    )
    from lcsas.exceptions import CatalogError, CatalogUnreadableError

    errors = collection_password_errors(config)
    # #1318: a repository no collection lists reaches no disc.  A
    # warning: the config is valid, and a set may be left out on purpose.
    outside = tables_in_no_collection(config)
    db_path = _resolve_db_path(args, config)
    with ExitStack() as stack:
        try:
            conn = stack.enter_context(
                _open_catalog(args, mode="read", db_path=db_path)
            )
        except CatalogUnreadableError as e:  # #968: there, but damaged
            return [*errors, str(e)]
        except CatalogError as e:
            if db_path.is_file():
                return [*errors, *_no_catalog_in(db_path)]
            # Pre-tag D4-4: the hint every other command gives (#1004): a
            # lost master catalog is rebuilt from the discs, not init'ed.
            logger.warning(
                "No catalog at %s: the collections' locations and "
                "repositories are not checked against it. Run this check "
                "again once the catalog is there.\nHint: %s", db_path,
                e.recovery_hint or _no_catalog_hint(db_path),
            )
            for name in outside:
                logger.warning("WARNING: %s", no_collection_warning(name))
            return errors
        from lcsas.config.table_join import Reads, TableJoin

        join = TableJoin.of(conn, config, reads=Reads.PATHS)
        for coll in config.collections.values():
            errors.extend(
                _collection_catalog_check(conn, config, coll, join)[1])
        for name in outside:
            if not _retired_table(join, name):
                logger.warning("WARNING: %s", no_collection_warning(name))
    return errors


def _retired_table(join: TableJoin, name: str) -> bool:
    """Whether the table *name* is a retired repository's: a collection
    must not list one, so it is in none on purpose (#1318)."""
    try:
        repo = join.find(name)
    except ValueError:
        return False
    return repo is not None and repo.status != "active"
