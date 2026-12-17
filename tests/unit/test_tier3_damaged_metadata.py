"""#1064: one damaged index or snapshot file does not stop tier 3.

Tier 1 (repo.c) skips an index file it cannot read and names it, and
restores everything else; a snapshot file it cannot read is named too,
and then "latest" is not taken without a choice (#662), while a snapshot
named with ``--snapshot`` is restored.  The Python reader does the same,
in the same words.  An error once files were being written says that
the restore stopped, and what it was.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from lcsas.restore import restic_fallback as fb
from tests.python_reader_cli import Ran, Reader

from .test_restic_fallback import _encrypt_with_master
from .tier3_repo_builder import PASSWORD, build_repo

_TREE = {"a.txt": b"alpha\n", "b.txt": b"bravo\n"}
_A_BLOB = hashlib.sha256(b"alpha\n").hexdigest()


def _flip(path: Path) -> None:
    data = bytearray(path.read_bytes())
    data[len(data) // 2] ^= 0xFF
    path.write_bytes(bytes(data))


def _write_doc(repo: Path, sub: str, doc: dict[str, object]) -> Path:
    raw = json.dumps(doc).encode()
    path = repo / sub / hashlib.sha256(raw).hexdigest()
    path.write_bytes(_encrypt_with_master(raw))
    return path


def _repo_with_index_files(tmp_path: Path) -> tuple[Path, Path]:
    """A repository with an index file per pack; returns it and the index
    file that holds the pack of a.txt."""
    layout: dict[str, list[str]] = {}
    repo = build_repo(tmp_path, _TREE, pack_per_blob=True, layout=layout,
                      index_per_pack=True)
    (a_pack,) = layout["a.txt"]
    return repo, repo / "index" / layout[f"index-{a_pack}"][0]


def _restorer(repo: Path, **kw: object) -> fb.PurePythonRestorer:
    return fb.PurePythonRestorer(repo, password=PASSWORD, interactive=False,
                                 **kw)  # type: ignore[arg-type]


# ── Index files ─────────────────────────────────────────────────────


def test_an_index_file_that_fails_its_mac_is_skipped_and_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    repo, bad = _repo_with_index_files(tmp_path)
    _flip(bad)
    restorer = _restorer(repo)
    restorer.restore(tmp_path / "out")
    assert (tmp_path / "out" / "b.txt").read_bytes() == b"bravo\n"
    assert not (tmp_path / "out" / "a.txt").exists()
    assert restorer.failures == 1
    rows = (tmp_path / "out" / "RESTORE_FAILURES.txt").read_text()
    assert f"a.txt\tblob not in index: {_A_BLOB}\t" in rows
    err = capsys.readouterr().err
    assert (f"WARNING: index file {bad.name} failed authentication; "
            "skipping") in err
    assert "1 index file(s) failed authentication and were skipped" in err


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0,
                    reason="root reads a mode-000 file")
def test_an_index_file_that_cannot_be_read_is_skipped_and_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    repo, bad = _repo_with_index_files(tmp_path)
    bad.chmod(0)
    restorer = _restorer(repo)
    restorer.restore(tmp_path / "out")
    assert restorer.failures == 1
    assert (f"WARNING: index file {bad.name} could not be read; skipping"
            in capsys.readouterr().err)


def test_an_index_file_that_will_not_parse_is_skipped_and_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Its MAC passes, but it is not an index (tier 1 stops here and
    points to tier 2; tier 3 is the last resort, so it goes on)."""
    repo, bad = _repo_with_index_files(tmp_path)
    bad.write_bytes(_encrypt_with_master(b'{"packs": [{"blobs": 7}]}'))
    restorer = _restorer(repo)
    restorer.restore(tmp_path / "out")
    assert restorer.failures == 1
    assert (f"WARNING: index file {bad.name} is corrupt; skipping"
            in capsys.readouterr().err)


def test_strict_still_stops_and_names_the_file(tmp_path: Path) -> None:
    """``lcsas stage`` reads with strict=True: a damaged index file must
    not pass unnoticed there."""
    repo, bad = _repo_with_index_files(tmp_path)
    _flip(bad)
    with pytest.raises(fb.IntegrityError, match=f"index file {bad.name} "
                       "failed authentication"):
        _restorer(repo, strict=True).restore(tmp_path / "out")


# ── Snapshot files ──────────────────────────────────────────────────


def _repo_with_old_snapshot(tmp_path: Path) -> tuple[Path, str, Path]:
    """A repository with its snapshot and an older one (damaged);
    returns it, the intact snapshot's id and the damaged file."""
    repo = build_repo(tmp_path, _TREE)
    (newest,) = [p.name for p in (repo / "snapshots").iterdir()]
    old = _write_doc(repo, "snapshots", {
        "time": "2025-06-01T09:00:00Z",
        "tree": _restorer(repo).list_snapshots()[0].tree,
        "paths": ["/home/test"], "hostname": "testhost",
    })
    _flip(old)
    return repo, newest, old


def test_a_named_snapshot_is_restored_beside_a_damaged_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    repo, newest, old = _repo_with_old_snapshot(tmp_path)
    restorer = _restorer(repo)
    restorer.restore(tmp_path / "out", snapshot_id=newest[:8])
    assert restorer.failures == 0
    assert (tmp_path / "out" / "a.txt").read_bytes() == b"alpha\n"
    assert restorer.unreadable_snapshots == [old.name]
    err = capsys.readouterr().err
    assert (f"WARNING: snapshot file {old.name} failed authentication; "
            "skipping") in err
    # Not "the newest on this disc": the damaged one may be newer.
    assert "Restoring the backup of 2026-01-15 10:30.\n" in err
    assert "the newest on this disc" not in err


