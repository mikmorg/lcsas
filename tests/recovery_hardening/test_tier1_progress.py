"""Hardening test for tier-1 restore progress output (recommendation #9).

The v3 blind-restore transcript flagged a "did it freeze?" concern:
tier 3 (`restic_fallback.py`) prints one banner ("Loaded index: N blobs
across M index files.") at startup and then silently restores; tier 1
(`lcsas-restore`) was even quieter.  An operator watching a multi-disc
restore had no way to tell whether the binary was making progress or
had wedged on a stalled read.

The fix: ``lcsas-restore`` now emits ``[lcsas-restore] progress:
N of M files, X of Y MB`` to stderr at restore start, every ~16 blobs
OR ~1 MB of decoded data (whichever fires first), and at restore end.
The totals are the snapshot's own summary (#1008); a snapshot without
one gives ``N files, X MB``.  (#966 dropped the size of the whole
index as a total: it is not the snapshot's, so a finished restore
ended below 100 %.)

This test pins three properties of that contract:

  * ``progress:`` lines appear in stderr for a restore that processes
    more than the per-tick threshold (>= 32 blobs).
  * At least one progress line matches the canonical pattern
    ``\\[lcsas-restore\\] progress: N[ of M] files, X[ of Y] MB``.
  * A finished restore (a fresh one, and one run again over it, with
    hardlinks and a link among the files) ends at the snapshot's totals
    (#1008).
  * Progress is interleaved with the restore (a progress line shows
    up *before* "restore complete"), not just dumped at the end —
    otherwise the anti-freeze UX value is zero.

What this catches:
  - Regression that removes ``lcsas_progress_tick`` from the inner
    blob loop in ``tree.c`` (the operator sees only the start banner
    and the final summary, with nothing in between for a long restore).
  - A refactor that swaps ``stderr`` for ``stdout`` and breaks the
    contract that progress is on stderr (so it composes cleanly with
    pipelines that capture restore output).
  - Changing the format string in a way that breaks the canonical
    regex used by downstream log scrapers / dashboards.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
RECOVERY = REPO_ROOT / "recovery"
# ``LCSAS_RESTORE_BIN`` overrides the default build location so the
# audit's parallel-instrumented builds (coverage-c #150, sanitiser
# #152) can point this test at an alternate binary without forking.
BINARY = Path(os.environ["LCSAS_RESTORE_BIN"]) if os.environ.get(
    "LCSAS_RESTORE_BIN"
) else RECOVERY / "build" / "lcsas-restore"

# Reuse the e2e fixture builder so we get a real restic-format repo
# the C binary can parse.  This is the cheapest way to exercise the
# whole tree -> blob -> tick code path; a unit test that stubbed
# read_blob would not catch the "tick called from the wrong place"
# regressions this hardening test exists for.
sys.path.insert(0, str(RECOVERY / "tests"))
sys.path.insert(0, str(REPO_ROOT / "src"))

PROGRESS_RE = re.compile(
    r"\[lcsas-restore\] progress: (\d+)(?: of (\d+))? files, "
    r"(\d+)(?: of (\d+))? MB"
)


def _build_repo_or_skip(tmp: Path) -> tuple[Path, Path, Path]:
    """Build a synthetic repo with >= 32 blobs.  Returns (repo, target, pw).

    Skips the test (rather than failing) if the tier-1 binary isn't
    built or the e2e fixture helper can't be imported -- this matches
    the rest of recovery_hardening's "skip-when-toolchain-absent" rule.
    """
    _override = os.environ.get("LCSAS_RESTORE_BIN")
    if _override and not (BINARY.is_file() and os.access(BINARY, os.X_OK)):
        pytest.skip(f"LCSAS_RESTORE_BIN={_override!r} not executable")
    if not BINARY.exists():
        pytest.skip(f"tier-1 binary not built at {BINARY} "
                    f"(run `make -C recovery build/lcsas-restore`)")
    try:
        import test_e2e  # type: ignore  # noqa: F401
    except ImportError as e:
        pytest.skip(f"recovery/tests/test_e2e helper not importable: {e}")
    import test_e2e  # type: ignore

    repo = tmp / "repo"
    target = tmp / "out"
    pwfile = tmp / "pw"
    pwfile.write_text("p\n")
    # 40 files -> 40 data blobs + 1 tree blob = 41 blobs, well above
    # the 16-blob per-tick threshold so we are guaranteed >= 2 ticks
    # (one mid-restore, one final summary).
    files = {f"file_{i:03d}.bin": os.urandom(64) for i in range(40)}
    test_e2e.build_repo(repo, "p", files, v2=False)
    return repo, target, pwfile


def _run_restore(repo: Path, target: Path, pwfile: Path
                 ) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(BINARY),
         "--repo", str(repo),
         "--password-file", str(pwfile),
         "--restore-folder", str(target),
         "--snapshot", "latest"],
        capture_output=True, text=True, timeout=30,
    )


def test_progress_lines_emitted() -> None:
    """Restore over >= 32 blobs must emit at least one canonical
    progress line on stderr."""
    tmp = Path(tempfile.mkdtemp(prefix="lcsas_progress_"))
    try:
        repo, target, pw = _build_repo_or_skip(tmp)
        res = _run_restore(repo, target, pw)
        assert res.returncode == 0, (
            f"restore failed: rc={res.returncode}\n"
            f"stdout:{res.stdout}\nstderr:{res.stderr}"
        )
        matches = PROGRESS_RE.findall(res.stderr)
        assert matches, (
            "no canonical progress line in stderr; the operator gets "
            f"no anti-freeze signal during long restores.\nstderr:\n"
            f"{res.stderr}"
        )
        # #966: never the index size as a total; #1008: this fixture's
        # snapshot has no summary, so no total at all.
        assert not re.search(r"progress: \d+/\d+", res.stderr), res.stderr
        assert all(not m[1] and not m[3] for m in matches), res.stderr
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_progress_is_interleaved_not_only_final() -> None:
    """A progress line must appear *before* the 'restore complete'
    banner -- otherwise the anti-freeze UX value is zero (the operator
    only sees motion after the run is already done)."""
    tmp = Path(tempfile.mkdtemp(prefix="lcsas_progress_inter_"))
    try:
        repo, target, pw = _build_repo_or_skip(tmp)
        res = _run_restore(repo, target, pw)
        assert res.returncode == 0, res.stderr

        # Find positions of the first progress line and the 'restore
        # complete' line.  Both should be present; progress should be
        # strictly first.
        complete_match = re.search(r"restore complete", res.stderr)
        progress_match = PROGRESS_RE.search(res.stderr)
        assert complete_match, (
            f"missing 'restore complete' banner; stderr:\n{res.stderr}"
        )
        assert progress_match, (
            f"missing progress line; stderr:\n{res.stderr}"
        )
        assert progress_match.start() < complete_match.start(), (
            "progress line appears AFTER 'restore complete' -- it's not "
            "actually surfacing during-restore progress, just a final "
            "dump.  This defeats the anti-freeze UX.\n"
            f"stderr:\n{res.stderr}"
        )

        # And require at least one mid-restore progress line (not just
        # the start banner with 0/N).  With 40 data blobs the inner
        # loop should tick at blob 16, 32, and 40 (final summary).
        non_zero = [m for m in PROGRESS_RE.findall(res.stderr)
                    if int(m[0]) > 0]
        assert non_zero, (
            "only the 0/N start banner appeared; the inner-loop tick "
            "is not running.\nstderr:\n" + res.stderr
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@pytest.mark.parametrize(("summary", "want"), [
    # The snapshot's totals: the last line is at them.
    ({"total_files_processed": 40, "total_bytes_processed": 40 * 64},
     ("40", "40", "0", "0")),
    # No usable summary: no totals.
    ({"total_files_processed": "40", "total_bytes_processed": -1},
     ("40", "", "0", "")),
    ([40], ("40", "", "0", "")),
])
def test_the_totals_are_the_snapshots_summary(
        tmp_path: Path, summary: object, want: tuple[str, ...]) -> None:
    """#1008: the totals come from the snapshot's summary, when it is an
    object with whole numbers; anything else gives no total."""
    _build_repo_or_skip(tmp_path)  # skips when the binary or helper is absent
    import test_e2e  # type: ignore

    repo = tmp_path / "repo-summary"
    files = {f"file_{i:03d}.bin": os.urandom(64) for i in range(40)}
    test_e2e.build_repo(repo, "p", files, v2=False, summary=summary)
    res = _run_restore(repo, tmp_path / "out-summary", tmp_path / "pw")
    assert res.returncode == 0, res.stderr
    lines = PROGRESS_RE.findall(res.stderr)
    assert lines and lines[-1] == want, res.stderr


def test_files_on_a_disc_not_in_a_drive_are_counted(tmp_path: Path) -> None:
    """#1008: a restore that cannot ask for a disc (no terminal) ends with
    the files restored, of the snapshot's total, and what the others
    need; the screen has no "item(s)" count of rows.  (Also runs main.c's
    closing count under coverage-c.)"""
    _build_repo_or_skip(tmp_path)  # skips when the binary or helper is absent
    import test_e2e  # type: ignore

    repo = tmp_path / "repo-missing"
    files = {f"file_{i}.bin": os.urandom(64) for i in range(4)}
    test_e2e.build_repo(repo, "p", files, v2=False, split_packs=2,
                        summary={"total_files_processed": 4,
                                 "total_bytes_processed": 4 * 64})
    packs = sorted(p for p in (repo / "data").rglob("*") if p.is_file())
    assert len(packs) == 2, packs
    packs[0].unlink()
    res = _run_restore(repo, tmp_path / "out-missing", tmp_path / "pw")
    assert res.returncode == 4, res.stderr
    assert re.search(
        r"\[lcsas-restore\] finished with errors: \d of 4 files were "
        r"restored; \d needs? a disc that was not in a drive\.", res.stderr
    ), res.stderr
    assert "need a disc that was not in a drive; see" not in res.stderr


@pytest.mark.skipif(shutil.which("rustic") is None, reason="needs rustic")
def test_a_finished_restore_ends_at_the_snapshots_totals(tmp_path: Path) -> None:
    """#1008: the totals are the snapshot's summary (rustic writes one),
    and a finished restore ends at them: files, hardlinks and a link all
    count, and a run again over a finished restore (every file skipped)
    ends there too."""
    if not BINARY.exists():
        pytest.skip(f"tier-1 binary not built at {BINARY}")
    src = tmp_path / "src"
    (src / "d").mkdir(parents=True)
    for i in range(6):
        (src / "d" / f"f{i}").write_bytes(os.urandom(400 * 1024))
    os.link(src / "d" / "f0", src / "hard")
    (src / "link").symlink_to("d/f1")
    pw = tmp_path / "pw"
    pw.write_text("p\n")
    repo = tmp_path / "repo"
    for args in (["init"], ["backup", str(src)]):
        subprocess.run(["rustic", "-r", str(repo), "--no-cache",
                        "--password-file", str(pw), *args],
                       capture_output=True, check=True, timeout=120)
    target = tmp_path / "out"
    for run in ("fresh", "again"):
        res = _run_restore(repo, target, pw)
        assert res.returncode == 0, f"{run}: {res.stderr}"
        lines = PROGRESS_RE.findall(res.stderr)
        assert lines, res.stderr
        first, last = lines[0], lines[-1]
        # 8 items that are not folders: 6 files, the hardlink, the link;
        # 7 x 400 KiB = 2.7 MiB.
        assert first[:2] == ("0", "8") and first[2:] == ("0", "2"), (
            run, res.stderr)
        assert last == ("8", "8", "2", "2"), (run, res.stderr)
