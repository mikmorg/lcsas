"""An archive made by an old release, restored by today's readers (#1104).

The catalog fixtures (tests/fixtures/catalogs, #961) keep each release's
disc catalog and a set's metadata, with no packs: they prove the readers
name the right disc, not that they restore data.  No data-bearing disc
set from a tagged release was ever restored by HEAD's tier 1, tier 3
and restore.sh, so a change to the readers that broke what an old
release wrote would ship green.

Rather than keep disc images in git, each archive is made again from its
tag:

1. ``git worktree add`` the release tag into a temporary folder;
2. tests/fixtures/old_release/build_archive.py, run with that worktree's
   ``src`` on ``PYTHONPATH`` (it refuses to run on any other lcsas),
   makes a small archive with the release's own owner commands: two
   backup sets, real rustic, TEST_TINY discs (the staged disc folders);
3. HEAD's META disc (``MetaVolumeBuilder``) restores each set with
   restore.sh: once with tier 1 (HEAD's committed binary), once with
   tiers 1, 2 and 2b taken away (no lcsas-restore, rustic-static or
   restic on the disc, no restic or rustic on PATH) so restore.sh falls
   to tier 3 (HEAD's Python reader); every file must come back byte
   for byte;
4. the same META disc restores each set with restore.bat under wine, by
   HEAD's Windows tier 1 (#1302): Windows is the computer an heir is
   most likely to have, and restore.bat reads a disc's labels, set names
   and lists of backups with code of its own, so a change there could
   refuse an old release's discs with restore.sh still green.

Opt-in: ``LCSAS_OLD_RELEASE=1`` (a few minutes per release, and the
tags must be fetched).  .github/workflows/old-release.yml runs it, and
weekly.yml calls that every Monday.  With the gate open, a missing tag,
rustic or wine fails rather than skips.

``RELEASES`` lists the release tags this runs: the newest ones, for
which the script's owner commands and config keys are the same as
today's.  Add each new release tag, newest first, and name the newest
in old-release.yml's two ``--require`` (its ``--min-passed`` is two
tests per tag; test_old_release_workflow.py checks both).  rc15 renamed
commands and flags (#1009, ADR 0005), but none the script uses: it runs
``init``, ``repo add``, ``scan`` and ``stage`` with no flag but the
global ``--config``, and writes config keys rc11 named (#934), so one
script drives every listed release.  There was no rc14 tag.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from tests.recovery_hardening.test_restore_bat_journey_wine import (  # noqa: F401
    _assert_clean,
    _Run,
    _Wine,
    fresh,
    wine,
)
from tests.recovery_hardening.test_restore_bat_wine_smoke import _map_drive

ROOT = Path(__file__).resolve().parents[2]
BUILDER = ROOT / "tests" / "fixtures" / "old_release" / "build_archive.py"

#: Release tags whose archive HEAD must restore: the newest first.
RELEASES = ["v1.0.0-rc17", "v1.0.0-rc16", "v1.0.0-rc15", "v1.0.0-rc13",
            "v1.0.0-rc12"]

pytestmark = pytest.mark.skipif(
    os.environ.get("LCSAS_OLD_RELEASE") != "1",
    reason="opt-in: LCSAS_OLD_RELEASE=1 (builds each release tag's archive)")


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True,
                          text=True, timeout=300, check=False)


@pytest.fixture(scope="module")
def archive_of(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[Callable[[str], dict[str, object]]]:
    """``archive_of(tag)``: the archive that release made, checked to be
    its own.  Made once per tag, for the restore.sh and the restore.bat
    test; neither writes to it.  The temporary worktrees are removed at
    the end."""
    base = tmp_path_factory.mktemp("old-release")
    added: list[Path] = []
    made: dict[str, dict[str, object]] = {}

    def get(tag: str) -> dict[str, object]:
        if tag in made:
            return made[tag]
        found = _git("rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}")
        assert found.returncode == 0, (
            f"tag {tag} is not in this clone: fetch the tags "
            "(actions/checkout with fetch-depth: 0, or `git fetch --tags`)")
        wt = base / f"wt-{tag}"
        res = _git("worktree", "add", "--detach", str(wt), tag)
        assert res.returncode == 0, res.stderr
        added.append(wt)
        archive = _build(wt, base / f"archive-{tag}")
        # The archive is the release's: made by its lcsas, not by HEAD's.
        assert Path(str(archive["lcsas_file"])).is_relative_to((wt / "src").resolve())
        assert archive["version"] == _version(wt)
        assert len(archive["discs"]) >= 2, archive["discs"]  # type: ignore[arg-type]
        made[tag] = archive
        return archive

    yield get
    for wt in added:
        _git("worktree", "remove", "--force", str(wt))
    _git("worktree", "prune")


def _build(wt: Path, work: Path) -> dict[str, object]:
    assert shutil.which("rustic"), "rustic is not on PATH: LCSAS_OLD_RELEASE=1 needs it"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LCSAS_", "PYTHON"))}
    env["PYTHONPATH"] = str(wt / "src")
    res = subprocess.run(
        [sys.executable, str(BUILDER), "--work", str(work), "--expect-src", str(wt / "src")],
        cwd=work.parent, env=env, capture_output=True, text=True, timeout=900, check=False)
    assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"
    return json.loads((work / "archive.json").read_text())


def _version(wt: Path) -> str:
    m = re.search(r'^version = "([^"]+)"', (wt / "pyproject.toml").read_text(), re.M)
    assert m, "no version in the tag's pyproject.toml"
    return m.group(1)


def _digest(folder: Path) -> dict[str, str]:
    return {
        p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(folder.rglob("*")) if p.is_file()
    }


def _path_without_stock_tools(farm: Path) -> Path:
    """A folder of links to every program in /usr/bin and /bin but
    restic and rustic, for PATH: restore.sh then finds no stock tool for
    tier 2b, whatever this computer has installed."""
    farm.mkdir(parents=True)
    for d in (Path("/usr/bin"), Path("/bin")):
        for p in sorted(d.iterdir()) if d.is_dir() else ():
            if p.name.startswith(("restic", "rustic")):
                continue
            link = farm / p.name
            if not link.exists() and not link.is_symlink():
                link.symlink_to(p)
    return farm


def _heir(archive: dict[str, object], work: Path, name: str, *,
          tier3: bool) -> tuple[subprocess.CompletedProcess[str], Path]:
    """restore.sh of a META disc built from HEAD, with every disc of the
    archive mounted and no questions; with *tier3*, every tier before
    tier 3 taken away: tier 1 (lcsas-restore), tier 2 (rustic-static)
    and tier 2b (a bundled restic, or a restic or rustic on PATH).
    Since rc16 a disc carries its set's pack list (LCSAS_PACKS.txt), so
    with rustic here restore.sh puts the set together and restores by
    tier 2; an older release's discs have none and tier 2 skips.  Taking
    tiers 2 and 2b away too makes the tier-3 run reach tier 3 for every
    release, pack list or not."""
    from lcsas.meta.builder import MetaVolumeBuilder

    run = work / f"heir-{name}-{'t3' if tier3 else 't1'}"
    mnt = run / "mnt"
    mnt.mkdir(parents=True)
    for label, tree in sorted(archive["discs"].items()):  # type: ignore[attr-defined]
        shutil.copytree(tree, mnt / label)
    meta = mnt / "LCSAS_META"
    MetaVolumeBuilder(meta, catalog_db_path=None, allow_no_dvdisaster_source=True).build()
    if tier3:
        bins = meta / "recovery" / "bin"
        gone = list(bins.rglob("lcsas-restore*"))
        assert gone, "the META disc has no tier-1 program to take away"
        gone += [p for pat in ("rustic-static*", "restic*") for p in bins.rglob(pat)]
        for p in gone:
            p.unlink()
    for sub in ("home", "tmp"):
        (run / sub).mkdir()
    out = run / "restored"
    path = "/usr/bin:/bin"
    if tier3:
        path = str(_path_without_stock_tools(run / "path"))
    env = {
        "PATH": path,
        "HOME": str(run / "home"),
        "TMPDIR": str(run / "tmp"),
        "LCSAS_MOUNT_DIRS": str(mnt),
        "LCSAS_TOOLS_DIR": str(run / "tools"),
        "LCSAS_NEWEST_DISC_PROMPT": "0",
        "LCSAS_ANOTHER_SET": "0",
        "LCSAS_INTERACTIVE": "off",
        "LCSAS_BACKUP_SET": name,
    }
    sets = archive["sets"]
    res = subprocess.run(
        ["sh", str(meta / "restore.sh"),
         "--password-file", sets[name]["password_file"],  # type: ignore[index]
         "--restore-folder", str(out)],
        capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=900)
    return res, out


@pytest.mark.parametrize("tag", RELEASES)
def test_heads_readers_restore_an_old_releases_archive(
    tag: str, tmp_path: Path, archive_of: Callable[[str], dict[str, object]],
) -> None:
    archive = archive_of(tag)
    for name, meta in archive["sets"].items():  # type: ignore[attr-defined]
        for tier3 in (False, True):
            res, out = _heir(archive, tmp_path, name, tier3=tier3)
            how = f"{tag} set {name} by {'tier 3' if tier3 else 'tier 1'}"
            assert res.returncode == 0, f"{how}: rc={res.returncode}\n{res.stderr[-4000:]}"
            assert (f"[tier {3 if tier3 else 1}]" in res.stderr
                    or f"[tier {3 if tier3 else 1}]" in res.stdout), (
                f"{how}: restore.sh did not say it used that tier\n{res.stderr[-4000:]}")
            assert _digest(out / name) == meta["files"], f"{how}: files differ"


@pytest.mark.parametrize("tag", RELEASES)
def test_heads_restore_bat_restores_an_old_releases_archive(
    tag: str, tmp_path: Path, archive_of: Callable[[str], dict[str, object]],
    request: pytest.FixtureRequest,
) -> None:
    """#1302: HEAD's restore.bat and Windows tier 1, under wine, with
    every disc of the archive in a drive of its own and the META disc in
    another.  wine cannot run the relaunch from the tools folder, so the
    script runs from the META disc (LCSAS_NO_RELOCATE=1)."""
    from lcsas.meta.builder import MetaVolumeBuilder

    assert shutil.which("wine"), "wine is not on PATH: LCSAS_OLD_RELEASE=1 needs it"
    prefix: _Wine = request.getfixturevalue("fresh")
    archive = archive_of(tag)
    meta_disc = tmp_path / "LCSAS_META"
    MetaVolumeBuilder(meta_disc, catalog_db_path=None,
                      allow_no_dvdisaster_source=True).build()
    letters = iter("DEFHIJKLMNOPQRSTUVWXYZ")
    for _label, tree in sorted(archive["discs"].items()):  # type: ignore[attr-defined]
        _map_drive(prefix.prefix, next(letters), Path(tree))
    _map_drive(prefix.prefix, "G", meta_disc)

    for name, meta in archive["sets"].items():  # type: ignore[attr-defined]
        folder = f"old-{tag.rpartition('-')[2]}-{name}"
        run = _Run(prefix, "G:\\restore.bat", {
            "LCSAS_NO_RELOCATE": "1",
            "LCSAS_TOOLS_DIR": f"C:\\tools-{folder}",
            "LCSAS_NEWEST_DISC_PROMPT": "0",
            "LCSAS_ANOTHER_SET": "0",
            "LCSAS_INTERACTIVE": "off",
            "LCSAS_BACKUP_SET": name,
            "LCSAS_PASSWORD": Path(meta["password_file"]).read_text().strip(),
        })
        try:
            run.answer("Restore to which folder?", f"C:\\{folder}")
            run.expect("Restore complete")
        finally:
            rc = run.finish()
        out = run.text
        how = f"{tag} set {name} by restore.bat"
        _assert_clean(out)
        assert rc == 0, f"{how}: rc={rc}\n{out}"
        assert "[tier 1] running" in out and "[tier 2]" not in out, f"{how}\n{out}"
        assert _digest(prefix.drive_c / folder / name) == meta["files"], (
            f"{how}: files differ\n{out}")
