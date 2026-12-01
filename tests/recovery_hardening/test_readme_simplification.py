"""Hardening test: the META disc's start text stays simple (Unit 5).

Two friction points in the blind-restore transcript came from the
operator-facing recovery README (README_RESTORE, retired in #1008: the
META disc's START_HERE.txt covers it, with recovery/docs/RESTORE.txt):

1. The recipe told users to ``sudo mount`` then ``cp -r /mnt/meta
   /tmp/lcsas-meta`` then ``cd`` then ``umount`` before running
   ``restore.sh``.  That manual relocation step is redundant —
   ``recovery/scripts/restore.sh`` has its own ``relocate_to_ram``
   logic that handles the read-only-media case automatically.

2. ``Ctrl+Z`` + ``fg`` to swap discs: after ``fg`` at the hidden
   password question the terminal showed the password as it was typed
   (#966).

This file fails the build if either regression returns to the text an
heir starts from (START_HERE.txt on the META disc, RESTORE.txt), or if
the ``LCSAS_NO_RELOCATE`` override stops being documented.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from lcsas.meta.builder import MetaVolumeBuilder

REPO_ROOT = Path(__file__).resolve().parents[2]
RESTORE_TXT = REPO_ROOT / "recovery" / "docs" / "RESTORE.txt"


@pytest.fixture(scope="module")
def pages(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    out = tmp_path_factory.mktemp("meta")
    start = MetaVolumeBuilder(out)._render_meta_start_here(None)
    return {
        "START_HERE.txt": start,
        "RESTORE.txt": RESTORE_TXT.read_text(encoding="utf-8"),
    }


def test_no_manual_cp(pages: dict[str, str]) -> None:
    """The old 4-step ``cp -r /mnt/meta /tmp/lcsas-meta`` recipe is gone."""
    bad = [name for name, text in pages.items() if "cp -r /mnt" in text]
    assert not bad, (
        f"{bad} document the obsolete `cp -r /mnt ...` manual-relocation "
        "recipe — restore.sh's relocate_to_ram logic handles this "
        "automatically."
    )


def test_relocate_override_is_documented(pages: dict[str, str]) -> None:
    """Advanced users need to know about the ``LCSAS_NO_RELOCATE`` escape hatch."""
    assert "LCSAS_NO_RELOCATE" in pages["RESTORE.txt"], (
        "RESTORE.txt does not mention the LCSAS_NO_RELOCATE override — "
        "operators who need to skip the auto-relocation (tests, dev, "
        "running from a pre-copied dir) will not know it exists."
    )


def test_no_ctrl_z_disc_swap(pages: dict[str, str]) -> None:
    """#966 item 8: Ctrl+Z, a disc swap, then ``fg`` at the hidden
    password question left the terminal showing the password as it was
    typed.  No start text suggests Ctrl+Z."""
    # "Ctrl+Z", "Ctrl-Z", "ctrl z", and the like.
    bad = [name for name, text in pages.items()
           if re.search(r"ctrl[\s+\-]?z", text, re.IGNORECASE)]
    assert not bad, f"{bad} suggest Ctrl+Z: after fg the password echoes"
