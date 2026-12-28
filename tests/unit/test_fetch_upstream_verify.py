"""Tests for ``recovery/scripts/fetch_upstream.sh --verify-only`` mode.

The verify-only mode (Phase 21.5.b) backs ``make verify-recovery``: it
audits the local cache against ``recovery/UPSTREAM.sha256`` without
downloading.  These tests exercise it with a tiny synthetic cache so
no network calls happen.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
FETCH_SCRIPT = REPO_ROOT / "recovery" / "scripts" / "fetch_upstream.sh"


def _run(*args: str, cache: Path | None = None) -> subprocess.CompletedProcess:
    """Invoke fetch_upstream.sh with a clean environment."""
    env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp"}
    if cache is not None:
        env["LCSAS_RECOVERY_CACHE"] = str(cache)
    return subprocess.run(
        ["sh", str(FETCH_SCRIPT), *args],
        capture_output=True, text=True, env=env,
    )


@pytest.fixture
def synthetic_cache(tmp_path):
    """Build a one-file cache with a known SHA-256 and a matching manifest.

    Returns (cache_root, manifest_path, body_sha).
    """
    cache = tmp_path / "cache"
    body = b"synthetic upstream tarball body"
    body_sha = hashlib.sha256(body).hexdigest()
    rel = "rustic/x86_64-unknown-linux-musl/synth.tar.gz"
    (cache / rel).parent.mkdir(parents=True)
    (cache / rel).write_bytes(body)

    manifest = tmp_path / "UPSTREAM.sha256"
    manifest.write_text(f"{body_sha}  {rel}\n")

    return cache, manifest, body_sha


class TestVerifyOnly:
    def test_clean_cache_passes(self, synthetic_cache):
        """Cache matches manifest → exit 0, prints [cached] + success."""
        cache, manifest, _ = synthetic_cache
        result = _run(
            "--verify-only",
            "--cache", str(cache),
            "--manifest", str(manifest),
        )
        assert result.returncode == 0
        # stderr because all the script's status logging goes there.
        out = result.stderr
        assert "[cached]" in out
        assert "all 1 artifacts verified" in out

    def test_corrupted_cache_fails(self, synthetic_cache):
        """A SHA mismatch against a cached file → exit 1 with [error]."""
        cache, manifest, _ = synthetic_cache
        # Replace the cached file with bytes that won't hash-match.
        bad_rel = "rustic/x86_64-unknown-linux-musl/synth.tar.gz"
        (cache / bad_rel).write_bytes(b"different content entirely")

        result = _run(
            "--verify-only",
            "--cache", str(cache),
            "--manifest", str(manifest),
        )
        assert result.returncode == 1
        out = result.stderr
        assert "SHA mismatch" in out
        assert "1 of 1 artifacts failed" in out

    def test_missing_file_fails(self, synthetic_cache):
        """Manifest entry with no cached file → exit 1 with [error]."""
        cache, manifest, _ = synthetic_cache
        # Add an extra manifest line for a file we never cached.
        with manifest.open("a") as f:
            f.write("0" * 64 + "  rustic/never-fetched/something.tar.gz\n")

        result = _run(
            "--verify-only",
            "--cache", str(cache),
            "--manifest", str(manifest),
        )
        assert result.returncode == 1
        out = result.stderr
        assert "missing from cache" in out
        assert "never-fetched/something.tar.gz" in out

    def test_verify_only_never_downloads(self, synthetic_cache, tmp_path):
        """Empty cache + valid manifest → exit 1 with "missing"
        (NOT a silent download).  Guard against the verify-only mode
        accidentally falling through to the fetch path."""
        empty_cache = tmp_path / "empty-cache"
        empty_cache.mkdir()
        _, manifest, _ = synthetic_cache

        result = _run(
            "--verify-only",
            "--cache", str(empty_cache),
            "--manifest", str(manifest),
        )
        assert result.returncode == 1
        out = result.stderr
        assert "missing from cache" in out
        # And the cache must stay empty — nothing was downloaded.
        assert not any(empty_cache.rglob("*.tar.gz"))

    def test_help_advertises_verify_only(self):
        """`fetch_upstream.sh --help` mentions the verify-only mode so
        operators can discover it without reading the script."""
        result = _run("--help")
        assert result.returncode == 0
        # Help goes to stderr per the script's convention.
        out = result.stderr
        assert "--verify-only" in out
        assert "make verify-recovery" in out


@pytest.mark.skipif(
    not shutil.which("make"),
    reason="GNU make not on PATH",
)
class TestMakeVerifyRecoveryTarget:
    """The Makefile target wires fetch_upstream.sh --verify-only.

    Smoke-test that `make verify-recovery` is registered and runnable;
    we don't actually invoke it against the live cache (which may or
    may not exist on the CI host).
    """

    def test_target_is_declared_phony(self):
        """`make verify-recovery` must be declared .PHONY so it always
        runs regardless of any file named verify-recovery."""
        makefile = (REPO_ROOT / "Makefile").read_text()
        assert "verify-recovery" in makefile
        # On the .PHONY line specifically.
        phony_line = next(
            line for line in makefile.splitlines() if line.startswith(".PHONY:")
        )
        assert "verify-recovery" in phony_line

    def test_target_invokes_verify_only_flag(self):
        """The make target body invokes fetch_upstream.sh with
        --verify-only (not the default download mode)."""
        makefile = (REPO_ROOT / "Makefile").read_text()
        # Find the recipe under the verify-recovery: line.
        in_recipe = False
        recipe_lines: list[str] = []
        for line in makefile.splitlines():
            if line.startswith("verify-recovery:"):
                in_recipe = True
                continue
            if in_recipe:
                if line.startswith("\t"):
                    recipe_lines.append(line.strip())
                else:
                    break
        body = " ".join(recipe_lines)
        assert "fetch_upstream.sh" in body
        assert "--verify-only" in body


class TestMuslLoaderExtraction:
    """#714: the musl/ category pins an Alpine minirootfs; only musl's
    loader is extracted from it, flat into musl/<target>/."""

    def _minirootfs(self, path: Path, arch: str) -> bytes:
        import io
        import tarfile

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, data, mode in (
                (f"./lib/ld-musl-{arch}.so.1", b"\x7fELF loader", 0o755),
                ("./etc/passwd", b"root:x:0:0::/root:/bin/sh\n", 0o644),
                ("./bin/busybox", b"\x7fELF busybox", 0o755),
            ):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = mode
                tar.addfile(info, io.BytesIO(data))
        body = buf.getvalue()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        return body

    def test_only_the_loader_is_extracted(self, tmp_path):
        cache = tmp_path / "cache"
        rel = ("musl/aarch64-unknown-linux-musl/"
               "alpine-minirootfs-3.24.4-aarch64.tar.gz")
        body = self._minirootfs(cache / rel, "aarch64")
        manifest = tmp_path / "UPSTREAM.sha256"
        manifest.write_text(f"{hashlib.sha256(body).hexdigest()}  {rel}\n")

        result = _run("--cache", str(cache), "--manifest", str(manifest))

        assert result.returncode == 0, result.stderr
        target_dir = cache / "musl" / "aarch64-unknown-linux-musl"
        loader = target_dir / "ld-musl-aarch64.so.1"
        assert loader.read_bytes() == b"\x7fELF loader"
        assert loader.stat().st_mode & 0o111
        names = sorted(p.name for p in target_dir.iterdir())
        assert names == [
            ".extracted",
            "alpine-minirootfs-3.24.4-aarch64.tar.gz",
            "ld-musl-aarch64.so.1",
        ], names

    def test_committed_manifest_pins_a_loader_per_linux_musl_target(self):
        """UPSTREAM.sha256 pins one minirootfs for each target that
        required_contents says needs a musl loader."""
        from lcsas.meta.required_contents import MUSL_LOADER_ARCH

        rows = [
            line.split("  ", 1)[1]
            for line in (REPO_ROOT / "recovery" / "UPSTREAM.sha256")
            .read_text().splitlines()
            if line.strip() and not line.startswith("#")
        ]
        musl_rows = sorted(r for r in rows if r.startswith("musl/"))
        assert musl_rows == sorted(
            f"musl/{t}/alpine-minirootfs-3.24.4-{a}.tar.gz"
            for t, a in MUSL_LOADER_ARCH.items()
        ), musl_rows


_RUSTIC = "https://github.com/rustic-rs/rustic/releases/download/v0.11.2/"
_RESTIC = "https://github.com/restic/restic/releases/download/v0.19.0/"
_PYTHON = ("https://github.com/astral-sh/python-build-standalone/releases/"
           "download/20260510/")
_ALPINE = "https://dl-cdn.alpinelinux.org/alpine/v3.24/releases/"

#: The URL of every pinned file.  A new release changes its row in
#: UPSTREAM.sha256 and its line here, and nothing in the script (#1223).
_URLS = [
    f"{_RUSTIC}rustic-v0.11.2-x86_64-unknown-linux-musl.tar.gz",
    f"{_RUSTIC}rustic-v0.11.2-aarch64-unknown-linux-musl.tar.gz",
    f"{_RUSTIC}rustic-v0.11.2-armv7-unknown-linux-gnueabihf.tar.gz",
    f"{_RUSTIC}rustic-v0.11.2-aarch64-apple-darwin.tar.gz",
    f"{_RUSTIC}rustic-v0.11.2-x86_64-apple-darwin.tar.gz",
    f"{_RUSTIC}rustic-v0.11.2-x86_64-pc-windows-gnu.tar.gz",
    f"{_RESTIC}restic_0.19.0_linux_amd64.bz2",
    f"{_RESTIC}restic_0.19.0_linux_arm64.bz2",
    f"{_RESTIC}restic_0.19.0_linux_arm.bz2",
    f"{_RESTIC}restic_0.19.0_darwin_arm64.bz2",
    f"{_RESTIC}restic_0.19.0_darwin_amd64.bz2",
    f"{_RESTIC}restic_0.19.0_windows_amd64.zip",
    *(f"{_PYTHON}cpython-3.12.13+20260510-{target}-"
      "install_only_stripped.tar.gz"
      for target in (
          "x86_64-unknown-linux-musl", "aarch64-unknown-linux-musl",
          "armv7-unknown-linux-gnueabihf", "aarch64-apple-darwin",
          "x86_64-apple-darwin", "x86_64-pc-windows-msvc")),
    "https://codeload.github.com/speed47/dvdisaster/tar.gz/refs/tags/"
    "v0.79.10-pl6",
    f"{_ALPINE}x86_64/alpine-minirootfs-3.24.4-x86_64.tar.gz",
    f"{_ALPINE}aarch64/alpine-minirootfs-3.24.4-aarch64.tar.gz",
]


def _fetch_urls(tmp_path: Path, manifest: Path) -> list[str]:
    """The URLs the script asks for, with a curl that only notes them."""
    stub = tmp_path / "bin"
    stub.mkdir()
    log = tmp_path / "urls"
    (stub / "curl").write_text(
        "#!/bin/sh\n"
        f"for last do :; done\nprintf '%s\\n' \"$last\" >> '{log}'\nexit 22\n")
    (stub / "curl").chmod(0o755)
    result = subprocess.run(
        ["sh", str(FETCH_SCRIPT), "--no-extract", "--manifest", str(manifest),
         "--cache", str(tmp_path / "cache")],
        capture_output=True, text=True,
        env={"PATH": f"{stub}:/usr/bin:/bin", "HOME": str(tmp_path)},
    )
    assert result.returncode == 1, result.stderr  # nothing was downloaded
    return log.read_text().splitlines()


class TestSourceUrls:
    def test_every_pin_has_its_url(self, tmp_path):
        manifest = REPO_ROOT / "recovery" / "UPSTREAM.sha256"
        assert _fetch_urls(tmp_path, manifest) == _URLS

    def test_the_version_comes_from_the_pinned_name(self, tmp_path):
        """#1223: the versions stood in the script too, so an edited row
        asked for the new file in the old release."""
        manifest = tmp_path / "UPSTREAM.sha256"
        manifest.write_text("".join(f"{'0' * 64}  {rel}\n" for rel in (
            "rustic/t/rustic-v9.8.7-x86_64-unknown-linux-musl.tar.gz",
            "restic/t/restic_9.8.7_linux_amd64.bz2",
            "python/t/cpython-9.8.7+20991231-t-install_only_stripped.tar.gz",
            "musl/t/alpine-minirootfs-9.8.7-x86_64.tar.gz",
        )))
        folders = [url.rsplit("/", 1)[0].split("/", 3)[3]
                   for url in _fetch_urls(tmp_path, manifest)]
        assert folders == [
            "rustic-rs/rustic/releases/download/v9.8.7",
            "restic/restic/releases/download/v9.8.7",
            "astral-sh/python-build-standalone/releases/download/20991231",
            "alpine/v9.8/releases/x86_64",
        ]


_REL = "rustic/x86_64-unknown-linux-musl/synth.tar.gz"


@pytest.mark.parametrize("row", [
    f"{'0' * 64} {_REL}",              # one space
    f"{'0' * 63}  {_REL}",             # a digit short
    f"{'0' * 64}  rustic/synth.tar.gz",  # no target
    f"{'0' * 64}  a/b/c/d",
    "onlyonefield",
])
def test_a_malformed_row_fails_both_readers(synthetic_cache, row):
    """#1223: fetch_upstream.sh printed [skip] and could still exit 0, and
    the builder ignored the row, as if nothing had been pinned."""
    from lcsas.meta.upstream import UpstreamError, read_upstream_pins

    cache, manifest, _ = synthetic_cache
    assert len(read_upstream_pins(manifest)) == 1
    with manifest.open("a") as f:
        f.write(row)  # and no newline at the end
    result = _run("--verify-only", "--cache", str(cache),
                  "--manifest", str(manifest))
    assert result.returncode == 1, result.stderr
    assert f"malformed manifest line: {row}" in result.stderr
    assert "1 of 2 artifacts failed" in result.stderr
    with pytest.raises(UpstreamError, match="line 2 is not a pin"):
        read_upstream_pins(manifest)
