"""The owner guides' own command blocks do what the text around them says.

Each test runs, or reads the order of, the lines an owner types:

* the first install calls ``lcsas`` only after the folder the wrapper
  insists on exists;
* going back to the old release leaves the catalog under the name the old
  config gives it, also across the rename of ``archive.db``;
* the lost-mirror steps print the repository's folder when the disc holds
  one repository only, count the backups the chosen disc lists before
  anything is built from it, and gather from another location's discs
  before the index is repaired (#1314);
* the routine's copy to the writer computer takes each ISO image with its
  ``.iso.staged`` file and nothing else, and its burns type no location
  (#1314).
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

GUIDES = Path(__file__).resolve().parents[2] / "docs" / "guides"
DOCKER_GUIDE = GUIDES / "docker-install.md"
TASKS_GUIDE = GUIDES / "occasional-tasks.md"
ROUTINE_GUIDE = GUIDES / "two-media-routine.md"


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


def test_a_new_meta_image_does_not_stop_at_the_last_one() -> None:
    """#1223: the page says the last meta.iso may be kept, and ``meta build
    --iso`` refuses a file that is there; the next block would then burn the
    old image as the new disc."""
    text = TASKS_GUIDE.read_text(encoding="utf-8")
    assert "Keep `meta.iso`" in text
    lines = next(b for b in _blocks(text)
                 if "lcsas meta build" in b).splitlines()
    build = next(i for i, line in enumerate(lines)
                 if line.startswith("lcsas meta build"))
    iso = lines[build].split("--iso ")[1]
    assert f"rm -f {iso}" in lines[:build]


def _lost_mirror() -> str:
    return _section(
        TASKS_GUIDE,
        "## The mirror of a repository is lost\n",
        "## The computer is lost\n",
    )


def _disc(root: Path, packs: dict[str, str], snapshots: int) -> Path:
    """A data disc's folder: *packs* maps each pack on its list to the
    labels the list gives it; the disc holds the packs listed for it."""
    meta = root / "metadata" / "abc123"
    for sub in ("config", "index", "keys", "snapshots"):
        (meta / sub).mkdir(parents=True)
    for n in range(snapshots):
        (meta / "snapshots" / f"{n:064x}").write_text("{}")
    (meta / "LCSAS_PACKS.txt").write_text(
        "# lcsas-pack-list 1 complete=yes\n# a comment\n"
        + "".join(f"{sha}|3|{labels}\n" for sha, labels in packs.items()))
    for sha, labels in packs.items():
        if root.name in labels.split():
            (root / "data" / sha[:2]).mkdir(parents=True, exist_ok=True)
            (root / "data" / sha[:2] / sha).write_text("abc")
    return root


def _copy_block(section: str, disc: Path, new: Path) -> str:
    copy = next(b for b in _blocks(section) if "cp -R" in b)
    script, n = re.subn(r"^NEW=.*$", f"NEW='{new}'", copy, flags=re.M)
    assert n == 1
    return f"DISC='{disc}'\n" + script.replace("metadata/ID/", "metadata/abc123/")


def test_lost_mirror_chooses_the_disc_by_location_list() -> None:
    """#1314: "the highest number" can be a disc of a location that is
    behind.  The page asks the catalog first, and stops on a disc that
    lists no backup."""
    section = _lost_mirror()
    flat = " ".join(section.split())
    first = _blocks(section)[0].splitlines()
    assert first[0] == "lcsas location list"
    assert first[1].startswith("lcsas location discs ")
    assert "`all current`" in flat
    assert "(the highest number)" not in flat
    assert "**If it prints 0, stop.**" in flat
    # Asked before the index is repaired, not after.
    assert flat.index("**Do not run `rustic repair index` yet.**") < flat.index(
        "run `rustic repair index` with the same")


@pytest.mark.parametrize("snapshots", [0, 3])
def test_lost_mirror_counts_the_backups_the_disc_lists(
    tmp_path: Path, snapshots: int
) -> None:
    disc = _disc(tmp_path / "DISC_0002", {"aa" * 32: "DISC_0002"}, snapshots)
    new = tmp_path / "rebuilt" / "family"
    out = _sh(_copy_block(_lost_mirror(), disc, new))
    assert out.split() == [str(snapshots)]
    assert (new / "keys").is_dir()
    assert Path(f"{new}.packs").is_file()


def test_lost_mirror_gathers_from_the_other_location_before_a_repair(
    tmp_path: Path,
) -> None:
    """A pack only the other location's disc holds is not on the first
    disc's list.  The page's second gather, with the other disc's list,
    brings it in; gather.sh itself is as the page gives it."""
    here, there, both = "aa" * 32, "bb" * 32, "cc" * 32
    home = _disc(tmp_path / "DISC_0001",
                 {here: "DISC_0001", both: "DISC_0001"}, 2)
    away = _disc(tmp_path / "DISC_0002",
                 {there: "DISC_0002", both: "DISC_0002"}, 1)
    new = tmp_path / "rebuilt" / "family"
    section = _lost_mirror()
    _sh(_copy_block(section, home, new))
    gather = tmp_path / "gather.sh"
    gather.write_text(next(b for b in _blocks(section) if "usage: sh gather.sh" in b))

    def have() -> set[str]:
        return {p.name for p in (new / "data").glob("*/*")}

    run = f"sh '{gather}' '{new}' "
    assert _sh(run + f"'{home}'") == ""
    assert have() == {here, both}

    again = next(b for b in _blocks(section)
                 if b.startswith('cp "$DISC"/metadata/ID/LCSAS_PACKS.txt'))
    script = (f"DISC='{away}'\nNEW='{new}'\n"
              + again.replace("metadata/ID/", "metadata/abc123/")
                     .replace("~/gather.sh", f"'{gather}'"))
    assert _sh(script) == ""
    assert have() == {here, both, there}


def test_the_routine_copies_each_iso_with_its_staged_file(tmp_path: Path) -> None:
    """#1314: the page's rsync took ``*.iso`` only, so ``burn-iso`` on
    the writer computer had no ``.iso.staged`` file: it could check
    neither the copy nor the location (and since #1318 refuses to burn).
    The page's own filter runs here over a staging area."""
    assert shutil.which("rsync"), "this test runs the page's rsync line"
    staging, burn = tmp_path / "staging", tmp_path / "burn"
    wanted = set()
    for session, label in (("2026-12-01T10-00-00-aa", "ARCHIVE_MD100_2026_0001"),
                           ("2026-12-01T10-05-00-bb", "ARCHIVE_BD25_2026_0002")):
        folder = staging / session
        (folder / label / "data" / "ab").mkdir(parents=True)
        (folder / label / "data" / "ab" / "abcd").write_text("a pack")
        (folder / label / "START_HERE.txt").write_text("a disc page")
        (folder / "session.json").write_text("{}")
        for name in (f"{label}.iso", f"{label}.iso.staged"):
            (folder / name).write_text(name)
            wanted.add(f"{session}/{name}")
    # A stage that was killed: a folder with no ISO image yet.
    (staging / "2026-12-02T09-00-00-cc" / "ARCHIVE_BD25_2026_0003").mkdir(parents=True)
    (staging / "orphan.tmp").write_text("x")

    section = _section(ROUTINE_GUIDE, "### 4. Copy the ISO images", "### 5. Burn")
    [line] = [ln for b in _blocks(section) for ln in b.splitlines()
              if ln.startswith("rsync") and "staging" in ln]
    assert "--include='*.iso.staged'" in line
    command = line.replace("server:/srv/lcsas/staging/", f"{staging}/").replace(
        "~/burn/", f"{burn}/")
    assert command != line and "server:" not in command and "~" not in command
    done = subprocess.run(["bash", "-c", command], capture_output=True,
                          text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr

    copied = {str(p.relative_to(burn)) for p in burn.rglob("*") if p.is_file()}
    assert copied == wanted
    # No empty folder of a session with nothing to burn.
    assert {p.name for p in burn.iterdir()} == {w.split("/")[0] for w in wanted}


def test_the_routine_s_burns_type_no_location() -> None:
    """The location comes from the ``.iso.staged`` file: typed by hand,
    a disc of one location got the other's name once."""
    section = _section(ROUTINE_GUIDE, "### 5. Burn", "### 6. Record the discs")
    burns = [ln for b in _blocks(section) for ln in b.splitlines()
             if ln.startswith("lcsas burn-iso")]
    assert len(burns) == 2
    for line in burns:
        assert "--location" not in line, line
        assert "--emit-receipt ~/burn/receipts/" in line
    # A read-back takes it from the disc's receipt (#1216); only for a
    # disc that was moved since is its present place typed.
    back = _section(ROUTINE_GUIDE, "## Read the discs back", "## The monthly")
    [check, moved] = [ln for b in _blocks(back) for ln in b.splitlines()
                      if ln.startswith("lcsas burn-iso")]
    assert "_home-shelf.json --verify-only " in check
    assert "--location" not in check
    assert "--verify-only --location offsite --allow-other-location" in moved


def test_the_backup_steps_say_what_a_warn_line_means() -> None:
    """#1314: rustic skips a file it cannot read, prints a [WARN] line,
    saves the snapshot and exits 0.  Each page that shows a backup says
    that no such line may appear."""
    for page in (ROUTINE_GUIDE, GUIDES / "getting-started.md"):
        flat = " ".join(page.read_text(encoding="utf-8").split())
        assert "`[WARN] ignoring error`" in flat, page.name


def test_the_readme_sends_an_owner_to_the_guides() -> None:
    """#1224 (owner-docs-3): the README held a second setup and burn guide,
    which drifted from getting-started.md.  It names the guides, and keeps
    the section the ``catalog rebuild`` message sends the reader to."""
    usage = _section(GUIDES.parents[1] / "README.md", "## Usage Guide\n",
                     "## Restoring After a Disaster (Meta Disc)\n")
    assert _blocks(usage) == []
    for page in ("getting-started", "docker-install", "debian-packages",
                 "two-media-routine", "occasional-tasks"):
        assert f"(docs/guides/{page}.md)" in usage, page
    lost = usage[usage.index("### The master catalog is lost\n"):]
    assert "Do **not** run `lcsas init`" in lost
    assert "occasional-tasks.md#the-master-catalog-is-lost" in lost


def test_a_new_media_type_is_burned_for_every_location() -> None:
    """#1302 (years-long-maintenance-7): a volume is consolidated once, so
    without collections the new discs are burned for every location before
    ``consolidate --deprecate``.  Only collections go one at a time."""
    page = GUIDES.parent / "ESTATE_PLANNING.md"
    section = " ".join(_section(
        page, "### 6. When Blanks or Drives Are No Longer Sold\n", "\n---\n").split())
    assert "for every location, as in [Re-burn the archive" in section
    assert "one location at a time" not in section
    assert "`lcsas consolidate --all --collection NAME --execute`" in section
