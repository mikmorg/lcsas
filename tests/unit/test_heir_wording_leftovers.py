"""rc13 (#1010): the heir-facing text that #1016 (#1001), #1015 (#1002)
and #1019 (#1018) reported and left as it was.

- ``RESTORE.txt`` "WHAT restore.sh ASKS" listed no folder question, and
  its SHARE CARDS section and examples still used ``~/repo.key`` and
  ``--restore-folder ~/restored`` where the cards and ``START_HERE.txt``
  give the bare start command (the script asks for the folder).
- ``docs/RECOVERY_GUIDE.md`` Appendix C sent the reader to
  "START_HERE.txt on any disc" with the old command.
- A data disc's ``RESTORE_INSTRUCTIONS.txt`` said "repository" for what
  the heir restores (a backup set, ``CONTEXT.md``).
- The scripts' retired-set sentence named one disc, which since #1019
  may be kept at another location than the heir's.
- ``restore.sh``'s copy hint and ``combine_shares.py``'s header gave
  ``--restore-folder`` and ``~/repo.key``.
"""

from __future__ import annotations

import re
from pathlib import Path

from lcsas.staging.metadata import HolographicInjector
from tests.contract.journeys import _RETIRED_SENTENCE

REPO_ROOT = Path(__file__).resolve().parents[2]
RESTORE_TXT = REPO_ROOT / "recovery" / "docs" / "RESTORE.txt"
RESTORE_SH = REPO_ROOT / "recovery" / "scripts" / "restore.sh"
RESTORE_BAT = REPO_ROOT / "recovery" / "scripts" / "restore.bat"
GUIDE = REPO_ROOT / "docs" / "RECOVERY_GUIDE.md"
COMBINER = REPO_ROOT / "src" / "lcsas" / "meta" / "combine_shares.py"

#: The one Linux start command: the estate card's.
LINUX_START = "sh /media/$USER/LCSAS_META/restore.sh"


def _flat(text: str) -> str:
    return " ".join(text.split())


def _section(text: str, start: str, end: str) -> str:
    return text[text.index(f"\n{start}\n"):text.index(f"\n{end}\n")]


# ── RESTORE.txt ─────────────────────────────────────────────────────


def _asks() -> str:
    return _section(RESTORE_TXT.read_text(encoding="utf-8"),
                    "WHAT restore.sh ASKS", "CASCADE DETAILS")


def _numbered(section: str) -> dict[int, str]:
    """Each numbered question of the section, flattened, by number."""
    items: dict[int, list[str]] = {}
    at = 0
    for line in section.splitlines():
        m = re.match(r"^  (\d)\. (.*)$", line)
        if m:
            at = int(m.group(1))
            items[at] = [m.group(2)]
        elif at and line.startswith("     "):
            items[at].append(line)
        elif at and line.strip() and not line.startswith(" "):
            at = 0
    return {n: _flat(" ".join(lines)) for n, lines in items.items()}


def test_restore_txt_lists_the_questions_in_the_scripts_order() -> None:
    """The order restore.sh asks them in, as a capture under the pty
    shows (newest data disc, backup set, folder, password, the discs,
    another set?), with the folder question that was missing."""
    items = _numbered(_asks())
    assert sorted(items) == [1, 2, 3, 4, 5, 6], items
    assert items[1].startswith("Your NEWEST data disc.")
    assert items[2].startswith("The backup set, when the discs hold more than one.")
    assert items[3].startswith("The folder to restore into.")
    assert items[4].startswith("The password.")
    assert items[5].startswith("The discs, one by one")
    assert items[6].startswith("After a restore that succeeds")
    folder = items[3]
    assert "Restore to which folder? (ENTER: /home/alice/restored; Q then ENTER: stop):" in folder
    assert "ENTER takes ~/restored" in folder
    assert "--restore-folder" in folder
    # The second set's default is a folder beside the first, named
    # after the set (#1008).
    assert "Folder to restore it into (ENTER: /home/alice/restored-photos;" in folder
    # The free-space question comes after the folder: it checks that
    # folder's disk.
    assert "Carry on anyway? [y/N]" in folder
    assert "Carry on anyway?" not in items[2]
    # The cross-references follow the numbers.
    assert "after question 6 it means no other set" in items[2]
    assert "starts again at question 2" in items[6]
    asks = _flat(_asks())
    assert ("Question 1, the folder question, the free-space question, the "
            "check of the password, and question 6 come only on a terminal") in asks


