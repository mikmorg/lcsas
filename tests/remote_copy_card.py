"""The commands on ``docs/REMOTE_COPY_CARD.txt``, for the tests that run them."""

from __future__ import annotations

from pathlib import Path

CARD = Path(__file__).resolve().parents[1] / "docs" / "REMOTE_COPY_CARD.txt"


def card_commands(system: str) -> list[str]:
    """The lines an heir types, for "windows" or "posix" (macOS and Linux)."""
    text = CARD.read_text(encoding="utf-8")
    _, windows = text.split("\nON WINDOWS\n")
    windows, posix = windows.split("\nON A MAC, OR WITH LINUX\n")
    posix, _ = posix.split("\nAFTER THAT\n")
    part = {"windows": windows, "posix": posix}[system]
    return [line.strip() for line in part.splitlines()
            if line.startswith(" " * 7)]
