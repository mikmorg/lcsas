"""Mirror damage: a pack file the mirror's index still needs is gone (#947).

``lcsas scan`` notices a pack the catalog knows that is no longer in the
mirror's ``data/``.  Two things look the same from the file list:

- **pruned**: rustic removed it.  The index no longer lists the pack, or
  lists it under ``packs_to_delete`` (rustic's two-step prune marks a
  pack first and deletes the file in a later prune).
- **damaged**: a disk fault, an fsck or a stray delete removed it.  The
  index still lists it as a live pack, so the repository still needs it.

Recording damage as a prune drops the pack from every later decision
(consolidation leaves it behind, and a lost tree pack takes a set's
snapshots off the next disc), so the two are told apart by reading the
index with the tier-3 Python reader, which needs the repository
password.  Index files only; no pack is read.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from lcsas.exceptions import StagingError
from lcsas.restore.restic_fallback import (
    PARSE_ERRORS,
    IntegrityError,
    MasterKey,
    Repository,
    quiet_log,
    repository_files,
    try_keys_with_file,
)
from lcsas.staging.builder import UNFINISHED_BACKUP_HINT, CorruptPacksError


class MirrorDamageError(StagingError):
    """A mirror lost pack files that its index still needs (#947)."""


def live_pack_ids(mirror_path: Path, password_file: Path) -> set[str]:
    """Pack IDs the mirror's index lists as live packs.

    Read from every index file that no other index file supersedes, under
    ``packs`` only: ``packs_to_delete`` (marked by a prune, deleted by a
    later one) are not live.

    Raises:
        ValueError: the password_file does not open the repository.
        IntegrityError: an index file cannot be read, named in the
            reader's words ("index file X failed authentication: ...",
            #1277).
        OSError: the ``index/`` folder cannot be listed.
    """
    password_data = password_file.read_bytes()
    with quiet_log():
        key: MasterKey | None
        try:
            key = try_keys_with_file(mirror_path / "keys", password_data)
        except IntegrityError:
            key = None
        if key is None:
            raise ValueError("the password_file does not open the repository")
        # Its own reading of the index files, not Repository.index(),
        # which keeps no pack without a blob and no file name.
        repo = Repository(mirror_path, key)
        index_dir = mirror_path / "index"
        docs: list[tuple[str, dict[str, Any]]] = []
        superseded: set[str] = set()
        for f in repository_files(index_dir):
            doc = _read_index_file(repo, f.name)
            docs.append((f.name, doc))
            superseded.update(doc.get("supersedes") or [])
    live: set[str] = set()
    for name, doc in docs:
        if name in superseded:
            continue
        for entry in doc.get("packs") or []:
            live.add(str(entry["id"]))
    return live


def _read_index_file(repo: Repository, name: str) -> dict[str, Any]:
    """The parsed index file *name*, or IntegrityError naming it, in the
    words the reader's own index load uses (#1277)."""
    why: str
    err: BaseException
    try:
        doc = repo.read_doc(f"index/{name}")
    except IntegrityError as exc:
        why, err = "failed authentication", exc
    except OSError as exc:
        why, err = "could not be read", exc
    except PARSE_ERRORS as exc:
        why, err = "is corrupt", exc
    else:
        if isinstance(doc, dict):
            return doc
        raise IntegrityError(
            f"index file {name} is corrupt: not a JSON object")
    raise IntegrityError(f"index file {name} {why}: {err}") from err


def discs_holding(
    conn: sqlite3.Connection, shas: Iterable[str],
) -> dict[str, list[str]]:
    """Pack SHA-256 -> labels of the burned volumes that hold it."""
    from lcsas.db.pack_copies import DURABLE_SQL

    held: dict[str, list[str]] = {}
    for sha in shas:
        rows = conn.execute(
            f"""SELECT v.label FROM volumes v
                JOIN volume_packs vp ON vp.volume_id = v.volume_id
                JOIN packs p ON p.pack_id = vp.pack_id
                WHERE p.sha256 = ? AND v.status IN {DURABLE_SQL}
                ORDER BY v.label""",
            (sha,),
        ).fetchall()
        held[sha] = [str(r[0]) for r in rows]
    return held


class CorruptMirrorPacksError(CorruptPacksError, StagingError):
    """``stage`` found packs in a mirror whose bytes are not their pack
    ID's (#1299): the message lists each with the discs that hold a good
    copy, and what to do with one on no disc."""

    def __init__(
        self, repo_name: str, corrupt: list[tuple[str, str]],
        discs: dict[str, list[str]],
    ) -> None:
        lines = [f"Mirror of '{repo_name}' is damaged: {len(discs)} pack "
                 f"file(s) are CORRUPT (the content does not match the pack "
                 f"ID in the file name):"]
        for sha, labels in sorted(discs.items()):
            where = (f"on disc(s) {', '.join(labels)}" if labels
                     else "on no disc")
            lines.append(f"  {sha}  (data/{sha[:2]}/{sha}, {where})")
        lines.append(f"{UNFINISHED_BACKUP_HINT} If they are still listed "
                     f"then, they are damaged:")
        lines.append("If you keep a remote copy of the repository (a cloud "
                     "bucket, another disk), copy these files back from it.")
        if any(discs.values()):
            lines.append("Copy a pack that is on a disc back from it over the "
                         "file in the mirror (the path shown, on both).")
        if not all(discs.values()):
            lines.append("For a pack on no disc a remote copy is the only "
                         "good one. Without one, move the file out "
                         "of the mirror (keep it), run 'rustic repair index', "
                         "and back up again with 'rustic backup --force': "
                         "what your files still hold is stored again.")
        lines.append("Then run 'rustic check --read-data', 'lcsas scan' and "
                     "'lcsas stage' again. See "
                     "docs/guides/occasional-tasks.md.")
        Exception.__init__(self, "\n".join(lines))
        self.recovery_hint = ""
        self.corrupt = corrupt


def damage_message(
    repo_name: str, discs: dict[str, list[str]], *, unreadable: bool = False,
    to_stage: bool = False,
) -> str:
    """The block ``scan`` and ``stage`` print for a damaged mirror.

    *discs* maps each lost pack to the labels of the discs holding it.
    *unreadable*: the pack file may be present but cannot be read (what
    ``stage`` sees when a tree cannot be read), not only missing.
    *to_stage*: the files are missing although this stage must copy them
    (the index was not read).
    """
    n = len(discs)
    what = "missing or unreadable" if unreadable else "missing"
    files = "pack file is" if n == 1 else "pack files are"
    them = "it" if n == 1 else "them"
    need = (f"this stage must copy {them}" if to_stage
            else f"its index still needs {them}")
    lines = [
        f"Mirror of '{repo_name}' is damaged: {n} {files} {what} but "
        f"{need}:"
    ]
    for sha, labels in sorted(discs.items()):
        where = (f"on disc(s) {', '.join(labels)}" if labels
                 else "on no disc")
        lines.append(f"  {sha}  (data/{sha[:2]}/{sha}, {where})")
    lines.append(
        "Copy each one back into the mirror's data/ folder (the path "
        "shown), from a remote copy of the repository or from a disc, then "
        "run 'rustic check', or repair the mirror; "
        f"until then new backups of '{repo_name}' may be incomplete."
    )
    return "\n".join(lines)