def test_restore_txt_start_commands_are_bare() -> None:
    """The start command is the bare one; --restore-folder stays only
    where the example is about naming the folder in advance."""
    text = RESTORE_TXT.read_text(encoding="utf-8")
    assert "repo.key" not in text
    # Every command that starts restore.sh with --restore-folder.
    runs = [ln.strip() for ln in text.splitlines()
            if re.search(r"\bsh \S*restore\.sh .*--restore-folder", ln)]
    assert runs == [
        # Answers given in advance, so that nothing is asked.
        "sh /mnt/restore.sh --restore-folder ~/restored",
        # The restore folder on a USB disk (a live USB stick).
        "sh /mnt/restore.sh --restore-folder /media/$USER/USBDISK/restored",
    ], runs
    # The DECISION FLOW's primary path, the copy-and-run workaround, the
    # single-drive steps, a snapshot, the share cards.
    flat = _flat(text)
    assert "YES -> primary path: sh /mnt/restore.sh This asks a few questions" in flat
    assert flat.count("sh ~/lcsas-meta/restore.sh ") == 2
    assert "sh ~/lcsas-meta/restore.sh --restore-folder" not in flat
    assert "2. Run: sh /mnt/restore.sh 3. restore.sh copies itself" in flat
    assert "sh /mnt/restore.sh --snapshot a1b2c3d4" in flat
    assert "LCSAS_SHARES_DIR=/path/to/cards sh /mnt/restore.sh A card file" in flat
    assert "sh /mnt/restore.sh --password-file ~/password.txt Format" in flat
    assert flat.count("> ~/password.txt") == 2


def test_restore_txt_retired_example_is_what_the_scripts_print() -> None:
    text = RESTORE_TXT.read_text(encoding="utf-8")
    at = text.index("restored from:\n")
    example = _flat(text[at + len("restored from:\n"):text.index("\nDISCS WITH THE SAME LABEL\n")])
    assert re.fullmatch(_RETIRED_SENTENCE, example), example


# ── RECOVERY_GUIDE.md Appendix C ────────────────────────────────────


def test_recovery_guide_quick_reference_card() -> None:
    text = GUIDE.read_text(encoding="utf-8")
    card = text[text.index("## Appendix C"):]
    card = card[card.index("```\n") + 4:]
    card = card[:card.index("```")]
    lines = card.splitlines()
    # The box stays a box.
    assert len({len(ln) for ln in lines}) == 1, [ln for ln in lines if len(ln) != len(lines[0])]
    flat = _flat(card.replace("│", " "))
    assert "on any disc" not in flat
    assert "START_HERE.txt on the META disc" in flat
    assert LINUX_START in flat
    assert "sudo mount /dev/sr0 /mnt sh /mnt/restore.sh" in flat
    assert "--restore-folder" not in flat
    assert "repositor" not in flat.lower()
    assert "the folder to restore into (ENTER: ~/restored)" in flat


# ── RESTORE_INSTRUCTIONS.txt ────────────────────────────────────────


def test_restore_instructions_say_backup_set(tmp_path: Path) -> None:
    """What the heir restores is a backup set.  "repository" is left
    only where it is the technical object rustic reads."""
    HolographicInjector(tmp_path).write_restore_instructions()
    text = (tmp_path / "RESTORE_INSTRUCTIONS.txt").read_text(encoding="utf-8")
    # (#1174: the one technical line, "For zstd-compressed repositories,
    # also install: pip install zstandard", is gone: the Python reader
    # carries its own zstd decoder.)
    bad = [ln.strip() for ln in text.splitlines()
           if re.search(r"repositor(?:y|ies)", ln, re.IGNORECASE)]
    assert not bad, "\n".join(bad)
    flat = _flat(text)
    assert "REPO_ID is the backup set's id" in flat
    assert "Each folder in metadata/ is one backup set, named by its id." in flat
    assert "PASSWORD_INFO.txt Which password each backup set needs" in flat


def test_restore_instructions_say_where_a_disc_that_fails_goes(
        tmp_path: Path) -> None:
    """#1197: the manual steps copy the packs with cp -R, which keeps
    the copy from the disc copied last.  "copying it twice is harmless"
    was untrue for a disc cp could not read: its copy cut short replaced
    a good one.  The page says to copy such discs first, to leave one
    out only when a disc of the same label holds the same data, and
    what to do when two copies are damaged in different packs."""
    HolographicInjector(tmp_path).write_restore_instructions()
    flat = _flat((tmp_path / "RESTORE_INSTRUCTIONS.txt").read_text(
        encoding="utf-8"))
    assert "harmless" not in flat
    assert ("A pack on two discs is the same file, and the copy from the "
            "disc copied last is the one kept.") in flat
    assert ("If cp reports an error reading a disc, a pack it cut short "
            "may have replaced the good copy from a disc copied before it. "
            "Copy every disc that reports errors FIRST, then every other "
            "disc again: their good copies then replace what it cut short. "
            "Leave a disc out only if another disc with the same label "
            "holds the same data: a pack only it holds is lost otherwise. "
            "If two discs with the same data are damaged in different "
            "packs, no order works:") in flat
    assert ("restore with the Python reader instead (HOW TO RESTORE (pure "
            "Python) above)") in flat


# ── The retired-set sentence in both scripts ────────────────────────


def _bat_retired_sentence() -> str:
    lines = RESTORE_BAT.read_text(encoding="utf-8").splitlines()
    at = lines.index(":say_retired")
    said = []
    for ln in lines[at:]:
        if ln == "goto :eof":
            break
        if ln.startswith("echo   "):
            said.append(ln[len("echo "):])
    return _flat(" ".join(said).replace("!RT_NAME!", "photos")
                 .replace("!RT_DATE!", "2026-03-02")
                 .replace("!RT_LABEL!", "LCSAS_BD25_2026_0010"))


