"""#1001 (rc13): the cards and the on-disc pages agree on where the heir
starts, with which command, and what the restore will ask.

At rc12 the estate card sent the heir to "START_HERE.txt on any disc"
for a walkthrough no START_HERE.txt had; the pages showed three start
commands; a data disc's START_HERE.txt opened with 65 lines of
share-combiner commands before "WHAT TO DO NEXT"; the META disc's said
"a newer restore.sh asks for the share cards itself" on the disc that
carries that script; and the pages said "repository" where the cards
say "backup set".

The pages are rendered here the way the builders render them: a data
disc's by ``HolographicInjector``, the META disc's by the partial build
``tests/unit/test_meta_builder.py`` uses (no tool bundling).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from lcsas.cli.main import _estate_card_text
from lcsas.config.settings import LCSASConfig, RepositoryConfig
from lcsas.meta.builder import MetaVolumeBuilder
from lcsas.staging.metadata import START_HERE_WIDTH, HolographicInjector

REPO_ROOT = Path(__file__).resolve().parents[2]
RECOVERY_DOCS = REPO_ROOT / "recovery" / "docs"
RESTORE_SH = REPO_ROOT / "recovery" / "scripts" / "restore.sh"

#: The one Linux start command: the estate card's.
LINUX_START = "sh /media/$USER/LCSAS_META/restore.sh"
#: A command that rebuilds a split password.
COMBINER = re.compile(r"lcsas-shares|combine_shares\.py <|python3 ")
#: The one a data disc gives: its own combine_shares.py (item 6).
DISC_COMBINER = "python3 <disc>/combine_shares.py <card1> <card2>"


def _config(base: Path, kind: str) -> LCSASConfig:
    """A config of one *kind*: ``uniform`` (every set split alike),
    ``mixed`` (photos split, documents not), ``plain`` (no split),
    ``same-file`` (two sets, one password file), ``unnamed`` (two sets,
    one with no password file) or ``empty`` (no sets)."""
    def repo(name: str, pw: str | None = "", **kw: object) -> RepositoryConfig:
        return RepositoryConfig(
            name=name, mirror_path=base / "mirror" / name,
            password_file=None if pw is None else Path(f"/keys/{pw or name}.pw"),
            **kw)  # type: ignore[arg-type]

    common: dict[str, object] = dict(
        mirror_base_path=base / "mirror", staging_path=base / "staging",
        db_path=base / "db.db", archive_owner="A. N. Owner",
        archive_description="Family papers and photographs",
        key_storage_hints="In the envelope in the fire safe.",
        technical_contact="A family friend who works in IT",
    )
    if kind == "uniform":
        return LCSASConfig(**common, key_split=True, key_threshold=2,  # type: ignore[arg-type]
                           key_shares=5,
                           repositories={"documents": repo("documents")})
    if kind == "mixed":
        return LCSASConfig(**common, repositories={  # type: ignore[arg-type]
            "documents": repo("documents"),
            "photos": repo("photos", key_split=True, key_threshold=2,
                           key_shares=3)})
    if kind == "plain":
        return LCSASConfig(**common, repositories={  # type: ignore[arg-type]
            "documents": repo("documents"), "photos": repo("photos")})
    if kind == "same-file":
        return LCSASConfig(**common, repositories={  # type: ignore[arg-type]
            "documents": repo("documents", "all"), "photos": repo("photos", "all")})
    if kind == "unnamed":
        return LCSASConfig(**common, repositories={  # type: ignore[arg-type]
            "documents": repo("documents"), "photos": repo("photos", None)})
    assert kind == "empty"
    return LCSASConfig(**common)  # type: ignore[arg-type]


KINDS = ("uniform", "mixed", "plain", "same-file", "unnamed", "empty")
SPLIT_KINDS = ("uniform", "mixed")


#: The rendered pages, by disc and kind: rendered once per run.
_PAGES: dict[tuple[str, str], dict[str, str]] = {}


def _data_disc(tmp_path: Path, kind: str) -> dict[str, str]:
    """The pages of a data disc of a *kind* archive, by file name."""
    if ("data", kind) in _PAGES:
        return _PAGES["data", kind]
    root = tmp_path / f"data-{kind}"
    root.mkdir()
    config = _config(tmp_path, kind)
    injector = HolographicInjector(root)
    injector.write_start_here(config)
    injector.write_key_info(config)
    injector.write_config_summary(config)
    injector.write_restore_instructions()
    _PAGES["data", kind] = {
        p.name: p.read_text(encoding="utf-8") for p in root.iterdir()}
    return _PAGES["data", kind]


def _meta_disc(tmp_path: Path, kind: str) -> dict[str, str]:
    """The pages of a META disc built for a *kind* archive: the steps of
    ``MetaVolumeBuilder.build`` that write them, without the tools."""
    if ("meta", kind) in _PAGES:
        return _PAGES["meta", kind]
    out = tmp_path / f"meta-{kind}"
    out.mkdir()
    builder = MetaVolumeBuilder(out, config=_config(tmp_path, kind))
    builder._bundle_docs()
    builder._bundle_keyshare_combiner()
    builder._bundle_recovery_toolchain_artifacts()
    builder._write_restore_script()
    builder._write_start_here()
    _PAGES["meta", kind] = {
        p.name: p.read_text(encoding="utf-8")
        for p in out.iterdir() if p.suffix in (".txt", ".md")}
    return _PAGES["meta", kind]


def _estate_card() -> str:
    return _estate_card_text(
        owner="A. N. Owner", description="Family papers and photographs",
        technical_contact="A family friend", repositories=["documents", "photos"],
        key_storage_hints="In the fire safe", key_split=False, key_threshold=2,
        key_shares=5, label_prefix="LCSAS", disc_count=4,
        card_date="2026-11-28", split_repos={"photos": (2, 3)},
        unsplit_repos=("documents",))


def linux_start_command(text: str) -> str:
    """The first restore.sh command a page gives for Linux: the first
    line starting ``sh `` and naming restore.sh, at or after the first
    line that says Linux."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if "Linux" in line:
            for later in lines[i:]:
                cmd = later.strip().strip("`")
                if cmd.startswith("sh ") and "restore.sh" in cmd:
                    return cmd
    raise AssertionError("no Linux restore.sh command found in:\n" + text)


