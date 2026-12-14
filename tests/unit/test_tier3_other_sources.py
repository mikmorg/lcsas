"""#1191: tier 3 says when "latest" leaves other backups of the set out.

"latest" restores one snapshot: the newest of the whole backup set.  An
owner who backs up two folders (or two computers) as two snapshots per
run gives the heir only the folder backed up last.  The restore itself
does not change; after it, the Python reader names the other sources
(hostname and paths) with the date of the newest backup of each, and
points to --list-snapshots and --snapshot ID.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.restore import restic_fallback as fb

from .tier3_repo_builder import PASSWORD, build_repo

_TREE = {"letters.txt": b"dear all\n"}

_FAMILY1: dict[str, object] = {"time": "2026-12-01T02:00:00Z", "paths": ["/data/family1"],
            "hostname": "host-a"}
_FAMILY2: dict[str, object] = {"time": "2026-12-01T02:00:41Z", "paths": ["/data/family2"],
            "hostname": "host-a"}


def _restore(tmp_path: Path, snapshots: list[dict[str, object]],
             snapshot_id: str | None = None) -> fb.PurePythonRestorer:
    repo = build_repo(tmp_path, _TREE, snapshots=snapshots)
    restorer = fb.PurePythonRestorer(repo, password=PASSWORD,
                                     interactive=False)
    restorer.restore(tmp_path / "out", snapshot_id=snapshot_id)
    assert restorer.failures == 0
    return restorer


def test_two_sources_name_the_one_not_restored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """The review's case: two snapshots of other paths, 41 s apart."""
    _restore(tmp_path, [_FAMILY1, _FAMILY2])
    err = capsys.readouterr().err
    lines = [line.removeprefix("[restic-fallback] ")
             for line in err.splitlines()]
    start = lines.index(
        "Note: this backup set also holds backups of 1 other source "
        "(other folders or another")
    assert lines[start:] == [
        "Note: this backup set also holds backups of 1 other source "
        "(other folders or another",
        "      computer).  Only the newest backup was restored, so these "
        "were not:",
        "        /data/family1  (newest 2026-12-01 02:00)",
        "      --list-snapshots lists every backup; to restore one, run "
        "the restore",
        "      again with --snapshot ID.",
    ]
    # After the restore's own last lines, so it is what the heir reads
    # last; the restore is still the newest snapshot, as before.
    assert lines[start - 1] == "Restore complete."
    assert "Restoring the backup of 2026-12-01 02:00, the newest on this disc." \
        in lines


def test_another_computer_is_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    other = {**_FAMILY2, "time": "2026-11-30T22:15:00Z",
             "hostname": "laptop"}
    _restore(tmp_path, [_FAMILY2, other, _FAMILY1])
    err = capsys.readouterr().err
    assert "backups of 2 other sources" in err
    # Newest first; the computer is named when it is another one.
    first = err.index("/data/family1  (newest 2026-12-01 02:00)")
    second = err.index(
        "/data/family2 on computer laptop  (newest 2026-11-30 22:15)")
    assert first < second


@pytest.mark.parametrize(
    ("older", "newest"),
    [
        # The same source, an earlier run.
        ({**_FAMILY2, "time": "2026-11-01T02:00:00Z"}, _FAMILY2),
        # The same folders in another order: the same source.
        ({"time": "2026-11-01T02:00:00Z",
          "paths": ["/data/family2", "/data/family1"], "hostname": "host-a"},
         {**_FAMILY2, "paths": ["/data/family1", "/data/family2"]}),
    ],
)
def test_one_source_says_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
    older: dict[str, object], newest: dict[str, object],
) -> None:
    _restore(tmp_path, [older, newest])
    assert "other source" not in capsys.readouterr().err


def test_a_named_snapshot_says_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """--snapshot ID: the heir chose; nothing is said about the others."""
    repo = build_repo(tmp_path, _TREE, snapshots=[_FAMILY1, _FAMILY2])
    restorer = fb.PurePythonRestorer(repo, password=PASSWORD,
                                     interactive=False)
    snaps = restorer.list_snapshots()
    assert [s.paths for s in snaps] == [["/data/family1"], ["/data/family2"]]
    capsys.readouterr()
    restorer.restore(tmp_path / "out", snapshot_id=snaps[0].snapshot_id)
    assert "other source" not in capsys.readouterr().err


def test_no_more_than_five_sources_are_listed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    snaps: list[dict[str, object]] = [
        {"time": f"2026-12-01T01:0{i}:00Z", "paths": [f"/data/d{i}"],
         "hostname": "host-a"}
        for i in range(7)
    ]
    snaps.append(_FAMILY2)
    _restore(tmp_path, snaps)
    err = capsys.readouterr().err
    assert "backups of 7 other sources" in err
    assert "/data/d6  (newest 2026-12-01 01:06)" in err
    assert "/data/d2  (newest 2026-12-01 01:02)" in err
    assert "/data/d1  (newest" not in err
    assert "        and 2 more" in err


@pytest.mark.parametrize(
    ("hostname", "paths", "key"),
    [
        ("h", ["/b", "/a"], ("h", ("/a", "/b"))),
        ("h", [], ("h", ())),
        (None, "not a list", ("", ())),   # damaged: counted as empty
    ],
)
def test_snapshot_source(hostname: object, paths: object,
                         key: tuple[str, tuple[str, ...]]) -> None:
    snap = fb.SnapshotMeta(snapshot_id="s", time="", tree="t",
                           paths=paths,  # type: ignore[arg-type]
                           hostname=hostname)  # type: ignore[arg-type]
    assert fb.snapshot_source(snap) == key
