"""#1191: ``lcsas stage`` warns when "latest" would leave a backup out.

The heir's default restore takes one snapshot, the newest.  A backup
run that makes one snapshot per folder (two ``rustic backup`` commands,
or a profile with two snapshot entries) or per computer gives the heir
only the folders backed up last.  Stage groups the snapshots its discs
carry with the Python reader's own rule (``other_sources``), from the
walk it already makes, and warns.  It does not refuse.  The rule: by
folders, within a day before the newest; the computer only when two
computers backed up the same folders in that day; a Docker container ID
counts as no computer; a backup of fewer of the newest snapshot's
folders from the same computer (a folder added since) is not named.
"""

from __future__ import annotations

import logging

import pytest

from lcsas.cli.commands.stage import _report_snapshot_coverage
from lcsas.packs.snapshot_coverage import (
    SnapshotCoverage,
    SourceGap,
    SourceSnapshot,
    latest_source_gap,
)

A, B, C, D = "a" * 64, "b" * 64, "c" * 64, "d" * 64
_DATA1 = ("host-a", ("/data/family1",))
_DATA2 = ("host-a", ("/data/family2",))

_Snaps = dict[str, tuple[str, tuple[str, tuple[str, ...]]]]


def _cov(snaps: _Snaps) -> SnapshotCoverage:
    """Snapshot ID -> (time, source as snapshot_coverage records it)."""
    cov = SnapshotCoverage()
    for sid, (time, source) in snaps.items():
        cov.missing[sid] = frozenset()
        cov.times[sid] = time
        cov.sources[sid] = source
    return cov


def test_two_snapshots_of_one_run_are_named() -> None:
    """The review's case: /data/family1 at 02:00:00, /data/family2 at
    02:00:41; "latest" is family2 alone."""
    cov = _cov({
        A: ("2026-11-01T02:00:00Z", _DATA1),
        B: ("2026-12-01T02:00:00Z", _DATA1),
        C: ("2026-12-01T02:00:41Z", _DATA2),
    })
    gap = latest_source_gap(cov, [A, B, C])
    # Only one computer: it is not named for the other snapshot.
    assert gap == SourceGap(
        latest=SourceSnapshot(C, "2026-12-01T02:00:41Z", *_DATA2),
        others=(SourceSnapshot(B, "2026-12-01T02:00:00Z", "",
                               ("/data/family1",)),),
    )


@pytest.mark.parametrize(
    "snaps",
    [
        # One source, run after run.
        {A: ("2026-11-01T02:00:00Z", _DATA1),
         B: ("2026-12-01T02:00:00Z", _DATA1)},
        # The other folders' newest backup is more than a day older.
        {A: ("2026-11-29T02:00:00Z", _DATA1),
         B: ("2026-12-01T02:00:41Z", _DATA2)},
        # docker/rustic-c without --hostname: a new container ID per run
        # (snapshot_source records it as no hostname).
        {A: ("2026-12-01T01:00:00Z", ("", ("/data/family2",))),
         B: ("2026-12-01T02:00:41Z", ("", ("/data/family2",)))},
        # A folder added: the older snapshot's folders are all in the
        # newest.
        {A: ("2026-12-01T01:00:00Z", _DATA1),
         B: ("2026-12-01T02:00:41Z",
             ("host-a", ("/data/family1", "/data/family2")))},
    ],
    ids=["one-source", "older-than-a-day", "container-ids", "folder-added"],
)
def test_no_gap(snaps: _Snaps) -> None:
    assert latest_source_gap(_cov(snaps), list(snaps)) is None


def test_container_id_hostnames_are_no_hostname() -> None:
    """What the walk records: snapshot_source maps a container ID to ""."""
    from lcsas.restore.restic_fallback import SnapshotMeta, snapshot_source

    snap = SnapshotMeta(snapshot_id=A, time="", tree="t",
                        paths=["/data/family2"], hostname="3f2a9c0d1e2f")
    assert snapshot_source(snap) == ("", ("/data/family2",))


def test_two_computers_with_the_same_folders() -> None:
    cov = _cov({
        A: ("2026-12-01T01:00:00Z", ("laptop", ("/data/family2",))),
        B: ("2026-12-01T02:00:41Z", _DATA2),
    })
    gap = latest_source_gap(cov, [A, B])
    assert gap is not None
    assert gap.others == (
        SourceSnapshot(A, "2026-12-01T01:00:00Z", "laptop",
                       ("/data/family2",)),)


