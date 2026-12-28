"""recovery/VENDORED.sha256 pins every vendored sqlite and zstd source file.

FAILURE MODE CAUGHT
-------------------
Tier 1 compiles third-party C we keep in recovery/vendored/ (the sqlite
amalgamation and the zstd decoder).  Until #894 the committed
recovery/MANIFEST.sha256 pinned those files along with everything we
author; when it stopped being committed, a changed vendored file would no
longer show up as a changed pin in review.  recovery/VENDORED.sha256 is the
committed pin for that folder alone.

WHAT THIS GATE ASSERTS
----------------------
  * Every row of recovery/VENDORED.sha256 names a file under
    recovery/vendored/ whose SHA-256 matches.
  * Every file under recovery/vendored/ that git tracks or would track has
    a row.  Regenerate the pin with ``make -C recovery vendored-pin``.
  * #1223: each folder's README.txt names the release its files come from,
    with a URL and a SHA-256, and ``recovery/scripts/check_vendored.sh``
    tells a file that is not the released one.  (Tried here on made-up
    releases; upstream-canary.yml runs it on the real ones.)
"""

from __future__ import annotations

import hashlib
import io
import re
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
RECOVERY = REPO_ROOT / "recovery"
PIN = RECOVERY / "VENDORED.sha256"


def _rows() -> dict[str, str]:
    rows: dict[str, str] = {}
    for line in PIN.read_text(encoding="utf-8").splitlines():
        digest, rel = line.split("  ", 1)
        assert len(digest) == 64, f"malformed row: {line!r}"
        assert rel.startswith("./vendored/"), f"row outside vendored/: {line!r}"
        assert rel not in rows, f"listed twice: {rel}"
        rows[rel] = digest
    return rows


def test_every_pinned_file_matches() -> None:
    rows = _rows()
    assert rows, "recovery/VENDORED.sha256 is empty"
    bad = [
        rel for rel, digest in rows.items()
        if not (RECOVERY / rel).is_file()
        or hashlib.sha256((RECOVERY / rel).read_bytes()).hexdigest() != digest
    ]
    assert not bad, (
        "vendored file(s) missing or changed without the pin; if the change "
        "is intended, run `make -C recovery vendored-pin`:\n  " + "\n  ".join(bad)
    )


def test_every_vendored_file_is_pinned() -> None:
    if shutil.which("git") is None or not (REPO_ROOT / ".git").exists():
        pytest.skip("not a git work tree")
    proc = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", "vendored"],
        cwd=RECOVERY, capture_output=True, text=True, check=True,
    )
    on_disk = {f"./{line}" for line in proc.stdout.splitlines() if line}
    unpinned = sorted(on_disk - set(_rows()))
    assert not unpinned, (
        "vendored file(s) with no row in recovery/VENDORED.sha256; run "
        "`make -C recovery vendored-pin`:\n  " + "\n  ".join(unpinned)
    )


@pytest.mark.parametrize("library", ["sqlite", "zstd"])
def test_each_readme_names_its_release(library: str) -> None:
    text = (RECOVERY / "vendored" / library / "README.txt").read_text()
    assert re.search(r"^Source: https://\S+\.(zip|tar\.gz)$", text, re.M), text
    assert re.search(r"^SHA-256: [0-9a-f]{64}$", text, re.M), text


_COMBINE = """\
import sys
out = sys.argv[sys.argv.index("-o") + 1]
open(out, "w").write("/* one file */\\n" + open(sys.argv[-1]).read())
"""


@pytest.fixture
def made_up(tmp_path: Path) -> Path:
    """A recovery/ folder with its own small sqlite and zstd releases, and
    a curl that copies them."""
    releases = tmp_path / "releases"
    releases.mkdir()
    with zipfile.ZipFile(releases / "sq.zip", "w") as archive:
        archive.writestr("sq/sqlite3.c", "int sq;\n")
        archive.writestr("sq/sqlite3.h", "extern int sq;\n")
    with tarfile.open(releases / "z.tar.gz", "w:gz") as tar:
        for name, text in (
            ("LICENSE", "BSD\n"), ("lib/zstd.h", "extern int z;\n"),
            ("build/single_file_libs/combine.py", _COMBINE),
            ("build/single_file_libs/zstddeclib-in.c", "int z;\n"),
        ):
            info = tarfile.TarInfo(f"z/{name}")
            info.size = len(text)
            tar.addfile(info, io.BytesIO(text.encode()))

    recovery = tmp_path / "recovery"
    (recovery / "scripts").mkdir(parents=True)
    shutil.copy(RECOVERY / "scripts" / "check_vendored.sh", recovery / "scripts")
    for library, archive_name, files in (
        ("sqlite", "sq.zip",
         {"sqlite3.c": "int sq;\n", "sqlite3.h": "extern int sq;\n"}),
        ("zstd", "z.tar.gz",
         {"zstddeclib.c": "/* one file */\nint z;\n",
          "zstd.h": "extern int z;\n", "LICENSE": "BSD\n"}),
    ):
        folder = recovery / "vendored" / library
        folder.mkdir(parents=True)
        for name, text in files.items():
            (folder / name).write_text(text)
        digest = hashlib.sha256((releases / archive_name).read_bytes()).hexdigest()
        (folder / "README.txt").write_text(
            f"{library}\nSource: https://example.invalid/{archive_name}\n"
            f"SHA-256: {digest}\n")
    curl = tmp_path / "bin" / "curl"
    curl.parent.mkdir()
    curl.write_text(f"#!/bin/sh\ncp '{releases}'/\"${{4##*/}}\" \"$3\"\n")
    curl.chmod(0o755)
    return recovery


def _check(recovery: Path) -> subprocess.CompletedProcess[str]:
    if shutil.which("unzip") is None:
        pytest.skip("unzip not on PATH")
    path = f"{recovery.parent / 'bin'}:/usr/local/bin:/usr/bin:/bin"
    return subprocess.run(
        ["sh", str(recovery / "scripts" / "check_vendored.sh")],
        env={"PATH": path, "TMPDIR": str(recovery.parent)},
        capture_output=True, text=True, timeout=60,
    )


def test_check_vendored_passes_the_released_files(made_up: Path) -> None:
    result = _check(made_up)
    assert result.returncode == 0, result.stderr
    assert result.stderr.count("[ok]") == 5, result.stderr


@pytest.mark.parametrize("name", [
    "sqlite/sqlite3.c", "sqlite/sqlite3.h", "zstd/zstddeclib.c", "zstd/zstd.h",
])
def test_check_vendored_names_a_changed_file(made_up: Path, name: str) -> None:
    with (made_up / "vendored" / name).open("a") as f:
        f.write("/* changed */\n")
    result = _check(made_up)
    assert result.returncode == 1, result.stderr
    assert f"vendored/{name} is not the released file" in result.stderr
    assert "1 vendored file(s) differ" in result.stderr


def test_check_vendored_refuses_another_release(made_up: Path) -> None:
    readme = made_up / "vendored" / "zstd" / "README.txt"
    readme.write_text(re.sub(r"SHA-256: \w+", f"SHA-256: {'0' * 64}",
                             readme.read_text()))
    result = _check(made_up)
    assert result.returncode == 1, result.stderr
    assert "README.txt says" in result.stderr
