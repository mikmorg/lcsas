"""verify.sh's first check: the restored tree is exactly alpha's newest backup (#1223).

``tests/e2e/cdemu_blind_restore/tree_manifest.py`` records a tree (path,
type, link target, SHA-256) and compares a restore with it.  The old
check compared basenames and hashes, one way only: a restore of the
older backup passed whenever the newer one only added files, and a
deleted file still there, an extra file, a file in the wrong folder or a
flattened tree went unseen (g-blind-harness-1, -8).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
HARNESS = REPO_ROOT / "tests" / "e2e" / "cdemu_blind_restore"
sys.path.insert(0, str(HARNESS))
import tree_manifest  # noqa: E402

# Where a restore puts the backed-up folder: its full path, under the
# folder restored into.
BACKED_UP = "var/lib/lcsas-blind-test/sources/alpha"


def _tree(root: Path) -> Path:
    """A small tree with each kind of entry the blind fixture has."""
    (root / "private").mkdir(parents=True)
    os.chmod(root / "private", 0o700)
    (root / "private" / "note.txt").write_bytes(b"note")
    (root / "file_000.bin").write_bytes(b"zero" * 100)
    (root / "file_001.bin").write_bytes(b"one" * 100)
    (root / "link-to-file_000.bin").symlink_to("file_000.bin")
    (root / "hardlink-a.bin").write_bytes(b"pair")
    os.link(root / "hardlink-a.bin", root / "hardlink-b.bin")
    (root / "empty.txt").write_bytes(b"")
    (root / "café-ñandú-€.txt").write_bytes(b"accents")
    deep = root / "nested-01" / "nested-02" / "nested-03"
    deep.mkdir(parents=True)
    (deep / "end.bin").write_bytes(b"deep")
    return root


def _restored(tmp_path: Path, source: Path, where: str = BACKED_UP) -> Path:
    """*source* restored as a restore lays it out: under its full path in
    restored/, with restore.sh's marker at the top."""
    restored = tmp_path / "restored"
    target = restored / where if where else restored
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, target, symlinks=True, dirs_exist_ok=True)
    (restored / tree_manifest.RESTORE_MARKER).write_text("set-id\n")
    return restored


@pytest.fixture
def source(tmp_path: Path) -> Path:
    return _tree(tmp_path / "source")


@pytest.fixture
def want(source: Path, tmp_path: Path) -> tree_manifest.Entries:
    return tree_manifest.write(source, tmp_path / "manifest.json")


def test_entries_record_type_target_and_hash(source: Path) -> None:
    got = tree_manifest.entries(source)
    assert got["private"] == ["dir", ""]
    assert got["link-to-file_000.bin"] == ["symlink", "file_000.bin"]
    assert got["empty.txt"][0] == "file"
    assert got["hardlink-a.bin"] == got["hardlink-b.bin"]
    assert got["café-ñandú-€.txt"][0] == "file"
    assert "nested-01/nested-02/nested-03/end.bin" in got
    assert got["file_000.bin"][1] != got["file_001.bin"][1]


def test_a_link_to_a_folder_is_not_followed(tmp_path: Path) -> None:
    (tmp_path / "t" / "real").mkdir(parents=True)
    (tmp_path / "t" / "real" / "f").write_bytes(b"x")
    (tmp_path / "t" / "alias").symlink_to("real")
    got = tree_manifest.entries(tmp_path / "t")
    assert got["alias"] == ["symlink", "real"]
    assert "alias/f" not in got


def test_the_manifest_reads_back(tmp_path: Path, want) -> None:
    assert tree_manifest.read(tmp_path / "manifest.json") == want
    (tmp_path / "empty.json").write_text(json.dumps({"entries": {}}))
    with pytest.raises(ValueError):
        tree_manifest.read(tmp_path / "empty.json")


@pytest.mark.parametrize("where", [BACKED_UP, "alpha", ""])
def test_the_same_tree_matches_wherever_it_was_restored(
    tmp_path: Path, source: Path, want, where: str,
) -> None:
    restored = _restored(tmp_path, source, where)
    assert tree_manifest.compare(want, restored) == []


