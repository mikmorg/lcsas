"""#1100: the tier-2 rustic the META disc ships is executed, not only pinned.

Tier 2 on a META disc is the upstream rustic release pinned in
recovery/UPSTREAM.sha256: the static musl build for Linux x86_64
(``bin/<target>/rustic-static``) and the windows-gnu ``rustic.exe``.
CI ran only the -gnu rustic of .github/actions/install-rustic, and the
e2e fixtures build META without the upstream cache, so neither shipped
binary was ever run anywhere: a bad pin, a broken release asset or a
CLI change in it would reach a burned disc unseen.

These tests take each binary from the upstream cache that
``recovery/scripts/fetch_upstream.sh`` fills (``$LCSAS_RECOVERY_CACHE``,
default ``~/.cache/lcsas/recovery-binaries``), check the archive
against its pin, extract the binary themselves, and restore a repository
written by the pinned rustic with it:

* the musl ``rustic-static`` through restore.sh, as tier 2 of a
  single-disc set with no tier-1 binary, byte for byte;
* ``rustic.exe`` under wine, byte for byte.

They skip when the cache does not hold the archive (run
``make fetch-recovery`` first).  The recovery-hardening job of test.yml
fetches the two archives and runs them.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from tests.recovery_hardening._diff_helpers import build_rustic_repo, diff_trees
from tests.recovery_hardening._wine_helpers import stop_wineserver

REPO_ROOT = Path(__file__).resolve().parents[2]
UPSTREAM = REPO_ROOT / "recovery" / "UPSTREAM.sha256"
RESTORE_SH = REPO_ROOT / "recovery" / "scripts" / "restore.sh"
HOST_TARGET = "x86_64-unknown-linux-musl"
WIN_TARGET = "x86_64-pc-windows-gnu"
PASSWORD = "shipped-tier2-password"

CACHE = Path(os.environ.get("LCSAS_RECOVERY_CACHE")
             or Path.home() / ".cache" / "lcsas" / "recovery-binaries")


def _pin(target: str) -> tuple[str, str]:
    """(sha256, file name) of the rustic archive pinned for *target*."""
    for line in UPSTREAM.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if (len(parts) == 2 and not line.startswith("#")
                and parts[1].startswith(f"rustic/{target}/")):
            return parts[0], parts[1].rsplit("/", 1)[1]
    raise AssertionError(f"recovery/UPSTREAM.sha256 pins no rustic for {target}")


def _archive(target: str) -> Path | None:
    _, name = _pin(target)
    path = CACHE / "rustic" / target / name
    return path if path.is_file() else None


_MUSL_ARCHIVE = _archive(HOST_TARGET)
_WIN_ARCHIVE = _archive(WIN_TARGET)
_FETCH = "(make fetch-recovery, or set LCSAS_RECOVERY_CACHE)"


def _shipped_binary(target: str, name: str, dest: Path) -> Path:
    """Extract *name* from the pinned archive for *target* into *dest*,
    after checking the archive against its pin."""
    archive = _archive(target)
    assert archive is not None, f"no {target} rustic archive in {CACHE}"
    want, _ = _pin(target)
    got = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert got == want, (
        f"{archive} does not match its pin in recovery/UPSTREAM.sha256: "
        f"{got} != {want}"
    )
    with tarfile.open(archive) as tar:
        member = next((m for m in tar.getmembers()
                       if m.isfile() and Path(m.name).name == name), None)
        assert member is not None, f"{archive} holds no {name}"
        fh = tar.extractfile(member)
        assert fh is not None
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(fh.read())
    dest.chmod(0o755)
    return dest


def _source(src: Path) -> None:
    src.mkdir()
    (src / "a.txt").write_text("tier 2 shipped\n")
    (src / "sub").mkdir()
    (src / "sub" / "b.bin").write_bytes(os.urandom(300_000))
    (src / "sub" / "empty").write_bytes(b"")


def _restored_root(target: Path) -> Path:
    """The folder the source tree came back in (restore.sh leaves its
    marker at the top of *target*, beside the snapshot's own path)."""
    found = sorted(target.rglob("a.txt"))
    assert len(found) == 1, f"expected one a.txt under {target}: {found}"
    return found[0].parent


def _backup(tmp_path: Path) -> tuple[Path, Path, Path]:
    if not shutil.which("rustic"):
        pytest.skip("rustic not on PATH (it writes the test repository)")
    src = tmp_path / "src"
    _source(src)
    pw = tmp_path / "pw"
    pw.write_text(PASSWORD + "\n")
    repo = tmp_path / "repo"
    build_rustic_repo(src, repo, pw)
    return src, repo, pw


@pytest.mark.skipif(_MUSL_ARCHIVE is None,
                    reason=f"no {HOST_TARGET} rustic archive in {CACHE} {_FETCH}")
def test_shipped_musl_rustic_static_restores_as_tier_2(tmp_path: Path) -> None:
    """restore.sh, tier 1 absent, runs the shipped musl rustic-static as
    tier 2 on a single-disc set, and the restore is byte-identical."""
    recovery = tmp_path / "disc"
    rustic_static = _shipped_binary(
        HOST_TARGET, "rustic", recovery / "bin" / HOST_TARGET / "rustic-static")
    src, repo, _ = _backup(tmp_path)
    # A single-disc set: the repository, data/ included, under metadata/.
    shutil.copytree(repo, recovery / "metadata" / "alpha")

    target = tmp_path / "restored"
    env = {
        **os.environ,
        "LCSAS_MOUNT_DIRS": "",
        "LCSAS_TIER_FALLBACK": "1",
        "LCSAS_ALLOW_NO_PACK_SEARCH": "1",
    }
    res = subprocess.run(
        ["sh", str(RESTORE_SH), "--restore-folder", str(target), str(recovery)],
        input=PASSWORD + "\n", capture_output=True, text=True,
        env=env, timeout=300,
    )
    out = f"rc={res.returncode}\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    assert res.returncode == 0, out
    assert f"[tier 2] using vendored rustic-static ({HOST_TARGET})" in res.stderr, out
    assert "falling through" not in res.stderr, out
    assert "[tier 2b]" not in res.stderr and "[tier 3]" not in res.stderr, out
    assert rustic_static.is_file()
    diffs = diff_trees(src, _restored_root(target))
    assert not diffs, f"tier 2 restore differs from the source: {diffs}\n{out}"


@pytest.mark.skipif(_WIN_ARCHIVE is None,
                    reason=f"no {WIN_TARGET} rustic archive in {CACHE} {_FETCH}")
@pytest.mark.skipif(shutil.which("wine") is None, reason="needs wine")
def test_shipped_windows_rustic_exe_restores(tmp_path: Path) -> None:
    """The shipped windows-gnu rustic.exe, under wine, restores a
    repository the pinned rustic wrote, byte for byte."""
    exe = _shipped_binary(WIN_TARGET, "rustic.exe", tmp_path / "win" / "rustic.exe")
    src, repo, pw = _backup(tmp_path)
    target = tmp_path / "restored"
    target.mkdir()
    prefix = tmp_path / "prefix"
    env = {**os.environ, "WINEPREFIX": str(prefix), "WINEDEBUG": "-all",
           "DISPLAY": "", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}

    def win(p: Path) -> str:
        return "Z:" + str(p).replace("/", "\\")

    try:
        res = subprocess.run(
            ["wine", str(exe), "-r", win(repo), "--password-file", win(pw),
             "restore", "latest", win(target)],
            env=env, capture_output=True, timeout=600,
        )
    finally:
        stop_wineserver(prefix)
    out = (res.stdout + res.stderr).decode("utf-8", "replace")
    assert res.returncode == 0, out
    # Windows has no POSIX modes: compare names and contents.
    restored = _restored_root(target)
    got = {p.relative_to(restored).as_posix(): p.read_bytes()
           for p in restored.rglob("*") if p.is_file()}
    want = {p.relative_to(src).as_posix(): p.read_bytes()
            for p in src.rglob("*") if p.is_file()}
    assert got.keys() == want.keys(), (sorted(got), sorted(want), out)
    assert got == want, f"rustic.exe restored different bytes\n{out}"
