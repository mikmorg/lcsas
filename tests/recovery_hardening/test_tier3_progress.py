"""Hardening test: tier-3 pure-Python restorer emits periodic progress.

Tier-3 restore (pure-Python `restic_fallback.PurePythonRestorer`) is
slow (~1 MB/s).  Without periodic stderr output an operator watching a
quiet terminal cannot tell "still working" from "frozen" and may abort
a valid restore.  Recommendation #9 from the blind-restore audit
required that the restorer emit a periodic ``[restic-fallback]`` line
showing N/M files + MB transferred while it works.

What this test catches:
  - Removal of the periodic progress emission entirely.
  - The standalone bundle (concatenated by `standalone_builder`)
    drifting out of sync — e.g. someone edits the source but forgets
    to verify the bundle still picks up the new code, or someone
    accidentally renames a helper such that it can't be referenced
    from the concatenated form.
  - A regression that breaks the ``LCSAS_PROGRESS=0`` escape hatch
    (operators must be able to silence the chatter on quiet hosts).

A line comes by time: after 5 seconds, then every 30 (#967, #1303).  The
tests set those times to 0, or move the clock, so that a tiny synthetic
repo (2 files, ~30 bytes) prints one.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

# Re-use the existing synthetic-repo builders from the unit-test suite
# rather than re-deriving them — keeps the two suites in lockstep so a
# format change can't drift between them.
_UNIT_DIR = Path(__file__).resolve().parents[1] / "unit"
sys.path.insert(0, str(_UNIT_DIR))
from test_restic_fallback import (  # noqa: E402
    PASSWORD,
    _build_test_repo,
)

from lcsas.restore import restic_fallback  # noqa: E402
from lcsas.restore.restic_fallback import PurePythonRestorer  # noqa: E402
from lcsas.restore.standalone_builder import build_standalone  # noqa: E402

#: What rustic writes in the snapshot of _build_test_repo's two files.
_SUMMARY = {"total_files_processed": 2, "total_bytes_processed": 35}

# Pattern the operator sees in the wild — banner prefix, "N/M", and
# a megabyte counter.  Pinned permissively (\.\d) on MB so a future
# formatter change doesn't break the test unnecessarily, but the
# core "files restored, X MB" structure is locked in.
_PROGRESS_RE = re.compile(
    r"\[restic-fallback\].*\d+/\d+ files? restored,\s*[\d.]+\s*MB",
)


def test_progress_line_emitted_during_restore(tmp_path, capsys, monkeypatch):
    """A progress line lands on stderr between the start and end banners."""
    # A line is always due.
    monkeypatch.setattr(restic_fallback, "_PROGRESS_FIRST_SECONDS", 0.0)
    monkeypatch.setattr(restic_fallback, "_PROGRESS_SECONDS", 0.0)
    # Keep progress enabled regardless of host env.
    monkeypatch.setenv("LCSAS_PROGRESS", "1")

    repo = _build_test_repo(tmp_path, _SUMMARY)
    restorer = PurePythonRestorer(repo, password=PASSWORD)
    restorer.restore(target=tmp_path / "restored")

    err = capsys.readouterr().err
    progress_lines = [ln for ln in err.splitlines() if _PROGRESS_RE.search(ln)]
    assert progress_lines, (
        f"No progress line matched {_PROGRESS_RE.pattern!r} in stderr:\n{err}"
    )

    # Sanity: at least one progress line appears *before* the final
    # "Restore complete." banner — otherwise the operator only sees
    # output after the work is already done, defeating the purpose.
    complete_idx = err.find("Restore complete.")
    assert complete_idx >= 0, "Restore-complete banner missing"
    first_progress_idx = err.find(progress_lines[0])
    assert first_progress_idx < complete_idx, (
        "Progress line emitted only after 'Restore complete.' — should "
        "land while work is in progress, not after."
    )


def test_progress_silenced_by_env_var(tmp_path, capsys, monkeypatch):
    """LCSAS_PROGRESS=0 fully silences the progress output."""
    # A line is always due, but the env-var gate suppresses it.
    monkeypatch.setattr(restic_fallback, "_PROGRESS_FIRST_SECONDS", 0.0)
    monkeypatch.setattr(restic_fallback, "_PROGRESS_SECONDS", 0.0)
    monkeypatch.setenv("LCSAS_PROGRESS", "0")

    repo = _build_test_repo(tmp_path, _SUMMARY)
    restorer = PurePythonRestorer(repo, password=PASSWORD)
    restorer.restore(target=tmp_path / "restored")

    err = capsys.readouterr().err
    assert not _PROGRESS_RE.search(err), (
        f"Progress line emitted despite LCSAS_PROGRESS=0:\n{err}"
    )


def test_progress_final_line_at_completion(tmp_path, capsys, monkeypatch):
    """The last progress line reports the full N/N total, not a partial."""
    # Use the default times (a tiny repo is done before the first) so the
    # ONLY progress line comes from the force-emit at the end.  That
    # final line must show all files done, not e.g. 1/2.
    monkeypatch.setenv("LCSAS_PROGRESS", "1")

    repo = _build_test_repo(tmp_path, _SUMMARY)
    restorer = PurePythonRestorer(repo, password=PASSWORD)
    restorer.restore(target=tmp_path / "restored")

    err = capsys.readouterr().err
    matches = _PROGRESS_RE.findall(err)
    assert matches, f"No progress line found in:\n{err}"

    # Pull the N/M counters off the last progress line and verify
    # N == M (i.e. the restore reported full completion).
    nm_re = re.compile(r"(\d+)/(\d+) files? restored")
    last_match = None
    for ln in err.splitlines():
        m = nm_re.search(ln)
        if m:
            last_match = m
    assert last_match is not None
    done, total = int(last_match.group(1)), int(last_match.group(2))
    assert done == total == 2, (
        f"Final progress line showed {done}/{total}, expected 2/2"
    )


def _clock(monkeypatch, step: float) -> None:
    """The restorer's clock: every reading *step* seconds after the last."""
    import types

    now = [0.0]

    def monotonic() -> float:
        now[0] += step
        return now[0]

    monkeypatch.setattr(restic_fallback, "time",
                        types.SimpleNamespace(monotonic=monotonic))


