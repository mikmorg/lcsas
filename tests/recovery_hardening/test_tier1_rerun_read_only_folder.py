"""#1073 for tier 1: a rerun fills a read-only folder (#1104).

A 0555 folder (a Go module cache, a read-only share) holding two files,
one of whose packs is on a disc that is not at hand: the first run
restores the other file, lists this one and leaves the folder 0555; the
rerun, with the pack back, must restore it (the "skip the disc, rerun
later" flow) and leave the folder 0555 again.

Tier 3 has this test (tests/unit/test_tier3_resume.py,
test_a_rerun_fills_a_read_only_folder).  Tier 1's own C test
(recovery/tests/test_tree.c, test_readonly_dir_with_children, #654)
reruns over a FINISHED read-only tree only, never one with a file left
to fill.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.recovery_hardening.test_readers_target_errors import rows, run_tier1
from tests.unit.tier3_repo_builder import build_repo


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0,
                    reason="root writes into a read-only folder")
def test_a_rerun_fills_a_read_only_folder(tmp_path: Path) -> None:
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
        first = run_tier1(repo, target, tmp_path)
        assert first.returncode == 4, first.stderr
        assert rows(target) == [("ro/b", f"pack not found: {pack}")]
        assert (target / "ro" / "a").read_bytes() == b"alpha\n"
        assert (target / "ro").stat().st_mode & 0o777 == 0o555

        away.rename(pack_file)
        second = run_tier1(repo, target, tmp_path)
        assert second.returncode == 0, second.stderr
        assert (target / "ro" / "b").read_bytes() == b"bravo\n"
        assert (target / "ro" / "a").read_bytes() == b"alpha\n"
        assert (target / "ro").stat().st_mode & 0o777 == 0o555
        assert rows(target) == []
    finally:
        if (target / "ro").exists():
            (target / "ro").chmod(0o755)