def _section(text: str, heading: str) -> list[str]:
    """The lines of the section under *heading* (a line at the margin),
    up to the next line at the margin that is not a rule."""
    lines = text.splitlines()
    start = lines.index(heading)
    body: list[str] = []
    for line in lines[start + 1:]:
        if line and not line[0].isspace() and not set(line) <= set("-="):
            break
        body.append(line)
    while body and not body[-1].strip():
        body.pop()
    return [heading, *body]


# ── One start command ───────────────────────────────────────────────


def test_one_linux_start_command_on_the_card_and_every_page(tmp_path: Path) -> None:
    meta = _meta_disc(tmp_path, "mixed")
    data = _data_disc(tmp_path, "mixed")
    found = {
        "estate card": linux_start_command(_estate_card()),
        "META START_HERE.txt": linux_start_command(meta["START_HERE.txt"]),
        "data disc RESTORE_INSTRUCTIONS.txt":
            linux_start_command(data["RESTORE_INSTRUCTIONS.txt"]),
    }
    assert set(found.values()) == {LINUX_START}, found


@pytest.mark.parametrize("kind", KINDS)
def test_no_page_starts_the_restore_with_a_folder_flag(tmp_path: Path, kind: str) -> None:
    """The script asks for the folder; only the by-hand password step
    of PASSWORD_INFO.txt gives restore.sh a flag (--password-file)."""
    pages = {f"META {n}": t for n, t in _meta_disc(tmp_path, kind).items()}
    pages.update({f"data {n}": t for n, t in _data_disc(tmp_path, kind).items()})
    bad = [f"{name}: {line.strip()}" for name, text in pages.items()
           for line in text.splitlines()
           if re.search(r"restore\.sh\b.*--(?:restore-folder|snapshot)\b", line)]
    assert not bad, "\n".join(bad)
    macos = "sh /Volumes/LCSAS_META/restore.sh"
    assert macos in [ln.strip() for ln in pages["META START_HERE.txt"].splitlines()]
    assert macos in [ln.strip() for ln in _estate_card().splitlines()]


def test_the_mount_fallback_stays_with_the_bare_command(tmp_path: Path) -> None:
    for name, text in (
        ("RESTORE_INSTRUCTIONS.txt",
         _data_disc(tmp_path, "plain")["RESTORE_INSTRUCTIONS.txt"]),
    ):
        cmds = [ln.strip() for ln in text.splitlines()]
        assert "sudo mount /dev/sr0 /mnt" in cmds, name
        assert cmds[cmds.index("sudo mount /dev/sr0 /mnt") + 1] == "sh /mnt/restore.sh", name
        # The folder question is named, now that no flag answers it.
        flat = " ".join(text.split())
        assert "the folder to restore into" in flat, name


