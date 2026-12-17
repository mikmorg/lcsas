"""A small synthetic restic repository for tier-3 (the Python reader) tests.

Not a test module itself (no ``test_`` prefix).  It builds a repository
with nested directories, one pack per call, and lets a test store a
blob's bytes as they should sit in the pack (for example a damaged zstd
frame whose index entry says "compressed").  The keys, password and
encryption come from ``test_restic_fallback`` so every tier-3 test uses
the same scheme.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Union

from lcsas.restore.restic_fallback import MasterKey

from .test_restic_fallback import (
    MASTER_ENCRYPT,
    MASTER_MAC_K,
    MASTER_MAC_R,
    PASSWORD,
    _encrypt_with_master,
    _make_key_file,
)

__all__ = [
    "PASSWORD", "Blob", "RawNode", "RawTree", "build_repo", "damage",
    "write_doc",
]


@dataclass(frozen=True)
class Blob:
    """One data blob: the bytes stored (before encryption) and its index entry.

    ``blob_id`` defaults to the SHA-256 of ``stored``.  Set
    ``uncompressed_length`` to mark the blob compressed in the index.
    """

    stored: bytes
    blob_id: str = ""
    uncompressed_length: int | None = None

    def id(self) -> str:
        return self.blob_id or hashlib.sha256(self.stored).hexdigest()


@dataclass(frozen=True)
class RawNode:
    """A node stored as given (its ``name`` comes from the tree key).

    For what rustic will not write: a device, which needs root to make,
    or a node whose ``type`` is unknown or missing.  It has no blobs.
    """

    node: dict[str, object]


@dataclass(frozen=True)
class RawTree:
    """A folder whose tree blob is *doc*, stored as given (MAC-valid,
    its id the SHA-256 of *doc*): for a tree blob that is not the shape
    of a tree (#1133)."""

    doc: bytes


def write_doc(repo: Path, sub: str, doc: object) -> str:
    """Write *doc* as JSON, encrypted with the test master key, to
    ``repo/sub/<id>`` (an index or snapshot file); return its name, the
    SHA-256 of the JSON.  *doc* is written as given, so a test can store
    a document of the wrong shape (#1127)."""
    raw = json.dumps(doc).encode()
    d = repo / sub
    d.mkdir(exist_ok=True)
    name = hashlib.sha256(raw).hexdigest()
    (d / name).write_bytes(_encrypt_with_master(raw))
    return name


def damage(path: Path, offset: int) -> None:
    """Flip every bit of the byte at *offset* of the file *path* (a
    negative offset counts from the end): a MAC over it then fails."""
    data = bytearray(path.read_bytes())
    data[offset] ^= 0xFF
    path.write_bytes(bytes(data))


#: A file is its content bytes (one plain blob) or a list of Blob.
#: A directory is a dict of name -> file or directory.
Tree = dict[str, Union[bytes, list[Blob], RawNode, RawTree, "Tree"]]


def build_repo(
    tmp_path: Path, tree: Tree, *, name: str = "repo",
    pack_per_blob: bool = False,
    layout: dict[str, list[str]] | None = None,
    index_per_pack: bool = False,
    dir_modes: dict[str, int] | None = None,
    file_fields: dict[str, dict[str, object]] | None = None,
    snapshots: list[dict[str, object]] | None = None,
    twin_packs: bool = False,
) -> Path:
    """Write a repository holding one snapshot of *tree*; return its path.

    All blobs go in one pack, or with *pack_per_blob* each blob in a
    pack of its own (to spread a snapshot over several discs).

    *layout*, when given, is filled with where each item's own blobs
    went: its path ("/"-joined; "" is the root folder) -> the pack id of
    each of its blobs, in order (a file's content blobs, a folder's tree
    blob).  With *index_per_pack* each pack gets an index file of its
    own, named ``index-<pack id>`` in *layout*.  *dir_modes* gives a
    folder (by its path) a mode other than 0o755.  *file_fields* adds
    fields to a file's node, by its path (``inode``, ``links``,
    ``device_id`` for a hardlink, #1192).  *snapshots*, when given,
    are the snapshot documents written instead of the one default
    snapshot, each with the tree of *tree* unless it names one (#1191).
    With *twin_packs* every pack is also stored under a second id (the
    SHA-256 of its bytes and b"twin"), listed in an index file of its
    own, so the index lists every blob in two packs (#1241); *layout*
    then maps ``twin-<pack id>`` to ``[<twin id>]``.
    """
    repo = tmp_path / name
    repo.mkdir()
    mk = MasterKey(encrypt=MASTER_ENCRYPT, mac_k=MASTER_MAC_K, mac_r=MASTER_MAC_R)
    _make_key_file(mk, PASSWORD, repo)

    packs: list[tuple[bytearray, list[dict[str, object]]]] = [(bytearray(), [])]
    seen: dict[str, int] = {}       # blob id -> index of its pack
    item_blobs: dict[str, list[str]] = {}

    def add_blob(stored: bytes, blob_id: str, btype: str,
                 ulen: int | None) -> None:
        if blob_id in seen:
            return
        if pack_per_blob and packs[-1][1]:
            packs.append((bytearray(), []))
        seen[blob_id] = len(packs) - 1
        pack, entries = packs[-1]
        enc = _encrypt_with_master(stored)
        entry: dict[str, object] = {
            "id": blob_id, "type": btype,
            "offset": len(pack), "length": len(enc),
        }
        if ulen is not None:
            entry["uncompressed_length"] = ulen
        entries.append(entry)
        pack.extend(enc)

    def add_tree(t: Tree, at: str = "") -> str:
        nodes: list[dict[str, object]] = []
        for nm, item in t.items():
            path = f"{at}/{nm}" if at else nm
            if isinstance(item, dict):
                nodes.append({"name": nm, "type": "dir",
                              "mode": (dir_modes or {}).get(path, 0o755),
                              "subtree": add_tree(item, path)})
                continue
            if isinstance(item, RawNode):
                nodes.append({"name": nm, **item.node})
                continue
            if isinstance(item, RawTree):
                tid = hashlib.sha256(item.doc).hexdigest()
                add_blob(item.doc, tid, "tree", None)
                item_blobs[path] = [tid]
                nodes.append({"name": nm, "type": "dir", "mode": 0o755,
                              "subtree": tid})
                continue
            blobs = [Blob(item)] if isinstance(item, bytes) else item
            for b in blobs:
                add_blob(b.stored, b.id(), "data", b.uncompressed_length)
            item_blobs[path] = [b.id() for b in blobs]
            size = sum(
                b.uncompressed_length if b.uncompressed_length is not None
                else len(b.stored)
                for b in blobs
            )
            nodes.append({
                "name": nm, "type": "file", "mode": 0o644,
                "mtime": "2026-01-15T10:00:00.000000000Z",
                "size": size,
                "content": [b.id() for b in blobs],
                **(file_fields or {}).get(path, {}),
            })
        doc = json.dumps({"nodes": nodes}).encode()
        tid = hashlib.sha256(doc).hexdigest()
        add_blob(doc, tid, "tree", None)
        item_blobs[at] = [tid]
        return tid

    root = add_tree(tree)

    index_packs: list[dict[str, object]] = []
    pack_ids: list[str] = []
    for pack, entries in packs:
        pack_id = hashlib.sha256(bytes(pack)).hexdigest()
        (repo / "data" / pack_id[:2]).mkdir(parents=True, exist_ok=True)
        (repo / "data" / pack_id[:2] / pack_id).write_bytes(bytes(pack))
        index_packs.append({"id": pack_id, "blobs": entries})
        pack_ids.append(pack_id)
    if layout is not None:
        for path, ids in item_blobs.items():
            layout[path] = [pack_ids[seen[b]] for b in ids]

    if twin_packs:
        twins: list[dict[str, object]] = []
        for (pack, entries), pack_id in zip(packs, pack_ids, strict=True):
            twin = hashlib.sha256(bytes(pack) + b"twin").hexdigest()
            (repo / "data" / twin[:2]).mkdir(parents=True, exist_ok=True)
            (repo / "data" / twin[:2] / twin).write_bytes(bytes(pack))
            twins.append({"id": twin, "blobs": entries})
            if layout is not None:
                layout[f"twin-{pack_id}"] = [twin]
        write_doc(repo, "index", {"packs": twins})
    if index_per_pack:
        for entry in index_packs:
            name = write_doc(repo, "index", {"packs": [entry]})
            if layout is not None:
                layout[f"index-{entry['id']}"] = [name]
    else:
        write_doc(repo, "index", {"packs": index_packs})
    if snapshots is None:
        write_doc(repo, "snapshots", {
            "time": "2026-01-15T10:30:00.000000000Z", "tree": root,
            "paths": ["/home/test"], "hostname": "testhost",
        })
    for snap in snapshots or []:
        write_doc(repo, "snapshots", {"tree": root, **snap})
    (repo / "config").write_bytes(_encrypt_with_master(json.dumps(
        {"version": 2, "id": "tier3-test", "chunker_polynomial": "3DA3358B4DC173"},
    ).encode()))
    return repo
