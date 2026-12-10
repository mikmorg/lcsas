"""#1001 (rc13): the cards and pages the owner's own commands write.

Two real seams:

* A scratch install (real rustic, real xorriso, ``lcsas`` through its
  ``main``): ``lcsas password split``, ``password card`` and ``estate
  card`` print the cards and ``lcsas stage`` writes a data disc.  The
  pages on that disc put "WHAT TO DO NEXT" first, give the estate
  card's start command, and say "backup set"; the disc carries
  ``combine_shares.py``, the ``keyshare`` package it imports and
  ``SHARE_FORMAT.md`` (item 6, owner decision 2026-11-29), and the
  printed share cards go through that combiner, run from the extracted
  read-only disc by a Python with nothing installed, and through the
  committed ``lcsas-shares``.  The real ``restore.sh`` and tier 1 then
  restore from the staged discs (the new files are not taken for
  anything else).
* The journey harness (``tests/contract/journeys.py``): the printed
  share cards are typed at the share prompt of the real ``restore.sh``
  under a pseudoterminal, and rebuilt with the META disc's own
  ``lcsas-shares``.

``tests/unit/test_heir_pages.py`` holds the wording, for every kind of
archive; this file checks that what the commands write is that text.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.contract.journeys import (
    ARCHIVES,
    JOURNEYS,
    Archive,
    Card,
    Journey,
    Rebuilt,
    build_archive,
    mismatches,
    run_journey_sh,
    writable,
)
from tests.integration.scratch_install import ScratchInstall
from tests.unit.test_heir_pages import LINUX_START, linux_start_command

REPO_ROOT = Path(__file__).resolve().parents[2]
SHARES_BIN = REPO_ROOT / "recovery" / "bin" / "x86_64" / "lcsas-shares"
COMBINER = REPO_ROOT / "src" / "lcsas" / "meta" / "combine_shares.py"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_rustic,
    pytest.mark.requires_xorriso,
]

#: The share card's new sentence, with its K.
ASKS = ("When it asks for a share card, type the words of this card in order, "
        "then ENTER (the first 4 letters of each word are enough). It asks "
        "for {k} cards in all, in any order: type a different card each time.")


def _flat(text: str) -> str:
    return " ".join(text.split())


def _split_install(root: Path) -> tuple[ScratchInstall, list[Path]]:
    """Two sets, ``photos`` split 2 of 3 by ``lcsas password split``,
    one backup each, staged.  Returns the install and the printed share
    cards, card 1 first."""
    inst = ScratchInstall(root, repos=("documents", "photos"))
    # The config's last table is [repos.photos].
    with inst.config.open("a", encoding="utf-8") as f:
        f.write("split = true\nsplit_threshold = 2\nsplit_shares = 3\n")
    for name in inst.repos:
        inst.backup(name, f"{name}.bin")
    inst.add_repos()
    cards_dir = root / "cards"
    assert inst.lcsas("password", "split", "--repo", "photos",
                      "--output", str(cards_dir)) == 0
    cards = sorted(cards_dir.glob("*-share-*-card.txt"))
    assert len(cards) == 3, cards
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("stage") == 0
    return inst, cards


def test_cards_and_a_staged_data_disc(tmp_path: Path) -> None:
    inst, cards = _split_install(tmp_path / "x")
    password = inst.key("photos").read_text().rstrip("\n")

    # ── the cards, as the commands print them ──
    estate = tmp_path / "estate-card.txt"
    assert inst.lcsas("estate", "card", "--output", str(estate)) == 0
    pw_card = tmp_path / "documents-password-card.txt"
    assert inst.lcsas("password", "card", "--repo", "documents",
                      "--output", str(pw_card)) == 0
    estate_text = estate.read_text(encoding="utf-8")
    assert ("Then answer its questions (START_HERE.txt on the META disc lists "
            "them):") in _flat(estate_text)
    assert ("Start the restore as the estate card says (or as START_HERE.txt "
            "on the META disc says), choose the backup set"
            ) in _flat(pw_card.read_text(encoding="utf-8"))
    for n, card in enumerate(cards, start=1):
        text = card.read_text(encoding="utf-8")
        assert f"Share      : {n} of 3" in text
        assert ASKS.format(k=2) in _flat(text), text
        assert "(or as START_HERE.txt on the META disc says)" in _flat(text)
        for old in ("on any disc", "share card 1", "at each question"):
            assert old not in _flat(text), old

    # ── the staged data disc ──
    (label,) = inst.labels()
    tree = inst.disc_trees()[label]
    start = (tree / "START_HERE.txt").read_text(encoding="utf-8")
    info = (tree / "PASSWORD_INFO.txt").read_text(encoding="utf-8")
    summary = (tree / "CONFIG_SUMMARY.txt").read_text(encoding="utf-8")
    instructions = (tree / "RESTORE_INSTRUCTIONS.txt").read_text(encoding="utf-8")

    # "WHAT TO DO NEXT" before the share cards and before any command.
    next_at = start.index("\nWHAT TO DO NEXT\n")
    assert start.index("\nWHAT ARE THESE DISCS?\n") < next_at
    assert next_at < start.index("\nSOME PASSWORDS ARE SPLIT INTO SHARE CARDS\n")
    assert next_at < start.index("\nHOW TO GET YOUR FILES BACK\n")
    for command in ("lcsas-shares", "sh /"):
        assert command not in start, command
    assert "photos : any 2 of 3 share cards" in start
    assert "PASSWORD_INFO.txt on this disc has the steps." in _flat(start)
    # Item 6: the disc carries the combiner, all it imports and the
    # format page, byte-identical to their sources; its pages name them.
    src = REPO_ROOT / "src" / "lcsas"
    assert (tree / "combine_shares.py").read_bytes() == COMBINER.read_bytes()
    assert (tree / "SHARE_FORMAT.md").read_bytes() == (
        REPO_ROOT / "docs" / "SHARE_FORMAT.md").read_bytes()
    package = {p.name: p.read_bytes() for p in (src / "keyshare").iterdir()
               if p.is_file() and p.suffix != ".pyc"}
    assert {p.name: p.read_bytes() for p in (tree / "keyshare").iterdir()} == package
    combine = "python3 <disc>/combine_shares.py <card1> <card2>"
    assert combine in [line.strip() for line in start.splitlines()]
    assert next_at < start.index(combine)
    assert "SHARE_FORMAT.md on this disc" in _flat(start)
    assert ("python3 /tmp/vol1/combine_shares.py ~/card1.txt ~/card2.txt "
            "> ~/password.txt") in instructions
    for name in ("combine_shares.py", "keyshare/", "SHARE_FORMAT.md"):
        assert re.search(rf"^  {re.escape(name)}\s", instructions, re.MULTILINE), name

    # "Backup set", and the password saved as ~/password.txt.
    for name, page in (("START_HERE.txt", start), ("PASSWORD_INFO.txt", info),
                       ("CONFIG_SUMMARY.txt", summary)):
        assert not re.search(r"repositor(?:y|ies)", page, re.IGNORECASE), name
    assert "BACKUP SETS" in summary.splitlines()
    assert "~/repo.key" not in info and "> ~/password.txt" in info
    assert "Password: SPLIT into 3 share cards (any 2 rebuild it)" in info

    # One start command: the estate card's.
    assert linux_start_command(estate_text) == LINUX_START
    assert linux_start_command(instructions) == LINUX_START
    assert LINUX_START in [line.strip() for line in info.splitlines()]

    # ── the printed cards rebuild the password ──
    # With the disc's own combiner: the disc extracted from the real
    # ISO, read-only, and a Python with nothing installed (-I -S: no
    # site-packages, no PYTHONPATH), so only the disc's files are used.
    two = [str(cards[0]), str(cards[2])]
    (iso,) = sorted(inst.staging.rglob("*.iso"))
    disc = tmp_path / "disc"
    subprocess.run(["xorriso", "-osirrox", "on", "-indev", str(iso),
                    "-extract", "/", str(disc)],
                   capture_output=True, check=True, timeout=300)
    subprocess.run(["chmod", "-R", "a-w", str(disc)], check=True)
    try:
        assert (disc / "combine_shares.py").read_bytes() == COMBINER.read_bytes()
        by_python = subprocess.run(
            [sys.executable, "-I", "-S", str(disc / "combine_shares.py"), *two],
            capture_output=True, timeout=120, cwd=tmp_path,
            env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)})
        assert by_python.returncode == 0, by_python.stderr.decode(errors="replace")
        assert by_python.stdout.decode() == password
        assert not list(disc.rglob("__pycache__"))
        # One card is not enough, and says so.
        one = subprocess.run(
            [sys.executable, "-I", "-S", str(disc / "combine_shares.py"), two[0]],
            capture_output=True, timeout=120, cwd=tmp_path,
            env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)})
        assert one.returncode == 1 and one.stdout == b""
    finally:
        subprocess.run(["chmod", "-R", "u+w", str(disc)], check=False)

    probe = subprocess.run([str(SHARES_BIN), "--help"], capture_output=True) \
        if SHARES_BIN.is_file() else None
    if probe is not None and probe.returncode == 0:
        by_c = subprocess.run([str(SHARES_BIN), *two], capture_output=True,
                              timeout=120)
        assert by_c.returncode == 0, by_c.stderr.decode(errors="replace")
        assert by_c.stdout.decode().rstrip("\n") == password


def test_restore_sh_and_tier_1_restore_from_discs_that_carry_the_combiner(
        tmp_path: Path) -> None:
    """The data-disc recognisers of restore.sh and of tier 1 meet the
    new files (combine_shares.py, keyshare/, SHARE_FORMAT.md) on every
    data disc and take them for nothing else: the META disc's real
    restore.sh restores the unsplit set from the staged discs."""
    from tests.integration.scratch_install import tree_digest

    inst, _cards = _split_install(tmp_path / "x")
    for tree in inst.disc_trees().values():
        assert (tree / "combine_shares.py").is_file()
        assert (tree / "keyshare" / "wordlist.txt").is_file()
    inst.mark_burned(inst.sessions()[0])
    out = tmp_path / "restored"
    run = inst.heir_restore("documents", out)
    assert run.returncode == 0, run.stderr[-4000:]
    got = {k.rsplit("/", 1)[-1]: v for k, v in tree_digest(out).items()
           if k.endswith(".bin")}
    assert got == tree_digest(inst.data("documents"))


@pytest.fixture(scope="module")
def two_sets(tmp_path_factory: pytest.TempPathFactory):
    """The journey archive "two sets": "Family documents" split 2 of 3
    by ``lcsas password split``, burned by the real pipeline."""
    archive = build_archive(ARCHIVES["two sets"],
                            tmp_path_factory.mktemp("heir-cards"))
    try:
        yield archive
    finally:
        for d in (archive.meta, *archive.discs.values()):
            writable(d)


def _journey_with(kind: type) -> Journey:
    """The first journey of the table in which a :class:`Card` typed
    with its numbers, or a :class:`Rebuilt` password, is typed."""
    for journey in JOURNEYS:
        if journey.archive != "two sets":
            continue
        if any(isinstance(t, kind) and (kind is Rebuilt or t.numbered)
               for t in journey.typed):
            return journey
    raise AssertionError(f"no journey types a {kind.__name__}")


@pytest.mark.parametrize("kind", [Card, Rebuilt], ids=["typed at the prompt",
                                                       "rebuilt with lcsas-shares"])
def test_the_new_share_cards_restore_through_restore_sh(
        kind: type, two_sets: Archive, tmp_path: Path) -> None:
    """The share cards as printed since #1001 still work at the share
    prompt of the real restore.sh, typed as printed, and through the
    META disc's lcsas-shares (then P and the password)."""
    split = next(s for s in two_sets.sets.values() if s.card_texts)
    for text in split.card_texts:
        assert ASKS.format(k=2) in _flat(text), text
    journey = _journey_with(kind)
    result = run_journey_sh(journey, two_sets, tmp_path)
    bad = mismatches(journey, result, two_sets)
    assert not bad, (f"{journey.name}:\n  " + "\n  ".join(bad)
                     + f"\n--- output ---\n{result.output[-6000:]}")
