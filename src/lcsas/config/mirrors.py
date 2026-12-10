"""Where a repository's mirror is: the config owns the path (#958).

A repository's mirror path is in two places: the config's
``[repos.<name>] mirror_path`` and the catalog's
``repositories.mirror_path``.  The config is the one owner.  The catalog
column is a record of the last path ``lcsas scan`` saw (scan refreshes
it), read only where no config is in play, and blank in every disc copy
of the catalog, so a catalog rebuilt from discs has none.

Every command that opens a mirror with a config at hand finds it with
:func:`mirror_path`: the config's path, else the catalog's, and a worded
refusal naming both when they differ and the config's does not exist.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING

from lcsas.exceptions import ConfigError

if TYPE_CHECKING:
    from lcsas.config.settings import LCSASConfig, RepositoryConfig
    from lcsas.db.models import Repository


class MirrorPathError(ConfigError):
    """The config's mirror path does not exist and the catalog records
    another one: which is right is the owner's to say."""


def config_for_repo(
    config: LCSASConfig, name: str, catalog_path: str,
) -> RepositoryConfig | None:
    """The ``[repos.<key>]`` of a catalog repository, or None.

    Joined on the mirror path first (the catalog ``name`` may differ from
    the config key), then the name, then the name ignoring case.  A blank
    catalog path (a catalog rebuilt from discs) joins on the name alone:
    ``Path('')`` is the current folder, never a mirror.
    """
    from lcsas.db.repos import same_mirror_path

    if catalog_path:
        # Lexical first: no file system access while the path is the
        # same, so a stale mount cannot hang the join (#427).
        for cfg in config.repositories.values():
            if same_mirror_path(cfg.mirror_path, catalog_path):
                return cfg
        try:
            db_resolved = Path(catalog_path).resolve()
        except OSError:
            db_resolved = Path(catalog_path)
        for cfg in config.repositories.values():
            try:
                if cfg.mirror_path.resolve() == db_resolved:
                    return cfg
            except OSError:
                continue
    if name in config.repositories:
        return config.repositories[name]
    for key, cfg in config.repositories.items():
        if key.lower() == name.lower():
            return cfg
    return None


def mirror_path(config: LCSASConfig | None, repo: Repository) -> Path | None:
    """Where *repo*'s mirror is, or None when nothing says.

    The config's ``mirror_path`` when the config has the repository;
    else the path the catalog records (None when it is blank).  Raises
    :class:`MirrorPathError` when the config's path does not exist and
    the catalog records a different one.
    """
    from lcsas.db.repos import same_mirror_path

    catalog = Path(repo.mirror_path) if repo.mirror_path else None
    cfg = (config_for_repo(config, repo.name, repo.mirror_path)
           if config is not None else None)
    if cfg is None:
        return catalog
    configured = cfg.mirror_path
    if (catalog is None or same_mirror_path(configured, catalog)
            or configured.exists()):
        return configured
    raise MirrorPathError(
        f"Repository '{repo.name}': the config's [repos.{cfg.name}] "
        f"mirror_path is {configured}, which does not exist; the catalog "
        f"last saw the mirror at {catalog}. Nothing was done.",
        recovery_hint=(
            f"Set [repos.{cfg.name}] mirror_path to the folder the mirror "
            f"is in now (mount it if it is on a NAS), then run "
            f"'lcsas scan'."
        ),
    )


def mirror_paths(
    conn: sqlite3.Connection, config: LCSASConfig | None,
    repo_ids: set[str] | None = None,
) -> dict[str, Path]:
    """:func:`mirror_path` of every catalog repository (or only
    *repo_ids*), by repo_id.  A repository nothing places is left out."""
    from lcsas.db.repos import list_repos

    paths: dict[str, Path] = {}
    for repo in list_repos(conn):
        if repo_ids is not None and repo.repo_id not in repo_ids:
            continue
        path = mirror_path(config, repo)
        if path is not None:
            paths[repo.repo_id] = path
    return paths