def test_latest_is_not_taken_without_a_choice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    repo, newest, old = _repo_with_old_snapshot(tmp_path)
    with pytest.raises(fb.SnapshotChoiceError) as exc:
        _restorer(repo).restore(tmp_path / "out")
    assert str(exc.value) == (
        'ERROR: not restoring "latest" without a choice.  Run again with '
        f"--snapshot {newest[:8]} to restore that snapshot, or use another "
        "copy of the disc.")
    err = capsys.readouterr().err
    assert (f"WARNING: 1 snapshot file(s) could not be read (first: "
            f"{old.name}).") in err
    assert "The newest snapshot may be one of them." in err
    assert (f"The newest snapshot that could be read is {newest[:8]} from "
            "2026-01-15T10:30:00.000000000Z.") in err
    assert not (tmp_path / "out" / "a.txt").exists()


@pytest.mark.parametrize(("answer", "restores"),
                         [("y\n", True), ("n\n", False), ("", False)])
def test_latest_asks_when_someone_is_there(
    tmp_path: Path, answer: str, restores: bool,
) -> None:
    repo, newest, _old = _repo_with_old_snapshot(tmp_path)
    said: list[str] = []
    restorer = fb.PurePythonRestorer(
        repo, password=PASSWORD, interactive=True,
        prompt_in=lambda: answer, prompt_out=said.append)
    if restores:
        restorer.restore(tmp_path / "out")
        assert (tmp_path / "out" / "a.txt").read_bytes() == b"alpha\n"
    else:
        with pytest.raises(fb.SnapshotChoiceError, match="^Not restoring.$"):
            restorer.restore(tmp_path / "out")
        assert not (tmp_path / "out" / "a.txt").exists()
    assert said == [f"Restore snapshot {newest[:8]} instead? [y/N] "]


def test_stage_still_stops_on_a_damaged_snapshot(tmp_path: Path) -> None:
    """A snapshot left out of the walk would be left out of the stage's
    report: tolerant or not, the walk refuses."""
    repo, _newest, old = _repo_with_old_snapshot(tmp_path)
    with pytest.raises(fb.IntegrityError, match=old.name):
        _restorer(repo).missing_packs_by_snapshot(set())


# ── The message when the restore stops ──────────────────────────────


def _cli(reader: Reader, tmp_path: Path, repo: Path, *args: str) -> Ran:
    pw = tmp_path / "pw"
    pw.write_bytes(PASSWORD + b"\n")
    return reader.restore(repo, pw, tmp_path / "out", "--interactive", "off",
                          *args)


def test_cli_index_file_damaged_restores_the_rest(
    reader: Reader, tmp_path: Path,
) -> None:
    repo, bad = _repo_with_index_files(tmp_path)
    _flip(bad)
    res = _cli(reader, tmp_path, repo)
    assert res.code == fb.EXIT_NOT_ALL_RESTORED, res.err
    assert "could not start" not in res.err
    assert (tmp_path / "out" / "b.txt").read_bytes() == b"bravo\n"


def test_cli_latest_refused_exits_1(reader: Reader, tmp_path: Path) -> None:
    repo, newest, _old = _repo_with_old_snapshot(tmp_path)
    res = _cli(reader, tmp_path, repo)
    assert res.code == 1
    assert res.err.rstrip().endswith(
        f"--snapshot {newest[:8]} to restore that snapshot, or use another "
        "copy of the disc.")
    assert "Check the password" not in res.err
    res = _cli(reader, tmp_path, repo, "--snapshot", newest[:8])
    assert res.code == 0, res.err
    res = _cli(reader, tmp_path, repo, "--list-snapshots")
    assert res.out.splitlines()[-1] == (
        "(1 snapshot file(s) could not be read; see the warnings above)")


def test_cli_error_part_way_says_the_restore_stopped(
    reader: Reader, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An error this reader does not expect, after files were written:
    not "could not start … check the password".  (A ``content`` of 7
    was such an error until #1127 listed it as badly stored; the error
    is now made by hand.)"""
    repo = build_repo(tmp_path, {"a.txt": b"alpha\n", "z.txt": b"zulu\n"})
    real = fb.PurePythonRestorer._restore_file

    def broken(self: fb.PurePythonRestorer, node: dict[str, object],
               path: Path) -> None:
        if path.name == "z.txt":
            raise TypeError("unexpected")
        real(self, node, path)

    monkeypatch.setattr(fb.PurePythonRestorer, "_restore_file", broken)
    res = _cli(reader, tmp_path, repo)
    assert res.code == 1, res.err
    assert "[lcsas-restore] the restore stopped: TypeError: " in res.err
    assert "could not start" not in res.err
    assert "Check the password" not in res.err
    assert (tmp_path / "out" / "a.txt").read_bytes() == b"alpha\n"


def test_cli_error_before_the_walk_names_no_password_once_unlocked(
    reader: Reader, tmp_path: Path,
) -> None:
    repo = build_repo(tmp_path, _TREE)
    res = _cli(reader, tmp_path, repo, "--snapshot", "ffffffff")
    assert res.code == 1
    assert ("[lcsas-restore] restore could not start: ValueError: Snapshot "
            "not found: 'ffffffff'") in res.err
    assert "Check the password" not in res.err
