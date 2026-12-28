"""#729: tier 3 keeps the files an earlier run finished.

A file already at its path with the node's size and mtime is kept and
none of its data is read, as tier 1 and rustic do.  The mtime may be up
to 2 seconds off: FAT stores times in 2-second steps (#787).  A file
that an interrupted run left only as its partial file, or one with
another size or mtime, is restored again.  ``resume=False``
(``--no-resume``) restores everything again.
"""

from __future__ import annotations

import collections
import hashlib
import os
from pathlib import Path
from typing import Any

import pytest

from lcsas.restore import restic_fallback as fb

from .tier3_repo_builder import PASSWORD, build_repo

_TREE = {
    "a.txt": b"alpha\n",
    "d1": {"b.txt": b"bravo\n" * 3, "d2": {"c.txt": b"charlie\n"}},
    "e.txt": [],  # an empty file: no blob
}
_MTIME = fb._parse_timestamp("2026-01-15T10:00:00.000000000Z")


def _restore(
    repo: Path, target: Path, monkeypatch: pytest.MonkeyPatch,
    *, resume: bool = True,
) -> tuple[fb.PurePythonRestorer, collections.Counter[str]]:
    """Restore *repo* into *target*; count the data blobs read, by blob."""
    restorer = fb.PurePythonRestorer(
        repo, password=PASSWORD, interactive=False, resume=resume,
    )
    reads: collections.Counter[str] = collections.Counter()
    real = fb.Repository.read_blob

    def spy(self: fb.Repository, blob_id: str) -> bytes:
        loc = self.index().get(blob_id)
        if loc is not None and loc.blob_type == "data":
            reads[blob_id] += 1
        return real(self, blob_id)

    monkeypatch.setattr(fb.Repository, "read_blob", spy)
    restorer.restore(target)
    monkeypatch.undo()
    assert restorer.failures == 0
    assert (target / "a.txt").read_bytes() == b"alpha\n"
    assert (target / "d1" / "b.txt").read_bytes() == b"bravo\n" * 3
    assert (target / "d1" / "d2" / "c.txt").read_bytes() == b"charlie\n"
    assert (target / "e.txt").read_bytes() == b""
    return restorer, reads


def _blob(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, Path]:
    repo = build_repo(tmp_path, _TREE)
    target = tmp_path / "out"
    _restorer, reads = _restore(repo, target, monkeypatch)
    assert len(reads) == 3  # the empty file has no blob
    return repo, target


