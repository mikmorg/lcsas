"""The last heir-text fixes of rc13, from the final heir review (#1010).

Each test names the review item it pins.  The screens themselves are
proved by the journeys rows (tests/contract/journeys.py) and by
tests/recovery_hardening/test_restore_sh_journey.py.
"""

from __future__ import annotations

import re
from pathlib import Path

from tests.unit.test_heir_pages_pretag import (
    RECOVERY_DOCS,
    RESTORE_BAT,
    RESTORE_SH,
    _data_pages,
    _flat,
    _meta_pages,
    _prod_config,
    _read,
)

#: The words that say a restore is done, in both scripts' closing line.
DONE = "The restore is finished."
#: The rest of that line differs: restore.bat run from the disc itself
#: says to wait until its window has closed.
SH_REST = "You may take the disc out of the drive."
BAT_ON_DISC_REST = "Take the disc out once this window has closed."

_LOWER_META = re.compile(r"\b[Mm]eta\s+disc")


def _label_body(text: str, label: str) -> list[str]:
    lines = text.splitlines()
    start = lines.index(label)
    body = []
    for line in lines[start + 1:]:
        if line.startswith(":") and not line.startswith("::"):
            break
        body.append(line)
    return body


# ── Item 1: a mistyped share card ───────────────────────────────────


def test_restore_bat_shows_the_bad_word_without_the_share_number() -> None:
    """lcsas-shares says "share (the card you just typed): word 5 ..."
    and "... failed individual validation ...".  restore.bat showed both
    (type keyshare.txt); it now shows "The card you just typed: word 5
    ..." and leaves the jargon line out."""
    bad = _label_body(RESTORE_BAT, ":share_bad")
    code = [ln.strip() for ln in bad if not ln.strip().upper().startswith("REM")]
    assert not any(ln.startswith("type ") for ln in code), code
    assert 'set /p "KS_LINE=" <"%SH_DIR%\\keyshare.txt"' in code
    assert ('if not "!KS_LINE:~0,33!"=="share (the card you just typed): " '
            "goto :share_bad_other") in code
    assert len("share (the card you just typed): ") == 33
    # Under wine lcsas-shares ends its lines with LF alone, and set /p
    # read both: the jargon line is cut out of what it read.
    assert ('if defined KS_LINE set "KS_LINE=!KS_LINE:lcsas-shares: one or more '
            'shares failed individual validation; fix the flagged words above '
            'and retry=!"') in code
    assert "echo   The card you just typed: !KS_LINE:~33!" in RESTORE_BAT


def test_restore_sh_shows_the_bad_word_without_the_share_number() -> None:
    assert '"The card you just typed: "' in RESTORE_SH
    assert 'if (index($0, "failed individual validation")) next' in RESTORE_SH


# ── Item 2: Q at the share cards ────────────────────────────────────


def test_restore_txt_says_what_q_at_the_cards_prints() -> None:
    text = _flat(_read(RECOVERY_DOCS / "RESTORE.txt"))
    assert '"Stopped before the restore of ... began"' in text


# ── Item 3: the closing line ────────────────────────────────────────


def test_both_closing_lines_start_with_the_words_the_pages_quote() -> None:
    assert f"printf '\\n{DONE}  {SH_REST}\\n'" in RESTORE_SH
    assert f"echo {DONE}  {SH_REST}\n" in RESTORE_BAT
    assert f"echo {DONE}  {BAT_ON_DISC_REST}\n" in RESTORE_BAT


def test_meta_start_here_quotes_only_the_words_both_scripts_print(
        tmp_path: Path) -> None:
    text = _flat(_meta_pages(tmp_path, _prod_config(tmp_path))["START_HERE.txt"])
    assert f'it is done when it says "{DONE}"' in text, text
    assert SH_REST not in text


def test_restore_instructions_quote_the_words_that_say_done(tmp_path: Path) -> None:
    text = _flat(_data_pages(tmp_path, _prod_config(tmp_path))["RESTORE_INSTRUCTIONS.txt"])
    assert f'It is done when it says "{DONE}"' in text
    assert SH_REST not in text


