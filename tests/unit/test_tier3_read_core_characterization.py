"""R3 slice 0 (#1160): what the Python reader's read core does today.

The read core is how tier 3 (the Python reader) reads a repository:
the index files, the snapshot files, and one blob at a time (decrypt,
decompress, hash check) with the reason a blob that cannot be read is
listed with.  R3 slice 1 moves it out of ``PurePythonRestorer`` into a
``Repository`` class.  These tests pin what it does now, through the
public API only (``restore()``, ``list_snapshots()``, ``repo_info()``,
RESTORE_FAILURES.txt, ``live_pack_ids``, ``snapshot_coverage``,
``snapshot_packs``), so they pass unchanged after that move.  No test
here may use a private member of the restorer.

The format preflight's refusal texts are pinned in
test_burn_preflight_repo_version.py.

Pack ids and index file names change every run (the encryption's IV is
random): expected texts are built from the builder's ``layout`` and
from the file names, never written out.
"""

from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path

import pytest

from lcsas.packs.mirror_damage import live_pack_ids
from lcsas.packs.snapshot_coverage import (
    SnapshotPacksError,
    snapshot_coverage,
    snapshot_packs,
)
from lcsas.restore import restic_fallback as fb

from .tier3_repo_builder import PASSWORD, Blob, build_repo, damage, write_doc

_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_PREFIX = "[restic-fallback] "

#: Lines whose presence depends on the process or the machine, not the
#: read core: the AES backend and the pure zstd decoder are said once
#: per process (by the first test that uses them), the slow-AES estimate
#: only without a native AES, and a progress line also after 5 seconds.
_UNPINNED = ("AES-256-CTR:", "zstd: using the slow", "This snapshot holds",
             "Progress:")

#: The IV is 16 bytes: offset 16 is the first byte of the ciphertext.
_IN_CIPHERTEXT = 16


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _pack(repo: Path, pack_id: str) -> Path:
    return repo / "data" / pack_id[:2] / pack_id


def _restorer(repo: Path, **kw: object) -> fb.PurePythonRestorer:
    return fb.PurePythonRestorer(repo, password=PASSWORD, interactive=False,
                                 **kw)  # type: ignore[arg-type]


def _log_lines(err: str, tmp_path: Path) -> list[str]:
    """The reader's stderr, one entry per line, with the temporary
    folder as ``<tmp>`` and without the lines in ``_UNPINNED``."""
    out = []
    for line in err.replace(str(tmp_path), "<tmp>").splitlines():
        text = line.removeprefix(_PREFIX)
        if not text.startswith(_UNPINNED):
            out.append(line)
    return out


def _rows(target: Path) -> list[tuple[str, str, str]]:
    """RESTORE_FAILURES.txt's rows below its column line: (path under
    *target*, reason, blob id)."""
    lines = (target / "RESTORE_FAILURES.txt").read_text(
        encoding="utf-8").splitlines()
    rows = []
    for line in lines[lines.index("path\treason\tblob_id") + 1:]:
        path, reason, blob_id = line.split("\t")
        rows.append((path.removeprefix(f"{target}/"), reason, blob_id))
    return rows


# ── (a) The whole log, one damaged index file and one snapshot file ──


_A, _B = b"alpha\n", b"bravo\n"


def _damaged_index_and_snapshot(tmp_path: Path) -> tuple[Path, str, str, str]:
    """A repository with an index file per pack, the one of a.txt's pack
    damaged, and a second snapshot file, damaged.  Returns the repository,
    the damaged index file's name, the damaged snapshot file's name and
    the readable snapshot's id."""
    layout: dict[str, list[str]] = {}
    repo = build_repo(tmp_path, {"a.txt": _A, "b.txt": _B},
                      pack_per_blob=True, layout=layout, index_per_pack=True)
    (a_pack,) = layout["a.txt"]
    bad_index = layout[f"index-{a_pack}"][0]
    damage(repo / "index" / bad_index, _IN_CIPHERTEXT)
    (good_snap,) = (p.name for p in (repo / "snapshots").iterdir())
    bad_snap = write_doc(repo, "snapshots", {
        "time": "2026-02-01T09:00:00Z", "tree": "0" * 64,
        "paths": ["/home/test"], "hostname": "testhost",
    })
    damage(repo / "snapshots" / bad_snap, _IN_CIPHERTEXT)
    return repo, bad_index, bad_snap, good_snap


def _load_lines(bad_index: str, bad_snap: str) -> list[str]:
    return [
        f"{_PREFIX}Master key decrypted successfully.",
        f"{_PREFIX}WARNING: index file {bad_index} failed authentication; "
        "skipping",
        f"{_PREFIX}1 index file(s) failed authentication and were skipped",
        f"{_PREFIX}Loaded index: 2 blobs across 2 index files.",
        f"{_PREFIX}WARNING: snapshot file {bad_snap} failed authentication; "
        "skipping",
        f"{_PREFIX}Found 1 snapshot(s).",
    ]


