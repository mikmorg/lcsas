"""rc13 pre-tag review (#1010): the heir pages agree with what the
scripts do, and fit the page for an archive of a production shape.

* D1-2: RECOVERY_GUIDE.md's short version gave the questions in the
  wrong order and said the script names the first data disc.
* D1-3: three pages named three different lines as the end of a
  restore; the end is restore.sh's and restore.bat's closing line.
* D1-5: no list of the questions named the older-disc question.
* D1-7: combine_shares.py's header sent the reader to "Password:" with
  no word about P at the share-card question.
* D1-8: quoted script output left out lines the scripts print.
* D1-9, D6-2, D6-3: the data-disc layouts lacked the files #1016 put on
  every data disc.
* Critic gap 1: SHARE_FORMAT.md, now on every data disc too, was
  written for the META disc only.
* Critic gap 4: owner text (contact, description, set names) was not
  wrapped on the META disc's START_HERE.txt, CONFIG_SUMMARY.txt and the
  estate card; the estate card had five share-holder lines whatever the
  number of share cards; the META disc's START_HERE box was one column
  short.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path

from lcsas.cli.main import _CARD_WIDTH, _estate_card_text
from lcsas.config.settings import LCSASConfig, RepositoryConfig
from lcsas.meta.builder import MetaVolumeBuilder
from lcsas.staging.metadata import START_HERE_WIDTH, HolographicInjector

REPO_ROOT = Path(__file__).resolve().parents[2]
RECOVERY_DOCS = REPO_ROOT / "recovery" / "docs"
RESTORE_SH = (REPO_ROOT / "recovery" / "scripts" / "restore.sh").read_text(
    encoding="utf-8")
RESTORE_BAT = (REPO_ROOT / "recovery" / "scripts" / "restore.bat").read_text(
    encoding="utf-8")
COMBINER = REPO_ROOT / "src" / "lcsas" / "meta" / "combine_shares.py"
SHARE_FORMAT = REPO_ROOT / "docs" / "SHARE_FORMAT.md"
GUIDE = REPO_ROOT / "docs" / "RECOVERY_GUIDE.md"

#: The closing line of a restore, in both scripts.
FINISHED = "The restore is finished.  You may take the disc out of the drive."

#: Invented owner text of a production shape: long, several lines.
CONTACT = ("A family friend who works in IT; their number is in the "
           "address book under Archive help")
DESCRIPTION = ("Family photographs and home videos from 1998 on,\n"
               "scanned letters and papers, the household accounts, and "
               "the music\ncollection.  The oldest material is in the "
               "documents set.")
HINT = ("The password card for each set is in the sealed envelope in the "
        "fire safe, top shelf, behind the deeds and the insurance papers.\n"
        "The share cards are with the people named on the estate card.")


def _flat(text: str) -> str:
    return " ".join(text.split())


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _prod_config(base: Path) -> LCSASConfig:
    """Five backup sets, two split with different K/N, long names and
    long owner text: the shape of a real archive, every name invented."""
    def repo(name: str, **kw: object) -> RepositoryConfig:
        return RepositoryConfig(
            name=name, mirror_path=base / "mirror" / name,
            password_file=Path(f"/keys/{name}.pw"), **kw)  # type: ignore[arg-type]

    return LCSASConfig(  # type: ignore[arg-type]
        mirror_base_path=base / "mirror", staging_path=base / "staging",
        db_path=base / "db.db",
        archive_owner="Example Person (the family archivist, born 1961)",
        archive_description=DESCRIPTION, key_storage_hints=HINT,
        technical_contact=CONTACT,
        repositories={
            "documents-and-correspondence": repo("documents-and-correspondence"),
            "family-photographs": repo("family-photographs", key_split=True,
                                       key_threshold=2, key_shares=3),
            "home-videos-1998-on": repo("home-videos-1998-on", key_split=True,
                                        key_threshold=3, key_shares=5),
            "music-library": repo("music-library"),
            "household-accounts": repo("household-accounts"),
        })


def _meta_pages(tmp_path: Path, config: LCSASConfig) -> dict[str, str]:
    out = tmp_path / "meta"
    out.mkdir()
    builder = MetaVolumeBuilder(out, config=config)
    builder._bundle_docs()
    builder._bundle_keyshare_combiner()
    builder._bundle_recovery_toolchain_artifacts()
    builder._write_restore_script()
    builder._write_start_here()  # also CONFIG_SUMMARY.txt, PASSWORD_INFO.txt
    return {p.name: _read(p) for p in out.iterdir() if p.suffix in (".txt", ".md")}


def _data_pages(tmp_path: Path, config: LCSASConfig) -> dict[str, str]:
    root = tmp_path / "data"
    root.mkdir()
    injector = HolographicInjector(root)
    injector.write_start_here(config)
    injector.write_key_info(config)
    injector.write_config_summary(config)
    injector.write_restore_instructions()
    return {p.name: _read(p) for p in root.iterdir()}


def _section(text: str, heading: str) -> str:
    """The text from the line *heading* to the next line at the margin
    that is not a rule."""
    lines = text.splitlines()
    start = lines.index(heading)
    body = [heading]
    for line in lines[start + 1:]:
        if line and not line[0].isspace() and not set(line) <= set("-="):
            break
        body.append(line)
    return "\n".join(body)


# ── D1-2, D1-5, D1-9, D6-3: RECOVERY_GUIDE.md ───────────────────────


def test_recovery_guide_short_version_gives_the_questions_in_order() -> None:
    text = _read(GUIDE)
    short = _flat(text[text.index("## The short version"):
                       text.index("## Troubleshooting")])
    assert "tells you which data disc to insert" not in short
    assert "which repository" not in short
    order = ["NEWEST data disc", "the backup set", "the folder to restore into",
             "the password", "each further data disc"]
    at = [short.index(words) for words in order]
    assert at == sorted(at), short
    assert "A WRONG OR MIXED-UP DISC" in short


def test_recovery_guide_says_backup_set_where_the_heir_chooses_one() -> None:
    text = _read(GUIDE)
    trouble = text[text.index('### "wrong password"'):
                   text.index('### "missing pack"')]
    assert not re.search(r"repositor(?:y|ies)", trouble), trouble
    # The one start command, without a folder flag (#1001).
    assert "sh /mnt/restore.sh --restore-folder" not in text


def test_recovery_guide_disc_layout_lists_the_share_combiner_files() -> None:
    text = _read(GUIDE)
    tree = text[text.index("Every LCSAS data disc contains:"):
                text.index("The **META disc** holds no catalog.")]
    for name in ("RESTORE_INSTRUCTIONS.txt", "combine_shares.py", "keyshare/",
                 "SHARE_FORMAT.md"):
        assert re.search(rf"── {re.escape(name)}\s", tree), name
    note = _flat(text[text.index("> **Password split into share cards?**"):
                      text.index("## Which walkthrough")])
    assert "python3 combine_shares.py" in note
    assert "on any data disc" in note


def test_restore_disc_only_lists_the_share_combiner_files() -> None:
    text = _read(REPO_ROOT / "docs" / "workflows" / "restore-disc-only.md")
    rows = [ln for ln in text.splitlines() if ln.startswith("| `combine_shares.py`")]
    assert len(rows) == 1, rows
    for name in ("`keyshare/`", "`SHARE_FORMAT.md`", "write_share_combiner()"):
        assert name in rows[0], name


def test_restore_txt_ends_at_the_closing_line() -> None:
    text = _read(RECOVERY_DOCS / "RESTORE.txt")
    assert FINISHED in text
    asks = text[text.index("\nWHAT restore.sh ASKS\n"):
                text.index("\nCASCADE DETAILS\n")]
    at = asks.index("A run that ends after a complete restore says so last of all:")
    assert FINISHED in asks[at:]


def test_one_linux_walkthrough() -> None:
    """#1224 (owner-docs-10): guides/recovery-runbook.md told the steps of
    RESTORE.txt a second time and had drifted from it."""
    assert not (REPO_ROOT / "docs" / "guides" / "recovery-runbook.md").exists()
    [linux] = [ln for ln in _read(GUIDE).splitlines()
               if ln.startswith("| Linux (any distro) |")]
    assert "(../recovery/docs/RESTORE.txt)" in linux


def test_troubleshooting_checks_the_restored_files(tmp_path: Path) -> None:
    """#1224 (owner-docs-10): the runbook's "Check the restore" step.  Its
    commands are run as printed, on a list made in the original folder."""
    text = _read(REPO_ROOT / "docs" / "TROUBLESHOOTING.md")
    section = text.split("## Are the restored files right?\n", 1)[1]
    section = section.split("\n---\n", 1)[0]
    count, compare = re.findall(r"```sh\n(.*?)```", section, re.S)

    folder = tmp_path / "restored" / "var" / "lib" / "foo"
    folder.mkdir(parents=True)
    (folder / "a.txt").write_text("a")
    (folder / "b.txt").write_text("b")
    sums = tmp_path / "manifest.sha256"
    sums.write_text("".join(
        f"{hashlib.sha256(name.encode()).hexdigest()}  ./{name}.txt\n"
        for name in ("a", "b")))
    compare = compare.replace("/path/to/manifest.sha256", f"'{sums}'")

    def sh(script: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sh", "-c", script], capture_output=True, text=True, timeout=30,
            env={**os.environ, "HOME": str(tmp_path), "LC_ALL": "C"})

    assert sh(count).stdout.strip() == "2"
    good = sh(compare)
    assert good.returncode == 0, good.stderr
    assert good.stdout.splitlines() == ["./a.txt: OK", "./b.txt: OK"]
    (folder / "b.txt").write_text("damaged")
    assert sh(compare).returncode != 0


def test_recovery_guide_names_every_tier_before_the_python_reader() -> None:
    text = _read(GUIDE)
    wont_run = text[text.index("### The bundled binary won't run"):
                    text.index("### Tier 3 (the Python reader)")]
    at = [wont_run.index(w) for w in ("tier 2)", "tier 2b)", "tier 3,")]
    assert at == sorted(at)


# ── D6-2: FORMAT.txt ────────────────────────────────────────────────


def test_format_txt_lists_the_share_combiner_files() -> None:
    text = _read(RECOVERY_DOCS / "FORMAT.txt")
    layout = text[text.index("VOLUME LAYOUT (LCSAS data disc)"):]
    layout = layout[:layout.index("/lcsas_src/")]
    for name in ("/combine_shares.py", "/keyshare/", "/SHARE_FORMAT.md"):
        assert re.search(rf"^  {re.escape(name)}\s", layout, re.MULTILINE), name


# ── D1-3, D1-5: where a restore ends, and the older-disc question ───


def test_meta_start_here_ends_with_the_closing_line(tmp_path: Path) -> None:
    text = _meta_pages(tmp_path, _prod_config(tmp_path))["START_HERE.txt"]
    asks = _flat(_section(text, "WHAT THE RESTORE WILL ASK YOU"))
    # rc13 final review: the words both scripts print (restore.bat run
    # from the disc itself ends its line otherwise).
    assert '"The restore is finished."' in asks, asks
    assert "Whether to restore another backup set" in asks
    # The older-disc question, by its section, not by its prompt.
    assert "A WRONG OR MIXED-UP DISC" in asks
    assert "RESTORE_WINDOWS.txt" in asks


def test_the_closing_line_is_what_both_scripts_print() -> None:
    assert f"printf '\\n{FINISHED}\\n'" in RESTORE_SH
    assert f"echo {FINISHED}\n" in RESTORE_BAT


def test_restore_instructions_end_with_the_closing_line(tmp_path: Path) -> None:
    text = _data_pages(tmp_path, _prod_config(tmp_path))["RESTORE_INSTRUCTIONS.txt"]
    meta = _flat(text[text.index("HOW TO RESTORE (with the META disc)"):
                      text.index("HOW TO RESTORE (pure Python")])
    assert 'It is done when it says "The restore is finished."' in meta
    assert "[lcsas-restore] restore complete" not in meta
    assert "A WRONG OR MIXED-UP DISC" in meta


def test_the_older_disc_question_is_where_the_pointers_say() -> None:
    """The pointers name sections; the question's keys are explained in
    them (the other rc13 worker owns that text, so check, after every
    rebase, that it has not moved)."""
    text = _read(RECOVERY_DOCS / "RESTORE.txt")
    lines = text.splitlines()
    at = lines.index("A WRONG OR MIXED-UP DISC")
    rest = "\n".join(lines[at:])
    rest = rest[:re.search(r"\n[A-Z][A-Z0-9 ,'()/-]+\n", rest[30:]).start() + 30]
    assert "O then ENTER" in rest, rest
    win = _read(RECOVERY_DOCS / "RESTORE_WINDOWS.txt")
    section = win[win.index("\nMORE THAN ONE BACKUP SET\n"):]
    section = section[:section.index("\nRESTORE FOLDER NOTES\n")]
    assert "O then ENTER" in section
    # At its end: the last thing in the section is that question.
    assert section.rstrip("─\n ").endswith('See RESTORE.txt, "A WRONG OR MIXED-UP DISC".')


def test_restore_txt_question_1_points_at_the_older_disc_question() -> None:
    text = _read(RECOVERY_DOCS / "RESTORE.txt")
    q1 = _flat(text[text.index("  1. Your NEWEST data disc."):
                    text.index("  2. The backup set, when")])
    assert "may be an older one" in q1
    assert '"A WRONG OR MIXED-UP DISC"' in q1


def test_restore_windows_names_the_older_disc_question() -> None:
    text = _read(RECOVERY_DOCS / "RESTORE_WINDOWS.txt")
    quick = _flat(text[text.index("QUICK START (90 SECONDS)"):
                       text.index("WHY 1709?")])
    assert "may be an older one" in quick
    newest = _flat(text[text.index("THE NEWEST DATA DISC FIRST\n"):
                        text.index("SWAPPING DISCS\n")])
    assert "may be an older one" in newest
    assert '"MORE THAN ONE BACKUP SET"' in newest


# ── D1-8: quoted script output is what the scripts print ────────────


def test_restore_txt_quotes_the_whole_share_prompt() -> None:
    text = _read(RECOVERY_DOCS / "RESTORE.txt")
    quote = text[text.index("    The password for photos is split into 3 share cards;"):]
    quote = quote[:quote.index("\n\n")].splitlines()
    assert [ln.strip() for ln in quote[2:5]] == [
        "Type the words of each card on one line; they show as you type.",
        "If you have already rebuilt the password, type P then ENTER instead",
        "of a card, then type the password.",
    ], quote
    for line in quote[2:5]:
        assert f"printf '{line.strip()}\\n'" in RESTORE_SH


def test_restore_windows_quotes_the_whole_share_prompt_and_stop_text() -> None:
    text = _read(RECOVERY_DOCS / "RESTORE_WINDOWS.txt")
    share = text[text.index("     The password for Holiday photos is split"):]
    share = [ln.strip() for ln in share[:share.index("Words of the card:")].splitlines()]
    for line in ("If you have already rebuilt the password, type P then ENTER instead",
                 "of a card, then type the password."):
        assert line in share, share
        assert f"echo {line}\n" in RESTORE_BAT
    stop = text[text.index("     The restore stopped before it finished (code 75)."):]
    stop = [ln.strip() for ln in stop[:stop.index("\nThe files restored so far")].splitlines()]
    for line in ("You stopped it at the disc box.",
                 "The META disc is not needed for that.  It skips the files that",
                 "are already there and goes on from where it stopped."):
        assert line in stop, stop
        assert f"echo  {line}" in RESTORE_BAT


# ── D1-7, D6-1: combine_shares.py ───────────────────────────────────


def test_combine_shares_header_names_p_at_the_share_card_question() -> None:
    head = _flat(_read(COMBINER).split('"""', 1)[0])
    assert ('(restore.sh -> "Password:")' not in head)
    assert "type P then ENTER" in head