def _sh_retired_sentence() -> str:
    text = RESTORE_SH.read_text(encoding="utf-8")
    body = text[text.index("\nsay_retired() {"):text.index("\nsay_retired_disc() {")]
    body = body[body.index("    else\n"):]
    said = re.findall(r"printf '  ([^']*?)(?:\\n)?'", body)
    out = " ".join(said)
    out = out.replace("%s: retired after %s.", "photos: retired after 2026-03-02.")
    return _flat(out.replace("%s", "LCSAS_BD25_2026_0010"))


def test_both_scripts_print_the_same_retired_sentence() -> None:
    """#1019: the label may be a disc kept at another location, so the
    sentence offers the highest-numbered disc the heir has that the
    estate card lists for the set.  restore.bat runs only in CI (wine),
    so its words are read from the script here."""
    bat = _bat_retired_sentence()
    sh = _sh_retired_sentence()
    want = ("photos: retired after 2026-03-02.  Its backups are on the discs "
            "up to LCSAS_BD25_2026_0010.  To restore it, use LCSAS_BD25_2026_0010 "
            "as the newest data disc, or, if you do not have it, the "
            "highest-numbered data disc you have that is listed for it on the "
            "estate card.")
    assert sh == _flat(want), sh
    assert bat == _flat(want), bat
    assert re.fullmatch(_RETIRED_SENTENCE, bat), bat


def test_both_scripts_say_the_same_of_a_retired_set_with_no_disc() -> None:
    """#1217: a "-" label is also a set whose discs were all recorded lost
    or deprecated.  An heir may still find one, so neither script says
    that no disc holds its backups: they say to use it."""
    bat = RESTORE_BAT.read_text(encoding="utf-8")
    bat = bat[bat.index("\n:say_retired\n"):bat.index("\n:say_foreign\n")]
    sh = RESTORE_SH.read_text(encoding="utf-8")
    sh = sh[sh.index("\nsay_retired() {"):sh.index("\nsay_retired_disc() {")]
    sh = sh[:sh.index("    else\n")]
    said = {
        "restore.bat": " ".join(re.findall(
            r"^if not defined RT_LABEL echo +(.*)$", bat, re.M)
        ).replace("!RT_NAME!", "photos"),
        "restore.sh": " ".join(re.findall(
            r"printf '  ([^']*?)\\n'", sh)).replace("%s", "photos"),
    }
    want = _flat("photos: retired.  The archive lists no disc in service for "
                 "it.  If you have discs of it, use the highest-numbered one "
                 "you have as the newest data disc.")
    assert {k: _flat(v) for k, v in said.items()} == {
        "restore.bat": want, "restore.sh": want}


def test_restore_bat_retired_lines_have_no_parentheses() -> None:
    lines = RESTORE_BAT.read_text(encoding="utf-8").splitlines()
    at = lines.index(":say_retired")
    for ln in lines[at:]:
        if ln == "goto :eof":
            break
        if ln.startswith("echo"):
            assert "(" not in ln and ")" not in ln, ln


# ── combine_shares.py's header ──────────────────────────────────────


def test_combine_shares_header_gives_password_txt_and_the_bare_command() -> None:
    head = COMBINER.read_text(encoding="utf-8").split('"""', 1)[0]
    assert "repo.key" not in head
    assert "--restore-folder" not in head
    cmds = [ln.lstrip("#").strip() for ln in head.splitlines()]
    assert "python3 combine_shares.py ~/card1.txt ~/card2.txt > ~/password.txt" in cmds
    assert f"{LINUX_START} --password-file ~/password.txt" in cmds


# ── restore.sh --help and the other recovery docs ───────────────────


def test_restore_sh_help_quick_start_matches_restore_txt() -> None:
    """The --help QUICK START gives the bare command and the questions
    in the order RESTORE.txt lists them, the folder among them."""
    import subprocess

    res = subprocess.run(["sh", str(RESTORE_SH), "--help"],
                         capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    quick = res.stdout[res.stdout.index("QUICK START:"):res.stdout.index("To stop,")]
    assert "  3. Run: sh /mnt/restore.sh\n" in quick, quick
    assert "--restore-folder" not in quick, quick
    flat = _flat(quick)
    order = ["newest data disc", "the backup set",
             "the folder to restore into (ENTER: ~/restored)", "its password"]
    at = [flat.find(p) for p in order]
    assert -1 not in at and at == sorted(at), (at, flat)


def test_recovery_docs_save_the_password_as_password_txt() -> None:
    docs = REPO_ROOT / "recovery" / "docs"
    bad = [f"{p.name}: {ln.strip()}" for p in sorted(docs.glob("*.txt"))
           for ln in p.read_text(encoding="utf-8").splitlines() if "repo.key" in ln]
    assert not bad, "\n".join(bad)
    win = (docs / "RESTORE_WINDOWS.txt").read_text(encoding="utf-8")
    # Since #1062 in the command itself, not as words to add to it.
    assert '\n                   > C:\\Users\\me\\password.txt\n' in win