def retired_mirror(config: LCSASConfig | None, repo: Repository) -> Path | None:
    """A retired repository's mirror while it can still be read (#1020):
    :func:`mirror_path` (the catalog's path when its table is gone), when
    it has a ``data/`` folder; else None."""
    try:
        path = mirror_path(config, repo)
    except ConfigError:
        path = Path(repo.mirror_path) if repo.mirror_path else None
    if path is None:
        return None
    try:
        return path if (path / "data").is_dir() else None
    except OSError:
        return None


def retired_mirror_line(
    config: LCSASConfig | None, repo: Repository, *,
    where: str = "a location", again: str = "run 'lcsas stage' and burn it",
) -> str:
    """What the owner can still do for retired *repo* (#1020): while its
    mirror is there, give *where* a disc of it the one way there is (it
    is active again for one stage); once it is gone, nothing."""
    path = retired_mirror(config, repo)
    if path is None:
        return "Its mirror is gone, so no new disc of it can be made."
    return (f"Its mirror is still at {path}. To give {where} a disc of it, "
            f"{retired_table_step(config, repo)}, run 'lcsas repo activate "
            f"{repo.name}', {again}, then run 'lcsas repo retire "
            f"{repo.name}' and remove the table.")


def retired_table_step(config: LCSASConfig | None, repo: Repository) -> str:
    """"put back its [repos.X] table (with its password_file)", or "keep"
    when the config still has it."""
    kept = (config is not None
            and config_for_repo(config, repo.name, repo.mirror_path) is not None)
    return (f"{'keep' if kept else 'put back'} its [repos.{repo.name}] table "
            "(with its password_file)")


class MissingRepoTable:
    """What lcsas.toml lacks for one active catalog repository (#1009).

    A repository registered with ``lcsas repo add`` but given no
    ``[repos.<name>]`` table, or a table with no ``password_file``:
    ``scan`` cannot list its snapshots (with no table it is not scanned
    at all), and ``stage`` refuses it, as it can neither prove its
    format readable nor check which of its snapshots have all their
    packs on discs.  ``repo add``, ``scan``, ``config check`` and
    ``stage`` all word it from here.
    """

    def __init__(self, name: str, mirror: str, table: str | None) -> None:
        #: The catalog name.
        self.name = name
        #: The mirror the catalog records ("" in a rebuilt catalog).
        self.mirror = mirror
        #: The config key of its table when the table is there with no
        #: password_file; None when there is no table.
        self.table = table

    def what(self) -> str:
        """What is missing, as one clause."""
        if self.table is None:
            return f"lcsas.toml has no [repos.<name>] table for '{self.name}'"
        return f"[repos.{self.table}] in lcsas.toml has no password_file"

    def fix(self) -> str:
        """What to add: the table to paste, or the key to set."""
        if self.table is not None:
            return f"Set password_file in [repos.{self.table}]."
        mirror = self.mirror or "<the folder of its mirror>"
        return (
            f"Add a [repos.<name>] table for '{self.name}' with its "
            f"password_file, for example:\n"
            f"  [repos.{self.name}]\n"
            f"  mirror_path = \"{mirror}\"\n"
            f"  password_file = \"<the file holding its password>\""
        )


def missing_repo_table(
    config: LCSASConfig, name: str, catalog_path: str,
) -> MissingRepoTable | None:
    """What lcsas.toml lacks for the catalog repository *name*, or None
    when its table (:func:`config_for_repo`) has a password_file."""
    cfg = config_for_repo(config, name, catalog_path)
    if cfg is not None and cfg.password_file is not None:
        return None
    return MissingRepoTable(name, catalog_path,
                            None if cfg is None else cfg.name)


def missing_repo_tables(
    conn: sqlite3.Connection, config: LCSASConfig,
) -> list[MissingRepoTable]:
    """:func:`missing_repo_table` of every repository that is not
    retired, by name.  A retired repository is never staged again
    (#1020), and its table may be gone on purpose."""
    from lcsas.db.repos import REPO_STATUS_RETIRED, list_repos

    found = []
    for repo in sorted(list_repos(conn), key=lambda r: r.name):
        if repo.status == REPO_STATUS_RETIRED:
            continue
        gap = missing_repo_table(config, repo.name, repo.mirror_path)
        if gap is not None:
            found.append(gap)
    return found
