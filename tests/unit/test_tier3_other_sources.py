"""#1191: tier 3 says when "latest" leaves other recent snapshots out.

"latest" restores one snapshot: the newest of the whole backup set.  An
owner who backs up two folders (or two computers) as two snapshots per
run gives the heir only the folders backed up last.  The restore itself
does not change; after it, the Python reader names the snapshots of
other folders made within a day before the restored one, and points to
--list-snapshots and --snapshot ID.

The grouping (``other_sources``) is shared with ``lcsas stage``: by
folders, within ``SAME_RUN_SECONDS``; the computer only when two
computers backed up the same folders in that window; a Docker container
ID as no computer; and a snapshot of fewer of the restored snapshot's
folders, from the same computer (a folder added since), never named.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.restore import restic_fallback as fb

from .tier3_repo_builder import PASSWORD, build_repo

_TREE = {"letters.txt": b"dear all\n"}

_FAMILY1: dict[str, object] = {"time": "2026-12-01T02:00:00Z",
                               "paths": ["/data/family1"],
                               "hostname": "host-a"}
_FAMILY2: dict[str, object] = {"time": "2026-12-01T02:00:41Z",
                               "paths": ["/data/family2"],
                               "hostname": "host-a"}

_PREFIX = "[restic-fallback] "


def _restore(tmp_path: Path, snapshots: list[dict[str, object]],
             snapshot_id: str | None = None) -> fb.PurePythonRestorer:
    repo = build_repo(tmp_path, _TREE, snapshots=snapshots)
    restorer = fb.PurePythonRestorer(repo, password=PASSWORD,
                                     interactive=False)
    restorer.restore(tmp_path / "out", snapshot_id=snapshot_id)
    assert restorer.failures == 0
    return restorer


def _note(err: str) -> list[str]:
    """The note's lines and what follows, without the log prefix ([]
    when there is no note)."""
    lines = [line.removeprefix(_PREFIX) for line in err.splitlines()]
    for i, line in enumerate(lines):
        if line.startswith("Note: a restore takes one snapshot"):
            return lines[i:]
    return []


def test_two_snapshots_of_one_run_name_the_other(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """The review's case: two snapshots of other paths, 41 s apart."""
    _restore(tmp_path, [_FAMILY1, _FAMILY2])
    err = capsys.readouterr().err
    note = _note(err)
    assert note == [
        "Note: a restore takes one snapshot, the newest.  This backup",
        "      set also has 1 snapshot of other folders,",
        "      made within a day of it:",
        "        /data/family1  (2026-12-01 02:00)",
        "      --list-snapshots lists every snapshot; to restore one,",
        "      run again with --snapshot ID.",
    ]
    lines = [line.removeprefix(_PREFIX) for line in err.splitlines()]
    # Said last, after the restore's own last line; what is restored is
    # still the newest snapshot, as before.
    assert lines[lines.index(note[0]) - 1] == "Restore complete."
    assert ("Restoring the backup of 2026-12-01 02:00, the newest on this "
            "disc.") in lines
    # Every line fits 80 columns with the prefix.
    assert all(len(_PREFIX + line) <= 80 for line in note)


