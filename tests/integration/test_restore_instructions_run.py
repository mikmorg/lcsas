"""#954: the steps of RESTORE_INSTRUCTIONS.txt restore the files.

Every data disc carries RESTORE_INSTRUCTIONS.txt, and the data disc's
START_HERE.txt sends the heir there when the META disc is missing.  Its
step 3 copied packs with a loop over ``data/*``; packs are one level
deeper (``data/<2 hex>/<sha256>``), so the loop copied nothing, used a
bash-only substitution, and the ``rustic restore`` of step 5 crashed.

These tests read the steps out of the file a real stage wrote, and run
them as written under POSIX ``sh``, against disc trees extracted from
the real ISOs with the page's own xorriso line (read-only files, as on
a disc), with a stock rustic and with the disc's python_reader.py, and
compare the restore with the backed-up files.  Only the placeholders
are filled in: DISC (the folder a disc opened in), REPO_ID, IMAGE.iso,
the password file, and /media/$USER (the folder that holds every disc,
one level down, as a desktop mounts them); the home folder is the
test's.

#1001: the split-set route (step 5: the disc's own combine_shares.py) is
run the same way, from a read-only extracted disc.

#1174: the steps copied the backup set's metadata "from any disc", shown
with the first disc, so ``latest`` was the newest backup when the FIRST
disc was burned.  They now start from the newest data disc (the latest
year, then the highest number, in its label), and the pure-Python
section uses the reader's disc-swap form.  A two-session archive checks
that following them restores the newest backup.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.integration.scratch_install import ScratchInstall, tree_digest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_rustic,
    pytest.mark.requires_xorriso,
]

MANUAL = "HOW TO RESTORE (manual)"
PURE_PYTHON = "HOW TO RESTORE (pure Python"


def _steps(text: str, heading: str) -> dict[int, list[str]]:
    """The command lines of each numbered step of the section under
    *heading*: the lines indented by 7 spaces or more under the step
    (a command's continuation lines included), less those 7 spaces."""
    lines = text.splitlines()
    (at,) = [i for i, ln in enumerate(lines) if ln.startswith(heading)]
    steps: dict[int, list[str]] = {}
    current = 0
    for line in lines[at + 1:]:
        if line.startswith(("HOW TO RESTORE ", "DISC CONTENTS")):
            break
        m = re.match(r"^(\d+)\. ", line)
        if m:
            current = int(m.group(1))
            steps[current] = []
            continue
        if current and line.startswith("       ") and line.strip():
            steps[current].append(line[7:])
    return steps


def _manual_steps(text: str) -> dict[int, list[str]]:
    return _steps(text, MANUAL)


def _run_sh(script: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["sh", "-ec", script], capture_output=True,
                          text=True, env=env, timeout=600,
                          stdin=subprocess.DEVNULL)


def _fill(cmd: str, disc: Path, repo_id: str, password: Path,
          media: Path | None = None) -> str:
    """*cmd* with the page's placeholders filled in."""
    out = (cmd.replace("DISC/", f"{disc}/")
           .replace("REPO_ID", repo_id)
           .replace("~/password.txt", str(password)))
    if media is not None:
        out = out.replace("/media/$USER", str(media))
    return out


def _runnable(lines: list[str]) -> list[str]:
    """The lines to run: not the listing (grep) and not a mount by hand
    (sudo): the test's discs are extracted folders."""
    return [c for c in lines if not c.startswith(("grep ", "sudo "))]


def _extract(steps: dict[int, list[str]], iso: Path, label: str,
             env: dict[str, str]) -> Path:
    """Step 1's line for a disc image, as written, into
    ``~/media/<label>``: the folder a desktop would open the disc in."""
    (line,) = [c for c in steps[1] if c.startswith("xorriso ")]
    assert "IMAGE.iso" in line and line.endswith(" ~/disc1"), line
    cmd = line.replace("IMAGE.iso", str(iso)).replace("~/disc1",
                                                       f"~/media/{label}")
    run = _run_sh(f"mkdir -p ~/media\n{cmd}", env)
    assert run.returncode == 0, run.stderr
    disc = Path(env["HOME"]) / "media" / label
    assert (disc / "metadata").is_dir(), sorted(disc.iterdir())
    return disc


def _manual_script(steps: dict[int, list[str]], newest: Path,
                   discs: list[Path], repo_id: str, password: Path,
                   *, with_cards: bool = False) -> str:
    """Steps 3 to 6 of the manual section as written: step 3 on the
    newest disc, step 4 once per disc (the newest first), step 5 only
    for a split password."""
    lines = [_fill(c, newest, repo_id, password) for c in _runnable(steps[3])]
    for disc in [newest] + [d for d in discs if d != newest]:
        lines += [_fill(c, disc, repo_id, password) for c in _runnable(steps[4])]
    if with_cards:
        lines += [_fill(c, newest, repo_id, password) for c in steps[5]]
    lines += [_fill(c, newest, repo_id, password) for c in steps[6]]
    return "\n".join(lines)


def _pure_python_script(text: str, newest: Path, media: Path, repo_id: str,
                        password: Path) -> str:
    """Steps 2 and 4 of the pure-Python section as written (step 1 is
    putting the disc in, step 3 saving the password)."""
    steps = _steps(text, PURE_PYTHON)
    assert sorted(steps) == [1, 2, 3, 4], steps
    assert not steps[3], steps[3]
    (run,) = [i for i, c in enumerate(steps[4]) if c.startswith("python3 ")]
    assert "--mount-point /media/$USER" in " ".join(steps[4][run:]), steps[4]
    return "\n".join(_fill(c, newest, repo_id, password, media)
                     for c in _runnable(steps[2]) + steps[4])


def _restored(folder: Path) -> dict[str, str]:
    return {k.rsplit("/", 1)[-1]: v for k, v in tree_digest(folder).items()}


def test_manual_steps_restore_a_two_disc_set(tmp_path: Path) -> None:
    """#1163: the same pack on two discs is copied twice by step 4; the
    copy off the first disc was read-only, so the second disc's copy
    failed.  The pure-Python section restores the same set."""
    inst = ScratchInstall(tmp_path / "x", repos=("alpha",))
    for i in range(3):
        inst.backup("alpha", f"big{i}.bin", size=700_000)
    inst.backup("alpha", "small.txt", size=3000)
    inst.add_repos()
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("stage") == 0
    isos = sorted(inst.staging.rglob("*.iso"))
    assert len(isos) >= 2, "the set must span more than one disc"
    repo_id = inst.repo_id("alpha")
    key = inst.key("alpha")

    work = tmp_path / "heir"
    work.mkdir()
    text = (inst.disc_trees()[inst.labels()[0]]
            / "RESTORE_INSTRUCTIONS.txt").read_text()
    steps = _manual_steps(text)
    env = {"PATH": os.environ["PATH"], "HOME": str(work),
           "TMPDIR": str(tmp_path)}
    discs = [_extract(steps, iso, iso.stem, env) for iso in isos]
    newest = discs[-1]          # the highest label
    shared = _share_a_data_folder(discs[1], discs[0], stray=False)
    script = _manual_script(steps, newest, discs, repo_id, key)
    try:
        run = _run_sh(script, env)
    finally:
        subprocess.run(["chmod", "-R", "u+w", *map(str, discs)], check=False)
    assert run.returncode == 0, (script, run.stdout, run.stderr)
    cache = work / "lcsas-set" / repo_id / "data"
    assert {p.name for p in (cache / shared).iterdir()} == _names_on(
        discs, shared)
    assert all(os.access(p, os.W_OK) for p in (cache, *cache.rglob("*")))
    expected = tree_digest(inst.data("alpha"))
    assert _restored(work / "restored") == expected, sorted(
        tree_digest(work / "restored"))

    # "HOW TO RESTORE (pure Python)": the disc's python_reader.py copied
    # off the newest disc with the set's folder, the discs found under
    # the folder they open in.  Another home folder: nothing of the
    # manual run is used.
    home = tmp_path / "heir-py"
    home.mkdir()
    subprocess.run(["chmod", "-R", "a-w", *map(str, discs)], check=True)
    script = _pure_python_script(text, newest, work / "media", repo_id, key)
    try:
        run = _run_sh(script, {**env, "HOME": str(home)})
    finally:
        subprocess.run(["chmod", "-R", "u+w", *map(str, discs)], check=False)
    assert run.returncode == 0, (script, run.stderr[-2000:])
    assert not (home / "lcsas-set" / repo_id / "data").exists()
    assert _restored(home / "restored") == expected, sorted(
        tree_digest(home / "restored"))


def _share_a_data_folder(newer: Path, older: Path, *, stray: bool = True) -> str:
    """#1163: make two extracted discs share a ``data/<xx>/`` folder, as
    two discs of a real archive usually do (256 folders, hundreds of
    packs per disc).  A real pack of *newer* is put on *older* as well
    (the same pack on two discs), and, with *stray*, so is a file of
    another name in that folder, which restic never reads.  Both discs
    are read-only again afterwards.  Returns the folder's name."""
    pack = sorted(p for p in (newer / "data").rglob("*") if p.is_file())[0]
    folder = pack.parent.name
    subprocess.run(["chmod", "-R", "u+w", str(older)], check=True)
    (older / "data" / folder).mkdir(parents=True, exist_ok=True)
    shutil.copyfile(pack, older / "data" / folder / pack.name)
    if stray:
        name = folder + "0" * 62
        assert name != pack.name
        (older / "data" / folder / name).write_bytes(b"not a pack restic reads")
    subprocess.run(["chmod", "-R", "a-w", str(newer), str(older)], check=True)
    return folder


def _names_on(discs: list[Path], folder: str) -> set[str]:
    """The names of the files every disc holds in ``data/<folder>/``
    (a disc of the set need not have that folder)."""
    return {p.name for d in discs for p in (d / "data" / folder).glob("*")}


def test_both_routes_restore_the_newest_backup_of_two_sessions(
        tmp_path: Path) -> None:
    """#1174: two burn sessions, one backup before each, so the first
    disc knows the first backup only and the second disc knows both.
    The page's steps, followed from the disc the page names (the newest
    label), restore the second backup by either route; the folder of
    the first disc, which the old step 4 ("from any disc", /tmp/vol1)
    took, would have restored the first."""
    inst = ScratchInstall(tmp_path / "x", repos=("family",))
    inst.add_repos()
    snaps: list[str] = []
    for name in ("first.bin", "second.bin"):
        before = inst.mirror_snapshots("family")
        inst.backup("family", name)
        (snap,) = inst.mirror_snapshots("family") - before
        snaps.append(snap)
        done = set(inst.sessions())
        assert inst.lcsas("scan") == 0
        assert inst.lcsas("stage") == 0
        for session in set(inst.sessions()) - done:
            inst.mark_burned(session)
    older, newer = inst.labels()
    assert inst.disc_snapshots(older, "family") == {snaps[0]}
    assert inst.disc_snapshots(newer, "family") == set(snaps)
    expected = tree_digest(inst.data("family"))
    assert {k.rsplit("/", 1)[-1] for k in expected} == {"first.bin", "second.bin"}
    repo_id = inst.repo_id("family")
    key = inst.key("family")

    work = tmp_path / "heir"
    work.mkdir()
    # The page is the same on every disc: read off the first.
    text = (inst.disc_trees()[older] / "RESTORE_INSTRUCTIONS.txt").read_text()
    flat = " ".join(text.split())
    assert "from any disc" not in flat
    assert ("Put in your NEWEST data disc: the latest year in its label, "
            "then the highest number.") in flat
    steps = _manual_steps(text)
    env = {"PATH": os.environ["PATH"], "HOME": str(work),
           "TMPDIR": str(tmp_path)}
    discs = [_extract(steps, inst.disc_trees()[lab].parent / f"{lab}.iso", lab, env)
             for lab in (older, newer)]
    # The page's rule: the latest year, then the highest number.
    newest = work / "media" / max((older, newer),
                                  key=lambda lab: (lab[-9:-5], int(lab[-4:])))
    assert newest == discs[1]
    subprocess.run(["chmod", "-R", "a-w", *map(str, discs)], check=True)
    try:
        run = _run_sh(_manual_script(steps, newest, discs, repo_id, key), env)
        assert run.returncode == 0, (run.stdout, run.stderr)
        assert _restored(work / "restored") == expected
        home = tmp_path / "heir-py"
        home.mkdir()
        run = _run_sh(_pure_python_script(text, newest, work / "media",
                                          repo_id, key),
                      {**env, "HOME": str(home)})
        assert run.returncode == 0, run.stderr[-2000:]
        assert _restored(home / "restored") == expected
    finally:
        subprocess.run(["chmod", "-R", "u+w", *map(str, discs)], check=False)


def test_manual_steps_restore_a_split_set_with_no_meta_disc(tmp_path: Path) -> None:
    """#1001 item 6 (owner decision 2026-11-29): share cards, a data disc
    and no META disc.  Step 5 of the manual steps, as written, rebuilds
    the password with the disc's own combine_shares.py from two card
    files printed by ``lcsas password split``; step 6 restores with it.

    The disc is extracted from the real ISO and made read-only, and
    ``python3`` is a Python with nothing installed (``-I -S``: no
    site-packages, no PYTHONPATH), so the combiner can only use what
    the disc carries."""
    inst = ScratchInstall(tmp_path / "x", repos=("alpha",))
    with inst.config.open("a", encoding="utf-8") as f:   # [repos.alpha]
        f.write("split = true\nsplit_threshold = 2\nsplit_shares = 3\n")
    inst.backup("alpha", "letters.bin", size=40_000)
    inst.backup("alpha", "small.txt", size=3000)
    inst.add_repos()
    cards_dir = tmp_path / "cards"
    assert inst.lcsas("password", "split", "--repo", "alpha",
                      "--output", str(cards_dir)) == 0
    cards = sorted(cards_dir.glob("*-share-*-card.txt"))
    assert len(cards) == 3
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("stage") == 0
    (iso,) = sorted(inst.staging.rglob("*.iso"))

    work = tmp_path / "heir"
    bindir = tmp_path / "bin"
    work.mkdir()
    bindir.mkdir()
    shim = bindir / "python3"
    shim.write_text(f'#!/bin/sh\nexec {sys.executable} -I -S "$@"\n')
    shim.chmod(0o755)
    password_file = work / "password.txt"
    text = (inst.disc_trees()[inst.labels()[0]]
            / "RESTORE_INSTRUCTIONS.txt").read_text()
    steps = _manual_steps(text)
    assert sorted(steps) == [1, 2, 3, 4, 5, 6]
    (combine,) = steps[5]
    assert combine == ("python3 DISC/combine_shares.py ~/card1.txt "
                       "~/card2.txt > ~/password.txt")

    env = {"PATH": f"{bindir}:{os.environ['PATH']}", "HOME": str(work),
           "TMPDIR": str(tmp_path)}
    disc = _extract(steps, iso, inst.labels()[0], env)
    subprocess.run(["chmod", "-R", "a-w", str(disc)], check=True)
    try:
        # The disc holds the combiner, all it imports, and the format
        # page, byte-identical to their sources.
        root = Path(__file__).resolve().parents[2]
        src = root / "src" / "lcsas"
        assert (disc / "combine_shares.py").read_bytes() == (
            src / "meta" / "combine_shares.py").read_bytes()
        assert (disc / "SHARE_FORMAT.md").read_bytes() == (
            root / "docs" / "SHARE_FORMAT.md").read_bytes()
        for name in ("__init__.py", "slip39.py", "cards.py", "codec.py",
                     "wordlist.py", "wordlist.txt"):
            assert (disc / "keyshare" / name).read_bytes() == (
                src / "keyshare" / name).read_bytes(), name

        # Steps 3 to 6 as written, in one POSIX shell; the cards are
        # the first and the third.
        script = (_manual_script(steps, disc, [disc], inst.repo_id("alpha"),
                                 password_file, with_cards=True)
                  .replace("~/card1.txt", str(cards[0]))
                  .replace("~/card2.txt", str(cards[2])))
        run = _run_sh(script, env)
        assert run.returncode == 0, (script, run.stdout, run.stderr)
        # The combiner left nothing on the disc, and what it printed is
        # the password.
        assert not list(disc.rglob("__pycache__"))
        assert password_file.read_bytes() == (
            inst.key("alpha").read_bytes().rstrip(b"\n"))
    finally:
        subprocess.run(["chmod", "-R", "u+w", str(disc)], check=False)

    assert _restored(work / "restored") == tree_digest(inst.data("alpha")), (
        sorted(tree_digest(work / "restored")))


def _standard_tools_discs(tmp_path: Path) -> tuple[ScratchInstall, Path,
                                                   list[Path], str]:
    """A set staged on two or more discs, extracted read-only under
    ``heir/disc<N>`` (disc1 the newest), two of them sharing a
    ``data/<xx>/`` folder (see :func:`_share_a_data_folder`)."""
    if not shutil.which("restic"):
        pytest.skip("stock restic not on PATH")
    inst = ScratchInstall(tmp_path / "x", repos=("alpha",))
    for i in range(3):
        inst.backup("alpha", f"big{i}.bin", size=700_000)
    inst.add_repos()
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("stage") == 0
    isos = sorted(inst.staging.rglob("*.iso"))
    assert len(isos) >= 2
    work = tmp_path / "heir"
    discs = []
    for n, iso in enumerate(reversed(isos), 1):     # disc1 = the newest
        disc = work / f"disc{n}"
        subprocess.run(["xorriso", "-osirrox", "on", "-indev", str(iso),
                        "-extract", "/", str(disc)],
                       capture_output=True, check=True)
        discs.append(disc)
    shared = _share_a_data_folder(discs[0], discs[1])
    return inst, work, discs, shared


def _run_standard_tools(inst: ScratchInstall, work: Path,
                        listed: list[Path], newest: Path,
                        program: str = "restic",
                        ) -> tuple[subprocess.CompletedProcess[str], str, Path]:
    """Steps 2 and 4 of the META disc's RESTORE_STANDARD_TOOLS.txt (zero
    LCSAS code) as written, with stock restic: step 2a's loop over
    *listed*, in that order, and step 2b from *newest*.  With *program*
    "rustic", step 4's rustic lines instead, with the installed rustic
    standing in for the disc's rustic-static.  Returns the run, the script and
    the folder the page's /tmp/ stands for."""
    runbook = (Path(__file__).resolve().parents[2] / "recovery" / "docs"
               / "RESTORE_STANDARD_TOOLS.txt").read_text()

    def block(start: str, end: str) -> list[str]:
        part = runbook.split(start, 1)[1].split(end, 1)[0]
        return [ln[4:] for ln in part.splitlines()
                if ln.startswith("    ") and ln.strip()
                and not ln.strip().startswith("#")]

    tmp = work / "tmp"
    tmp.mkdir()
    step2 = block("reassemble one restic repository from the discs",
                  "You now have")
    if program == "rustic":
        step4 = block("OR WITH RUSTIC", "If restic or rustic reported")
        assert any("rustic-static" in ln for ln in step4), step4
        # "first put the password in the file /tmp/repo.pw"
        (tmp / "repo.pw").write_bytes(inst.key("alpha").read_bytes())
    else:
        step4 = block("restore with stock restic", "Your files are now")
    script = []
    for line in step2 + step4:
        line = line.split("  #", 1)[0].rstrip()
        if line.startswith("export RESTIC_PASSWORD="):
            script.append(f"export RESTIC_PASSWORD_FILE={inst.key('alpha')}")
            continue
        line = (line.replace("/tmp/", f"{tmp}/")
                .replace("for d in /mnt/disc1 /mnt/disc2 /mnt/disc3",
                         "for d in " + " ".join(map(str, listed)))
                .replace("/mnt/disc1", str(newest))
                .replace("recovery/bin/<your-machine>/rustic-static", "rustic")
                .replace("<repository-id>", inst.repo_id("alpha")))
        script.append(line)
    env = {"PATH": os.environ["PATH"], "HOME": str(work),
           "TMPDIR": str(tmp), "RESTIC_CACHE_DIR": str(work / "cache"),
           "RUSTIC_CACHE_DIR": str(work / "cache")}
    try:
        run = _run_sh("\n".join(script), env)
    finally:
        subprocess.run(["chmod", "-R", "u+w", *map(str, listed)], check=False)
    return run, "\n".join(script), tmp


def test_standard_tools_runbook_restores_a_two_disc_set(tmp_path: Path) -> None:
    """The META disc's RESTORE_STANDARD_TOOLS.txt (zero LCSAS code), steps
    2 and 4 as written, with stock restic, on discs extracted read-only.

    #1163: step 2a copied a read-only data/<xx>/ folder off the first
    disc, so a second disc with another pack in that folder failed.  The
    discs here always share a folder, so the drill no longer depends on
    the random pack ids colliding."""
    inst, work, discs, shared = _standard_tools_discs(tmp_path)
    run, script, tmp = _run_standard_tools(inst, work, discs, discs[0])
    assert run.returncode == 0, (script, run.stderr[-3000:])
    restored = tree_digest(tmp / "restored")
    got = {k.rsplit("/", 1)[-1]: v for k, v in restored.items()}
    assert got == tree_digest(inst.data("alpha")), sorted(restored)
    # Step 2a merged every disc's files into the shared folder, and left
    # the merged tree writable for one more disc.
    data = tmp / "restore-repo" / "data"
    on_discs = _names_on(discs, shared)
    assert {p.name for p in (data / shared).iterdir()} == on_discs
    assert len(on_discs) >= 2
    assert all(os.access(p, os.W_OK) for p in (data, *data.rglob("*")))


def test_standard_tools_runbook_restores_with_rustic(tmp_path: Path) -> None:
    """#1224 (meta-heir-docs-8): the page's own rustic lines restore the
    set.  It said that rustic takes restic's commands; rustic refuses
    --target and --no-lock."""
    inst, work, discs, _shared = _standard_tools_discs(tmp_path)
    run, script, tmp = _run_standard_tools(inst, work, discs, discs[0],
                                           program="rustic")
    assert "--password-file" in script and "restic -r" not in script
    assert run.returncode == 0, (script, run.stderr[-3000:])
    restored = tree_digest(tmp / "restored")
    got = {k.rsplit("/", 1)[-1]: v for k, v in restored.items()}
    assert got == tree_digest(inst.data("alpha")), sorted(restored)


def test_standard_tools_runbook_a_disc_that_cuts_a_pack_short_goes_first(
        tmp_path: Path) -> None:
    """#1197: step 2a's cp -R keeps the copy from the disc listed last.
    A disc cp cannot read leaves its copy of a pack cut short, over the
    good copy from a disc listed before it; repairing fails the same way
    on every run.  Here the older disc's copy of a pack the newest disc
    also holds is cut short (what a failed read leaves behind).  Listed
    last, as the loop's example lists it, the pack ends up cut short;
    listed FIRST, as step 2a now says, the restore is whole."""
    inst, work, discs, shared = _standard_tools_discs(tmp_path)
    good = sorted(p for p in (discs[0] / "data" / shared).iterdir()
                  if p.is_file())[0]
    bad = discs[1] / "data" / shared / good.name
    subprocess.run(["chmod", "-R", "u+w", str(discs[1])], check=True)
    bad.write_bytes(good.read_bytes()[:len(good.read_bytes()) // 2])
    subprocess.run(["chmod", "-R", "a-w", str(discs[1])], check=True)

    # The bad disc listed after the good one: its copy is the one kept.
    first = work / "first"
    first.mkdir()
    _run, _script, tmp = _run_standard_tools(inst, first, discs, discs[0])
    kept = tmp / "restore-repo" / "data" / shared / good.name
    assert kept.read_bytes() == bad.read_bytes()

    # Listed first, as step 2a says: every good copy is made after it.
    subprocess.run(["chmod", "-R", "a-w", *map(str, discs)], check=True)
    second = work / "second"
    second.mkdir()
    order = [discs[1], discs[0], *discs[2:]]
    run, script, tmp = _run_standard_tools(inst, second, order, discs[0])
    assert run.returncode == 0, (script, run.stderr[-3000:])
    kept = tmp / "restore-repo" / "data" / shared / good.name
    assert kept.read_bytes() == good.read_bytes()
    restored = tree_digest(tmp / "restored")
    got = {k.rsplit("/", 1)[-1]: v for k, v in restored.items()}
    assert got == tree_digest(inst.data("alpha")), sorted(restored)
