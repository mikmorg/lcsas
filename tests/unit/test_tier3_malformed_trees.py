"""#1127: a tree blob or index file that passes its MAC but is not the
shape the reader takes never stops a tier-3 restore.

The MAC and the content hash say the bytes are what the backup program
wrote; when that is not a tree (a writer bug, format drift), the folder
or the item it describes is listed in RESTORE_FAILURES.txt as "badly
stored in the backup: <tree blob id>", the restore goes on, and it ends
"not all restored" (exit 4), as for a damaged pack.  No file is ever
left at its path half-written.  A field that only sets metadata (times,
mode, owner, attributes, hardlink numbers) is skipped as tier 1 skips
it: the data is restored.  An index file of the wrong shape is skipped
and named ("is corrupt"), as one that will not parse (#1064).

Found by the property tests of #1104 (tests/unit/test_property_
restic_json.py); these are the shapes, fixed.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from lcsas.restore import restic_fallback as fb
from lcsas.restore.standalone_builder import build_standalone

from .test_restic_fallback import _encrypt_with_master
from .tier3_repo_builder import PASSWORD, RawNode, build_repo

FAILURES = "RESTORE_FAILURES.txt"
_KEEP = b"this file is beside the damage\n"
_AFTER = b"after the damaged folder\n"
_KEEP_ID = hashlib.sha256(_KEEP).hexdigest()


def _add_blob_pack(repo: Path, plain: bytes, blob_id: str, btype: str) -> None:
    """A pack holding *plain* as one blob, and an index file naming it."""
    enc = _encrypt_with_master(plain)
    pack_id = hashlib.sha256(enc).hexdigest()
    (repo / "data" / pack_id[:2]).mkdir(parents=True, exist_ok=True)
    (repo / "data" / pack_id[:2] / pack_id).write_bytes(enc)
    _add_index(repo, json.dumps({"packs": [{"id": pack_id, "blobs": [{
        "id": blob_id, "type": btype, "offset": 0,
        "length": len(enc)}]}]}).encode())


def _add_index(repo: Path, doc: bytes) -> Path:
    path = repo / "index" / hashlib.sha256(doc).hexdigest()
    path.write_bytes(_encrypt_with_master(doc))
    return path


def _rows(target: Path) -> list[tuple[str, str, str]]:
    f = target / FAILURES
    if not f.is_file():
        return []
    lines = f.read_text(encoding="utf-8").splitlines()
    out = []
    for ln in lines[lines.index("path\treason\tblob_id") + 1:]:
        path, reason, blob = ln.split("\t")
        out.append((path, reason, blob))
    return out


def _restore(repo: Path, target: Path, **kw: object) -> fb.PurePythonRestorer:
    restorer = fb.PurePythonRestorer(repo, password=PASSWORD,
                                     interactive=False, **kw)  # type: ignore[arg-type]
    restorer.restore(target)
    return restorer


def _repo_with_folder(tmp_path: Path, doc: bytes) -> tuple[Path, str]:
    """A repository whose folder ``damaged`` has *doc* as its tree blob
    (MAC-valid, content hash right), between two good files."""
    tree_id = hashlib.sha256(doc).hexdigest()
    repo = build_repo(tmp_path, {
        "keep.txt": _KEEP,
        "damaged": RawNode({"type": "dir", "mode": 0o755, "subtree": tree_id}),
        "zz-after.txt": _AFTER,
    })
    _add_blob_pack(repo, doc, tree_id, "tree")
    return repo, tree_id


def _no_partial_files(folder: Path) -> None:
    left = [p for p in folder.rglob("*") if ".lcsas-" in p.name]
    assert not left, left


# ── A folder whose tree blob is not a tree ───────────────────────────


@pytest.mark.parametrize("doc", [
    b"null", b"[]", b"7", b'"nodes"',
    b"\x80", b"\x00" * 5, b"\x00" * 17, b"not json",
    b'{"nodes": 5}', b'{"nodes": {"name": "f"}}',
    b'{"nodes": [null]}', b'{"nodes": [{"name": "f", "type": "file"}, 3]}',
    b"[" * 100_000,
], ids=["null", "list", "number", "string", "not-utf-8", "nul5", "nul17",
        "not-json", "nodes-number", "nodes-object", "node-null",
        "node-number", "nested-too-deep"])
def test_a_folder_whose_tree_is_badly_stored_is_listed(
    tmp_path: Path, doc: bytes,
) -> None:
    repo, tree_id = _repo_with_folder(tmp_path, doc)
    target = tmp_path / "out"
    restorer = _restore(repo, target)  # returns: nothing escapes the walk
    assert (target / "keep.txt").read_bytes() == _KEEP
    assert (target / "zz-after.txt").read_bytes() == _AFTER
    assert restorer.failures == 1
    assert _rows(target) == [(
        f"{target / 'damaged'}/",
        f"badly stored in the backup: {tree_id}", tree_id)]
    assert not any((target / "damaged").iterdir())


@pytest.mark.parametrize("doc", [b"{}", b'{"nodes": null}', b'{"nodes": []}'])
def test_a_tree_with_no_nodes_is_an_empty_folder(tmp_path: Path, doc: bytes) -> None:
    """Absent or null (Go's empty list) is no node, as restic reads it."""
    repo, _tree_id = _repo_with_folder(tmp_path, doc)
    target = tmp_path / "out"
    restorer = _restore(repo, target)
    assert restorer.failures == 0, _rows(target)
    assert (target / "damaged").is_dir()


def test_strict_names_the_badly_stored_tree(tmp_path: Path) -> None:
    repo, tree_id = _repo_with_folder(tmp_path, b"null")
    with pytest.raises(fb.IntegrityError, match=f"tree {tree_id} is badly stored"):
        _restore(repo, tmp_path / "out", strict=True)


# ── An item whose record is badly stored ────────────────────────────


_FILE = {"type": "file", "mode": 0o644, "size": 5,
         "mtime": "2026-01-15T10:00:00Z"}


def _folder_of(nodes: list[dict[str, object]]) -> bytes:
    return json.dumps({"nodes": nodes}).encode()


@pytest.mark.parametrize("content", [
    "abc", 7, {"id": "x"}, [7], [{"id": "x"}], [["a"]], [None], [_KEEP_ID, 5],
    None, [],
], ids=["string", "number", "object", "id-number", "id-object", "id-list",
        "id-null", "good-then-bad", "null-with-size", "none-with-size"])
def test_a_file_whose_content_is_no_list_of_ids_is_listed(
    tmp_path: Path, content: object,
) -> None:
    """Listed before anything is written: no file, no partial file; the
    items beside it in the same folder are restored.  No content for a
    file whose size is 5 is badly stored too: restic never stores a
    non-empty file without content, so restoring it empty would lose its
    data silently (tier 1 wrote 5 zero bytes until #1133)."""
    doc = _folder_of([
        {**_FILE, "name": "a-before", "content": [_KEEP_ID], "size": len(_KEEP)},
        {**_FILE, "name": "bad", "content": content},
        {**_FILE, "name": "z-after", "content": [_KEEP_ID], "size": len(_KEEP)},
    ])
    repo, tree_id = _repo_with_folder(tmp_path, doc)
    target = tmp_path / "out"
    restorer = _restore(repo, target)
    folder = target / "damaged"
    assert (folder / "a-before").read_bytes() == _KEEP
    assert (folder / "z-after").read_bytes() == _KEEP
    assert not (folder / "bad").exists()
    _no_partial_files(target)
    assert restorer.failures == 1
    assert _rows(target) == [(
        str(folder / "bad"), f"badly stored in the backup: {tree_id}", "")]


def test_a_file_with_no_content_and_a_size_is_listed(tmp_path: Path) -> None:
    """No ``content`` at all, for a file whose size is 5: badly stored,
    as for ``[]`` and ``null`` above."""
    assert "content" not in _FILE
    doc = _folder_of([{**_FILE, "name": "bad"}])
    repo, tree_id = _repo_with_folder(tmp_path, doc)
    target = tmp_path / "out"
    restorer = _restore(repo, target)
    assert not (target / "damaged" / "bad").exists()
    _no_partial_files(target)
    assert restorer.failures == 1
    assert _rows(target) == [(
        str(target / "damaged" / "bad"),
        f"badly stored in the backup: {tree_id}", "")]


_ABSENT = object()


@pytest.mark.parametrize("content", [None, [], _ABSENT],
                         ids=["null", "empty-list", "absent"])
def test_a_zero_size_file_with_no_content_is_empty(
    tmp_path: Path, content: object,
) -> None:
    """A zero-size file with no content is a normal empty file:
    ``"content": null`` is Go's empty list (rustic and restic write
    ``[]``), and an absent one is the same."""
    node: dict[str, object] = {**_FILE, "name": "f", "size": 0}
    if content is not _ABSENT:
        node["content"] = content
    doc = _folder_of([node])
    repo, _tree_id = _repo_with_folder(tmp_path, doc)
    target = tmp_path / "out"
    restorer = _restore(repo, target)
    assert restorer.failures == 0, _rows(target)
    assert (target / "damaged" / "f").read_bytes() == b""


@pytest.mark.parametrize("subtree", [5, None, ["ab"], {"id": "ab"}, True])
def test_a_folder_whose_subtree_is_no_id_is_listed(
    tmp_path: Path, subtree: object,
) -> None:
    doc = _folder_of([
        {"name": "d", "type": "dir", "mode": 0o755, "subtree": subtree},
        {**_FILE, "name": "e", "content": [_KEEP_ID], "size": len(_KEEP)},
    ])
    repo, tree_id = _repo_with_folder(tmp_path, doc)
    target = tmp_path / "out"
    restorer = _restore(repo, target)
    assert (target / "damaged" / "e").read_bytes() == _KEEP
    assert restorer.failures == 1
    assert _rows(target) == [(
        f"{target / 'damaged' / 'd'}/",
        f"badly stored in the backup: {tree_id}", "")]


@pytest.mark.parametrize("field", [
    {"mtime": True}, {"mtime": 5}, {"mtime": ["x"]}, {"atime": {"a": 1}},
    {"mtime": "yesterday"}, {"mode": {"x": 1}}, {"mode": "rwx"},
    {"uid": "root", "gid": []},
    {"inode": [1], "links": 2}, {"inode": 9, "links": "2"},
    {"inode": 9, "links": 2, "device_id": {"d": 1}}, {"links": None},
    {"extended_attributes": 5}, {"extended_attributes": [None, 3, "x"]},
    {"extended_attributes": [{"name": 5, "value": 6}]},
    {"size": "big"}, {"size": None},
], ids=lambda f: "-".join(f))
def test_a_bad_metadata_field_is_skipped_and_the_file_restored(
    tmp_path: Path, field: dict[str, object],
) -> None:
    doc = _folder_of([
        {**_FILE, "name": "f", "content": [_KEEP_ID], "size": len(_KEEP), **field},
        {**_FILE, "name": "g", "content": [_KEEP_ID], "size": len(_KEEP), **field},
    ])
    repo, _tree_id = _repo_with_folder(tmp_path, doc)
    target = tmp_path / "out"
    restorer = _restore(repo, target)
    assert restorer.failures == 0, _rows(target)
    assert (target / "damaged" / "f").read_bytes() == _KEEP
    assert (target / "damaged" / "g").read_bytes() == _KEEP


@pytest.mark.parametrize("node", [
    {"name": "s", "type": "fifo", "device": 1 << 80},
    {"name": "s", "type": "fifo", "device": [1]},
    {"name": "l", "type": "symlink", "linktarget": 5},
    {"name": 5, "type": "file"},
    {"name": "t", "type": ["file"]},
], ids=["device-huge", "device-list", "linktarget-number", "name-number",
        "type-list"])
def test_other_bad_records_never_stop_the_restore(
    tmp_path: Path, node: dict[str, object],
) -> None:
    doc = _folder_of([node, {**_FILE, "name": "z", "content": [_KEEP_ID],
                             "size": len(_KEEP)}])
    repo, _tree_id = _repo_with_folder(tmp_path, doc)
    target = tmp_path / "out"
    _restore(repo, target)
    assert (target / "damaged" / "z").read_bytes() == _KEEP
    assert (target / "zz-after.txt").read_bytes() == _AFTER


def test_the_stage_walk_counts_a_badly_stored_record_as_missing(
    tmp_path: Path,
) -> None:
    """``missing_packs_by_snapshot`` (lcsas stage): a snapshot with a
    badly stored record is never called complete."""
    doc = _folder_of([{**_FILE, "name": "bad", "content": [7]}])
    repo, tree_id = _repo_with_folder(tmp_path, doc)
    restorer = fb.PurePythonRestorer(repo, password=PASSWORD, interactive=False)
    ((_snap, missing),) = restorer.missing_packs_by_snapshot(set())
    assert f"?tree:{tree_id}" in missing
    (tmp_path / "2").mkdir()
    repo2, tree2 = _repo_with_folder(tmp_path / "2", b"null")
    restorer = fb.PurePythonRestorer(repo2, password=PASSWORD, interactive=False)
    ((_snap, missing),) = restorer.missing_packs_by_snapshot(set())
    assert f"?tree:{tree2}" in missing


@pytest.mark.parametrize(("size", "listed"), [(5, True), (0, False)])
def test_the_stage_walk_and_a_file_with_no_content(
    tmp_path: Path, size: int, listed: bool,
) -> None:
    """No content for a file with data is missing data to the stage
    walk too; for a zero-size file it is not."""
    doc = _folder_of([{**_FILE, "name": "f", "size": size, "content": []}])
    repo, tree_id = _repo_with_folder(tmp_path, doc)
    restorer = fb.PurePythonRestorer(repo, password=PASSWORD, interactive=False)
    ((_snap, missing),) = restorer.missing_packs_by_snapshot(set())
    assert (f"?tree:{tree_id}" in missing) is listed


# ── Index files of the wrong shape ──────────────────────────────────


@pytest.mark.parametrize("doc", [
    {"packs": [], "supersedes": [[]]},
    {"packs": [], "supersedes": "abc"},
    {"packs": 5},
    {"packs": [{"id": ["x"], "blobs": []}]},
    {"packs": [{"id": "ab" * 32, "blobs": [{"id": {"x": 1}, "type": "data",
                                           "offset": 0, "length": 40}]}]},
    {"packs": [{"id": "ab" * 32, "blobs": [{"id": _KEEP_ID, "type": "data",
                                           "offset": "0", "length": 40}]}]},
    {"packs": [{"id": "ab" * 32, "blobs": [{"id": _KEEP_ID, "type": "data",
                                           "offset": -2, "length": 40}]}]},
    {"packs": [{"id": "ab" * 32, "blobs": [{"id": _KEEP_ID, "type": "data",
                                           "offset": 0, "length": True}]}]},
    {"packs": [{"id": "ab" * 32, "blobs": [{"id": _KEEP_ID, "type": 1,
                                           "offset": 0, "length": 40}]}]},
    {"packs": [{"id": "ab" * 32, "blobs": [{
        "id": _KEEP_ID, "type": "data", "offset": 0, "length": 40,
        "uncompressed_length": "9"}]}]},
    [], None,
], ids=["supersedes-list-of-lists", "supersedes-string", "packs-number",
        "pack-id-list", "blob-id-object", "offset-string", "offset-negative",
        "length-bool", "type-number", "ulen-string", "list", "null"])
def test_an_index_file_of_the_wrong_shape_is_skipped_and_named(
    tmp_path: Path, doc: object, capsys: pytest.CaptureFixture[str],
) -> None:
    files = {"keep.txt": _KEEP, "other.txt": b"another file\n"}
    repo = build_repo(tmp_path, dict(files), pack_per_blob=True,
                      index_per_pack=True)
    bad = _add_index(repo, json.dumps(doc).encode())
    target = tmp_path / "out"
    restorer = _restore(repo, target)
    assert restorer.failures == 0, _rows(target)
    for name, content in files.items():
        assert (target / name).read_bytes() == content
    assert (f"WARNING: index file {bad.name} is corrupt; skipping"
            in capsys.readouterr().err)


def test_an_index_with_null_lists_is_read(tmp_path: Path) -> None:
    """``null`` for a list is Go's empty list: no entries, not corrupt."""
    repo = build_repo(tmp_path, {"keep.txt": _KEEP}, pack_per_blob=True,
                      index_per_pack=True)
    _add_index(repo, b'{"packs": null, "supersedes": null}')
    _add_index(repo, json.dumps({"packs": [{"id": "ab" * 32,
                                            "blobs": None}]}).encode())
    target = tmp_path / "out"
    restorer = _restore(repo, target)
    assert restorer.failures == 0, _rows(target)
    assert (target / "keep.txt").read_bytes() == _KEEP


# ── The exit code ───────────────────────────────────────────────────


def test_cli_a_badly_stored_folder_ends_not_all_restored(tmp_path: Path) -> None:
    """Exit 4, as tier 1's for an item it lists (#872), and the folder
    is named in the heir's words."""
    repo, tree_id = _repo_with_folder(tmp_path, b"\x80")
    script = tmp_path / "python_reader.py"
    script.write_text(build_standalone())
    pw = tmp_path / "pw"
    pw.write_bytes(PASSWORD + b"\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("LCSAS_")}
    res = subprocess.run(
        [sys.executable, "-I", str(script), "--repo", str(repo),
         "--password-file", str(pw), "--restore-folder", str(tmp_path / "out"),
         "--interactive", "off"],
        capture_output=True, text=True, timeout=120, env=env, check=False)
    assert res.returncode == fb.EXIT_NOT_ALL_RESTORED, res.stderr
    assert "Traceback" not in res.stderr, res.stderr
    assert f"badly stored in the backup: {tree_id}" in res.stderr
    assert (tmp_path / "out" / "zz-after.txt").read_bytes() == _AFTER