# ── META disc START_HERE.txt ────────────────────────────────────────


@pytest.mark.parametrize("kind", KINDS)
def test_meta_start_here_says_what_the_restore_will_ask(tmp_path: Path, kind: str) -> None:
    text = _meta_disc(tmp_path, kind)["START_HERE.txt"]
    section = _section(text, "WHAT THE RESTORE WILL ASK YOU")
    # 19 since the pre-tag review of #1010 added the older-disc pointer,
    # the another-set question and the closing line (was 14); 23 since
    # #1313 added the three lines for discs kept at two locations.
    assert len(section) <= 23, section
    assert max(len(line) for line in section) <= 66
    flat = " ".join(" ".join(section).split())
    for words in (
        "NEWEST data disc",
        "Which backup set",
        "The folder to restore into",
        "The password, or the share cards",
        "nothing shows on the screen while you type a password",
        "Each further data disc, by its label",
        "type S and ENTER",
        '"Restore complete"',
        "the number of files restored and the folder",
    ):
        assert words in flat, f"{words!r} not in: {flat}"
    # After the sections for each system, before the next section.
    assert (text.index(">>> No working computer at all <<<")
            < text.index("WHAT THE RESTORE WILL ASK YOU")
            < text.index("IF THE COMPUTER REFUSES TO RUN IT"))


#: #1032 Q7a: where both META pages send the reader for the backup sets.
NEWEST_DATA_DISC = ("Use the highest-numbered data disc you have: it knows "
                    "every backup set.")


@pytest.mark.parametrize("kind", KINDS)
def test_meta_pages_point_at_the_newest_data_disc(
        tmp_path: Path, kind: str) -> None:
    """#1032 Q7a: the META disc's START_HERE.txt and PASSWORD_INFO.txt
    name no backup set and no split, so a set added later never makes
    them out of date.  They point at the highest-numbered data disc's
    two pages, which have the sets, the splits and the by-hand steps."""
    meta = _meta_disc(tmp_path, kind)
    data = _data_disc(tmp_path, kind)
    for name in ("START_HERE.txt", "PASSWORD_INFO.txt"):
        text = meta[name]
        flat = " ".join(text.split())
        assert NEWEST_DATA_DISC in flat, (name, text)
        assert f"{name} at the top of that disc" in flat, (name, text)
        for gone in ("photos", "documents", "SPLIT PASSWORD", "share cards:",
                     "STEP 1", "A newer restore.sh"):
            assert gone not in text, (name, gone)
        assert not COMBINER.search(text), (name, COMBINER.search(text))
        assert max(len(ln) for ln in text.splitlines()) <= START_HERE_WIDTH
    # What the META pages leave out is on the data disc.
    if kind in SPLIT_KINDS:
        if kind == "mixed":
            assert "photos : any 2 of 3 share cards" in data["START_HERE.txt"]
        else:
            assert "You need ANY 2 of them." in data["START_HERE.txt"]
        info = data["PASSWORD_INFO.txt"]
        assert "/media/$USER/LCSAS_META/recovery/bin/<machine>/lcsas-shares" in info
        assert "/media/$USER/LCSAS_META/combine_shares.py <card1> <card2>" in info
        assert "recovery/bin/<platform>/python/bin/python3" in info


def test_meta_start_here_quotes_what_restore_sh_prints(tmp_path: Path) -> None:
    """A copy whose programs may not run: restore.sh says "the recovery
    programs are on this disc, but this computer will not run them"
    (run on 2026-11-28; RESTORE.txt quotes the same).  "lacks all
    recovery binaries" is what it says when the files are missing."""
    flat = " ".join(_meta_disc(tmp_path, "plain")["START_HERE.txt"].split())
    quote = ("the recovery programs are on this disc, but this computer "
             "will not run them")
    assert f'"{quote}"' in flat
    assert "lacks all recovery binaries" not in flat
    sh = RESTORE_SH.read_text(encoding="utf-8")
    assert "the recovery programs are on this disc, but this computer\\n" in sh
    assert "will not run them from %s" in sh
    assert quote in " ".join(
        (RECOVERY_DOCS / "RESTORE.txt").read_text(encoding="utf-8").split())