def test_a_slow_restore_says_progress_by_time_with_the_time_left(
        tmp_path, capsys, monkeypatch):
    """#967: a slow restore prints a line once the first-line delay has
    passed, saying of how much and how long is left at the rate so far.  The
    reviewer saw 9 MB in 75 s with no line at all.  The clock here moves 10 s per reading."""
    monkeypatch.setenv("LCSAS_PROGRESS", "1")
    _clock(monkeypatch, 10.0)

    repo = _build_test_repo(tmp_path, _SUMMARY)
    restorer = PurePythonRestorer(repo, password=PASSWORD)
    restorer.restore(target=tmp_path / "restored")

    err = capsys.readouterr().err
    timed = re.search(
        r"Progress: 0/2 files restored, [\d.]+ MB of [\d.]+ MB; "
        r"about \d+ seconds? left\.", err)
    assert timed, err
    assert timed.start() < err.index("Restore complete."), err


def test_a_fast_restore_is_not_chattier(tmp_path, capsys, monkeypatch):
    """#967: under the first-line delay (the clock barely moves) only
    the final 100% line is printed.  #1303: however many files there are
    (it was a line for every 50 files or 64 MB too)."""
    from tests.unit.tier3_repo_builder import build_repo

    monkeypatch.setenv("LCSAS_PROGRESS", "1")
    _clock(monkeypatch, 0.001)

    tree = {f"f{i:03d}": b"x%d" % i for i in range(120)}
    repo = build_repo(tmp_path, tree, snapshots=[{
        "time": "2026-01-15T10:30:00Z", "paths": ["/home/test"],
        "hostname": "testhost",
        "summary": {"total_files_processed": 120,
                    "total_bytes_processed": sum(map(len, tree.values()))},
    }])
    restorer = PurePythonRestorer(repo, password=PASSWORD)
    restorer.restore(target=tmp_path / "restored")

    err = capsys.readouterr().err
    lines = [ln for ln in err.splitlines() if "Progress:" in ln]
    assert len(lines) == 1 and "120/120 files restored" in lines[0], err
    assert "left" not in lines[0], err


