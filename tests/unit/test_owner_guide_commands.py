"""The owner guides' own command blocks do what the text around them says.

Each test runs, or reads the order of, the lines an owner types:

* the first install calls ``lcsas`` only after the folder the wrapper
  insists on exists;
* going back to the old release leaves the catalog under the name the old
  config gives it, also across the rename of ``archive.db``;
* the lost-mirror steps print the repository's folder when the disc holds
  one repository only.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

GUIDES = Path(__file__).resolve().parents[2] / "docs" / "guides"
DOCKER_GUIDE = GUIDES / "docker-install.md"
TASKS_GUIDE = GUIDES / "occasional-tasks.md"


def _section(page: Path, start: str, end: str) -> str:
    text = page.read_text(encoding="utf-8")
    begin = text.index(start)
    return text[begin : text.index(end, begin + len(start))]


def _blocks(text: str) -> list[str]:
    return [
        re.sub(r"^ {3}", "", block, flags=re.MULTILINE)
        for block in re.findall(r"^ *```bash\n(.*?)^ *```$", text, re.M | re.S)
    ]


def _sh(script: str) -> str:
    # No -e: the page says that `mv` may fail for a missing -wal or -shm.
    return subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=30
    ).stdout


def test_install_makes_the_root_folder_before_it_runs_a_wrapper() -> None:
    install = _section(DOCKER_GUIDE, "## Install\n", "## Upgrade\n")
    lines = "".join(_blocks(install)).splitlines()
    made = lines.index("sudo mkdir -p /srv/lcsas")
    runs = [i for i, ln in enumerate(lines) if re.match(r"(lcsas|rustic-c) ", ln)]
    assert runs
    assert made < runs[0], f"{lines[runs[0]]!r} runs before /srv/lcsas exists"


@pytest.mark.parametrize("format_changed", [True, False])
@pytest.mark.parametrize(
    ("key", "old_name"), [("catalog", "catalog.db"), ("database", "archive.db")]
)
def test_going_back_puts_the_catalog_where_the_old_config_looks(
    tmp_path: Path, key: str, old_name: str, format_changed: bool
) -> None:
    root = tmp_path / "lcsas"
    (root / "backup").mkdir(parents=True)
    old_config = f'[paths]\n{key} = "{root}/{old_name}"\n'
    (root / "backup" / "lcsas-before-1.0.1.toml").write_text(old_config)
    (root / "lcsas.toml").write_text(f'[paths]\ncatalog = "{root}/catalog.db"\n')
    (root / "catalog.db").write_text("current")
    (root / "catalog.db-wal").write_text("current wal")
    if format_changed:
        (root / "catalog.db.v11-before-upgrade").write_text("saved")

    section = _section(
        DOCKER_GUIDE, "## Go back to the old release\n", "## What changed in"
    )
    blocks = [b.replace("/srv/lcsas", str(root)) for b in _blocks(section)]
    assert len(blocks) == 4
    switch, changed, unchanged, _check = blocks

    printed = _sh(re.sub(r"^docker .*\n", "", switch, flags=re.M))
    assert (root / "lcsas.toml").read_text() == old_config
    match = re.search(r'"(.+)"', printed)
    assert match, "the page's grep did not print the old catalog path"
    looked_for = Path(match.group(1))

    if format_changed:
        script, n = re.subn(r"^OLD=.*$", f"OLD='{looked_for}'", changed, flags=re.M)
        assert n == 1
        _sh(script)
    elif looked_for.name == "archive.db":
        _sh(unchanged)

    assert looked_for.read_text() == ("saved" if format_changed else "current")
    wal = Path(f"{looked_for}-wal")
    assert wal.exists() is not format_changed


def test_lost_mirror_names_the_folder_of_the_only_repository(tmp_path: Path) -> None:
    folder = tmp_path / "metadata" / "abc123"
    folder.mkdir(parents=True)
    (folder / "LCSAS_BACKUP_SET.txt").write_text("id=abc123\nname=family\n")
    section = _section(
        TASKS_GUIDE,
        "## The mirror of a repository is lost\n",
        "## The computer is lost\n",
    )
    find = next(b for b in _blocks(section) if "LCSAS_BACKUP_SET.txt" in b)
    script, n = re.subn(r"^DISC=.*$", f"DISC='{tmp_path}'", find, flags=re.M)
    assert n == 1
    assert "metadata/abc123/LCSAS_BACKUP_SET.txt:name=family" in _sh(script)