# ── Critic gap 1: SHARE_FORMAT.md is true on both discs ─────────────


def test_share_format_is_true_on_a_data_disc_and_on_the_meta_disc() -> None:
    text = _read(SHARE_FORMAT)
    flat = _flat(text)
    for meta_only in (
        "it is bundled on every meta disc",
        "inside the bundled `lcsas.keyshare` python package on the meta disc",
        "run the combiner bundled on the meta disc:",
        "this repo's vendored implementation (`src/lcsas/keyshare/slip39.py`)",
        "checked into this repo at",
    ):
        assert meta_only not in flat, meta_only
    # Where each named file is, on which disc.
    for words in (
        "`keyshare/` folder beside `combine_shares.py`",
        "`lcsas-shares` is on the META disc only",
        "`keyshare/wordlist.txt`",
        "`keyshare/slip39.py`",
        "Python 3.10 or newer",
    ):
        assert words in flat, words
    # The companion specs are on the META disc.
    assert "`DVDISASTER_RS03_FORMAT.md` (in `source/docs/` on the META disc)" in flat


def test_password_info_points_at_the_format_page_on_either_disc(tmp_path: Path) -> None:
    config = _prod_config(tmp_path)
    # #1032 Q7a: the META disc's PASSWORD_INFO.txt has no share-card
    # section; it points at the data disc's, which has this line.
    assert "SHARE_FORMAT.md" not in _meta_pages(tmp_path, config)["PASSWORD_INFO.txt"]
    for pages in (_data_pages(tmp_path, config),):
        flat = _flat(pages["PASSWORD_INFO.txt"])
        assert "programmer: docs/SHARE_FORMAT.md on the META disc" not in flat
        assert ("How the share cards work, for a programmer: SHARE_FORMAT.md "
                "at the top of every data disc, and source/docs/SHARE_FORMAT.md "
                "on the META disc.") in flat


