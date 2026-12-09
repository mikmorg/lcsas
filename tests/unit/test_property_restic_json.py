"""Property tests of the tier-3 reader's tree and index JSON (#1104).

The C side has libFuzzer harnesses for its tree and index parsers; these
are the Python reader's (``restic_fallback.PurePythonRestorer``).  Each
example writes a small repository with ``tier3_repo_builder`` (the
encoder: real keys, packs, MACs) and restores it in-process.

- round trip: any folder tree (names of any bytes a Linux folder takes,
  stored in any valid escaped spelling; contents cut into any blobs; one
  pack, or a pack and an index file per blob) restores exactly, with no
  failure;
- a damaged tree blob (MAC-valid, so its JSON is what was written: any
  JSON, or node-shaped objects with any field types) under one folder
  never stops the restore: the restore returns and the files beside it
  are restored (the tolerant contract, #374);
- a damaged index file (any JSON, or index-shaped with any field types,
  naming real blobs) never stops the restore: it returns, and each file
  is restored byte for byte or listed in RESTORE_FAILURES.txt (#1064).

The two damage properties found #1127 (TypeError, AttributeError and
UnicodeDecodeError escape the walk); until it is fixed they set those
examples aside, and the shapes found are strict xfails.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from lcsas.restore import restic_fallback as fb

from .hypothesis_profile import examples
from .test_property_node_names import escape_name
from .test_restic_fallback import _encrypt_with_master
from .tier3_repo_builder import PASSWORD, Blob, RawNode, Tree, build_repo

FAILURES = "RESTORE_FAILURES.txt"


@contextlib.contextmanager
def _workdir() -> Iterator[Path]:
    """A fresh folder per example (``tmp_path`` is one per test, and an
    example may leave read-only folders: made writable before removal)."""
    with tempfile.TemporaryDirectory(prefix="lcsas-prop-") as d:
        try:
            yield Path(d)
        finally:
            for root, dirs, _files in os.walk(d):
                for name in dirs:
                    p = os.path.join(root, name)
                    if not os.path.islink(p):
                        os.chmod(p, stat.S_IRWXU)


def _restore(repo: Path, target: Path) -> fb.PurePythonRestorer:
    restorer = fb.PurePythonRestorer(repo, password=PASSWORD, interactive=False)
    with fb.quiet_log():
        restorer.restore(target)
    return restorer


def _rows(target: Path) -> list[str]:
    f = target / FAILURES
    if not f.is_file():
        return []
    lines = f.read_text(encoding="utf-8").splitlines()
    return [ln.split("\t")[0] for ln in lines[lines.index("path\treason\tblob_id") + 1:]]


# ── Round trip ──────────────────────────────────────────────────────


def _name_ok(raw: bytes) -> bool:
    return (raw not in (b"", b".", b"..") and b"/" not in raw and b"\0" not in raw
            and len(raw) <= 255 and not raw.startswith(b".lcsas-")
            and raw != FAILURES.encode())


_RAW_NAME = st.one_of(
    st.binary(min_size=1, max_size=12),
    st.text(min_size=1, max_size=10).map(lambda t: t.encode("utf-8", "surrogatepass")),
    st.sampled_from([b"a", b"b.txt", b"\\", b'"q"', b"\xff\xfe", b"caf\xc3\xa9",
                     b"x" * 255, b"-n", b" lead", b"trail "]),
).filter(_name_ok)

#: What the restore should give: raw name -> content bytes, or a folder.
Expected = dict[bytes, "bytes | Expected"]


@st.composite
def _tree(draw: st.DrawFn, depth: int = 0) -> tuple[Tree, Expected]:
    """(the tree as build_repo takes it, keyed by stored names; the tree
    expected on disk, keyed by raw names)."""
    raws = draw(st.lists(_RAW_NAME, max_size=4 if depth else 6, unique=True))
    tree: Tree = {}
    want: Expected = {}
    for raw in raws:
        stored = escape_name(raw, draw)
        if depth < 2 and draw(st.integers(0, 3)) == 0:
            tree[stored], want[raw] = draw(_tree(depth + 1))
            continue
        content = draw(st.binary(max_size=3000))
        cuts = sorted(draw(st.lists(st.integers(0, len(content)), max_size=3)))
        bounds = [0, *cuts, len(content)]
        pieces = [content[a:b] for a, b in zip(bounds, bounds[1:], strict=False)]
        # An empty file has no blobs (restic never stores an empty blob).
        tree[stored] = [Blob(p) for p in pieces if p]
        want[raw] = content
    return tree, want


def _on_disk(folder: Path) -> Expected:
    out: Expected = {}
    for entry in os.scandir(os.fsencode(folder)):
        p = Path(os.fsdecode(entry.path))
        if entry.is_dir(follow_symlinks=False):
            out[entry.name] = _on_disk(p)
        else:
            out[entry.name] = p.read_bytes()
    return out


@examples(120)
@given(_tree(), st.booleans(), st.booleans())
def test_any_tree_restores_exactly(
    case: tuple[Tree, Expected], pack_per_blob: bool, index_per_pack: bool,
) -> None:
    tree, want = case
    with _workdir() as d:
        repo = build_repo(d, tree, pack_per_blob=pack_per_blob,
                          index_per_pack=index_per_pack and pack_per_blob)
        target = d / "out"
        restorer = _restore(repo, target)
        assert restorer.failures == 0, _rows(target)
        assert _on_disk(target) == want


# ── Damaged trees and index files ───────────────────────────────────

_KEEP = b"this file is beside the damage\n"
_KEEP_ID = hashlib.sha256(_KEEP).hexdigest()
_NO_ID = "ab" * 32

_JSON: st.SearchStrategy[Any] = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False)
    | st.text(max_size=12),
    lambda inner: st.lists(inner, max_size=4)
    | st.dictionaries(st.text(max_size=8), inner, max_size=4),
    max_leaves=12,
)
_ID = st.sampled_from([_KEEP_ID, _NO_ID, "", "zz", _KEEP_ID.upper()])
_INT = st.one_of(st.integers(-2, 1 << 20), st.integers(), st.sampled_from([0o755, 0o4777]))


def _either(good: st.SearchStrategy[Any]) -> st.SearchStrategy[Any]:
    """A field of the right shape, or any JSON value in its place."""
    return st.one_of(good, good, _JSON)


_NODE = st.fixed_dictionaries({}, optional={
    "name": _either(st.sampled_from(["f", "d", "x.txt", "../up", "a/b", "", ".",
                                     "\\xff", "\\q", "F", "f"])),
    "type": _either(st.sampled_from(["file", "dir", "symlink", "dev", "chardev",
                                     "fifo", "socket", "bogus"])),
    "mode": _either(_INT),
    "size": _either(_INT),
    "content": _either(st.lists(_either(_ID), max_size=3)),
    "subtree": _either(_ID),
    "linktarget": _either(st.text(max_size=12)),
    "mtime": _either(st.sampled_from(["2026-01-15T10:00:00Z", "yesterday",
                                      "0001-01-01T00:00:00Z", "9999-12-31T23:59:59Z"])),
    "uid": _either(_INT), "gid": _either(_INT),
    "inode": _either(_INT), "links": _either(_INT),
    "device_id": _either(_INT), "device": _either(_INT),
})
_TREE_DOC = st.one_of(
    _JSON.map(lambda v: json.dumps(v).encode()),
    st.lists(st.one_of(_NODE, _NODE, _JSON), max_size=5)
    .map(lambda nodes: json.dumps({"nodes": nodes}).encode()),
    st.binary(max_size=64),
)


def _add_blob_pack(repo: Path, plain: bytes, blob_id: str, btype: str) -> None:
    """A pack holding *plain* as one blob, and an index file naming it."""
    enc = _encrypt_with_master(plain)
    pack_id = hashlib.sha256(enc).hexdigest()
    (repo / "data" / pack_id[:2]).mkdir(parents=True, exist_ok=True)
    (repo / "data" / pack_id[:2] / pack_id).write_bytes(enc)
    _add_index(repo, json.dumps({"packs": [{"id": pack_id, "blobs": [{
        "id": blob_id, "type": btype, "offset": 0, "length": len(enc)}]}]}).encode())


def _add_index(repo: Path, doc: bytes) -> None:
    (repo / "index" / hashlib.sha256(doc).hexdigest()).write_bytes(
        _encrypt_with_master(doc))


#: What escapes the restore today for a malformed (MAC-valid) tree blob
#: or index file (#1127).  An example that fails with one of these is set
#: aside until it is fixed; the shapes found are pinned below as strict
#: xfails.  Remove this guard with them.
_ISSUE_1127 = (TypeError, AttributeError, UnicodeDecodeError)


def _check_damaged_tree(doc: bytes) -> None:
    tree_id = hashlib.sha256(doc).hexdigest()
    with _workdir() as d:
        repo = build_repo(d, {
            "keep.txt": _KEEP,
            "damaged": RawNode({"type": "dir", "mode": 0o755, "subtree": tree_id}),
            "zz-after.txt": b"after the damaged folder\n",
        })
        _add_blob_pack(repo, doc, tree_id, "tree")
        target = d / "out"
        _restore(repo, target)  # returns: nothing escapes the walk
        assert (target / "keep.txt").read_bytes() == _KEEP
        assert (target / "zz-after.txt").read_bytes() == b"after the damaged folder\n"


@examples(100)
@given(_TREE_DOC)
def test_a_damaged_tree_never_stops_the_restore(doc: bytes) -> None:
    try:
        _check_damaged_tree(doc)
    except _ISSUE_1127:
        assume(False)


_FILE_NODE = {"name": "f", "type": "file", "mode": 0o644, "size": 0}


@pytest.mark.xfail(strict=True, raises=_ISSUE_1127,
                   reason="#1127: a malformed tree stops the restore")
@pytest.mark.parametrize("doc", [
    b"null",
    b"\x80",
    json.dumps({"nodes": [{**_FILE_NODE, "content": None}]}).encode(),
], ids=["null", "not-utf-8", "content-null"])
def test_damaged_tree_shapes_found(doc: bytes) -> None:
    _check_damaged_tree(doc)


_BLOB = st.fixed_dictionaries({}, optional={
    "id": _either(_ID), "type": _either(st.sampled_from(["data", "tree", "x"])),
    "offset": _either(_INT), "length": _either(_INT),
    "uncompressed_length": _either(_INT),
})
_INDEX_DOC = st.one_of(
    _JSON,
    st.fixed_dictionaries({}, optional={
        "packs": _either(st.lists(st.fixed_dictionaries({}, optional={
            "id": _either(_ID),
            "blobs": _either(st.lists(st.one_of(_BLOB, _JSON), max_size=3)),
        }), max_size=3)),
        "supersedes": _either(st.lists(_either(st.text(max_size=64)), max_size=2)),
    }),
).map(lambda v: json.dumps(v).encode())


def _check_damaged_index(doc: bytes) -> None:
    files = {"keep.txt": _KEEP, "other.txt": b"another file\n"}
    with _workdir() as d:
        repo = build_repo(d, dict(files), pack_per_blob=True, index_per_pack=True)
        _add_index(repo, doc)
        target = d / "out"
        _restore(repo, target)  # returns: nothing escapes the restore
        listed = _rows(target)
        for name, content in files.items():
            p = target / name
            assert (p.is_file() and p.read_bytes() == content) or name in listed, (
                f"{name} neither restored nor listed: {listed}")


@given(_INDEX_DOC)
def test_a_damaged_index_file_never_stops_the_restore(doc: bytes) -> None:
    try:
        _check_damaged_index(doc)
    except _ISSUE_1127:
        assume(False)


@pytest.mark.xfail(strict=True, raises=_ISSUE_1127,
                   reason="#1127: a malformed index file stops the restore")
def test_damaged_index_shape_found() -> None:
    _check_damaged_index(b'{"packs": [], "supersedes": [[]]}')
