"""Passwords and the cards an owner prints (#1211, #1212, #1213).

- #1211: a second ``password split`` of a repository whose split the
  catalog records says what that does to the cards handed out and asks
  first (``--yes`` on a script), after a password change too.
  ``password verify`` warns when the cards are of another split than
  the recorded one.
- #1212: the estate card shows the split the catalog records (#1160
  decision 7) and warns, on stderr, where lcsas.toml disagrees; a
  password card for a set whose split is recorded says so.
- #1213: ``password card`` checks the password against the repository
  and prints the can-it-be-typed warnings (#968) first.
- The PR #1244 review: a split after a ``--allow-unchecked-password`` split asks;
  the estate card's drift warning prints commands that run as printed;
  a card refused by a key file names the key files that could not be
  read (#481).
- #1220 (security-5): ``password verify`` and ``--record-existing`` read
  a UTF-16 card as the combiners do.

Every warning about a card goes to stderr: with no ``--output`` the card
itself is on stdout.
"""

from __future__ import annotations

import io
import re
import shlex
import sqlite3
from pathlib import Path

import pytest

from lcsas.cli.main import main
from tests.unit.test_cli_key import (
    PASSWORD,
    _config_file,
    _make_key_file,
    _share_card_files,
    _write_pw_file,
)

HINTS = '[survivability]\npassword_hints = "Ask my sister Ann"\n'
SPLIT_2_OF_3 = "split = true\nsplit_threshold = 2\nsplit_shares = 3\n"


@pytest.fixture(autouse=True)
def no_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """stdin at end of file: a question reads EOF, never hangs."""
    monkeypatch.setattr("sys.stdin", io.StringIO(""))


def _config(tmp_path: Path, *, split: bool = False, **kw: object) -> Path:
    """``test_cli_key``'s config ([repos.alpha] last, its mirror's keys/
    opened by PASSWORD) with a password hint, and optionally a 2-of-3
    split under [repos.alpha]."""
    cfg = _config_file(tmp_path, **kw)
    cfg.write_text(cfg.read_text() + (SPLIT_2_OF_3 if split else "") + HINTS)
    return cfg


def _split(cfg: Path, out: Path, *extra: str) -> int:
    return main(["--config", str(cfg), "password", "split", "--repo", "alpha",
                 "--threshold", "2", "--shares", "3", "--output", str(out),
                 *extra])


def _recorded(tmp_path: Path) -> list[tuple[int, int, int]]:
    conn = sqlite3.connect(tmp_path / "catalog.db")
    try:
        return [tuple(r) for r in conn.execute(
            "SELECT threshold, shares, slip39_id FROM key_escrow")]
    finally:
        conn.close()


def _split_id(card: Path) -> int:
    found = re.search(r"^Split ID +: (\d+)$", card.read_text(encoding="utf-8"),
                      re.M)
    assert found is not None, card
    return int(found.group(1))


# ---------------------------------------------------------------------------
# #1211: a second split
# ---------------------------------------------------------------------------


def test_a_first_split_does_not_ask(tmp_path: Path, capsys) -> None:
    cfg = _config(tmp_path)
    assert _split(cfg, tmp_path / "s1") == 0
    got = capsys.readouterr()
    assert "already records" not in got.err
    assert "Type 'yes'" not in got.out
    assert " It replaces " not in got.err
    (card,) = _share_card_files(tmp_path / "s1")[:1]
    assert _recorded(tmp_path) == [(2, 3, _split_id(card))]


def test_a_second_split_with_no_terminal_is_refused(
    tmp_path: Path, capsys,
) -> None:
    cfg = _config(tmp_path)
    assert _split(cfg, tmp_path / "s1") == 0
    first = _split_id(_share_card_files(tmp_path / "s1")[0])
    capsys.readouterr()

    assert _split(cfg, tmp_path / "s2") == 1
    err = capsys.readouterr().err
    assert (
        f"The catalog already records a 2-of-3 split of repository 'alpha' "
        f"(split ID {first:05d}, split on "
    ) in err
    assert ("A new split replaces that record: discs staged from now on name "
            "the new split ID, and the new share cards cannot be combined "
            "with the old ones, so give every share holder a new card.") in err
    assert '"A SHARE CARD IS LOST" in docs/ESTATE_PLANNING.md' in err
    assert ("No terminal available for confirmation (redirected input). No "
            "shares were written. Run it from a terminal, or add --yes to "
            "replace the recorded split without asking.") in err
    assert "Unexpected error" not in err
    assert not (tmp_path / "s2").exists()
    assert _recorded(tmp_path) == [(2, 3, first)]