# ── A data disc's START_HERE.txt ────────────────────────────────────


@pytest.mark.parametrize("kind", KINDS)
def test_data_disc_start_here_says_what_to_do_next_first(tmp_path: Path, kind: str) -> None:
    text = _data_disc(tmp_path, kind)["START_HERE.txt"]
    lines = text.splitlines()
    headings = [ln for ln in lines
                if ln and not ln[0].isspace() and re.fullmatch(r"[A-Z][A-Z0-9 ?'’]+", ln)]
    assert headings[:2] == ["WHAT ARE THESE DISCS?", "WHAT TO DO NEXT"], headings
    next_at = text.index("WHAT TO DO NEXT")
    m = COMBINER.search(text)
    assert m is None or m.start() > next_at
    assert "lcsas-shares" not in text
    share = text.find("SHARE CARDS")
    assert share == -1 or share > next_at
    assert max(len(line) for line in lines) <= START_HERE_WIDTH
    assert 'Look for a disc labeled "META"' in text
    assert "RESTORE_INSTRUCTIONS.txt on this disc" in " ".join(text.split())


@pytest.mark.parametrize("kind", SPLIT_KINDS)
def test_data_disc_says_how_to_rebuild_a_split_password_without_the_meta_disc(
        tmp_path: Path, kind: str) -> None:
    """#1001 item 6 (owner decision 2026-11-29): every data disc carries
    combine_shares.py and SHARE_FORMAT.md, and its pages say how to
    rebuild a split password with them when there is no META disc."""
    pages = _data_disc(tmp_path, kind)
    start = pages["START_HERE.txt"]
    assert "STEP 1" not in start and "A newer restore.sh" not in start
    assert "lcsas-shares" not in start
    lines = [line.strip() for line in start.splitlines()]
    assert DISC_COMBINER in lines
    flat = " ".join(start.split())
    assert ("asks for the share cards itself. Only if it asks for a password "
            "instead, rebuild the password by hand: PASSWORD_INFO.txt on this "
            "disc has the steps.") in flat
    assert "With share cards and no META disc" in flat
    assert "needs only Python 3 (3.10 or newer)" in flat
    assert ("as the password file in the manual steps of "
            "RESTORE_INSTRUCTIONS.txt") in flat
    assert "SHARE_FORMAT.md on this disc" in flat
    assert "docs/SHARE_FORMAT.md" not in start
    # What to do next still comes first.
    assert start.index("WHAT TO DO NEXT") < start.index(DISC_COMBINER)
    # The superseded smaller option: no SLIP-0039 recipe on the page.
    assert "SLIP-0039" not in start and "not on this one" not in start


@pytest.mark.parametrize("kind", [k for k in KINDS if k not in SPLIT_KINDS])
def test_data_disc_start_here_without_a_split_names_no_combiner(
        tmp_path: Path, kind: str) -> None:
    start = _data_disc(tmp_path, kind)["START_HERE.txt"]
    assert "combine_shares" not in start
    assert "SHARE CARDS" not in start and "share card" not in start.lower()


def test_restore_instructions_have_the_split_set_route(tmp_path: Path) -> None:
    """RESTORE_INSTRUCTIONS.txt is the same on every disc: the route is
    conditional in its words ("Only if the password is split").  The
    combiner step comes before the restore step and uses the path of
    the other manual steps."""
    text = _data_disc(tmp_path, "plain")["RESTORE_INSTRUCTIONS.txt"]
    manual = text.split("HOW TO RESTORE (manual)", 1)[1].split("\nDISC CONTENTS", 1)[0]
    combine = ("       python3 DISC/combine_shares.py ~/card1.txt ~/card2.txt "
               "> ~/password.txt")
    assert combine in manual.splitlines()
    assert manual.index(combine) < manual.index("       rustic restore latest ")
    assert "--password-file ~/password.txt" in manual
    flat = " ".join(manual.split())
    assert "Only if the password is split into share cards" in flat
    assert "needs only Python 3 (3.10 or newer)" in flat
    assert "SHARE_FORMAT.md on this disc" in flat
    contents = text.split("\nDISC CONTENTS", 1)[1]
    for name in ("combine_shares.py", "keyshare/", "SHARE_FORMAT.md"):
        assert re.search(rf"^  {re.escape(name)}\s", contents, re.MULTILINE), name
    assert "SLIP-0039" not in text.split("HOW TO RESTORE (with the META disc)")[0]