def test_the_older_backup_does_not_match(tmp_path: Path, source: Path, want) -> None:
    """The newest backup changed file_001, deleted file_002 and added
    file_003; the older one restored is caught both ways."""
    newer = tmp_path / "newer"
    shutil.copytree(source, newer, symlinks=True)
    (newer / "file_001.bin").write_bytes(b"changed")
    (newer / "file_003.bin").write_bytes(b"added")
    (source / "file_002.bin").write_bytes(b"deleted later")
    newest = tree_manifest.write(newer, tmp_path / "newest.json")
    restored = _restored(tmp_path, source)
    assert tree_manifest.compare(newest, restored) == [
        "DIFFERS  file_001.bin: want file "
        f"{newest['file_001.bin'][1][:12]}, got file "
        f"{tree_manifest.entries(source)['file_001.bin'][1][:12]}",
        "EXTRA    file_002.bin",
        "MISSING  file_003.bin",
    ]


def test_a_flattened_tree_does_not_match(tmp_path: Path, source: Path, want) -> None:
    restored = _restored(tmp_path, source)
    deep = restored / BACKED_UP / "nested-01" / "nested-02" / "nested-03"
    (deep / "end.bin").rename(restored / BACKED_UP / "end.bin")
    problems = tree_manifest.compare(want, restored)
    assert "MISSING  nested-01/nested-02/nested-03/end.bin" in problems
    assert "EXTRA    end.bin" in problems


def test_a_link_restored_as_a_file_does_not_match(
    tmp_path: Path, source: Path, want,
) -> None:
    restored = _restored(tmp_path, source)
    link = restored / BACKED_UP / "link-to-file_000.bin"
    link.unlink()
    link.write_bytes(b"zero" * 100)
    assert tree_manifest.compare(want, restored) == [
        "DIFFERS  link-to-file_000.bin: want link to file_000.bin, "
        f"got file {want['file_000.bin'][1][:12]}",
    ]


def test_anything_outside_the_backed_up_folder_does_not_match(
    tmp_path: Path, source: Path, want,
) -> None:
    restored = _restored(tmp_path, source)
    (restored / "var" / "stray.txt").write_text("x")
    (restored / "RESTORE_FAILURES.txt").write_text("LCSAS ...\n")
    assert tree_manifest.compare(want, restored) == [
        "OUTSIDE  RESTORE_FAILURES.txt", "OUTSIDE  var/stray.txt",
    ]


def test_the_marker_of_a_restore_into_a_subfolder_is_not_outside(
    tmp_path: Path, source: Path, want,
) -> None:
    """--restore-folder ~/restored/alpha puts restore.sh's marker in
    restored/alpha, a folder that leads to the tree: that is no stray."""
    restored = _restored(tmp_path, source, f"alpha/{BACKED_UP}")
    (restored / tree_manifest.RESTORE_MARKER).rename(
        restored / "alpha" / tree_manifest.RESTORE_MARKER)
    assert tree_manifest.compare(want, restored) == []
    (restored / "alpha" / "stray.txt").write_text("x")
    assert tree_manifest.compare(want, restored) == ["OUTSIDE  alpha/stray.txt"]


def test_no_restore_folder_or_no_tree_does_not_match(
    tmp_path: Path, want,
) -> None:
    assert tree_manifest.compare(want, tmp_path / "nowhere") == [
        f"no restore folder {tmp_path / 'nowhere'}"]
    (tmp_path / "restored").mkdir()
    problems = tree_manifest.compare(want, tmp_path / "restored")
    assert len(problems) == 1 and problems[0].startswith("no folder under")


def test_the_command_line(tmp_path: Path, source: Path, want) -> None:
    restored = _restored(tmp_path, source)
    script = HARNESS / "tree_manifest.py"
    cmd = [sys.executable, "-I", "-B", str(script)]
    ok = subprocess.run([*cmd, "compare", str(tmp_path / "manifest.json"),
                         str(restored)], capture_output=True, text=True)
    assert ok.returncode == 0, ok.stderr
    (restored / BACKED_UP / "empty.txt").unlink()
    bad = subprocess.run([*cmd, "compare", str(tmp_path / "manifest.json"),
                          str(restored)], capture_output=True, text=True)
    assert bad.returncode == 1 and "MISSING  empty.txt" in bad.stderr
    usage = subprocess.run([*cmd, "compare"], capture_output=True, text=True)
    assert usage.returncode == 2
    written = tmp_path / "again.json"
    assert subprocess.run([*cmd, "write", str(source), str(written)]).returncode == 0
    assert tree_manifest.read(written) == want