def test_two_computers_with_the_same_folders(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """The computer is named only when two computers backed up the same
    folders within the window."""
    laptop = {**_FAMILY2, "time": "2026-12-01T01:00:00Z",
              "hostname": "laptop"}
    _restore(tmp_path, [laptop, _FAMILY1, _FAMILY2])
    note = _note(capsys.readouterr().err)
    assert note[1] == ("      set also has 2 snapshots of other folders or "
                       "computers,")
    # Newest first.
    assert note[3:5] == [
        "        /data/family1  (2026-12-01 02:00)",
        "        /data/family2 on computer laptop  (2026-12-01 01:00)",
    ]
    assert all(len(_PREFIX + line) <= 80 for line in note[:3])


@pytest.mark.parametrize(
    "snapshots",
    [
        # The same folders, an earlier run.
        [{**_FAMILY2, "time": "2026-11-01T02:00:00Z"}, _FAMILY2],
        # The same folders in another order.
        [{**_FAMILY2, "time": "2026-11-30T02:00:00Z",
          "paths": ["/data/family2", "/data/family1"]},
         {**_FAMILY2, "paths": ["/data/family1", "/data/family2"]}],
        # Other folders, but more than a day before.
        [{**_FAMILY1, "time": "2026-11-29T02:00:00Z"}, _FAMILY2],
        # docker/rustic-c without --hostname: each run a new container
        # ID, the same folders.
        [{**_FAMILY2, "time": "2026-12-01T01:00:00Z",
          "hostname": "3f2a9c0d1e2f"},
         {**_FAMILY2, "hostname": "9b8c7d6e5f4a"}],
        # A container ID next to a computer's name: no computer to tell
        # apart.
        [{**_FAMILY2, "time": "2026-12-01T01:00:00Z",
          "hostname": "3f2a9c0d1e2f"}, _FAMILY2],
        # A folder added: the older snapshot's folders are all in the
        # newest.
        [{**_FAMILY1, "time": "2026-12-01T01:00:00Z"},
         {**_FAMILY2, "paths": ["/data/family1", "/data/family2"]}],
    ],
    ids=["same-folders", "same-folders-reordered", "older-than-a-day",
         "container-ids", "container-id-and-name", "folder-added"],
)
def test_nothing_is_said(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
    snapshots: list[dict[str, object]],
) -> None:
    _restore(tmp_path, snapshots)
    assert _note(capsys.readouterr().err) == []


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
    assert _note(capsys.readouterr().err) == []


def test_no_more_than_five_are_listed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    snaps: list[dict[str, object]] = [
        {"time": f"2026-12-01T01:0{i}:00Z", "paths": [f"/data/d{i}"],
         "hostname": "host-a"}
        for i in range(7)
    ]
    snaps.append(_FAMILY2)
    _restore(tmp_path, snaps)
    note = _note(capsys.readouterr().err)
    assert note[1] == "      set also has 7 snapshots of other folders,"
    assert note[3] == "        /data/d6  (2026-12-01 01:06)"
    assert note[7] == "        /data/d2  (2026-12-01 01:02)"
    assert note[8] == "        and 2 more"


# ── other_sources itself (shared with lcsas stage) ──────────────────


def _snap(sid: str, time: str, paths: list[str], host: str = "h",
          ) -> fb.SnapshotMeta:
    return fb.SnapshotMeta(snapshot_id=sid, time=time, tree="t",
                           paths=paths, hostname=host)


def test_the_window_is_one_day() -> None:
    latest = _snap("n", "2026-12-02T02:00:00Z", ["/b"])
    inside = _snap("i", "2026-12-01T02:00:00Z", ["/a"])   # exactly 24 h
    outside = _snap("o", "2026-12-01T01:59:59Z", ["/c"])
    assert fb.SAME_RUN_SECONDS == 24 * 3600
    assert fb.other_sources([outside, inside, latest], latest) == [
        (inside, "")]


def test_two_hosts_same_paths_and_subsets() -> None:
    latest = _snap("n", "2026-12-01T02:00:41Z", ["/a", "/b"], "desk")
    same_other = _snap("s", "2026-12-01T02:00:00Z", ["/a", "/b"], "laptop")
    subset_other = _snap("u", "2026-12-01T01:00:00Z", ["/a"], "laptop")
    subset_mine = _snap("m", "2026-12-01T00:00:00Z", ["/a"], "desk")
    found = fb.other_sources(
        [subset_mine, subset_other, same_other, latest], latest)
    # Another computer's backup is named, of the same folders or of
    # fewer; this computer's backup of fewer folders is not.
    assert found == [(same_other, "laptop"), (subset_other, "laptop")]


@pytest.mark.parametrize(
    ("hostname", "paths", "key"),
    [
        ("h", ["/b", "/a"], ("h", ("/a", "/b"))),
        ("h", [], ("h", ())),
        ("3f2a9c0d1e2f", ["/a"], ("", ("/a",))),   # a container ID
        ("3F2A9C0D1E2F", ["/a"], ("3F2A9C0D1E2F", ("/a",))),
        (None, "not a list", ("", ())),   # damaged: counted as empty
        # Not a string: no folder, as tier 1 (#1191 review).
        ("h", ["/b", 7, None, ["/n"], "/a"], ("h", ("/a", "/b"))),
    ],
)
def test_snapshot_source(hostname: object, paths: object,
                         key: tuple[str, tuple[str, ...]]) -> None:
    snap = fb.SnapshotMeta(snapshot_id="s", time="", tree="t",
                           paths=paths,  # type: ignore[arg-type]
                           hostname=hostname)  # type: ignore[arg-type]
    assert fb.snapshot_source(snap) == key


def test_paths_and_hostnames_are_shown_escaped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    latest: dict[str, object] = {"time": "2026-12-01T02:00:41Z",
                                 "paths": ["/b"], "hostname": "desk"}
    evil: dict[str, object] = {"time": "2026-12-01T02:00:00Z",
                               "paths": ["/b"], "hostname": "x\x1b[2J"}
    other: dict[str, object] = {"time": "2026-12-01T01:00:00Z",
                                "paths": ["/a\nb"], "hostname": "desk"}
    _restore(tmp_path, [other, evil, latest])
    note = _note(capsys.readouterr().err)
    assert note[3:5] == [
        "        /b on computer x\\x1b[2J  (2026-12-01 02:00)",
        "        /a\\x0ab  (2026-12-01 01:00)",
    ]