# ── Critic gap 4: a production-shaped archive fits the page ─────────


def test_meta_start_here_wraps_the_owners_text(tmp_path: Path) -> None:
    text = _meta_pages(tmp_path, _prod_config(tmp_path))["START_HERE.txt"]
    lines = text.splitlines()
    wide = [ln for ln in lines if len(ln) > START_HERE_WIDTH]
    assert not wide, wide
    # The box is as wide as its frame.
    assert len({len(ln) for ln in lines[:3]}) == 1, lines[:3]
    whose = _section(text, "WHOSE FILES ARE THESE?").splitlines()
    assert all(not ln or ln.startswith("  ") for ln in whose[1:]), whose
    flat = _flat(text)
    assert _flat(CONTACT) in flat and _flat(DESCRIPTION) in flat


def test_data_disc_pages_wrap_the_owners_text(tmp_path: Path) -> None:
    pages = _data_pages(tmp_path, _prod_config(tmp_path))
    for name in ("START_HERE.txt", "PASSWORD_INFO.txt", "CONFIG_SUMMARY.txt"):
        lines = pages[name].splitlines()
        wide = [ln for ln in lines if len(ln) > START_HERE_WIDTH]
        assert not wide, (name, wide)
    summary = _flat(pages["CONFIG_SUMMARY.txt"])
    assert f"Technical contact: {_flat(CONTACT)}" in summary
    assert _flat(HINT) in _flat(pages["PASSWORD_INFO.txt"])