def test_answering_anything_but_yes_cancels(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _config(tmp_path)
    assert _split(cfg, tmp_path / "s1") == 0
    first = _split_id(_share_card_files(tmp_path / "s1")[0])
    monkeypatch.setattr("sys.stdin", io.StringIO("no\n"))
    capsys.readouterr()
    assert _split(cfg, tmp_path / "s2") == 0
    assert "Canceled: no shares were written." in capsys.readouterr().out
    assert not (tmp_path / "s2").exists()
    assert _recorded(tmp_path) == [(2, 3, first)]


@pytest.mark.parametrize("how", ["typed yes", "--yes"])
def test_a_confirmed_second_split_replaces_the_record(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch, how: str,
) -> None:
    cfg = _config(tmp_path)
    assert _split(cfg, tmp_path / "s1") == 0
    first = _split_id(_share_card_files(tmp_path / "s1")[0])
    extra: tuple[str, ...] = ("--yes",)
    if how == "typed yes":
        monkeypatch.setattr("sys.stdin", io.StringIO("yes\n"))
        extra = ()
    capsys.readouterr()
    assert _split(cfg, tmp_path / "s2", *extra) == 0
    err = capsys.readouterr().err
    second = _split_id(_share_card_files(tmp_path / "s2")[0])
    assert second != first
    assert _recorded(tmp_path) == [(2, 3, second)]
    assert "The catalog already records a 2-of-3 split" in err
    assert re.search(
        rf"It replaces the 2-of-3 split recorded on \d{{4}}-\d\d-\d\d "
        rf"\(split ID {first:05d}\)\.", err), err


def _change_password(tmp_path: Path, new: bytes) -> None:
    """Rotation (ESTATE_PLANNING.md ROTATION): the new key file in, the
    old one out, and password_file holding the new password."""
    keys = tmp_path / "mirror" / "keys"
    for old in keys.iterdir():
        old.unlink()
    _make_key_file(keys, new, name="e1" * 32)
    _write_pw_file(tmp_path / "alpha.pw", pw=new)


def test_after_a_password_change_the_new_split_still_asks(
    tmp_path: Path, capsys,
) -> None:
    """Rotation: the recorded key file is gone from the mirror.  The
    split still asks (PR #1244 review): a gone key file does not prove
    that the cards handed out are of an old password."""
    cfg = _config(tmp_path)
    assert _split(cfg, tmp_path / "s1") == 0
    first = _split_id(_share_card_files(tmp_path / "s1")[0])
    _change_password(tmp_path, b"a new password for alpha")
    capsys.readouterr()

    assert _split(cfg, tmp_path / "s2") == 1
    err = capsys.readouterr().err
    assert (f"The catalog already records a 2-of-3 split of repository "
            f"'alpha' (split ID {first:05d}, split on ") in err
    assert ("The key file recorded for the repository is no longer in the "
            "mirror: its password was changed, or that key file was "
            "removed.") in err
    assert ("Keep the old cards until a disc staged after the new split is "
            "burned and a restore from it has passed") in err
    assert "made before the password changed" not in err
    assert "No terminal available for confirmation" in err
    assert _recorded(tmp_path)[0][2] == first

    assert _split(cfg, tmp_path / "s3", "--yes") == 0
    second = _split_id(_share_card_files(tmp_path / "s3")[0])
    assert _recorded(tmp_path) == [(2, 3, second)]


def test_a_split_after_an_unchecked_split_asks(tmp_path: Path, capsys) -> None:
    """The review's s1.py: a ``--allow-unchecked-password`` split after a password
    change leaves the old key file recorded.  The next split must not
    take that for a password change and replace the cards just handed
    out without a word (#1211)."""
    cfg = _config(tmp_path)
    assert _split(cfg, tmp_path / "s1") == 0
    _change_password(tmp_path, b"new password long enough 12345")
    assert _split(cfg, tmp_path / "s2", "--allow-unchecked-password", "--yes") == 0
    handed_out = _split_id(_share_card_files(tmp_path / "s2")[0])
    capsys.readouterr()

    assert _split(cfg, tmp_path / "s3") == 1
    err = capsys.readouterr().err
    assert (f"The catalog already records a 2-of-3 split of repository "
            f"'alpha' (split ID {handed_out:05d}, split on ") in err
    assert "No terminal available for confirmation" in err
    assert _recorded(tmp_path) == [(2, 3, handed_out)]
    assert not (tmp_path / "s3").exists() or not _share_card_files(
        tmp_path / "s3")


def test_the_split_names_its_next_step_only_when_the_config_lacks_it(
    tmp_path: Path, capsys,
) -> None:
    """#1220: NEXT STEP is the config edit; with lcsas.toml already
    saying this K-of-N split it is left out, and the estate card's line
    stays last."""
    cfg = _config(tmp_path, split=True)
    assert _split(cfg, tmp_path / "s1") == 0
    out = capsys.readouterr().out
    assert "NEXT STEP" not in out
    assert out.rstrip("\n").splitlines()[-1].startswith(
        "Next: print the estate card again")

    other = tmp_path / "other"
    other.mkdir()
    cfg = _config(other)
    assert _split(cfg, other / "s1") == 0
    assert "NEXT STEP: set split = true (and split_threshold = 2, " \
        "split_shares = 3)" in capsys.readouterr().out


def test_verify_warns_of_cards_of_another_split(tmp_path: Path, capsys) -> None:
    cfg = _config(tmp_path)
    assert _split(cfg, tmp_path / "s1") == 0
    assert _split(cfg, tmp_path / "s2", "--yes") == 0
    old = _share_card_files(tmp_path / "s1")
    new = _share_card_files(tmp_path / "s2")
    first, second = _split_id(old[0]), _split_id(new[0])
    capsys.readouterr()

    def verify(cards: list[Path]) -> tuple[int, str, str]:
        rc = main(["--config", str(cfg), "password", "verify", "--repo",
                   "alpha", "--share-file", str(cards[0]),
                   "--share-file", str(cards[1])])
        got = capsys.readouterr()
        return rc, got.out, got.err

    rc, out, err = verify(old)
    assert rc == 0  # the old cards still rebuild a password that opens it
    assert (f"These cards are of split {first:05d}, but the catalog records "
            f"split {second:05d} of repository 'alpha' (2-of-3, split on ") in err
    assert (f"Make sure every share holder has a card of split "
            f"{second:05d}.") in err
    assert "password split --repo alpha --record-existing --share-file " \
        f"{old[0]}" in err
    assert "OK: these 2 share(s) reconstruct" in out

    rc, _out, err = verify(new)
    assert rc == 0
    assert "These cards are of split" not in err


def test_verify_reads_a_utf16_card(tmp_path: Path, capsys) -> None:
    """#1220 security-5: as ``password combine`` and the C combiner."""
    cfg = _config(tmp_path)
    assert _split(cfg, tmp_path / "s1") == 0
    cards = _share_card_files(tmp_path / "s1")
    wide = tmp_path / "card-utf16.txt"
    wide.write_bytes(cards[0].read_text(encoding="utf-8").encode("utf-16"))
    capsys.readouterr()
    assert main(["--config", str(cfg), "password", "verify", "--repo", "alpha",
                 "--share-file", str(wide), "--share-file", str(cards[1])]) == 0
    assert "OK: these 2 share(s) reconstruct" in capsys.readouterr().out


def test_record_existing_reads_a_utf16_card(tmp_path: Path, capsys) -> None:
    """#1220 security-5."""
    cfg = _config(tmp_path, split=True)
    assert _split(cfg, tmp_path / "s1") == 0
    card = _share_card_files(tmp_path / "s1")[0]
    split_id = _split_id(card)
    assert main(["--config", str(cfg), "password", "unsplit", "--repo",
                 "alpha", "--yes"]) == 0
    assert _recorded(tmp_path) == []
    wide = tmp_path / "card-utf16.txt"
    wide.write_bytes(card.read_text(encoding="utf-8").encode("utf-16"))
    capsys.readouterr()
    assert main(["--config", str(cfg), "password", "split", "--repo", "alpha",
                 "--record-existing", "--share-file", str(wide)]) == 0
    assert _recorded(tmp_path) == [(2, 3, split_id)]


# ---------------------------------------------------------------------------
# #1212: the estate card and the recorded split
# ---------------------------------------------------------------------------


def _estate_card(cfg: Path, capsys) -> tuple[str, str]:
    capsys.readouterr()
    assert main(["--config", str(cfg), "estate", "card"]) == 0
    captured = capsys.readouterr()
    return captured.out, captured.err


def test_an_estate_card_printed_before_the_config_edit_shows_the_split(
    tmp_path: Path, capsys,
) -> None:
    """The split's last line says to print the estate card; an owner who
    does that before the NEXT STEP edit gets the share cards on it, and
    a warning on stderr, not on the card."""
    cfg = _config(tmp_path)
    assert _split(cfg, tmp_path / "s1") == 0
    out, err = _estate_card(cfg, capsys)
    assert "THE PASSWORD IS SPLIT INTO SHARE CARDS" in out
    assert "Any 2 of 3 share cards" in out
    drift = ("password split drift for repository 'alpha': lcsas.toml says "
             "split=false but the catalog records a 2-of-3 split on ")
    assert drift in err
    assert ("Print the estate card again once lcsas.toml and the catalog "
            "agree.") in err
    assert "password split drift" not in out
    # The review's s2.py: a command the owner can run as printed.
    typed = f"lcsas --config {shlex.quote(str(cfg))}"
    assert f"run '{typed} password unsplit --repo alpha'" in err
    assert "lcsas --config ..." not in err

    # After the edit: the same card, and nothing to warn of.
    cfg.write_text(cfg.read_text().replace(HINTS, SPLIT_2_OF_3 + HINTS))
    again, err = _estate_card(cfg, capsys)
    assert again == out
    assert "password split drift" not in err

    # Another K/N in lcsas.toml: the record still wins, and the command
    # names the repository.
    cfg.write_text(cfg.read_text().replace(
        SPLIT_2_OF_3, "split = true\nsplit_threshold = 3\nsplit_shares = 5\n"))
    again, err = _estate_card(cfg, capsys)
    assert again == out
    assert (f"Re-run '{typed} password split --repo alpha' or fix "
            "split_threshold/split_shares under [repos.alpha] or "
            "[defaults].") in err


def test_an_estate_card_for_a_split_never_made_shows_none(
    tmp_path: Path, capsys,
) -> None:
    cfg = _config(tmp_path, split=True)
    out, err = _estate_card(cfg, capsys)
    assert "SHARE CARDS" not in out
    assert ("password split drift for repository 'alpha': lcsas.toml says "
            "split=true 2-of-3 but the catalog records no split for this "
            "repository.") in err
    typed = f"lcsas --config {shlex.quote(str(cfg))}"
    assert (f"'{typed} password split --repo alpha --record-existing "
            "--share-file <card>'") in err
    assert f"run '{typed} password split --repo alpha' or set" in err


def test_a_password_card_names_the_recorded_split(
    tmp_path: Path, capsys,
) -> None:
    cfg = _config(tmp_path)
    assert _split(cfg, tmp_path / "s1") == 0
    split_id = _split_id(_share_card_files(tmp_path / "s1")[0])
    capsys.readouterr()
    assert main(["--config", str(cfg), "password", "card", "--repo",
                 "alpha"]) == 0
    captured = capsys.readouterr()
    assert "LCSAS PASSWORD CARD" in captured.out
    assert (f"The catalog records a 2-of-3 split of repository 'alpha' "
            f"(split ID {split_id:05d}): its discs tell the heir to rebuild "
            "the password from share cards.") in captured.err
    assert "split ID" not in captured.out


# ---------------------------------------------------------------------------
# #1213: the password card checks the password
# ---------------------------------------------------------------------------


def _card(cfg: Path, *extra: str) -> int:
    return main(["--config", str(cfg), "password", "card", "--repo", "alpha",
                 *extra])


def test_a_card_whose_password_does_not_open_the_repository_is_refused(
    tmp_path: Path, capsys,
) -> None:
    cfg = _config(tmp_path, keys_password=b"the password of today")
    out_file = tmp_path / "card.txt"
    assert _card(cfg, "--output", str(out_file)) == 1
    err = capsys.readouterr().err
    assert (f"The password in {tmp_path / 'alpha.pw'} does NOT unlock "
            "repository 'alpha' (1 key file(s) checked under "
            f"{tmp_path / 'mirror' / 'keys'}). A card of it would not open "
            "the discs.") in err
    assert "could not be read" not in err
    assert (f"lcsas --config {cfg} password verify --repo alpha "
            "--password-file <file>.") in err
    assert ("To make the card without this check, add --allow-unchecked-password. No "
            "card was printed.") in err
    assert "Unexpected error" not in err
    assert not out_file.exists()

    assert _card(cfg) == 1
    assert "LCSAS PASSWORD CARD" not in capsys.readouterr().out

    # The waiver: the card, and a warning on stderr.
    assert _card(cfg, "--allow-unchecked-password") == 0
    captured = capsys.readouterr()
    assert "LCSAS PASSWORD CARD" in captured.out
    assert "(--allow-unchecked-password)" in captured.err


def test_a_card_with_no_key_files_to_check_against_is_made_with_a_warning(
    tmp_path: Path, capsys,
) -> None:
    cfg = _config(tmp_path, keys_password=None)
    assert _card(cfg) == 0
    captured = capsys.readouterr()
    assert "LCSAS PASSWORD CARD" in captured.out
    assert (f"The password in {tmp_path / 'alpha.pw'} was NOT checked "
            "against repository 'alpha'") in captured.err
    assert (f"password verify --repo alpha --password-file "
            f"{tmp_path / 'alpha.pw'}") in captured.err
    assert "NOT checked" not in captured.out


def test_a_card_whose_key_files_cannot_be_read_is_refused(
    tmp_path: Path, capsys,
) -> None:
    cfg = _config(tmp_path, keys_password=None)
    keys = tmp_path / "mirror" / "keys"
    keys.mkdir()
    (keys / ("e0" * 32)).write_text("not a key file")
    assert _card(cfg) == 1
    got = capsys.readouterr()
    assert ("cannot check the password for repository 'alpha': every key "
            f"file under {keys} is unreadable or corrupt") in got.err
    assert "Repair the mirror's keys/." in got.err
    assert "No card was printed." in got.err
    assert "LCSAS PASSWORD CARD" not in got.out


def test_a_card_refused_beside_an_unreadable_key_file_says_to_repair_it(
    tmp_path: Path, capsys,
) -> None:
    """#481 through the card (PR #1244 review): one key file rejects the
    password and one cannot be read.  The one that cannot be read may be
    the one the password opens, so the owner is sent to keys/ first, not
    off to find another password."""
    cfg = _config(tmp_path, keys_password=b"the password of today")
    (tmp_path / "mirror" / "keys" / ("e9" * 32)).write_text(
        "not a key file")
    assert _card(cfg) == 1
    got = capsys.readouterr()
    assert (f"The password in {tmp_path / 'alpha.pw'} does NOT unlock "
            "repository 'alpha' (1 key file(s) checked under ") in got.err
    assert "1 more could not be read, so were not checked: " in got.err
    assert ("Repair the mirror's keys/ first: the key file this password "
            "opens may be one that could not be read.") in got.err
    assert "LCSAS PASSWORD CARD" not in got.out


def test_a_card_says_what_cannot_be_typed_back(tmp_path: Path, capsys) -> None:
    """#968's warnings, as ``config check`` gives them, before the card
    certifies the password: here it ends with a space."""
    spaced = PASSWORD + b" "
    cfg = _config(tmp_path, keys_password=spaced)
    _write_pw_file(tmp_path / "alpha.pw", pw=spaced)
    assert _card(cfg) == 0
    captured = capsys.readouterr()
    assert "LCSAS PASSWORD CARD" in captured.out
    assert ("repository 'alpha': password_file "
            f"{tmp_path / 'alpha.pw'}: the password ends with a space. The "
            "space is part of the password and does not show on a card."
            ) in captured.err
    assert "ends with a space" not in captured.out
