"""The printed cards describe the restore the heir meets (#955).

The share, password and estate cards are what an heir reads first.
Since #607 the restore asks for the share cards itself, so the cards say
to start the restore and type each card's words when asked; rebuilding
the password by hand is the fallback, and its password is typed after
answering P at the share-card question.  The share words are printed in
numbered rows of four with a word count, and every line fits a printed
page (66 characters).
"""

from __future__ import annotations

import re

import pytest

from lcsas.cli.main import _estate_card_text, _recovery_card_text, _share_card_text
from lcsas.keyshare import encode_master_secret, extract_mnemonic, split_secret

#: The widest line a card may have.
WIDTH = 66


def _shares(password_len: int, k: int = 2, n: int = 5) -> list[str]:
    return split_secret(encode_master_secret(b"p" * password_len), k, n)


def _share_card(password_len: int = 64, repo: str = "Family documents",
                k: int = 2, n: int = 5) -> tuple[str, str]:
    m = _shares(password_len, k, n)[0]
    return _share_card_text(repo, 1, k, n, m, "2026-11-23", 1234), m


def _estate(**over: object) -> str:
    kw: dict[str, object] = dict(
        owner="Jane Smith", description="Family photos 2000-2025",
        technical_contact="Bob (bob@example.org)",
        repositories=["Family documents", "Holiday photos"],
        key_storage_hints="Safe deposit box #1234", key_split=True,
        key_threshold=2, key_shares=5, label_prefix="LCSAS", disc_count=8,
        card_date="2026-11-23",
    )
    kw.update(over)
    return _estate_card_text(**kw)  # type: ignore[arg-type]


def _password_card(check_code: str | None = "fdcc") -> str:
    return _recovery_card_text(
        repo="Family documents", key_file_name="documents.pw",
        storage_hints="Home safe", card_date="2026-11-23",
        label_prefix="LCSAS", check_code=check_code,
    )


#: A backup set name of 30 characters, and six sets.
LONG = "Grandmother's letters and maps"
SIX = ["Family documents", "Holiday photos", LONG, "Tax records 1990-2025",
       "Recipes", "Home videos"]


def _all_cards() -> list[tuple[str, str]]:
    cards = []
    for pw_len in (8, 16, 32, 64, 88, 128):
        cards.append((f"share card, {pw_len}-byte password", _share_card(pw_len)[0]))
    cards.append(("share card, 9 of 16", _share_card(64, k=9, n=16)[0]))
    cards.append(("share card, long name", _share_card(64, repo=LONG)[0]))
    cards.append(("password card", _password_card()))
    cards.append(("password card, no check code", _password_card(None)))
    cards.append(("password card, long name", _recovery_card_text(
        repo=LONG, key_file_name="grandmothers-letters.pw",
        storage_hints="One copy in the safe at home, one with the solicitor "
                      "in town, one in the bank's deposit box",
        card_date="2026-11-23", label_prefix="LCSAS", check_code="fdcc")))
    cards.append(("estate card, six sets", _estate(repositories=SIX)))
    cards.append(("estate card, six sets mixed", _estate(
        repositories=SIX, key_split=False,
        split_repos={LONG: (2, 5), "Family documents": (3, 5)},
        unsplit_repos=("Holiday photos", "Tax records 1990-2025", "Recipes",
                       "Home videos"))))
    cards.append(("estate card, split", _estate()))
    cards.append(("estate card, not split", _estate(key_split=False)))
    cards.append(("estate card, no disc count", _estate(disc_count=None)))
    cards.append(("estate card, mixed", _estate(
        key_split=False, split_repos={"Family documents": (2, 5)},
        unsplit_repos=("Holiday photos",))))
    return cards


@pytest.mark.parametrize("name,card", _all_cards(), ids=[n for n, _ in _all_cards()])
def test_no_line_wider_than_a_page(name: str, card: str) -> None:
    wide = [ln for ln in card.splitlines() if len(ln) > WIDTH]
    assert not wide, f"{name}: lines over {WIDTH} characters:\n" + "\n".join(wide)


