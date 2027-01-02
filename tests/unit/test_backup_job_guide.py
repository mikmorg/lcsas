"""``docs/guides/your-own-backup-job.md``: the script an owner copies.

The page's script is run as it stands, with ``rustic`` and ``lcsas``
replaced by programs that record what they were given and whether the
mirrors lock was held.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

from lcsas.packs.mirrors_lock import mirrors_lock_path, reading_mirrors

PAGE = (Path(__file__).resolve().parents[2] / "docs" / "guides"
        / "your-own-backup-job.md")

_STUB = """#!/bin/sh
state=free
flock -n -s "$STUB_LOCK" true || state=held
echo "$(basename "$0") $state: $*" >> "$STUB_LOG"
[ "$(basename "$0")" = rustic ] && [ -n "$STUB_WARN" ] && echo "$STUB_WARN" >&2
[ "$(basename "$0")" = lcsas ] && exit "$STUB_SCAN"
exit "$STUB_RUSTIC"
"""
# As rustic 0.11.2 says it, with exit code 0.
_WARN = ("[WARN] ignoring error: Error: Failed to open ReadSourceOpen at "
         "`/srv/documents/x`")


def _script(root: Path) -> str:
    blocks = re.findall(r"^```bash\n(#!/bin/bash\n.*?)^```$",
                        PAGE.read_text(encoding="utf-8"), re.M | re.S)
    assert len(blocks) == 1
    return blocks[0].replace("/srv/lcsas", str(root)) + "echo COPIED\n"


def _run(tmp_path: Path, *, warn: str = "", rustic: int = 0, scan: int = 0,
         timeout: str = "7200") -> tuple[int, str, list[str]]:
    for name in ("rustic", "lcsas"):
        (tmp_path / name).write_text(_STUB)
        (tmp_path / name).chmod(0o755)
    log = tmp_path / "log"
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}",
           "STUB_LOG": str(log), "STUB_WARN": warn,
           "STUB_RUSTIC": str(rustic), "STUB_SCAN": str(scan),
           "STUB_LOCK": str(mirrors_lock_path(tmp_path / "catalog.db"))}
    done = subprocess.run(
        ["bash", "-c", _script(tmp_path).replace("7200", timeout)],
        env=env, capture_output=True, text=True, timeout=60, check=False)
    return (done.returncode, done.stdout,
            log.read_text().splitlines() if log.exists() else [])


def test_it_backs_up_under_the_lock_then_scans_then_copies(
    tmp_path: Path,
) -> None:
    code, out, ran = _run(tmp_path)
    assert code == 0 and out.endswith("COPIED\n")
    assert [line.split(":")[0] for line in ran] == ["rustic held", "lcsas free"]
    assert ran[1].endswith(" scan")


@pytest.mark.parametrize(("how", "code"), [
    ({"warn": _WARN}, 1),
    ({"rustic": 4}, 4),
    ({"scan": 75}, 75),
])
def test_nothing_is_copied_after_a_bad_backup(
    tmp_path: Path, how: dict[str, object], code: int,
) -> None:
    got, out, _ran = _run(tmp_path, **how)  # type: ignore[arg-type]
    assert got == code and "COPIED" not in out


def test_it_gives_up_while_a_stage_reads_the_mirrors(tmp_path: Path) -> None:
    with reading_mirrors(tmp_path / "catalog.db"):
        code, out, ran = _run(tmp_path, timeout="0.2")
    assert code == 75 and "COPIED" not in out and ran == []


def test_the_page_names_the_rustic_lcsas_brings() -> None:
    dockerfile = PAGE.parents[2] / "docker" / "Dockerfile.host-a"
    version = re.search(r"^ARG RUSTIC_VERSION=(\S+)$",
                        dockerfile.read_text(encoding="utf-8"), re.M)
    assert version
    page = PAGE.read_text(encoding="utf-8")
    assert f"release {version.group(1)}:" in page
    assert f"rustic-{version.group(1)}" in page