def test_restore_instructions_say_where_a_retired_set_is(tmp_path: Path) -> None:
    """#1174 review: a set retired before the newest data disc was made
    is not in that disc's metadata/, so the newest-disc steps would not
    list it.  Both routes point at metadata/RETIRED_SETS.txt, in the
    field order that file has, and at its label as the disc to start
    from, or, without that disc, at the highest-numbered one the estate
    card lists for the set."""
    from lcsas.staging.metadata import render_retired_sets_file

    text = _data_disc(tmp_path, "plain")["RESTORE_INSTRUCTIONS.txt"]
    fields = "id|label|date|name"
    assert f"#   {fields}\n" in render_retired_sets_file([])
    for heading in ("HOW TO RESTORE (pure Python", "HOW TO RESTORE (manual)"):
        section = text.split(heading, 1)[1].split("\nHOW TO RESTORE ", 1)[0]
        flat = " ".join(section.split("\nDISC CONTENTS", 1)[0].split())
        assert ("A backup set that is not listed may have been retired: "
                "then DISC/metadata/RETIRED_SETS.txt has a line for it, "
                f"{fields}, and the label is the last disc that holds its "
                "files.") in flat, heading
        assert ("Start again from step 1 with that disc as the newest "
                "data disc.") in flat, heading
        # Owner 2026-12-14 (#1229): RESTORE.txt's rule (#959) when that
        # disc is not at hand, in its words.
        assert ("If you do not have it, use the highest-numbered data disc "
                "you have that is listed for it on the estate card.") in flat, heading


def test_every_data_disc_gets_the_combiner_and_the_format_page(tmp_path: Path) -> None:
    """The files the pages name, byte-identical to their sources, and
    all the combiner imports (the keyshare package), with no bytecode."""
    import lcsas.keyshare
    import lcsas.meta.combine_shares

    root = tmp_path / "disc"
    root.mkdir()
    HolographicInjector(root).write_share_combiner()
    assert (root / "combine_shares.py").read_bytes() == Path(
        lcsas.meta.combine_shares.__file__).read_bytes()
    assert (root / "SHARE_FORMAT.md").read_bytes() == (
        REPO_ROOT / "docs" / "SHARE_FORMAT.md").read_bytes()
    package = Path(lcsas.keyshare.__file__).parent
    source = {p.name: p.read_bytes() for p in package.iterdir()
              if p.is_file() and p.suffix != ".pyc"}
    assert {"__init__.py", "slip39.py", "cards.py", "codec.py", "wordlist.py",
            "wordlist.txt"} <= set(source)
    on_disc = {p.name: p.read_bytes() for p in (root / "keyshare").iterdir()}
    assert on_disc == source
    # Nothing else: three entries at the top of the disc.
    assert sorted(p.name for p in root.iterdir()) == [
        "SHARE_FORMAT.md", "combine_shares.py", "keyshare"]


def test_the_packaged_format_page_is_the_one_in_docs() -> None:
    """``lcsas stage`` runs from an installed package, which has no
    docs/ folder: the page is kept as package data.  Keep the two the
    same:  cp docs/SHARE_FORMAT.md src/lcsas/staging/assets/"""
    packaged = REPO_ROOT / "src" / "lcsas" / "staging" / "assets" / "SHARE_FORMAT.md"
    assert packaged.read_bytes() == (REPO_ROOT / "docs" / "SHARE_FORMAT.md").read_bytes()
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"lcsas.staging" = ["assets/SHARE_FORMAT.md"]' in pyproject


def test_data_disc_start_here_keeps_the_lines_the_blind_harness_reads(
        tmp_path: Path) -> None:
    """tests/e2e/cdemu_blind_restore/setup.py checks the newest data
    disc's START_HERE.txt for these two phrases (STALENESS_LINES; it
    moved there from verify.sh, #1223), each on one line."""
    lines = _data_disc(tmp_path, "mixed")["START_HERE.txt"].splitlines()
    setup = (REPO_ROOT / "tests" / "e2e" / "cdemu_blind_restore"
             / "setup.py").read_text(encoding="utf-8")
    for phrase in ("catalog was written BEFORE this disc",
                   "the catalog on any NEWER disc"):
        assert f'    "{phrase}",' in setup, phrase
        assert any(phrase in line for line in lines), phrase


