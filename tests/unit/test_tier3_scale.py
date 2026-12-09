"""#1077: tier 3 at scale and on Windows.

- A folder tree deeper than Python's recursion limit is restored whole
  (the walk keeps its own stack; it used to stop with RecursionError).
- The index is built file by file into slotted records, so its memory
  per blob is well under the old figure.
- On Windows the target is written through its extended-length form
  (``\\\\?\\C:\\...``), as tier 1 does, and shown in the form given.
- Hardlinks are keyed by ``device_id`` and inode, as tier 1 keys them.
"""

from __future__ import annotations

import os
import sys
import tracemalloc
from pathlib import Path
from typing import Any

import pytest

from lcsas.restore import restic_fallback as fb

from .tier3_repo_builder import PASSWORD, RawNode, build_repo


def _restorer(repo: Path) -> fb.PurePythonRestorer:
    return fb.PurePythonRestorer(repo, password=PASSWORD, interactive=False)


def test_a_tree_deeper_than_the_recursion_limit_is_restored(
    tmp_path: Path,
) -> None:
    depth = sys.getrecursionlimit() + 100
    tree: dict[str, Any] = {"deepest.txt": b"at the bottom\n"}
    for _ in range(depth):
        tree = {"d": tree}
    tree["after.txt"] = b"after the deep folder\n"
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(depth * 4 + 1000)   # the builder recurses
    try:
        repo = build_repo(tmp_path, tree)
    finally:
        sys.setrecursionlimit(limit)
    out = tmp_path / "out"
    try:
        restorer = _restorer(repo)
        restorer.restore(out)
        assert restorer.failures == 0
        deepest = out.joinpath(*(["d"] * depth)) / "deepest.txt"
        assert deepest.read_bytes() == b"at the bottom\n"
        assert (out / "after.txt").read_bytes() == b"after the deep folder\n"
    finally:
        _remove_deep(out)


def _remove_deep(top: Path) -> None:
    """Remove *top* without recursion (pytest's own clean-up recurses)."""
    if not top.exists():
        return
    folders = [top]
    while (folders[-1] / "d").is_dir():
        folders.append(folders[-1] / "d")
    for folder in reversed(folders):
        for item in folder.iterdir():
            if not item.is_dir() or item.is_symlink():
                item.unlink()
        folder.rmdir()


def test_an_error_in_a_subfolder_reaches_its_parent_as_before(
    tmp_path: Path,
) -> None:
    """strict: the first error still stops the walk, from any depth."""
    layout: dict[str, list[str]] = {}
    repo = build_repo(tmp_path, {"a": {"b": {"c.txt": b"c\n"}}},
                      pack_per_blob=True, layout=layout)
    (pack,) = layout["a/b/c.txt"]
    (repo / "data" / pack[:2] / pack).unlink()
    restorer = fb.PurePythonRestorer(repo, password=PASSWORD,
                                     interactive=False, strict=True)
    with pytest.raises(FileNotFoundError):
        restorer.restore(tmp_path / "out")


# ── Index memory ────────────────────────────────────────────────────

_FILES, _PER_FILE = 10, 5000


def _index_doc(i: int) -> dict[str, Any]:
    return {"packs": [{"id": f"{i:02x}" + "a" * 62, "blobs": [
        {"id": f"{i:04x}{j:060x}", "type": "data", "offset": j * 100,
         "length": 100, "uncompressed_length": 200}
        for j in range(_PER_FILE)]}]}


def test_index_memory_per_blob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The parsed documents are not all kept while the map is built
    (about 480 bytes per blob at the peak before #1077, here 300)."""
    (tmp_path / "index").mkdir()
    for i in range(_FILES):
        (tmp_path / "index" / f"{i:064x}").write_bytes(b"-")
    monkeypatch.setattr(fb.PurePythonRestorer, "_read_json_file",
                        lambda self, path: _index_doc(int(path.name, 16)))
    restorer = fb.PurePythonRestorer(tmp_path, password=PASSWORD)
    tracemalloc.start()
    try:
        restorer._load_index()
        _now, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    blobs = _FILES * _PER_FILE
    assert restorer._blob_index is not None
    assert len(restorer._blob_index) == blobs
    assert peak / blobs < 380, peak / blobs
    loc = restorer._blob_index[f"{3:04x}{7:060x}"]
    assert (loc.pack_id, loc.offset, loc.length, loc.blob_type,
            loc.uncompressed_length) == (f"{3:02x}" + "a" * 62, 700, 100,
                                         "data", 200)
    assert not hasattr(loc, "__dict__")


# ── Windows long paths ──────────────────────────────────────────────


@pytest.mark.parametrize(("given", "want"), [
    ("C:\\r\\out", "\\\\?\\C:\\r\\out"),
    ("C:/r/./x/../out", "\\\\?\\C:\\r\\out"),
    ("\\\\server\\share\\out", "\\\\?\\UNC\\server\\share\\out"),
    ("\\\\?\\C:\\r\\out", "\\\\?\\C:\\r\\out"),
    ("\\\\.\\C:\\r\\out", "\\\\.\\C:\\r\\out"),
])
def test_extended_path(given: str, want: str) -> None:
    assert fb._extended_path(given) == want


def test_rows_show_the_target_as_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The walk writes through another spelling of the target (on
    Windows the \\\\?\\ form); what is said and listed uses the one
    given, as tier 1's do."""
    repo = build_repo(tmp_path, {"good": b"good\n", "..": b"dot dot\n",
                                 "sub": {"x\\q": b"bad escape\n"}})
    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real)
    target = real / "out"
    monkeypatch.setattr(fb, "_io_path", lambda t: alias / t.name)
    restorer = _restorer(repo)
    restorer.restore(target)
    assert (target / "good").read_bytes() == b"good\n"
    rows = (target / "RESTORE_FAILURES.txt").read_text()
    assert str(alias) not in rows
    assert f"{target}/..\tname refused" in rows
    assert f"{target}/sub/x\\q\tname refused" in rows


# ── Hardlinks ───────────────────────────────────────────────────────


def _linked(device_a: dict[str, int], device_b: dict[str, int]) -> dict[str, Any]:
    node = {"type": "file", "mode": 0o644, "inode": 4242, "links": 2,
            "size": 0, "content": [],
            "mtime": "2026-01-15T10:00:00.000000000Z"}
    return {"a": RawNode({**node, **device_a}),
            "b": RawNode({**node, **device_b})}


def test_hardlinks_are_keyed_by_device_id_not_device(tmp_path: Path) -> None:
    """``device`` is a device file's number: two links of one file that
    differ only there are still one file."""
    repo = build_repo(tmp_path, _linked({"device": 1}, {"device": 2}))
    out = tmp_path / "out"
    _restorer(repo).restore(out)
    assert os.stat(out / "a").st_ino == os.stat(out / "b").st_ino


def test_equal_inodes_on_two_device_ids_are_not_linked(tmp_path: Path) -> None:
    repo = build_repo(tmp_path, _linked({"device_id": 1}, {"device_id": 2}))
    out = tmp_path / "out"
    _restorer(repo).restore(out)
    assert os.stat(out / "a").st_ino != os.stat(out / "b").st_ino