def test_duration_words():
    """#967: the times the estimate and the progress lines print."""
    words = restic_fallback._duration_words
    assert words(0.2) == "1 second"
    assert words(8) == "8 seconds"
    assert words(600) == "10 minutes"
    assert words(3 * 3600 + 10 * 60) == "3 hours 10 minutes"
    assert words(2 * 86400 + 9 * 3600) == "2 days 9 hours"
    # The reviewer's 25 GB at the pure AES's 0.15 MB/s.
    assert words(25 * 1024**3 / restic_fallback._PURE_AES_BYTES_PER_SECOND) == (
        "47 hours 24 minutes")


def test_standalone_bundle_includes_progress_code():
    """The generated python_reader.py inherits the progress logic.

    `standalone_builder.build_standalone()` concatenates `_aes_pure.py`
    and `restic_fallback.py` into a single self-contained script for
    burning onto every disc.  If the concatenation logic ever drops a
    function (e.g. someone renames the source file or changes the
    import-stripping regex), the bundle silently loses code — which
    only surfaces during an actual blind restore.

    This test asserts that the new progress helpers make it into the
    bundle AND that the bundle compiles cleanly.
    """
    bundle = build_standalone()

    # Compile-check first — if this fails, all the substring checks
    # below would be misleading.
    compile(bundle, "<python_reader.py>", "exec")

    for sentinel in (
        "_PROGRESS_FIRST_SECONDS",
        "_PROGRESS_SECONDS",
        "_emit_progress",
        "_say_size",
        "LCSAS_PROGRESS",
    ):
        assert sentinel in bundle, (
            f"Standalone bundle is missing '{sentinel}' — the "
            f"concatenation step may have dropped the progress code."
        )


def test_progress_line_format_human_readable():
    """The progress line format documented in the audit is preserved.

    The blind-restore audit specifically requested an `N/M files
    restored, X MB` style line.  Lock that exact shape so a future
    refactor doesn't silently drop the byte count or the slash form.
    """
    sample = "[restic-fallback] Progress: 7/100 files restored, 12.3 MB."
    assert _PROGRESS_RE.search(sample), (
        "Reference progress line no longer matches the documented "
        "format — update either the format or the regex deliberately."
    )


@pytest.mark.parametrize("env_value", ["1", "yes", "on", ""])
def test_progress_default_on_for_truthy_envs(env_value, tmp_path, capsys, monkeypatch):
    """Only the literal LCSAS_PROGRESS=0 silences progress.

    Defensive: an operator setting LCSAS_PROGRESS to anything other
    than "0" (including unset) must continue to see progress output.
    """
    monkeypatch.setattr(restic_fallback, "_PROGRESS_FIRST_SECONDS", 0.0)
    monkeypatch.setattr(restic_fallback, "_PROGRESS_SECONDS", 0.0)
    if env_value == "":
        monkeypatch.delenv("LCSAS_PROGRESS", raising=False)
    else:
        monkeypatch.setenv("LCSAS_PROGRESS", env_value)

    repo = _build_test_repo(tmp_path, _SUMMARY)
    restorer = PurePythonRestorer(repo, password=PASSWORD)
    restorer.restore(target=tmp_path / "restored")

    err = capsys.readouterr().err
    assert _PROGRESS_RE.search(err), (
        f"Progress unexpectedly silenced with LCSAS_PROGRESS={env_value!r}:\n{err}"
    )
