"""The old-release gate runs every release tag since rc12 (#1104, #1298).

tests/recovery_hardening/test_old_release_restore.py makes an archive
with each tag in its ``RELEASES`` and restores it with HEAD's readers.
It is opt-in, so a tag left out of ``RELEASES`` is never seen: rc15 and
rc16 went untested until rc17.  .github/workflows/old-release.yml
checks the run by the newest tag's name and a floor of passed tests, so
it must follow ``RELEASES`` too.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "old-release.yml"
TEST_ID = ("tests/recovery_hardening/test_old_release_restore.py::"
           "test_heads_readers_restore_an_old_releases_archive")

_spec = importlib.util.spec_from_file_location(
    "old_release_restore",
    ROOT / "tests" / "recovery_hardening" / "test_old_release_restore.py")
assert _spec is not None and _spec.loader is not None
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
RELEASES: list[str] = _mod.RELEASES


def _rc(tag: str) -> int:
    m = re.fullmatch(r"v1\.0\.0-rc(\d+)", tag)
    assert m, f"not a release candidate tag: {tag}"
    return int(m.group(1))


def test_releases_list_rc15_and_rc16_newest_first() -> None:
    assert "v1.0.0-rc16" in RELEASES
    assert "v1.0.0-rc15" in RELEASES
    assert [_rc(t) for t in RELEASES] == sorted(
        (_rc(t) for t in RELEASES), reverse=True)
    assert len(set(RELEASES)) == len(RELEASES)


def test_workflow_requires_the_newest_release_and_every_one() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert f'--require "{TEST_ID}[{RELEASES[0]}]"' in text
    floor = re.search(r"old-release\.xml --min-passed (\d+)", text)
    assert floor, "old-release.yml lost its --min-passed floor"
    assert int(floor.group(1)) == len(RELEASES)


def test_every_tag_since_rc12_is_listed() -> None:
    """When the clone has the tags (CI's old-release job fetches them),
    no release candidate from rc12 on is missing from RELEASES."""
    res = subprocess.run(
        ["git", "-C", str(ROOT), "tag", "-l", "v1.0.0-rc*"],
        capture_output=True, text=True, timeout=60, check=False)
    tags = [t for t in res.stdout.split()
            if re.fullmatch(r"v1\.0\.0-rc\d+", t) and _rc(t) >= 12]
    if res.returncode != 0 or not tags:
        pytest.skip("this clone has no release tags")
    missing = sorted(set(tags) - set(RELEASES), key=_rc)
    assert not missing, f"tags not in RELEASES: {missing}"
