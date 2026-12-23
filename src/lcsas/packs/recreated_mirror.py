"""A mirror that was made again at the same path is another repository (#1299).

The config join (:mod:`lcsas.config.table_join`) places a repository table
by its mirror path first.  So after ``rustic init`` at the path of a lost
mirror, ``scan`` registered the new repository's packs under the old
catalog row and offered to mark every old pack pruned, and ``stage`` said
only that the password had changed: new discs carried another repository's
keys, index and snapshots under the old set's name.

:func:`recreated_mirror_text` tells that from what an owner does to a
repository that is still the same one:

- **a password change** replaces the key file, and keeps the packs;
- **a prune** removes or repacks packs, and keeps the key file (and with a
  password change too, the snapshots of the backups kept);
- **a moved mirror**, or one put together from the discs, holds the
  packs and the key file;
- **a first scan** has no pack in the catalog to compare with.

So a mirror is another repository only when all of these are gone at once:
the recorded key file, every pack and every snapshot the catalog knows.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from pathlib import Path

from lcsas.db.models import Repository
from lcsas.exceptions import StagingError
from lcsas.packs.scanner import scan_mirror_packs


class RecreatedMirrorError(StagingError):
    """A repository's mirror holds another repository, so a stage would
    burn that one under this one's name."""


def _is_another_repository(
    conn: sqlite3.Connection, repo: Repository, mirror: Path,
) -> int:
    """How many packs the catalog knows of *repo* when *mirror* holds
    another repository, else 0 (the same one, or it cannot be told)."""
    from lcsas.utils.fs import read_repo_key_ids

    recorded = repo.encryption_key_id
    if not recorded:
        return 0
    try:
        key_ids = read_repo_key_ids(mirror)
    except OSError:
        return 0  # not readable: said by the checks that read it
    # The usual case ends here, with one listing of keys/.
    if not key_ids or recorded in key_ids or not (mirror / "data").is_dir():
        return 0
    known: set[str] = set()
    expected = 0
    for row in conn.execute(
            "SELECT sha256, is_pruned FROM packs WHERE repo_id = ?",
            (repo.repo_id,)):
        known.add(str(row[0]))
        expected += not row[1]
    if not expected:
        return 0  # a first scan, or every pack pruned: nothing to compare
    found = scan_mirror_packs(mirror)
    if found.errors or not known.isdisjoint(found.packs):
        return 0
    try:
        snapshots = [p.name for p in (mirror / "snapshots").iterdir()]
    except OSError:
        snapshots = []
    for (snapshot_id,) in conn.execute(
            "SELECT snapshot_id FROM snapshots WHERE repo_id = ?",
            (repo.repo_id,)):
        # rustic may list a shortened ID; the file has the whole one.
        if snapshot_id and any(n.startswith(snapshot_id) for n in snapshots):
            return 0
    return expected


def recreated_mirror_text(
    conn: sqlite3.Connection, repo: Repository, mirror: Path,
    table: str | None = None, word: str | None = None,
    collections: Sequence[str] = (),
) -> str | None:
    """Why *mirror* is not *repo*'s, and what to do, or None when it is
    (or cannot be told).  *table* is its repository table's name, *word*
    what a command finds it by (:meth:`~lcsas.config.table_join.TableJoin.ref`),
    *collections* the collections whose ``repos`` list names the table
    (#1314: the list must take the new name too, or the config no longer
    loads and no collection stages the new repository)."""
    packs = _is_another_repository(conn, repo, mirror)
    if not packs:
        return None
    block = f"[repos.{table or repo.name}]"
    lists = ""
    if collections:
        tables = [f"[collections.{name}]" for name in collections]
        named = (tables[0] if len(tables) == 1 else
                 ", ".join(tables[:-1]) + f" and {tables[-1]}")
        lists = (f"put the new name in place of '{table or repo.name}' in "
                 f"the repos list of {named}, ")
    retire = ("" if repo.status == "retired" else
              f"run 'lcsas repo retire {word or repo.name}', ")
    return (
        f"The mirror at {mirror} is not repository '{repo.name}' any more: "
        f"the key file recorded for it is gone, and so are all {packs} "
        f"pack(s) and every snapshot the catalog knows of it. It looks like "
        f"a new repository made at the same path ('rustic init'). Discs made "
        f"from it would carry the new repository under the old name. "
        f"If the old mirror still exists, or can be put together from its "
        f"discs, put it back at {mirror}. If it is lost and the new "
        f"repository takes its place: move the new one to another folder, "
        f"{retire}replace the {block} table with one of a new name for that "
        f"folder, {lists}and run 'lcsas repo add <new name> <new folder>'. "
        f"The old discs are kept and can still be restored."
    )