# ── "Backup set", not "repository" ──────────────────────────────────


@pytest.mark.parametrize("kind", KINDS)
def test_the_pages_say_backup_set_not_repository(tmp_path: Path, kind: str) -> None:
    pages = {f"data disc {n}": t for n, t in _data_disc(tmp_path, kind).items()
             if n != "RESTORE_INSTRUCTIONS.txt"}
    pages.update({f"META disc {n}": t for n, t in _meta_disc(tmp_path, kind).items()
                  if n in ("START_HERE.txt", "PASSWORD_INFO.txt", "CONFIG_SUMMARY.txt")})
    assert len(pages) == 6
    bad = [f"{name}: {line.strip()}" for name, text in pages.items()
           for line in text.splitlines()
           if re.search(r"repositor(?:y|ies)|repo\.key", line, re.IGNORECASE)]
    assert not bad, "\n".join(bad)


def test_password_info_names_each_relation_of_passwords(tmp_path: Path) -> None:
    """The three notes on how the sets' passwords relate, in the
    glossary's words."""
    def note(kind: str) -> str:
        return " ".join(_data_disc(tmp_path, kind)["PASSWORD_INFO.txt"].split())

    assert ("NOTE: Each backup set listed above has its own password file. "
            "You need the password of the backup set you want to restore."
            ) in note("plain")
    assert ("NOTE: Every backup set listed above uses the same password "
            "file, so its one password opens all of them.") in note("same-file")
    assert ("NOTE: You need the password of the backup set you want to "
            "restore.") in note("unnamed")
    assert "No backup sets are configured." in note("empty")


def test_config_summary_lists_backup_sets(tmp_path: Path) -> None:
    lines = _data_disc(tmp_path, "plain")["CONFIG_SUMMARY.txt"].splitlines()
    at = lines.index("BACKUP SETS")
    assert lines[at + 1] == "-----------"
    assert lines[at + 2:at + 4] == ["  documents", "  photos"]


@pytest.mark.parametrize("kind", SPLIT_KINDS)
def test_password_info_by_hand_steps(tmp_path: Path, kind: str) -> None:
    """The by-hand steps stay in the data disc's PASSWORD_INFO.txt, with
    the password saved as ~/password.txt and the one start command.
    The META disc's points at it (#1032 Q7a)."""
    assert "STEP 1" not in _meta_disc(tmp_path, kind)["PASSWORD_INFO.txt"]
    for pages in (_data_disc(tmp_path, kind),):
        text = pages["PASSWORD_INFO.txt"]
        cmds = [ln.strip() for ln in text.splitlines()]
        assert "<card1> <card2> > ~/password.txt" in cmds
        assert LINUX_START in cmds
        assert f"{LINUX_START} --password-file ~/password.txt" in " ".join(
            c.rstrip("\\").strip() for c in cmds)
        flat = " ".join(text.split())
        assert ("sudo mount /dev/sr0 /mnt and then use /mnt in place of "
                "/media/$USER/LCSAS_META") in flat
        assert "STEP 1" in text and "STEP 2" in text
        # #1010 pre-tag: the page is on both discs, at two places.
        assert ("How the share cards work, for a programmer: SHARE_FORMAT.md "
                "at the top of every data disc, and source/docs/SHARE_FORMAT.md "
                "on the META disc.") in flat
        assert max(len(ln) for ln in text.splitlines()) <= START_HERE_WIDTH


# ── RESTORE.txt and RESTORE_WINDOWS.txt ─────────────────────────────


def test_restore_txt_copy_run_where_it_is_asks_for_the_newest_disc() -> None:
    """Run on 2026-11-28 (a writable copy of a META disc, run where it
    is, on a terminal): with no data disc in, restore.sh asks for the
    newest data disc; with the newest already mounted it does not, and
    uses that disc's list.  "WHAT restore.sh ASKS" said so; "IF THE
    COMPUTER REFUSES TO RUN THE TOOLS" said the opposite."""
    text = (RECOVERY_DOCS / "RESTORE.txt").read_text(encoding="utf-8")
    flat = " ".join(text.split())
    assert "does not ask for your newest data disc" not in flat
    refuses = " ".join(text[text.index("\nIF THE COMPUTER REFUSES TO RUN THE TOOLS\n"):
                            text.index("\nWHAT restore.sh ASKS\n")].split())
    assert ("A copy run where it is asks for your newest data disc, as a run "
            "from the disc does (see question 1 below)") in refuses
    asks = " ".join(text[text.index("\nWHAT restore.sh ASKS\n"):
                         text.index("\nCASCADE DETAILS\n")].split())
    assert ("If that disc is already in and mounted when you start the copy, "
            "it does not ask") in refuses
    assert ("and so does a copy of the disc that can be written to (a USB "
            "stick, or a folder on this computer) run where it is") in asks
    # What the script does (restore.sh, "Step 0").
    sh = RESTORE_SH.read_text(encoding="utf-8")
    assert 'elif is_meta_root "$META_ROOT" && [ -w "$META_ROOT" ]; then' in sh