def test_restore_windows_covers_both_endings() -> None:
    text = _flat(_read(RECOVERY_DOCS / "RESTORE_WINDOWS.txt"))
    assert f'It is done when it says "{DONE}"' in text
    assert "once this window has closed" in text
    assert f'"{DONE}  {SH_REST}"' not in text


# ── Item 4: restore.bat's password note ─────────────────────────────


def test_restore_bat_points_at_the_combiner_only_when_the_split_is_unknown() -> None:
    """The note "If PASSWORD_INFO.txt says the password is SPLIT ...,
    Rebuild it into a file" showed for a set whose marker says split=none:
    only a set whose marker says nothing gets it now.  A split set never
    did: the script asks for the cards."""
    pw_ask = _label_body(RESTORE_BAT, ":pw_ask")
    at = next(i for i, ln in enumerate(pw_ask) if "If PASSWORD_INFO.txt says" in ln)
    before = [ln.strip() for ln in pw_ask[:at]]
    assert "if defined SPLIT_K goto :pw_prompt" in before
    assert "if defined SPLIT_NONE goto :pw_prompt" in before
    assert 'if /i "%_T%"=="none" set "MK_ONE=1"' in RESTORE_BAT
    assert 'set "CAND_ONE_%NCAND%=!MK_ONE!"' in RESTORE_BAT
    assert 'set "SPLIT_NONE=!CAND_ONE_%SEL%!"' in RESTORE_BAT


# ── Item 5: "META disc" ─────────────────────────────────────────────


def test_rendered_heir_pages_say_upper_case_meta_disc(tmp_path: Path) -> None:
    config = _prod_config(tmp_path)
    pages = {f"META disc {n}": t for n, t in _meta_pages(tmp_path, config).items()
             if n in ("START_HERE.txt", "PASSWORD_INFO.txt", "CONFIG_SUMMARY.txt")}
    pages.update({f"data disc {n}": t for n, t in _data_pages(tmp_path, config).items()
                  if n.endswith(".txt")})
    assert len(pages) >= 6, sorted(pages)
    bad = [f"{name}: {m.group(0)!r}" for name, text in pages.items()
           for m in _LOWER_META.finditer(text)]
    assert not bad, bad


def test_heir_walkthroughs_say_upper_case_meta_disc() -> None:
    bad = []
    for name in ("RESTORE.txt", "RESTORE_WINDOWS.txt", "README.txt", "BOOT.txt",
                 "RESTORE_STANDARD_TOOLS.txt"):
        text = _read(RECOVERY_DOCS / name)
        bad += [f"{name}: {m.group(0)!r}" for m in _LOWER_META.finditer(text)]
    assert not bad, bad


def _printed_sh(src: str) -> list[str]:
    return [ln for ln in src.splitlines()
            if not ln.lstrip().startswith("#")
            and re.search(r"\b(?:printf|echo)\b", ln)]


def test_restore_scripts_print_upper_case_meta_disc() -> None:
    bad = [ln.strip() for ln in _printed_sh(RESTORE_SH) if _LOWER_META.search(ln)]
    bad += [ln.strip() for ln in RESTORE_BAT.splitlines()
            if re.match(r"\s*(?:if .*)?echo\b", ln, re.IGNORECASE)
            and _LOWER_META.search(ln)]
    assert not bad, bad


# ── Item 5: the two lines over 78 columns ───────────────────────────


def test_the_reviewed_paragraphs_fit_78_columns() -> None:
    for name, words in (("RESTORE.txt", "is not this set's, it starts again"),
                        ("RESTORE_WINDOWS.txt", "the copy in hand (the newest backup)")):
        lines = _read(RECOVERY_DOCS / name).splitlines()
        at = next(i for i, ln in enumerate(lines) if words in ln)
        para = []
        for ln in lines[at:]:
            if not ln.strip():
                break
            para.append(ln)
        long = [ln for ln in para if len(ln) > 78]
        assert not long, long