def test_a_second_run_reads_no_data(
    restored: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, target = restored
    capsys.readouterr()
    restorer, reads = _restore(repo, target, monkeypatch)
    assert not reads
    assert restorer._resumed == 4
    err = capsys.readouterr().err
    assert "4 file(s) were already restored by an earlier run" in err
    assert "Restore complete." in err


def test_an_interrupted_file_is_restored_again(
    restored: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run stopped in this file: only its partial file is there."""
    repo, target = restored
    final = target / "d1" / "b.txt"
    partial = final.with_name(".lcsas-ffa0da5d885fba09.partial")
    final.unlink()
    partial.write_bytes(b"bra")
    _restorer, reads = _restore(repo, target, monkeypatch)
    assert set(reads) == {_blob(b"bravo\n" * 3)}
    assert not partial.exists()


@pytest.mark.parametrize(
    ("content", "mtime_offset"),
    [
        (b"other size\n", 0.0),       # wrong size, right mtime
        (b"BRAVO\n" * 3, 10.0),       # right size, mtime 10 s off
        (b"BRAVO\n" * 3, -3.0),       # right size, mtime 3 s early
    ],
)
def test_a_wrong_size_or_mtime_is_restored_again(
    restored: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
    content: bytes, mtime_offset: float,
) -> None:
    repo, target = restored
    path = target / "d1" / "b.txt"
    path.write_bytes(content)
    os.utime(path, (_MTIME, _MTIME + mtime_offset))
    _restorer, reads = _restore(repo, target, monkeypatch)
    assert set(reads) == {_blob(b"bravo\n" * 3)}


@pytest.mark.parametrize("mtime_offset", [-2.0, -1.0, 1.5, 2.0])
def test_an_mtime_within_two_seconds_is_kept(
    restored: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
    mtime_offset: float,
) -> None:
    """FAT (#787): the time is stored in 2-second steps."""
    repo, target = restored
    path = target / "d1" / "b.txt"
    os.utime(path, (_MTIME, _MTIME + mtime_offset))
    _restorer, reads = _restore(repo, target, monkeypatch)
    assert not reads


def test_a_link_in_place_of_the_file_is_not_taken_for_it(
    restored: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, target = restored
    path = target / "a.txt"
    elsewhere = target.parent / "elsewhere.txt"
    elsewhere.write_bytes(b"alpha\n")
    os.utime(elsewhere, (_MTIME, _MTIME))
    path.unlink()
    os.symlink(elsewhere, path)
    _restorer, reads = _restore(repo, target, monkeypatch)
    assert set(reads) == {_blob(b"alpha\n")}
    assert not path.is_symlink()


def test_a_stale_partial_beside_a_finished_file_is_removed(
    restored: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, target = restored
    partial = target / ".lcsas-18b7cb099a9ea3f5.partial"
    partial.write_bytes(b"left by a stopped run")
    # #1058: and one an earlier release left under the old name.
    old = target / "a.txt.lcsas-partial"
    old.write_bytes(b"left by an older release")
    _restorer, reads = _restore(repo, target, monkeypatch)
    assert not reads
    assert not partial.exists()
    assert not old.exists()


def test_no_resume_restores_everything_again(
    restored: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, target = restored
    restorer, reads = _restore(repo, target, monkeypatch, resume=False)
    assert len(reads) == 3
    assert restorer._resumed == 0


@pytest.mark.parametrize(
    "node",
    [
        {"mtime": "2026-01-15T10:00:00Z"},                    # no size
        {"size": 6},                                          # no mtime
        {"size": "6", "mtime": "2026-01-15T10:00:00Z"},       # size not int
        {"size": True, "mtime": "2026-01-15T10:00:00Z"},      # a bool
        {"size": 6, "mtime": "yesterday"},                    # bad mtime
    ],
)
def test_a_node_without_a_usable_size_or_mtime_is_never_skipped(
    tmp_path: Path, node: dict[str, Any],
) -> None:
    path = tmp_path / "f"
    path.write_bytes(b"alpha\n")
    os.utime(path, (_MTIME, _MTIME))
    assert not fb._already_restored(node, path)
    assert fb._already_restored(
        {"size": 6, "mtime": "2026-01-15T10:00:00Z"}, path
    )


def test_a_finished_file_has_the_length_of_its_content(tmp_path: Path) -> None:
    """#1219: a node's size is wrong for a file that changed while it was
    backed up: read again on every run.  With a blob not in the index
    the size is all there is."""
    path = tmp_path / "f"
    path.write_bytes(b"alpha\n")
    os.utime(path, (_MTIME, _MTIME))
    node = {"size": 99, "mtime": "2026-01-15T10:00:00Z",
            "content": ["a", "b"]}
    plain = fb.BlobLocation("p", 0, 32 + 2, "data")
    packed = fb.BlobLocation("p", 34, 900, "data", 4)
    assert fb._already_restored(node, path, {"a": plain, "b": packed})
    assert not fb._already_restored(node, path, {"a": plain})
    assert not fb._already_restored({**node, "size": 6}, path,
                                    {"a": plain, "b": plain})
    assert fb._already_restored({**node, "size": 6}, path, {"a": plain})


def test_times_are_set_where_utime_cannot_leave_a_link_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1063: on Windows ``os.utime(..., follow_symlinks=False)`` raises
    NotImplementedError before it touches the file.  The times of files
    and folders are still set, so a second run keeps every file."""
    real = os.utime

    def windows_utime(path: Any, times: Any = None, *,
                      follow_symlinks: bool = True) -> None:
        if not follow_symlinks:
            raise NotImplementedError(
                "utime: follow_symlinks unavailable on this platform")
        real(path, times)

    repo = build_repo(tmp_path, _TREE)
    target = tmp_path / "out"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(os, "utime", windows_utime)
        mp.setattr(os, "supports_follow_symlinks",
                   set(os.supports_follow_symlinks) - {real})
        _restore(repo, target, monkeypatch)
        for path in (target / "a.txt", target / "d1" / "d2" / "c.txt"):
            assert abs(path.stat().st_mtime - _MTIME) < 1
        restorer, reads = _restore(repo, target, monkeypatch)
    assert not reads
    assert restorer._resumed == 4


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0,
                    reason="root writes into a read-only folder")
def test_a_rerun_fills_a_read_only_folder(tmp_path: Path) -> None:
    """#1073: a file of a 0555 folder skipped by the first run (its disc
    was not there) is restored by the rerun; the folder ends 0555."""
    layout: dict[str, list[str]] = {}
    repo = build_repo(tmp_path, {"ro": {"a": b"alpha\n", "b": b"bravo\n"}},
                      pack_per_blob=True, layout=layout,
                      dir_modes={"ro": 0o555})
    (pack,) = layout["ro/b"]
    pack_file = repo / "data" / pack[:2] / pack
    away = tmp_path / "away"
    pack_file.rename(away)
    target = tmp_path / "out"
    try:
        first = fb.PurePythonRestorer(repo, password=PASSWORD,
                                      interactive=False)
        first.restore(target)
        assert first.failures == 1
        assert (target / "ro").stat().st_mode & 0o777 == 0o555
        away.rename(pack_file)
        second = fb.PurePythonRestorer(repo, password=PASSWORD,
                                       interactive=False)
        second.restore(target)
        assert second.failures == 0
        assert (target / "ro" / "b").read_bytes() == b"bravo\n"
        assert (target / "ro").stat().st_mode & 0o777 == 0o555
    finally:
        if (target / "ro").exists():
            (target / "ro").chmod(0o755)


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
@pytest.mark.parametrize("left_by_an_earlier_run", [False, True])
def test_a_folder_is_private_while_it_is_filled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    left_by_an_earlier_run: bool,
) -> None:
    """#1219: a 0700 folder was 0755 (by the umask) until its last file
    was restored: other users of the computer could read what was in it.
    As in tier 1, it has its own mode, plus the owner's 0700, from the
    start."""
    modes = {"private": 0o700, "shared": 0o750, "ro": 0o555}
    repo = build_repo(
        tmp_path, {name: {"f": name.encode()} for name in modes},
        dir_modes=modes)
    target = tmp_path / "out"
    if left_by_an_earlier_run:
        for name in modes:
            (target / name).mkdir(parents=True)
            (target / name).chmod(0o755)
    seen: dict[str, int] = {}
    real = fb.PurePythonRestorer._restore_file

    def spy(self: fb.PurePythonRestorer, node: dict[str, Any],
            path: Path) -> None:
        seen[path.parent.name] = path.parent.stat().st_mode & 0o777
        real(self, node, path)

    monkeypatch.setattr(fb.PurePythonRestorer, "_restore_file", spy)
    before = os.umask(0o022)
    try:
        restorer = fb.PurePythonRestorer(repo, password=PASSWORD,
                                         interactive=False)
        restorer.restore(target)
    finally:
        os.umask(before)
    try:
        assert restorer.failures == 0
        assert seen == {"private": 0o700, "shared": 0o750, "ro": 0o755}
        assert {name: (target / name).stat().st_mode & 0o777
                for name in modes} == modes
    finally:
        (target / "ro").chmod(0o755)


# ---------------------------------------------------------------------------
# #1192: a hardlinked file an earlier run restored is kept.  On FAT or
# exFAT (no hardlinks) the second name was restored as a copy; a resume
# removed that copy before it knew a link could be made, and had to read
# the data from the discs again.  Tier 1 (tree.c) checks first.
# ---------------------------------------------------------------------------

_SAME = b"one file, two names\n"
_HARDLINKED = {"inode": 7, "links": 2, "device_id": 1}


def _hardlinked_repo(tmp_path: Path) -> tuple[Path, Path]:
    """A repository whose h1 and h2 are one file (one blob, in a pack
    of its own: the tree is in another); returns it and the path of the
    data pack."""
    layout: dict[str, list[str]] = {}
    repo = build_repo(tmp_path, {"h1": _SAME, "h2": _SAME}, layout=layout,
                      pack_per_blob=True,
                      file_fields={"h1": _HARDLINKED, "h2": _HARDLINKED})
    assert layout["h1"] == layout["h2"] != layout[""]
    (pack,) = layout["h1"]
    return repo, repo / "data" / pack[:2] / pack


def _run(repo: Path, target: Path, mp: pytest.MonkeyPatch, *,
         link_fails: bool,
         calls: list[tuple[str, str]] | None = None,
         ) -> tuple[fb.PurePythonRestorer, int]:
    """Restore *repo* into *target*; return the restorer and how many
    data blobs it read.  *link_fails*: as on FAT, os.link raises EPERM.
    *calls*, when given, gets ("link", name) and ("unlink", name) for
    each os.link and os.unlink (Path.unlink calls it), by file name."""
    reads = collections.Counter[str]()
    real = fb.Repository.read_blob

    def spy(self: fb.Repository, blob_id: str) -> bytes:
        loc = self.index().get(blob_id)
        if loc is not None and loc.blob_type == "data":
            reads[blob_id] += 1
        return real(self, blob_id)

    mp.setattr(fb.Repository, "read_blob", spy)
    real_link = _no_link if link_fails else os.link
    real_unlink = os.unlink

    def link(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        if calls is not None:
            calls.append(("link", Path(dst).name))
        real_link(src, dst, *args, **kwargs)

    def unlink(path: Any, *args: Any, **kwargs: Any) -> None:
        if calls is not None:
            calls.append(("unlink", Path(path).name))
        real_unlink(path, *args, **kwargs)

    mp.setattr(os, "link", link)
    mp.setattr(os, "unlink", unlink)
    restorer = fb.PurePythonRestorer(repo, password=PASSWORD,
                                     interactive=False)
    restorer.restore(target)
    return restorer, sum(reads.values())


def _no_link(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
    """os.link on FAT or exFAT."""
    raise PermissionError(1, "Operation not permitted", str(dst))


def _touching_h1_h2(calls: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The os.link calls, and the os.unlink calls of h1 or h2."""
    return [c for c in calls if c[0] == "link" or c[1] in ("h1", "h2")]


def _partials(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir()
                  if p.name.endswith(".partial"))


def test_one_inode_number_of_two_files_is_no_hardlink(
    tmp_path: Path,
) -> None:
    """#1219: without a device_id, files of two file systems can have one
    inode number.  The content tells them apart; two names of one file
    are still a link."""
    fields: dict[str, object] = {"inode": 7, "links": 2}
    repo = build_repo(tmp_path, {"a": b"alpha\n", "b": b"bravo\n",
                                 "c": b"alpha\n"},
                      file_fields=dict.fromkeys("abc", fields))
    target = tmp_path / "out"
    for _run_nr in (1, 2):   # fresh, then a resume
        restorer = fb.PurePythonRestorer(repo, password=PASSWORD,
                                         interactive=False)
        restorer.restore(target)
        assert restorer.failures == 0
        assert (target / "a").read_bytes() == b"alpha\n"
        assert (target / "b").read_bytes() == b"bravo\n"
        assert os.path.samefile(target / "a", target / "c")
        assert not os.path.samefile(target / "a", target / "b")


def test_a_hardlink_copy_is_kept_when_links_fail(tmp_path: Path) -> None:
    """The review's case: run 1 restores h2 as a copy; the pack is then
    out of reach.  Run 2 keeps both files and reads nothing."""
    repo, pack = _hardlinked_repo(tmp_path)
    target = tmp_path / "out"
    with pytest.MonkeyPatch.context() as mp:
        first, _reads = _run(repo, target, mp, link_fails=True)
    assert first.failures == 0
    h1, h2 = target / "h1", target / "h2"
    assert not os.path.samefile(h1, h2)
    pack.rename(tmp_path / "away")
    calls: list[tuple[str, str]] = []
    with pytest.MonkeyPatch.context() as mp:
        second, reads = _run(repo, target, mp, link_fails=True, calls=calls)
    # Kept as it is: no link is even tried, nothing is removed.
    assert _touching_h1_h2(calls) == []
    assert second.failures == 0
    assert reads == 0
    assert second._resumed == 2
    assert h1.read_bytes() == _SAME
    assert h2.read_bytes() == _SAME
    assert not (target / "RESTORE_FAILURES.txt").exists()
    assert _partials(target) == []


def test_a_hardlink_an_earlier_run_made_is_kept(tmp_path: Path) -> None:
    repo, _pack = _hardlinked_repo(tmp_path)
    target = tmp_path / "out"
    with pytest.MonkeyPatch.context() as mp:
        first, _reads = _run(repo, target, mp, link_fails=False)
    assert first.failures == 0
    h1, h2 = target / "h1", target / "h2"
    assert os.path.samefile(h1, h2)
    inode = os.lstat(h2).st_ino
    calls: list[tuple[str, str]] = []
    with pytest.MonkeyPatch.context() as mp:
        second, reads = _run(repo, target, mp, link_fails=False,
                             calls=calls)
    assert second.failures == 0
    assert reads == 0
    # Kept, not removed and linked again (as before #1192).
    assert _touching_h1_h2(calls) == []
    assert second._resumed == 2
    assert os.lstat(h2).st_ino == inode
    assert os.path.samefile(h1, h2)


def test_another_file_at_a_hardlink_name_is_replaced_by_the_link(
    tmp_path: Path,
) -> None:
    """Not this snapshot's file: it is replaced, but only once the link
    exists (made under the partial name, then renamed)."""
    repo, _pack = _hardlinked_repo(tmp_path)
    target = tmp_path / "out"
    with pytest.MonkeyPatch.context() as mp:
        _run(repo, target, mp, link_fails=False)
    h1, h2 = target / "h1", target / "h2"
    h2.unlink()
    h2.write_bytes(b"another file\n")
    calls: list[tuple[str, str]] = []
    with pytest.MonkeyPatch.context() as mp:
        second, reads = _run(repo, target, mp, link_fails=False,
                             calls=calls)
    assert second.failures == 0
    assert reads == 0  # h1 kept; h2 is a link of it
    # The link is made under the partial name and renamed onto h2: h2
    # is never removed, so it is never missing (before #1192 it was
    # unlinked, then linked).
    partial = fb._partial_name("h2")
    assert ("unlink", "h2") not in calls
    assert ("link", "h2") not in calls
    assert ("link", partial) in calls
    assert os.path.samefile(h1, h2)
    assert h2.read_bytes() == _SAME
    assert _partials(target) == []


def test_a_link_that_cannot_be_made_leaves_the_name_as_it_was(
    tmp_path: Path,
) -> None:
    """#1192: nothing is removed before the new link exists."""
    restorer = fb.PurePythonRestorer(tmp_path, password=PASSWORD,
                                     interactive=False)
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.write_bytes(b"new\n")
    dst.write_bytes(b"old\n")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(os, "link", _no_link)
        assert not restorer._link_into_place(src, dst)
    assert dst.read_bytes() == b"old\n"
    assert _partials(tmp_path) == []
    assert restorer._link_into_place(src, dst)
    assert os.path.samefile(src, dst)
    assert _partials(tmp_path) == []