def test_only_the_snapshots_the_discs_carry_count() -> None:
    cov = _cov({
        A: ("2026-12-01T02:00:00Z", _DATA1),
        B: ("2026-12-01T02:00:41Z", _DATA2),
    })
    assert latest_source_gap(cov, [B]) is None
    # The newest the discs carry is A: B is left off them.
    assert latest_source_gap(cov, [A]) is None
    # No sources recorded (an older coverage): nothing to say.
    assert latest_source_gap(SnapshotCoverage(), [A, B]) is None


def test_a_time_that_does_not_parse_counts_as_recent() -> None:
    cov = _cov({
        A: ("yesterday", ("host-a", ("/home/me",))),
        B: ("2026-12-01T01:00:00Z", _DATA1),
        C: ("2026-12-01T02:00:41Z", _DATA2),
    })
    gap = latest_source_gap(cov, [A, B, C])
    assert gap is not None
    assert gap.latest.snapshot_id == C
    # Newest first.
    assert [o.snapshot_id for o in gap.others] == [B, A]


class _Result:
    snapshots_left_out: dict[str, object] = {}
    snapshots_unchecked: dict[str, str] = {}

    def __init__(self, gaps: dict[str, SourceGap]) -> None:
        self.snapshot_source_gaps = gaps


def test_the_warning(caplog: pytest.LogCaptureFixture) -> None:
    gap = SourceGap(
        latest=SourceSnapshot(C, "2026-12-01T02:00:41Z", *_DATA2),
        others=(SourceSnapshot(B, "2026-12-01T02:00:00Z", "",
                               ("/data/family1",)),
                SourceSnapshot(A, "2026-12-01T01:00:00Z", "laptop\x1b[2J",
                               ("/data/a\nb",))),
    )
    with caplog.at_level(logging.WARNING, logger="lcsas"):
        _report_snapshot_coverage(_Result({"Family": gap}))
    assert [r.levelno for r in caplog.records] == [logging.WARNING] * 6
    assert [r.getMessage() for r in caplog.records] == [
        "WARNING: Repository 'Family': snapshots of other folders were made "
        "within a day of the newest snapshot.  The heir's default restore "
        "(\"latest\") brings back the newest snapshot ONLY:",
        f"  {C[:8]}  2026-12-01T02:00:41Z  host-a: /data/family2",
        "  and NOT these snapshots of other folders:",
        f"  {B[:8]}  2026-12-01T02:00:00Z  /data/family1",
        # Escaped: a path or hostname cannot move the cursor.
        f"  {A[:8]}  2026-12-01T01:00:00Z  laptop\\x1b[2J: /data/a\\x0ab",
        "  Back up all the folders of a repository in ONE snapshot: one "
        "'rustic backup' command with every path (docs/workflows/"
        "backup-and-scan.md, \"One snapshot per backup\").  These discs "
        "are staged anyway; the heir can still restore the others by "
        "giving their snapshot ID.",
    ]


def test_no_gap_no_warning(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="lcsas"):
        _report_snapshot_coverage(_Result({}))
    assert not caplog.records


# ---------------------------------------------------------------------------
# Through the stage: the sources come from the one coverage walk.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("first_time", "warned"),
    [("2026-11-16T02:00:00Z", True), ("2026-11-14T02:00:00Z", False)],
)
def test_stage_reports_the_gap(tmp_path, monkeypatch, first_time: str,
                               warned: bool) -> None:
    import lcsas.burn.orchestrator as orch_mod
    from tests.unit.test_stage_partial_snapshots import ALL, FIRST, OLD, _env

    orch, _conn, _x = _env(tmp_path, monkeypatch)
    walk = orch_mod.snapshot_coverage
    walks = []

    def with_sources(mirror, password_file, held):
        cov = walk(mirror, password_file, held)
        walks.append(cov)
        cov.times.update({OLD: "2026-11-01T02:00:00Z", FIRST: first_time,
                          ALL: "2026-11-16T02:00:41Z"})
        cov.sources.update({OLD: _DATA1, FIRST: _DATA1, ALL: _DATA2})
        return cov

    monkeypatch.setattr(orch_mod, "snapshot_coverage", with_sources)
    result = orch.stage()
    assert len(walks) == 1  # no second walk
    if not warned:
        assert result.snapshot_source_gaps == {}
        return
    gap = result.snapshot_source_gaps["Family"]
    assert gap.latest.snapshot_id == ALL
    assert [(o.snapshot_id, o.paths) for o in gap.others] == [
        (FIRST, ("/data/family1",))]