def test_restore_windows_txt_quick_start_comes_before_why_1709() -> None:
    text = (RECOVERY_DOCS / "RESTORE_WINDOWS.txt").read_text(encoding="utf-8")
    lines = text.splitlines()
    quick = lines.index("QUICK START (90 SECONDS)")
    why = lines.index("WHY 1709?")
    click = lines.index("A CLICK IN THE WINDOW PAUSES THE RESTORE (QuickEdit)")
    assert quick < why < click
    # The section moved whole.
    body = " ".join(" ".join(lines[why:click]).split())
    assert "Universal C Runtime (UCRT, the api-ms-win-crt-*.dll family)" in body
    assert 'For those systems, see "ON OLDER WINDOWS" below.' in body
    assert "\nON OLDER WINDOWS (XP / Vista / unpatched 7-8)\n" in text
    # What the reader needs still comes first.
    assert lines.index("You do NOT need:") < quick
    assert lines.index("You DO need:") < quick


# ── #1008: what README_RESTORE said, now in RESTORE.txt / START_HERE ──
#
# rc14 dropped README_RESTORE.md/.txt from the META disc.  Three things
# only they said were carried over (lead review of #1041); these pins
# replace the retired README_RESTORE hardening tests.


def _restore_txt() -> str:
    return (RECOVERY_DOCS / "RESTORE.txt").read_text(encoding="utf-8")


def test_restore_txt_says_how_to_swap_a_disc_mounted_by_hand() -> None:
    flat = " ".join(_restore_txt().split())
    assert ("To swap a disc that you mounted by hand, leave the restore "
            "waiting at its question and type the commands (sudo umount /mnt, "
            "sudo eject /dev/sr0, then sudo mount /dev/sr0 /mnt for the next "
            "disc) in a second terminal window.") in flat
    # No Ctrl+Z: after fg at the password question the password echoes (#966).
    assert not re.search(r"ctrl[\s+\-]?z", flat, re.IGNORECASE)


def test_restore_txt_lists_what_is_on_the_meta_disc() -> None:
    from tests.unit.test_meta_top_level import META_TOP_LEVEL, SOURCE_TOP_LEVEL

    table = _section(_restore_txt(), "WHAT'S ON THE META DISC")
    names = {ln.split()[0] for ln in table[1:]
             if ln.startswith("  ") and not ln.startswith("   ")}
    assert names == set(META_TOP_LEVEL | SOURCE_TOP_LEVEL) | {
        "recovery/scripts/restore_auto.sh"}, names
    assert "docs/" not in names
    flat = " ".join(" ".join(table).split())
    assert ("source/ The LCSAS source's project files and documentation "
            "(README.md, pyproject.toml, docs/); not needed for a restore.") in flat


def test_restore_txt_gives_the_restore_auto_command() -> None:
    text = _restore_txt()
    lines = [ln.strip() for ln in text.splitlines()]
    at = lines.index("LCSAS_PASSWORD_FILE=/full/path/to/password.txt \\")
    assert lines[at + 1] == (
        "sh /mnt/recovery/scripts/restore_auto.sh /mnt/recovery ~/restored")
    flat = " ".join(text.split())
    assert "restore_auto.sh is for scripted tests, not for an heir." in flat
    assert "run the same command again to carry on." in flat


@pytest.mark.parametrize("kind", ["plain", "mixed"])
def test_meta_start_here_says_source_is_not_needed(tmp_path: Path, kind: str) -> None:
    start = _meta_disc(tmp_path, kind)["START_HERE.txt"]
    assert ("  source/ (project files and documentation) is not needed "
            "for a restore.") in start.splitlines()