@pytest.mark.parametrize("name,card", _all_cards(), ids=[n for n, _ in _all_cards()])
def test_no_card_says_enter_it_at_the_restore_prompt(name: str, card: str) -> None:
    """A rebuilt password typed at the share-card question is read as a
    bad card (#955): no card may send the heir there."""
    assert "enter it at the restore prompt" not in card


@pytest.mark.parametrize("pw_len", [8, 16, 32, 64, 88, 128])
def test_share_words_numbered_in_rows_of_four_with_a_count(pw_len: int) -> None:
    card, mnemonic = _share_card(pw_len)
    words = mnemonic.split()
    m = re.search(r"^THE SHARE WORDS \((\d+) words; keep every word, in order\)$",
                  card, re.MULTILINE)
    assert m, card
    assert int(m.group(1)) == len(words)
    body = card[m.end():].split("\n\n", 1)[0].strip("\n").splitlines()
    assert len(body) == -(-len(words) // 4)
    got: list[str] = []
    for row in body:
        cells = re.findall(r"(\d+) (\S+)", row)
        assert 1 <= len(cells) <= 4, row
        for num, word in cells:
            assert int(num) == len(got) + 1, row
            got.append(word)
    assert got == words
    assert "the numbers are there to keep your place" in card
    # The card combines as it is printed.
    assert extract_mnemonic(card) == mnemonic


def test_share_card_starts_with_the_restore() -> None:
    """The card says to start the restore and type the words when it
    asks; the combiner commands are the fallback, after it."""
    card, _ = _share_card()
    flat = " ".join(card.split())
    start = flat.find("Start the restore")
    asks = flat.find("When it asks for a share card, type the words of this card")
    fallback = flat.find("lcsas-shares")
    assert 0 <= start < asks < fallback, card
    assert "first 4 letters of each word are enough" in flat
    assert "put each card's words in a text file" in flat
    # The machine folder is not left to guess: the card points at the
    # META disc's instructions for it.
    assert "RESTORE.txt" in flat and "RESTORE_WINDOWS.txt" in flat


def test_estate_card_starts_the_restore_first_and_says_p() -> None:
    for card in (_estate(), _estate(key_split=False, split_repos={"Family documents": (2, 5)},
                                    unsplit_repos=("Holiday photos",))):
        flat = " ".join(card.split())
        first = flat.find("FIRST STEP")
        shares = flat.lower().find("it asks for the share cards")
        assert 0 <= first < shares, card
        assert ("type the password it prints when the restore asks for the "
                "password. if it asks for a share card instead, type p and "
                "then the password.") in flat.lower()
    # Not split: nothing about share cards.
    plain = _estate(key_split=False)
    assert "share card" not in plain.lower()


def test_estate_card_counts_data_discs_apart_from_the_meta_disc() -> None:
    card = _estate(disc_count=8)
    assert re.search(r"^  Data discs\s*: 8, labeled LCSAS_\*", card, re.MULTILINE), card
    assert re.search(r"^  META disc\s*: LCSAS_META", card, re.MULTILINE), card
    assert "disc(s)" not in card
    blank = _estate(disc_count=None)
    assert re.search(r"^  Data discs\s*: _+, labeled LCSAS_\*", blank, re.MULTILINE), blank


def test_password_card_heir_lines() -> None:
    """The heir types the password when the restore asks for it; the
    password file name and the check command are for the owner."""
    card = _password_card()
    flat = " ".join(card.split())
    assert "type this password when the restore asks for it" in flat
    owner = card.index("FOR THE OWNER")
    for needle in ("documents.pw", "lcsas password card --check"):
        assert needle in card
        assert card.index(needle) > owner, needle
    assert "Password file :" not in card


def test_estate_card_points_at_repairing_a_damaged_disc() -> None:
    """#966 item 8: nothing an heir reads first said where a disc that
    will not read is repaired.  The estate card, kept with the discs,
    names the section, as the META disc's START_HERE.txt does."""
    for card in (_estate(), _estate(key_split=False)):
        flat = " ".join(card.split())
        assert ('"REPAIRING A DAMAGED DISC" in RESTORE.txt' in flat), card
        assert ('"A DISC IS MISSING OR WILL NOT READ" in RESTORE_WINDOWS.txt'
                in flat), card


# ── #1001 (rc13): where the walkthrough is, and no card numbers ──────


@pytest.mark.parametrize("k,n,index", [(2, 3, 1), (2, 3, 3), (3, 5, 4), (9, 16, 16)])
def test_share_card_names_no_card_number_at_the_question(k: int, n: int,
                                                         index: int) -> None:
    """The screen counts the cards typed, in any order; card 3 of 3 said
    "When it asks for share card 1, type the words of this card"."""
    m = _shares(64, k, n)[index - 1]
    card = _share_card_text("Family documents", index, k, n, m, "2026-11-28", 1234)
    flat = " ".join(card.split())
    assert ("When it asks for a share card, type the words of this card in "
            "order, then ENTER (the first 4 letters of each word are enough). "
            f"It asks for {k} cards in all, in any order: type a different "
            "card each time.") in flat, card
    assert "share card 1" not in flat
    assert "at each question" not in flat
    # The card still combines as it is printed.
    assert extract_mnemonic(card) == m


def test_cards_send_the_heir_to_the_meta_disc_s_start_here() -> None:
    """No START_HERE.txt but the META disc's says how to start, and
    none has "the full walkthrough": the cards name the META disc's."""
    share, _ = _share_card()
    flat = " ".join(share.split())
    assert ("Start the restore as the estate card says (or as START_HERE.txt "
            "on the META disc says).") in flat
    password = " ".join(_password_card().split())
    assert ("Start the restore as the estate card says (or as START_HERE.txt "
            "on the META disc says), choose the backup set") in password
    for card in (_estate(), _estate(key_split=False)):
        flat = " ".join(card.split())
        assert ("Then answer its questions (START_HERE.txt on the META disc "
                "lists them): the newest data disc, the backup set, the "
                "folder to restore into, then the password.") in flat, card


@pytest.mark.parametrize("name,card", _all_cards(), ids=[n for n, _ in _all_cards()])
def test_no_card_says_on_any_disc(name: str, card: str) -> None:
    flat = " ".join(card.split())
    assert "on any disc" not in flat
    assert "any disc)" not in flat
    assert "full walkthrough" not in flat


def test_password_card_template_names_the_meta_disc_s_start_here() -> None:
    """docs/PASSWORD_CARD.txt, the fill-in template of the password card."""
    from pathlib import Path

    text = (Path(__file__).resolve().parents[2] / "docs"
            / "PASSWORD_CARD.txt").read_text(encoding="utf-8")
    flat = " ".join(text.split())
    assert ("Start the restore as the estate card says (or as START_HERE.txt "
            "on the META disc says), choose the backup set named above, and "
            "type this password when the restore asks for it.") in flat
    assert "any disc" not in flat


# ── #1220 security-8: what fewer cards than K tell a finder ──────────


def test_no_heir_page_says_that_too_few_cards_reveal_nothing() -> None:
    """The number of words on one card gives the password's length, so
    "reveal nothing" was not true.  The technical pages, which say what
    a card does give away, say "nothing about it except"."""
    import glob
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    pages = dict(_all_cards())
    for path in ("recovery/docs/RESTORE.txt", "recovery/docs/RESTORE_WINDOWS.txt",
                 "src/lcsas/cli/main.py", "src/lcsas/cli/commands/key.py",
                 "src/lcsas/staging/metadata.py", "src/lcsas/meta/builder.py",
                 "docs/guides/getting-started.md",
                 *glob.glob("tests/unit/golden/password_state/*.txt",
                            root_dir=root)):
        pages[path] = (root / path).read_text(encoding="utf-8")
    for name, text in pages.items():
        flat = " ".join(text.split()).lower()
        assert "reveal nothing" not in flat, name
        assert "tells nothing" not in flat, name
    for path in ("docs/SHARE_FORMAT.md", "docs/ESTATE_PLANNING.md",
                 "docs/DISC_CONFIDENTIALITY.md"):
        flat = " ".join((root / path).read_text(encoding="utf-8").split())
        assert "except roughly how long it is" in flat, path


# ── #1220 cli-keys-estate-cmds-10: the password card's box and check ─


def _template() -> str:
    from pathlib import Path

    return (Path(__file__).resolve().parents[2] / "docs"
            / "PASSWORD_CARD.txt").read_text(encoding="utf-8")


def test_the_password_box_has_straight_sides() -> None:
    """The side lines were two columns wider than the top and bottom."""
    for name, text in (("card", _password_card()), ("template", _template())):
        box = [ln for ln in text.splitlines() if ln.strip()[:1] in "┌│└"
               and ln.strip()]
        assert len(box) == 4, (name, box)
        assert len({len(ln) for ln in box}) == 1, (name, [len(ln) for ln in box])


def test_the_password_card_says_how_to_check_and_nothing_of_leaks() -> None:
    card = _password_card()
    flat = " ".join(card.split())
    assert ("To check what you wrote, type it into a new file, run lcsas "
            "password card --check <file> --code fdcc then delete the "
            "file.") in flat
    assert "leak" not in card.lower() and "oracle" not in card.lower()


@pytest.mark.parametrize("data", [
    b"correct horse battery staple", b"correct horse battery staple\n",
    b"correct horse battery staple\r\n", b"first line\nsecond line\n",
    b"two\r\r\n", b"trailing blank \n\n"])
def test_the_template_one_liner_gives_the_code_of_the_card(
    data: bytes, tmp_path,
) -> None:
    """It stripped line ends from the whole file, so a file saved on
    Windows, or one of two lines, got another code than ``password card
    --check`` computes."""
    import shlex
    import subprocess
    import sys

    from lcsas.cli.main import _check_code
    from lcsas.restore.restic_fallback import password_from_file_bytes

    (line,) = [ln.strip() for ln in _template().splitlines()
               if ln.strip().startswith("python3 -c")]
    argv = shlex.split(line)
    assert argv[0] == "python3" and argv[-1] == "PASSWORD_FILE"
    typed = tmp_path / "typed.pw"
    typed.write_bytes(data)
    out = subprocess.run([sys.executable, *argv[1:-1], str(typed)],
                         capture_output=True, text=True, check=True).stdout
    assert out.strip() == _check_code(password_from_file_bytes(data))


# ── #1220 cli-keys-estate-cmds-11: what the by-hand steps say ────────


@pytest.mark.parametrize("k,n,files", [
    (2, 3, "<card1> <card2>"), (2, 2, "<card1> <card2>"),
    (3, 5, "<card1> <card2> <card3>"), (4, 5, "<card1> ... <card4>"),
    (9, 16, "<card1> ... <card9>")])
def test_the_combiner_commands_take_as_many_cards_as_needed(
    k: int, n: int, files: str,
) -> None:
    """They named two card files whatever the split needed."""
    one_set = _estate(key_threshold=k, key_shares=n)
    mixed = _estate(key_split=False, split_repos={"Family documents": (k, n)},
                    unsplit_repos=("Holiday photos",))
    for card in (_share_card(k=k, n=n)[0], one_set, mixed):
        lines = [ln.strip() for ln in card.splitlines()]
        assert f"recovery/bin/<machine>/lcsas-shares {files}" in lines, card
        assert f"python3 combine_shares.py {files}" in lines, card
        assert max(map(len, card.splitlines())) <= WIDTH


def test_an_estate_card_with_several_splits_names_no_number_of_files() -> None:
    card = _estate(key_split=False, split_repos={
        "Family documents": (2, 5), "Holiday photos": (3, 5)})
    assert "lcsas-shares <one file for each card>" in card
    assert "combine_shares.py <one file for each card>" in card
    assert "<card1>" not in card


def test_the_share_card_says_p_too() -> None:
    flat = " ".join(_share_card()[0].split())
    assert ("Type the password it prints when the restore asks for the "
            "password. If it asks for a share card instead, type P and then "
            "the password.") in flat


@pytest.mark.parametrize("k,n", [(2, 2), (3, 3)])
def test_a_split_with_no_spare_card_says_so(k: int, n: int) -> None:
    """It said "Losing more than 0 of the 3 shares"."""
    card = " ".join(_share_card(k=k, n=n)[0].split())
    assert ("Losing ANY one card means the password can never be "
            "rebuilt.") in card
    assert "more than 0" not in card
    spare = " ".join(_share_card(k=2, n=5)[0].split())
    assert ("Losing more than 3 of the 5 shares means the password can never "
            "be rebuilt.") in spare


# ── #1220 cli-keys-estate-cmds-6: whose archive a card belongs to ────


def _words_of_four(n: int, skip: int = 0) -> str:
    """*n* of the shortest share words: the most that fit on a line."""
    from lcsas.keyshare.wordlist import WORDLIST

    words = [w for w in WORDLIST if len(w) == 4][skip:skip + n]
    assert len(words) == n
    return " ".join(words)


OWNERS = [
    ("Jane Smith", "Family photos 2000-2025"),
    # The worst text: nothing but share words, far too long for a line.
    (_words_of_four(40), _words_of_four(50, skip=40)),
    (_words_of_four(9), _words_of_four(9, skip=9)),
    ("owner", "academic acid"),
    # 14 tokens with the label, few of them no share words: fits the width,
    # and read alone it is a share with bad words.
    (_words_of_four(10) + " a b", _words_of_four(10, skip=10) + " a b"),
    ("Jane\nSmith", "Family photographs and home videos from 1998 on,\n"
                    "scanned letters and papers"),
]


@pytest.mark.parametrize("owner,archive", OWNERS)
def test_owner_text_never_becomes_part_of_the_share(
    owner: str, archive: str,
) -> None:
    """A wrapped line of the archive's description made of share words
    would be read as part of the share."""
    from lcsas.keyshare import KeyShareError, split_shares

    shares = _shares(30, 2, 3)
    cards = [_share_card_text("photos", i, 2, 3, m, "2026-12-28", 1234,
                              owner=owner, archive=archive)
             for i, m in enumerate(shares, start=1)]
    for card, share in zip(cards, shares, strict=True):
        assert extract_mnemonic(card) == share
        assert max(map(len, card.splitlines())) <= WIDTH
    # Run together, as standard input of a combiner.
    assert [m for _line, m in split_shares("".join(cards))[0]] == shares
    # A mistyped word is still named by its place in the share.
    head, words = cards[0].split("THE SHARE WORDS")
    word = shares[0].split()[6]
    assert f"  7 {word}" in words
    with pytest.raises(KeyShareError, match="word 7 'qqqq' is not a share word"):
        extract_mnemonic(head + "THE SHARE WORDS"
                         + words.replace(f"  7 {word}", "  7 qqqq", 1))


@pytest.mark.parametrize("owner,archive", OWNERS)
def test_cards_name_the_owner_and_the_archive_on_one_line_each(
    owner: str, archive: str,
) -> None:
    password = _recovery_card_text(
        repo="photos", key_file_name="photos.pw", storage_hints="",
        card_date="2026-12-28", label_prefix="LCSAS", check_code="fdcc",
        owner=owner, archive=archive)
    share = _share_card_text("photos", 1, 2, 3, _shares(30, 2, 3)[0],
                             "2026-12-28", 1234, owner=owner, archive=archive)
    for card in (share, password):
        assert max(map(len, card.splitlines())) <= WIDTH
        for label, text in (("Owner", owner), ("Archive", archive)):
            (line,) = [ln for ln in card.splitlines()
                       if re.match(rf"{label}\s*: ", ln)]
            shown = line.split(": ", 1)[1]
            whole = " ".join(text.split())
            assert shown == whole or (
                shown.endswith("...") and whole.startswith(shown[:-3]))


def test_no_owner_text_leaves_no_line() -> None:
    for card in (_share_card()[0], _password_card(),
                 _share_card_text("photos", 1, 2, 3, _shares(30, 2, 3)[0],
                                  "2026-12-28", 1234, owner="  ", archive="\n")):
        assert not re.search(r"^(Owner|Archive)\s*:", card, re.MULTILINE)


def test_the_share_card_says_how_to_keep_it() -> None:
    flat = " ".join(_share_card()[0].split())
    assert ("KEEPING THIS CARD Keep it private, and never with the backup "
            "discs. Give it only to the person who restores this archive. If "
            "it is lost, tell the owner of the archive.") in flat
