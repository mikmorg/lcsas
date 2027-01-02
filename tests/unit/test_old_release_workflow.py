"""The old-release gate runs every release tag since rc18 (#1104, #1298).

tests/recovery_hardening/test_old_release_restore.py makes an archive
with each tag in its ``RELEASES`` and restores it with HEAD's readers,
by restore.sh and by restore.bat.
It is opt-in, so a tag left out of ``RELEASES`` is never seen: two
releases once went untested that way.  .github/workflows/old-release.yml
checks the run by the newest tag's name and a floor of passed tests, so
it must follow ``RELEASES`` too.  The tag check needs the tags, which
test.yml's shallow clone lacks: old-release.yml runs it in a step of its
own, and so does the lab's gate.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
from pathlib import Path

import pytest

from lcsas.db.schema import OLDEST_SUPPORTED_RELEASE

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "old-release.yml"
_FILE = "tests/recovery_hardening/test_old_release_restore.py::"
#: The two tests each release gets: restore.sh (tiers 1 and 3), and
#: restore.bat under wine (#1302).
TEST_IDS = (_FILE + "test_heads_readers_restore_an_old_releases_archive",
            _FILE + "test_heads_restore_bat_restores_an_old_releases_archive")

#: The release candidate of the oldest supported release (#1356).
_FIRST_RC = 18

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


def test_releases_start_at_the_oldest_supported_one_newest_first() -> None:
    assert RELEASES[-1] == OLDEST_SUPPORTED_RELEASE == f"v1.0.0-rc{_FIRST_RC}"
    assert [_rc(t) for t in RELEASES] == sorted(
        (_rc(t) for t in RELEASES), reverse=True)
    assert len(set(RELEASES)) == len(RELEASES)


def test_workflow_requires_the_newest_release_and_every_one() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    for test_id in TEST_IDS:
        assert hasattr(_mod, test_id.rpartition("::")[2]), test_id
        assert f'--require "{test_id}[{RELEASES[0]}]"' in text
    floor = re.search(r"old-release\.xml --min-passed (\d+)", text)
    assert floor, "old-release.yml lost its --min-passed floor"
    assert int(floor.group(1)) == len(TEST_IDS) * len(RELEASES)


def test_a_change_to_the_readers_starts_the_gate() -> None:
    """#1223 (tests-ci-3): the gate proves HEAD's readers, but a PR that
    changed one did not start it; the break showed the next Monday."""
    text = WORKFLOW.read_text(encoding="utf-8")
    paths = text.partition("    paths:\n")[2].partition("  workflow_dispatch")[0]
    for glob in ("src/lcsas/restore/**", "src/lcsas/meta/**",
                 "recovery/scripts/**", "recovery/bin/**"):
        assert f'- "{glob}"\n' in paths, f"{glob} does not start old-release.yml"


def _head_rc() -> int | None:
    """HEAD's own release candidate number (1.0.0rcN in
    src/lcsas/__init__.py), or None when HEAD is no release candidate."""
    text = (ROOT / "src" / "lcsas" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'^__version__ = "([^"]+)"$', text, re.MULTILINE)
    assert m, "src/lcsas/__init__.py lost its __version__ line"
    rc = re.fullmatch(r"1\.0\.0rc(\d+)", m.group(1))
    return int(rc.group(1)) if rc else None


def _tags_due(tags: list[str], head_rc: int | None) -> list[str]:
    """The release tags RELEASES must list at a commit whose version is
    1.0.0rc<head_rc>: every rc from rc18 on that is older than HEAD's own.
    HEAD's own tag (and any later one) is not due: RELEASES cannot name a
    tag before it exists (old-release.yml's --require would then name an
    archive that cannot be made), and a checkout of a tag, or master
    between a tag and the next version bump, must stay green.  The bump
    to 1.0.0rc<N+1> is the commit that adds rc<N>."""
    due = []
    for tag in tags:
        m = re.fullmatch(r"v1\.0\.0-rc(\d+)", tag)
        if m and int(m.group(1)) >= _FIRST_RC and (
                head_rc is None or int(m.group(1)) < head_rc):
            due.append(tag)
    return due


@pytest.mark.parametrize("tags, head_rc, due", [
    # At the rc19 tag, and on master until the next bump.
    (["v1.0.0-rc18", "v1.0.0-rc19"], 19, ["v1.0.0-rc18"]),
    # The bump to rc20: rc19 is due now.
    (["v1.0.0-rc18", "v1.0.0-rc19"], 20, ["v1.0.0-rc18", "v1.0.0-rc19"]),
    # Releases before rc18 are not supported.
    (["v1.0.0-rc17", "v1.0.0-rc18"], 19, ["v1.0.0-rc18"]),
    # A final version: every release candidate since rc18 is due.
    (["v1.0.0-rc18", "v1.0.0", "v1.0.0-rc9x"], None, ["v1.0.0-rc18"]),
])
def test_tags_due(tags: list[str], head_rc: int | None, due: list[str]) -> None:
    assert _tags_due(tags, head_rc) == due


def test_head_is_a_release_candidate_or_a_final() -> None:
    rc = _head_rc()
    assert rc is None or rc >= _FIRST_RC


def test_every_tag_since_rc18_is_listed() -> None:
    """When the clone has the tags (the lab's, and old-release.yml's own
    step, which checks out with every tag and fails on a skip), no
    release candidate from rc18 up to the one before HEAD's version is
    missing from RELEASES.  test.yml's shallow clone has no tags: it
    skips there."""
    res = subprocess.run(
        ["git", "-C", str(ROOT), "tag", "-l", "v1.0.0-rc*"],
        capture_output=True, text=True, timeout=60, check=False)
    if res.returncode != 0 or not res.stdout.split():
        pytest.skip("this clone has no release tags")
    missing = sorted(set(_tags_due(res.stdout.split(), _head_rc()))
                     - set(RELEASES), key=_rc)
    assert not missing, f"tags not in RELEASES: {missing}"
