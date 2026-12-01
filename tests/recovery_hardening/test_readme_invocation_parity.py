"""Hardening test #2: META start page ↔ restore.sh invocation parity.

The start page on the META disc (START_HERE.txt; README_RESTORE, which
also showed the command, was retired in #1008) must document the same
invocation form that `restore.sh` actually accepts.  A page that
documents a flag ``restore.sh`` no longer parses sends operators into an
error.  This test fails the build if a retired flag leaks back in.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from lcsas.meta.builder import MetaVolumeBuilder

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def start_here(tmp_path_factory: pytest.TempPathFactory) -> str:
    """The META disc's START_HERE.txt as the builder renders it."""
    out = tmp_path_factory.mktemp("meta")
    return MetaVolumeBuilder(out)._render_meta_start_here(None)


# Patterns that indicate a retired flag is being documented for
# `restore.sh`.  --key, --target and --repo were renamed in #934 (the
# script now refuses them); the legacy bash drivers that accepted
# --isos (restore_legacy.sh, restore-auto.sh) were retired in #689.
FORBIDDEN_INVOCATIONS = [
    r"\brestore\.sh\s+--key\b",
    r"\brestore\.sh\s+--repo\b",
    r"\brestore\.sh\s+--target\b",
    r"\brestore\.sh\s+--isos\b",
    r"\./restore\.sh\s+--key\b",
    r"\./restore\.sh\s+--repo\b",
    r"\./restore\.sh\s+--target\b",
    r"\./restore\.sh\s+--isos\b",
]


@pytest.mark.parametrize("pattern", FORBIDDEN_INVOCATIONS)
def test_start_here_no_obsolete_flag_ux(start_here: str, pattern: str) -> None:
    matches = re.findall(pattern, start_here)
    assert not matches, (
        f"START_HERE.txt documents a retired flag for restore.sh "
        f"({pattern!r}) -- restore.sh takes --restore-folder DIR, "
        f"--snapshot ID, --backup-set NAME and --password-file FILE."
    )


def test_start_here_shows_the_one_start_command(start_here: str) -> None:
    """The page shows how restore.sh is started: the estate card's
    command, with no flag (#1001: the script asks for the folder), and
    the mount for a disc that does not open by itself."""
    lines = [line.strip() for line in start_here.splitlines()]
    assert "sh /media/$USER/LCSAS_META/restore.sh" in lines, (
        "START_HERE.txt does not show the start command -- operators "
        "won't know how to call restore.sh."
    )
    assert "sudo mount /dev/sr0 /mnt" in lines
    assert not [ln for ln in lines if re.search(r"restore\.sh\s+--", ln)]


def test_recovery_scripts_restore_documents_restore_folder() -> None:
    """Sanity: the real script's usage line documents --restore-folder."""
    script = REPO_ROOT / "recovery" / "scripts" / "restore.sh"
    src = script.read_text()
    # The script's own usage line should mention --restore-folder.
    assert re.search(r"usage:.*--restore-folder", src), (
        "recovery/scripts/restore.sh no longer documents --restore-folder "
        "in its usage line -- its CLI may have changed in a way "
        "that contradicts what START_HERE.txt documents."
    )
