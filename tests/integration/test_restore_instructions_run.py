"""#954: the manual steps of RESTORE_INSTRUCTIONS.txt restore the files.

Every data disc carries RESTORE_INSTRUCTIONS.txt, and the data disc's
START_HERE.txt sends the heir there when the META disc is missing.  Its
step 3 copied packs with a loop over ``data/*``; packs are one level
deeper (``data/<2 hex>/<sha256>``), so the loop copied nothing, used a
bash-only substitution, and the ``rustic restore`` of step 5 crashed.

This test reads the steps out of the file a real stage wrote, runs them
as written under POSIX ``sh`` (only ``/tmp/`` is moved into the test's
folder and the placeholders are filled in), against disc trees extracted
from the real ISOs with xorriso (read-only files, as on a disc), with a
stock rustic, and compares the restore with the backed-up files.

#1001: the split-set route (step 5: the disc's own combine_shares.py) is
run the same way, from a read-only extracted disc.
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


def _manual_steps(text: str) -> dict[int, list[str]]:
    """The command lines of each numbered step of "HOW TO RESTORE
    (manual)": the lines indented by 7 spaces under the step."""
    section = text.split("HOW TO RESTORE (manual)", 1)[1]
    section = section.split("\nDISC CONTENTS", 1)[0]
    steps: dict[int, list[str]] = {}
    current = 0
    for line in section.splitlines():
        m = re.match(r"^(\d+)\. ", line)
        if m:
            current = int(m.group(1))
            steps[current] = []
            continue
        if current and line.startswith("       ") and line.strip():
            steps[current].append(line[7:])
    return steps


def _run_sh(script: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["sh", "-ec", script], capture_output=True,
                          text=True, env=env, timeout=600)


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


