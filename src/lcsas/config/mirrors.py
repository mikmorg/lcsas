"""Where a repository's mirror is: the config owns the path (#958).

A repository's mirror path is in two places: the config's
``[repos.<name>] mirror_path`` and the catalog's
``repositories.mirror_path``.  The config is the one owner.  The catalog
column is a record of the last path ``lcsas scan`` saw (scan refreshes
it), read only where no config is in play, and blank in every disc copy
of the catalog, so a catalog rebuilt from discs has none.

Every command that opens a mirror finds it with :func:`mirror_path`, on
the config join (:class:`lcsas.config.table_join.TableJoin`): its
repository table's path, else the catalog's, and a worded refusal naming
both when they differ and the table's does not exist.
"""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from lcsas.exceptions import ConfigError

if TYPE_CHECKING:
    from lcsas.config.settings import RepositoryConfig
    from lcsas.config.table_join import TableJoin
    from lcsas.db.models import Repository


class MirrorPathError(ConfigError):
    """The config's mirror path does not exist and the catalog records
    another one: which is right is the owner's to say."""


def mirror_path(join: TableJoin, repo: Repository) -> Path | None:
    """Where *repo*'s mirror is, or None when nothing says.

    The ``mirror_path`` of its repository table (:meth:`TableJoin.table`)
    when it has one; else the path the catalog records (None when it is
    blank).  Raises :class:`MirrorPathError` when the table's path does
    not exist and the catalog records a different one; only a join that
    may read paths (``Reads.PATHS`` and up) looks: at ``Reads.NONE``
    nothing is read and the table's path is the answer.
    """
    return _mirror_of(join, repo, join.table(repo.repo_id))


def _mirror_of(
    join: TableJoin, repo: Repository, cfg: RepositoryConfig | None,
) -> Path | None:
    """:func:`mirror_path` of *repo* with *cfg* as its table."""
    from lcsas.config.table_join import Reads
    from lcsas.db.repos import same_mirror_path

    catalog = Path(repo.mirror_path) if repo.mirror_path else None
    if cfg is None:
        return catalog
    configured = cfg.mirror_path
    if (catalog is None or same_mirror_path(configured, catalog)
            or join.reads < Reads.PATHS or configured.exists()):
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
    join: TableJoin, repo_ids: set[str] | None = None,
) -> dict[str, Path]:
    """:func:`mirror_path` of every catalog repository (or only
    *repo_ids*), by repo_id.  A repository nothing places is left out."""
    paths: dict[str, Path] = {}
    for repo in join.repositories:
        if repo_ids is not None and repo.repo_id not in repo_ids:
            continue
        path = mirror_path(join, repo)
        if path is not None:
            paths[repo.repo_id] = path
    return paths


def _retired_table(
    join: TableJoin, repo: Repository,
) -> RepositoryConfig | None:
    """The table of retired *repo*: the one the join places on it, else
    the one that names it (:meth:`TableJoin.retired_table`: a table
    refused only because its name is *repo*'s, #1160 decision 6)."""
    return join.table(repo.repo_id) or join.retired_table(repo.repo_id)


def retired_mirror(join: TableJoin, repo: Repository) -> Path | None:
    """A retired repository's mirror while it can still be read (#1020):
    :func:`mirror_path`, with the table that names it when the join
    places none (the catalog's path when its table is gone), when it has
    a ``data/`` folder; else None."""
    try:
        path = _mirror_of(join, repo, _retired_table(join, repo))
    except ConfigError:
        path = Path(repo.mirror_path) if repo.mirror_path else None
    if path is None:
        return None
    try:
        return path if (path / "data").is_dir() else None
    except OSError:
        return None


def retired_mirror_line(
    join: TableJoin, repo: Repository, *,
    where: str = "a location", again: str = "run 'lcsas stage' and burn it",
) -> str:
    """What the owner can still do for retired *repo* (#1020): while its
    mirror is there, give *where* a disc of it the one way there is (it
    is active again for one stage); once it is gone, nothing.

    The commands name it the way ``--repo`` finds it
    (:meth:`TableJoin.ref`): its catalog name, or its catalog ID when a
    table of another repository has that name (#1156)."""
    path = retired_mirror(join, repo)
    if path is None:
        return "Its mirror is gone, so no new disc of it can be made."
    word = join.ref(repo.repo_id)
    return (f"Its mirror is still at {path}. To give {where} a disc of it, "
            f"{retired_table_step(join, repo)}, run 'lcsas repo activate "
            f"{word}', {again}, then run 'lcsas repo retire "
            f"{word}' and remove the table.")


def retired_table_step(join: TableJoin, repo: Repository) -> str:
    """"keep its [repos.X] table (with its password_file)" when its
    table is there (X: the real table name, or the table that names it),
    else "put back" the table of its catalog name; or, when another
    repository's table has that name (#1156), add one under a name no
    other table uses."""
    cfg = _retired_table(join, repo)
    if cfg is not None:
        return f"keep its [repos.{cfg.name}] table (with its password_file)"
    if join.ref(repo.repo_id) != repo.name:
        return ("add a [repos.<name>] table for it under a name no other "
                "table uses (with that mirror_path and its password_file)")
    return f"put back its [repos.{repo.name}] table (with its password_file)"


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
        #: The table name of its table when the table is there with no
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
    join: TableJoin, repo: Repository,
) -> MissingRepoTable | None:
    """What lcsas.toml lacks for the catalog repository *repo*, or None
    when its table (:meth:`TableJoin.table`) has a password_file."""
    cfg = join.table(repo.repo_id)
    if cfg is not None and cfg.password_file is not None:
        return None
    return MissingRepoTable(repo.name, repo.mirror_path,
                            None if cfg is None else cfg.name)


def missing_repo_tables(join: TableJoin) -> list[MissingRepoTable]:
    """:func:`missing_repo_table` of every repository that is not
    retired, by name.  A retired repository is never staged again
    (#1020), and its table may be gone on purpose."""
    from lcsas.db.repos import REPO_STATUS_RETIRED

    found = []
    for repo in sorted(join.repositories, key=lambda r: r.name):
        if repo.status == REPO_STATUS_RETIRED:
            continue
        gap = missing_repo_table(join, repo)
        if gap is not None:
            found.append(gap)
    return found