def test_meta_config_summary_wraps_the_owners_text(tmp_path: Path) -> None:
    pages = _meta_pages(tmp_path, _prod_config(tmp_path))
    lines = pages["CONFIG_SUMMARY.txt"].splitlines()
    assert max(len(ln) for ln in lines) <= START_HERE_WIDTH


def test_estate_card_fits_with_long_text_and_several_splits() -> None:
    text = _estate_card_text(
        owner="Example Person (the family archivist, born 1961)",
        description=DESCRIPTION, technical_contact=CONTACT,
        repositories=["documents-and-correspondence", "family-photographs",
                      "home-videos-1998-on", "household-accounts",
                      "music-library"],
        key_storage_hints=HINT, key_split=False, key_threshold=2, key_shares=5,
        label_prefix="LCSAS", disc_count=40, card_date="2026-11-30",
        split_repos={"family-photographs": (2, 3), "home-videos-1998-on": (3, 5)},
        unsplit_repos=("documents-and-correspondence", "household-accounts",
                       "music-library"))
    lines = text.splitlines()
    wide = [ln for ln in lines if len(ln) > _CARD_WIDTH]
    assert not wide, wide
    assert f"Technical contact: {_flat(CONTACT)}" in _flat(text)
    # One share-holder line for each of the 3 + 5 share cards.
    holders = re.findall(r"\b(\d+)\. _{10,}", text)
    assert holders == [str(i) for i in range(1, 9)], holders


def test_estate_card_holder_lines_follow_an_archive_wide_split() -> None:
    text = _estate_card_text(
        owner="A. N. Owner", description="Papers", technical_contact="",
        repositories=["documents"], key_storage_hints="", key_split=True,
        key_threshold=3, key_shares=7, label_prefix="LCSAS", disc_count=2,
        card_date="2026-11-30")
    holders = re.findall(r"\b(\d+)\. _{10,}", text)
    assert holders == [str(i) for i in range(1, 8)], holders