def test_manual_steps_restore_a_two_disc_set(tmp_path: Path) -> None:
    """#1163: the same pack on two discs (vol1 and vol2) is copied twice
    by step 3; the copy off vol1 was read-only, so vol2's copy failed."""
    inst = ScratchInstall(tmp_path / "x", repos=("alpha",))
    for i in range(3):
        inst.backup("alpha", f"big{i}.bin", size=700_000)
    inst.backup("alpha", "small.txt", size=3000)
    inst.add_repos()
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("stage") == 0
    isos = sorted(inst.staging.rglob("*.iso"))
    assert len(isos) >= 2, "the set must span more than one disc"

    work = tmp_path / "heir"
    tmp = work / "tmp"          # stands in for /tmp
    tmp.mkdir(parents=True)
    text = (inst.disc_trees()[inst.labels()[0]]
            / "RESTORE_INSTRUCTIONS.txt").read_text()
    steps = _manual_steps(text)

    def fill(cmd: str) -> str:
        return (cmd.replace("/tmp/", f"{tmp}/")
                .replace("REPO_ID", inst.repo_id("alpha"))
                .replace("~/password.txt", str(inst.key("alpha")))
                .replace(" /output ", f" {work / 'output'} "))

    env = {"PATH": os.environ["PATH"], "HOME": str(work),
           "TMPDIR": str(tmp)}
    # Step 1 once per disc (vol1, vol2, ...): option C (xorriso), and
    # option B (7z) for the second disc when 7z is there.
    (xorriso_line,) = [c for c in steps[1] if c.startswith("xorriso")]
    (sevenz_line,) = [c for c in steps[1] if c.startswith("7z ")]
    for n, iso in enumerate(isos, 1):
        line = sevenz_line if n == 2 and shutil.which("7z") else xorriso_line
        cmd = (fill(line.replace("/vol1/", f"/vol{n}/"))
               .replace("VOLUME.iso", str(iso)))
        run = _run_sh(cmd, env)
        assert run.returncode == 0, run.stderr
    vols = [tmp / f"vol{n}" for n in range(1, len(isos) + 1)]
    shared = _share_a_data_folder(vols[1], vols[0], stray=False)
    # Steps 3, 4 and 6 as written, in one POSIX shell (step 5 is only
    # for a password split into share cards: the test below).
    script = "\n".join(fill(c) for s in (3, 4, 6) for c in steps[s]
                       if not c.startswith("grep "))
    try:
        run = _run_sh(script, env)
    finally:
        subprocess.run(["chmod", "-R", "u+w", *map(str, vols)], check=False)
    assert run.returncode == 0, (script, run.stdout, run.stderr)
    cache = tmp / "cache" / inst.repo_id("alpha") / "data"
    assert {p.name for p in (cache / shared).iterdir()} == _names_on(
        vols, shared)
    assert all(os.access(p, os.W_OK) for p in (cache, *cache.rglob("*")))

    expected = tree_digest(inst.data("alpha"))
    restored = tree_digest(work / "output")
    got = {k.rsplit("/", 1)[-1]: v for k, v in restored.items()}
    assert got == expected, (sorted(restored), sorted(expected))

    # "HOW TO RESTORE (pure Python)": the disc's python_reader.py on the
    # same cache, its command as written.
    py_section = text.split("HOW TO RESTORE (pure Python", 1)[1]
    py_section = py_section.split("HOW TO RESTORE (manual)", 1)[0]
    cmd = " ".join(line.strip().rstrip("\\").strip()
                   for line in py_section.splitlines()
                   if line.strip().startswith(("python3 ", "--password-file")))
    reader = inst.disc_trees()[inst.labels()[0]] / "python_reader.py"
    cmd = (cmd.replace("/tmp/", f"{tmp}/")
           .replace("REPO_ID", inst.repo_id("alpha"))
           .replace("python_reader.py", str(reader))
           .replace("/path/to/password.txt", str(inst.key("alpha")))
           .replace("/path/to/output", str(work / "output-py")))
    run = _run_sh(cmd, env)
    assert run.returncode == 0, (cmd, run.stderr[-2000:])
    restored = tree_digest(work / "output-py")
    got = {k.rsplit("/", 1)[-1]: v for k, v in restored.items()}
    assert got == expected, sorted(restored)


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
    tmp = work / "tmp"          # stands in for /tmp
    bindir = work / "bin"
    tmp.mkdir(parents=True)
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
    assert combine == ("python3 /tmp/vol1/combine_shares.py ~/card1.txt "
                       "~/card2.txt > ~/password.txt")

    def fill(cmd: str) -> str:
        return (cmd.replace("/tmp/", f"{tmp}/")
                .replace("REPO_ID", inst.repo_id("alpha"))
                .replace("~/card1.txt", str(cards[0]))
                .replace("~/card2.txt", str(cards[2]))
                .replace("~/password.txt", str(password_file))
                .replace(" /output ", f" {work / 'output'} "))

    env = {"PATH": f"{bindir}:{os.environ['PATH']}", "HOME": str(work),
           "TMPDIR": str(tmp)}
    (xorriso_line,) = [c for c in steps[1] if c.startswith("xorriso")]
    run = _run_sh(fill(xorriso_line).replace("VOLUME.iso", str(iso)), env)
    assert run.returncode == 0, run.stderr
    disc = tmp / "vol1"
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

        # Steps 3 to 6 as written, in one POSIX shell.
        script = "\n".join(fill(c) for s in (3, 4, 5, 6) for c in steps[s]
                           if not c.startswith("grep "))
        run = _run_sh(script, env)
        assert run.returncode == 0, (script, run.stdout, run.stderr)
        # The combiner left nothing on the disc, and what it printed is
        # the password.
        assert not list(disc.rglob("__pycache__"))
        assert password_file.read_bytes() == (
            inst.key("alpha").read_bytes().rstrip(b"\n"))
    finally:
        subprocess.run(["chmod", "-R", "u+w", str(disc)], check=False)

    restored = tree_digest(work / "output")
    got = {k.rsplit("/", 1)[-1]: v for k, v in restored.items()}
    assert got == tree_digest(inst.data("alpha")), sorted(restored)


def test_standard_tools_runbook_restores_a_two_disc_set(tmp_path: Path) -> None:
    """The META disc's RESTORE_STANDARD_TOOLS.txt (zero LCSAS code), steps
    2 and 4 as written, with stock restic, on discs extracted read-only.

    #1163: step 2a copied a read-only data/<xx>/ folder off the first
    disc, so a second disc with another pack in that folder failed.  The
    discs here always share a folder, so the drill no longer depends on
    the random pack ids colliding."""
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
    step4 = block("restore with stock restic", "Your files are now")
    script = []
    for line in step2 + step4:
        line = line.split("  #", 1)[0].rstrip()
        if line.startswith("export RESTIC_PASSWORD="):
            script.append(f"export RESTIC_PASSWORD_FILE={inst.key('alpha')}")
            continue
        line = (line.replace("/tmp/", f"{tmp}/")
                .replace("for d in /mnt/disc1 /mnt/disc2 /mnt/disc3",
                         "for d in " + " ".join(map(str, discs)))
                .replace("/mnt/disc1", str(discs[0]))
                .replace("<repository-id>", inst.repo_id("alpha")))
        script.append(line)
    env = {"PATH": os.environ["PATH"], "HOME": str(work),
           "TMPDIR": str(tmp), "RESTIC_CACHE_DIR": str(work / "cache")}
    try:
        run = _run_sh("\n".join(script), env)
    finally:
        subprocess.run(["chmod", "-R", "u+w", *map(str, discs)], check=False)
    assert run.returncode == 0, ("\n".join(script), run.stderr[-3000:])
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
