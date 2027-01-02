"""``docs/REMOTE_COPY_CARD.txt`` and its guide page: what can be checked
without restic.  ``tests/recovery_hardening/test_remote_copy_card.py`` runs
the card's commands."""

from __future__ import annotations

import re
from pathlib import Path

from tests.remote_copy_card import CARD, card_commands

REPO_ROOT = Path(__file__).resolve().parents[2]
GUIDE = REPO_ROOT / "docs" / "guides" / "restore-from-the-remote-copy.md"


def _restic_folders() -> set[str]:
    """The folders under recovery/bin that a META disc has a restic in."""
    pins = (REPO_ROOT / "recovery" / "UPSTREAM.sha256").read_text("utf-8")
    return set(re.findall(r"^[0-9a-f]{64}  restic/([^/]+)/", pins, re.M))


def test_every_folder_on_the_card_has_a_restic() -> None:
    folders = _restic_folders()
    assert len(folders) == 6
    windows, posix = card_commands("windows"), card_commands("posix")
    assert windows[:2] == ["D:", "cd \\recovery\\bin\\x86_64-pc-windows-gnu"]
    named = {c.split()[1] for c in posix if re.match(r"cd [^/]", c)}
    assert named == {"aarch64-apple-darwin", "x86_64-apple-darwin",
                     "x86_64-unknown-linux-musl"}
    assert named | {"x86_64-pc-windows-gnu"} <= folders


def test_windows_and_posix_say_the_same() -> None:
    windows = [c.replace("set ", "", 1) for c in card_commands("windows")[2:]]
    posix = [re.sub(r"^(export |\./)", "", c) for c in card_commands("posix")
             if not c.startswith("cd ")]
    assert len(windows) == len(posix) == 5
    assert windows[:4] == posix[:4]
    assert windows[4].replace("C:\\restored", "~/restored") == posix[4]


def test_every_restic_command_is_told_not_to_lock() -> None:
    """The card's key cannot write, and restic writes a lock otherwise."""
    lines = [c for s in ("windows", "posix") for c in card_commands(s)
             if "restic " in c]
    assert len(lines) == 4
    assert all("--no-lock" in line for line in lines)


def test_the_guide_explains_every_word_to_replace() -> None:
    words = set(re.findall(r"MY-[A-Z-]*[A-Z]", CARD.read_text("utf-8")))
    table = {w for row in GUIDE.read_text("utf-8").splitlines()
             if row.startswith("| `MY-")
             for w in re.findall(r"`(MY-[A-Z-]+)`", row.split("|")[1])}
    assert words == table and len(words) == 9


def test_the_card_fits_the_paper() -> None:
    """66 characters, as the other cards; the address may be longer."""
    wide = [ln for ln in CARD.read_text("utf-8").splitlines()
            if len(ln) > 66 and "RESTIC_REPOSITORY" not in ln]
    assert wide == []
