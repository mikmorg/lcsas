"""#1228: tier 3 reads each folder's tree once and takes its totals from
the snapshot.

A pass over every tree of the snapshot used to count the files first, for
the "N/M files" progress line.  On an archive of several discs it asked
for the discs before the first file was restored, and a rustic snapshot,
which says its own totals, threw the count away.  Now there is no such
pass: a snapshot without totals gets progress lines without them.
"""

from __future__ import annotations

import collections
from pathlib import Path

import pytest

from lcsas.restore import restic_fallback as fb

from .tier3_repo_builder import PASSWORD, build_repo

_TREE = {
    "a.txt": b"alpha\n",
    "d1": {"b.txt": b"bravo\n", "d2": {"c.txt": b"charlie\n"}},
    "d3": {"e.txt": b"echo\n"},
}
_N_TREES = 4  # root, d1, d1/d2, d3
_SUMMARY = {"total_files_processed": 4, "total_bytes_processed": 25}


def _repo(tmp_path: Path, summary: dict[str, object] | None) -> Path:
    snap: dict[str, object] = {
        "time": "2026-01-15T10:30:00Z", "paths": ["/home/test"],
        "hostname": "testhost",
    }
    if summary is not None:
        snap["summary"] = summary
    return build_repo(tmp_path, _TREE, snapshots=[snap])


@pytest.fixture(autouse=True)
def _a_line_is_always_due(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LCSAS_PROGRESS", raising=False)
    monkeypatch.delenv("LCSAS_TIER3_AES", raising=False)
    monkeypatch.setattr(fb, "_PROGRESS_FIRST_SECONDS", 0.0)
    monkeypatch.setattr(fb, "_PROGRESS_SECONDS", 0.0)


@pytest.mark.parametrize("summary", [_SUMMARY, None], ids=["totals", "no totals"])
def test_each_tree_is_read_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], summary: dict[str, object] | None,
) -> None:
    """The first file is restored after the root tree alone."""
    restorer = fb.PurePythonRestorer(_repo(tmp_path, summary), password=PASSWORD,
                                     interactive=False)
    reads: list[tuple[str, str]] = []
    real = fb.Repository.read_blob

    def spy(self: fb.Repository, blob_id: str) -> bytes:
        loc = self.index().get(blob_id)
        assert loc is not None
        reads.append((loc.blob_type, blob_id))
        return real(self, blob_id)

    monkeypatch.setattr(fb.Repository, "read_blob", spy)
    target = tmp_path / "out"
    restorer.restore(target)
    assert restorer.failures == 0
    assert (target / "d1" / "d2" / "c.txt").read_bytes() == b"charlie\n"
    assert (target / "d3" / "e.txt").read_bytes() == b"echo\n"

    trees = collections.Counter(b for kind, b in reads if kind == "tree")
    assert len(trees) == _N_TREES and set(trees.values()) == {1}, trees
    assert [kind for kind, _b in reads[:2]] == ["tree", "data"], reads

    err = capsys.readouterr().err
    if summary is None:
        assert "This snapshot holds" not in err, err
        assert "Progress: 4 files restored, 0.0 MB.\n" in err, err
    else:
        assert "This snapshot holds 4 file(s)" in err or "MB in 4 file(s)." in err, err
        assert "Progress: 4/4 files restored, 0.0 MB of 0.0 MB.\n" in err, err


@pytest.mark.parametrize(("summary", "said"), [
    (_SUMMARY, "This snapshot holds 0.0 MB in 4 file(s). At about 0.15 MB/s "
               "(the slow built-in AES) that takes about 1 second."),
    (None, "The slow built-in AES restores about 0.15 MB/s: 1 GB takes about "),
], ids=["totals", "no totals"])
def test_the_slow_aes_is_announced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    summary: dict[str, object] | None, said: str,
) -> None:
    """Without the snapshot's size only the speed can be said."""
    monkeypatch.setenv("LCSAS_TIER3_AES", "pure")
    monkeypatch.setattr(fb, "_AES_CTR", None)  # choose again
    fb.PurePythonRestorer(_repo(tmp_path, summary), password=PASSWORD,
                          interactive=False).restore(tmp_path / "out")
    err = capsys.readouterr().err
    assert err.count(said) == 1, err
    assert err.index(said) < err.index("Restore complete."), err