def test_restore_log_in_order_with_a_damaged_index_and_snapshot(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LCSAS_PROGRESS", raising=False)  # "Counted ..."
    repo, bad_index, bad_snap, good_snap = _damaged_index_and_snapshot(
        tmp_path)
    restorer = _restorer(repo)
    snap = restorer.restore(tmp_path / "out", snapshot_id=good_snap[:8])
    assert snap.snapshot_id == good_snap
    out, err = capsys.readouterr()
    assert out == ""
    a_blob = _sha(_A)
    assert _log_lines(err, tmp_path) == [
        *_load_lines(bad_index, bad_snap),
        f"{_PREFIX}Restoring the backup of 2026-01-15 10:30.",
        f"{_PREFIX}Restoring to <tmp>/out",
        f"{_PREFIX}Counted 2 file(s) to restore.",
        f"{_PREFIX}FAILED (continuing): <tmp>/out/a.txt — "
        f"'Blob not found in index: {a_blob}'",
        f"{_PREFIX}ERROR: 1 item(s) were NOT restored.",
        f"{_PREFIX}See <tmp>/out/RESTORE_FAILURES.txt for the list.",
        f"{_PREFIX}finished with errors: 1 file was restored; some were not.",
    ]
    assert restorer.failures == 1
    assert (tmp_path / "out" / "b.txt").read_bytes() == _B
    assert _rows(tmp_path / "out") == [
        ("a.txt", f"blob not in index: {a_blob}", a_blob)]


def test_restore_latest_refused_log_in_order(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Without a snapshot id the damaged snapshot file may be the newest:
    "latest" is refused, after the same loading lines."""
    repo, bad_index, bad_snap, good_snap = _damaged_index_and_snapshot(
        tmp_path)
    with pytest.raises(fb.SnapshotChoiceError) as exc:
        _restorer(repo).restore(tmp_path / "out")
    assert str(exc.value) == (
        'ERROR: not restoring "latest" without a choice.  Run again with '
        f"--snapshot {good_snap[:8]} to restore that snapshot, or use "
        "another copy of the disc.")
    assert _log_lines(capsys.readouterr().err, tmp_path) == [
        *_load_lines(bad_index, bad_snap),
        f"{_PREFIX}WARNING: 1 snapshot file(s) could not be read "
        f"(first: {bad_snap}).",
        f"{_PREFIX}         The newest snapshot may be one of them.",
        f"{_PREFIX}         The newest snapshot that could be read is "
        f"{good_snap[:8]} from 2026-01-15T10:30:00.000000000Z.",
    ]


def test_list_snapshots_log_in_order_with_a_damaged_index_and_snapshot(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    repo, bad_index, bad_snap, good_snap = _damaged_index_and_snapshot(
        tmp_path)
    restorer = _restorer(repo)
    assert [s.snapshot_id for s in restorer.list_snapshots()] == [good_snap]
    assert restorer.unreadable_snapshots == [bad_snap]
    out, err = capsys.readouterr()
    assert out == ""
    assert _log_lines(err, tmp_path) == _load_lines(bad_index, bad_snap)


def test_repo_info_counts_what_could_be_read(tmp_path: Path) -> None:
    repo, _bad_index, _bad_snap, _good = _damaged_index_and_snapshot(tmp_path)
    assert _restorer(repo).repo_info() == {
        "repository_id": "tier3-test",
        "version": 2,
        "snapshots": 1,
        "indexed_blobs": 2,
        "has_zstd": fb._HAS_ZSTD,
    }


# ── (b) The reason column of RESTORE_FAILURES.txt ───────────────────


def test_failure_reasons(tmp_path: Path) -> None:
    """Each reason a blob cannot be read is listed with (#909), and #374:
    a MAC-valid blob whose zstd frame is bad (the index says compressed)
    is "pack damaged" and the restore goes on."""
    bad_frame = _ZSTD_MAGIC + b"\xff" * 64
    frame_id = _sha(b"intended-original-content")
    layout: dict[str, list[str]] = {}
    repo = build_repo(tmp_path, {
        "gone.txt": b"gone\n",
        "bent.txt": b"bent\n",
        "lost.txt": b"lost\n",
        "frame.bin": [Blob(bad_frame, blob_id=frame_id,
                           uncompressed_length=100)],
        "fine.txt": b"fine\n",
    }, pack_per_blob=True, layout=layout, index_per_pack=True)
    (gone,) = layout["gone.txt"]
    (bent,) = layout["bent.txt"]
    (lost,) = layout["lost.txt"]
    (frame,) = layout["frame.bin"]
    _pack(repo, gone).unlink()
    damage(_pack(repo, bent), _IN_CIPHERTEXT)
    (repo / "index" / layout[f"index-{lost}"][0]).unlink()

    lost_blob = _sha(b"lost\n")
    target = tmp_path / "out"
    restorer = _restorer(repo)
    restorer.restore(target)

    assert (target / "fine.txt").read_bytes() == b"fine\n"
    assert restorer.failures == 4
    assert _rows(target) == [
        ("gone.txt", f"pack not found: {gone}", _sha(b"gone\n")),
        ("bent.txt", f"pack damaged: {bent}", _sha(b"bent\n")),
        ("lost.txt", f"blob not in index: {lost_blob}", lost_blob),
        ("frame.bin", f"pack damaged: {frame}", frame_id),
    ]


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0,
                    reason="root reads a mode-000 file")
def test_failure_reason_pack_unreadable(tmp_path: Path) -> None:
    layout: dict[str, list[str]] = {}
    repo = build_repo(tmp_path, {"locked.txt": b"locked\n",
                                 "fine.txt": b"fine\n"},
                      pack_per_blob=True, layout=layout)
    (locked,) = layout["locked.txt"]
    _pack(repo, locked).chmod(0)
    target = tmp_path / "out"
    restorer = _restorer(repo)
    restorer.restore(target)
    assert (target / "fine.txt").read_bytes() == b"fine\n"
    assert restorer.failures == 1
    assert _rows(target) == [
        ("locked.txt", f"pack unreadable: {locked}", _sha(b"locked\n"))]


# ── (c) #1072: a damaged copy, then a good one ──────────────────────


def test_a_damaged_copy_under_one_root_and_a_good_one_under_the_next(
    tmp_path: Path,
) -> None:
    layout: dict[str, list[str]] = {}
    repo = build_repo(tmp_path, {"a.txt": _A, "b.txt": _B},
                      pack_per_blob=True, layout=layout)
    first, second = tmp_path / "disc1", tmp_path / "disc2"
    shutil.copytree(repo / "data", first / "data")
    shutil.move(str(repo / "data"), str(second / "data"))
    (b_pack,) = layout["b.txt"]
    damage(_pack(first, b_pack), _IN_CIPHERTEXT)

    said: list[str] = []
    target = tmp_path / "out"
    restorer = _restorer(repo, pack_search_paths=[first, second],
                         prompt_out=said.append)
    restorer.restore(target)

    assert restorer.failures == 0
    assert (target / "a.txt").read_bytes() == _A
    assert (target / "b.txt").read_bytes() == _B
    assert not (target / "RESTORE_FAILURES.txt").exists()
    assert said == [
        f"[lcsas-restore] the copy at {_pack(first, b_pack)} is damaged; "
        "looking for another copy.\n",
        f"[lcsas-restore] read from another copy at "
        f"{_pack(second, b_pack)}.\n",
    ]


# ── (d) When a blob is decompressed ─────────────────────────────────


def _restored(tmp_path: Path, blob: Blob) -> bytes:
    repo = build_repo(tmp_path, {"f": [blob]})
    restorer = _restorer(repo)
    restorer.restore(tmp_path / "out")
    assert restorer.failures == 0
    return (tmp_path / "out" / "f").read_bytes()


def test_an_incompressible_blob_that_starts_with_the_zstd_magic(
    tmp_path: Path,
) -> None:
    """The index is silent and the bytes as stored hash to the blob id:
    they are the blob, returned unchanged, never sent to a decoder.  No
    decoder is needed, so this runs with or without zstandard."""
    stored = _ZSTD_MAGIC + bytes(range(256)) * 4
    assert _restored(tmp_path, Blob(stored)) == stored


def test_a_zstd_frame_stored_uncompressed_is_returned_as_it_is(
    tmp_path: Path,
) -> None:
    """A real zstd frame (an archived .zst file) stored as it is, the
    index silent: the bytes hash to the blob id, so it is not
    decompressed."""
    zstd = pytest.importorskip("zstandard")
    frame = zstd.ZstdCompressor().compress(b"the payload of a .zst file\n")
    assert frame[:4] == _ZSTD_MAGIC
    assert _restored(tmp_path, Blob(frame)) == frame


_PLAIN = b"a blob that is stored compressed\n" * 3


@pytest.mark.parametrize("index_says", [True, False],
                         ids=["v2-uncompressed_length", "v1-index-silent"])
def test_a_compressed_blob_is_decompressed(
    tmp_path: Path, index_says: bool,
) -> None:
    """v2: the index entry has ``uncompressed_length``.  v1 (or a legacy
    index): it is silent, the bytes start with the zstd magic and do not
    hash to the blob id, so they are decompressed."""
    zstd = pytest.importorskip("zstandard")
    stored = zstd.ZstdCompressor().compress(_PLAIN)
    blob = Blob(stored, blob_id=_sha(_PLAIN),
                uncompressed_length=len(_PLAIN) if index_says else None)
    assert _restored(tmp_path, blob) == _PLAIN


# ── (f) mirror_damage.live_pack_ids ─────────────────────────────────


def _password_file(tmp_path: Path, password: bytes = PASSWORD) -> Path:
    pw = tmp_path / "password"
    pw.write_bytes(password)
    return pw


def _two_packs(tmp_path: Path) -> tuple[Path, dict[str, list[str]]]:
    layout: dict[str, list[str]] = {}
    repo = build_repo(tmp_path, {"a": _A, "b": _B}, pack_per_blob=True,
                      layout=layout, index_per_pack=True)
    return repo, layout


def test_live_pack_ids_are_every_pack_of_the_index(tmp_path: Path) -> None:
    repo, layout = _two_packs(tmp_path)
    assert live_pack_ids(repo, _password_file(tmp_path)) == {
        layout["a"][0], layout["b"][0], layout[""][0]}


def test_live_pack_ids_leave_out_superseded_files_and_packs_to_delete(
    tmp_path: Path,
) -> None:
    """A pack listed only in an index file another supersedes is not
    live, nor one under ``packs_to_delete``; a pack with no blobs
    (an empty or absent list) is."""
    repo, layout = _two_packs(tmp_path)
    (a_pack,) = layout["a"]
    no_blobs, empty_blobs, to_delete = "c" * 64, "e" * 64, "d" * 64
    write_doc(repo, "index", {
        "supersedes": [layout[f"index-{a_pack}"][0]],
        "packs": [{"id": empty_blobs, "blobs": []}],
        "packs_to_delete": [{"id": to_delete, "blobs": []}],
    })
    write_doc(repo, "index", {"packs": [{"id": no_blobs}]})
    assert live_pack_ids(repo, _password_file(tmp_path)) == {
        layout["b"][0], layout[""][0], empty_blobs, no_blobs}


def test_live_pack_ids_wrong_password(tmp_path: Path) -> None:
    repo, _layout = _two_packs(tmp_path)
    with pytest.raises(ValueError) as exc:
        live_pack_ids(repo, _password_file(tmp_path, b"not-the-password"))
    assert str(exc.value) == "the password_file does not open the repository"


def test_live_pack_ids_damaged_index_file_raises(tmp_path: Path) -> None:
    repo, layout = _two_packs(tmp_path)
    (b_pack,) = layout["b"]
    damage(repo / "index" / layout[f"index-{b_pack}"][0], _IN_CIPHERTEXT)
    with pytest.raises(fb.IntegrityError) as exc:
        live_pack_ids(repo, _password_file(tmp_path))
    # #1277: the file is named, in the words of the reader's index load.
    assert str(exc.value) == (
        f"index file {layout[f'index-{b_pack}'][0]} failed authentication: "
        "MAC verification failed — wrong key or corrupted data")


# ── (g) snapshot_coverage and snapshot_packs ────────────────────────


def test_unreadable_tree_packs_names_a_damaged_tree_pack(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """#947: the tree of folder d cannot be read; the pack the index
    places it in is named, and the snapshot is left out even with every
    pack held.  #1277: the walk prints no line of the restore tool
    ("the copy at ... is damaged") on the way."""
    layout: dict[str, list[str]] = {}
    repo = build_repo(tmp_path, {"d": {"x": b"x\n"}, "y": b"y\n"},
                      pack_per_blob=True, layout=layout)
    (d_pack,) = layout["d"]
    damage(_pack(repo, d_pack), _IN_CIPHERTEXT)
    every_pack = {p for ids in layout.values() for p in ids}
    cov = snapshot_coverage(repo, _password_file(tmp_path), every_pack)
    assert cov.unreadable_tree_packs == {d_pack}
    assert cov.complete == set()
    ((snap_id, missing),) = cov.missing.items()
    assert len(missing) == 1
    assert next(iter(missing)).startswith("?tree:")
    assert [s.snapshot_id for s in cov.left_out] == [snap_id]
    assert capsys.readouterr().err == ""


def test_snapshot_packs_wrong_password(tmp_path: Path) -> None:
    repo, _layout = _two_packs(tmp_path)
    pw = _password_file(tmp_path, b"not-the-password")
    with pytest.raises(SnapshotPacksError) as exc:
        snapshot_packs(repo, pw)
    assert exc.value.wrong_password is True
    assert str(exc.value) == (
        f"The password file {pw} does not open the repository at {repo}: "
        f"Could not decrypt any key file in {repo / 'keys'} — wrong "
        "password? (1 key file(s) rejected it)")