# ── rc14 (#1029 items 2, 4, 5; #1008 share errors): the share card
#    lines.  Functional proof: the share card rows of
#    tests/contract/journeys.py and test_restore_sh_journey.py.


def _sh_printed(text: str) -> list[str]:
    """The lines restore.sh prints with printf '...\\n' (no arguments)."""
    return re.findall(r"printf '([^'%]*?)(?:\\n)?(?:> )?' >&2", text)


def _bat_echoed(text: str) -> list[str]:
    return [ln.strip()[5:] for ln in text.splitlines() if ln.strip().startswith("echo ")]


def test_the_p_line_is_one_sentence_in_both_scripts() -> None:
    """#1029 item 4: restore.sh said "P then ENTER instead: type the
    password itself."; restore.bat said it in other words."""
    lines = ("If you have already rebuilt the password, type P then ENTER instead",
             "of a card, then type the password.")
    for line in lines:
        assert line in _sh_printed(RESTORE_SH), line
        assert line in _bat_echoed(RESTORE_BAT), line
    assert "type the password itself" not in RESTORE_SH
    assert "and then the password." not in RESTORE_BAT


def test_a_mistyped_card_is_asked_for_in_one_instruction() -> None:
    """#1029 item 2: "Type that card again." was followed at once by
    "Type the words of any share card you have not typed yet".  After a
    mistake, the lines that say so are the question, in the same words
    in both scripts."""
    again = ("Check each word against the card and type it again, on one line,",)
    for line in again:
        assert line in _sh_printed(RESTORE_SH), line
        assert line in _bat_echoed(RESTORE_BAT), line
    # rc14 Q2: "the lines above say where" when the first card's word
    # count is said too, else "the line above says where".
    assert "printf 'That share card was not typed right: %s.\\n' \"$_as_where\"" in RESTORE_SH
    assert "That share card was not typed right: !SB_WHERE!." in _bat_echoed(RESTORE_BAT)
    for where in ("the line above says where", "the lines above say where"):
        assert f'_as_where="{where}"' in RESTORE_SH, where
        assert f'set "SB_WHERE={where}"' in RESTORE_BAT, where
    assert "Type that card again." not in RESTORE_SH
    # restore.bat goes back to the prompt itself, past the question.
    bad = "\n".join(_label_body(RESTORE_BAT, ":share_bad_do"))
    assert "goto :share_read" in bad and "goto :share_next" not in bad
    read = RESTORE_BAT.index(":share_read")
    assert RESTORE_BAT.rindex("you have not typed yet", 0, read) > RESTORE_BAT.index(
        ":share_next")
    assert '_as_again=1 ;;' in RESTORE_SH


def test_a_card_accepted_is_said_in_both_scripts() -> None:
    """#1008: nothing said that a card was taken."""
    assert "printf 'Card accepted.\\n' >&2" in RESTORE_SH
    first = _label_body(RESTORE_BAT, ":share_first")
    assert "echo Card accepted." in [ln.strip() for ln in first]


def test_a_card_with_another_word_count_than_the_first_is_named() -> None:
    """#1008: a card a word short said "checksum FAILED".  lcsas-shares
    now names its word count; the scripts add the first card's."""
    assert "printf '  The first card you typed has %s words.\\n'" in RESTORE_SH
    assert "echo   The first card you typed has !SKN_FIRST! words." in RESTORE_BAT


def test_cards_that_do_not_fit_are_not_numbered() -> None:
    """#1029 item 5: say_cards_err printed lcsas-shares' "share 1 (card
    1): OK" lines, numbered by the order the cards were typed in.  Both
    scripts now say the same, with no card numbered."""
    assert "say_cards_err" not in RESTORE_SH
    for line in ("Those share cards do not fit together, so they do not rebuild the",
                 "password.  Every card must have the same Split ID and belong to"):
        assert line in _sh_printed(RESTORE_SH), line
        assert line in _bat_echoed(RESTORE_BAT), line
