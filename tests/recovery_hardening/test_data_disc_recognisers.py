"""Each recogniser takes a data disc built from the stated list (#969).

``lcsas.staging.data_disc_contents`` states what a data disc carries,
and gives its ``volume_info.json`` a ``"type": "data"`` (the META disc's
says ``"meta"``).  Old data discs, already burned, have no type key.
Here a disc is built from the list (``_data_disc.py``) with the key and
without it, and:

* restore.sh takes it as a data disc, reads its label, and uses its copy
  of the backup set over an older disc's;
* tier 1 (``disc_locator.c``) names it by its label;
* restore.bat does the same under wine
  (``test_restore_bat_journey_wine.py``,
  ``test_a_data_disc_from_the_stated_list_is_the_newest``).

The stage code checks a staged tree against the same list before it
masters the ISO image (``BurnOrchestrator._stage_single_volume``).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from lcsas.staging.data_disc_contents import (
    META_ONLY,
    RECOGNISED_BY,
    VOLUME_TYPE,
    missing_data_disc_contents,
    required_data_disc_paths,
)

from ._data_disc import data_disc, fill_from_list, write_volume_info
from .test_restore_sh_journey import (
    DOCS,
    DOCS_ID,
    GOOD_PW,
    _env,
    _run,
    _runs,
    _set,
    _two_sets,
)
from .test_tier1_auto_mount import _Run, _setup
from .test_tier1_rescan import _require_binary, _verify_restore

OLDER = "LCSAS_TEST_TINY_2026_0001"
NEWER = "LCSAS_TEST_TINY_2026_0002"


# ── The list itself ─────────────────────────────────────────────────


def test_the_list_holds_what_each_recogniser_keys_on() -> None:
    listed = {p.rstrip("/") for p in required_data_disc_paths(["s"])}
    for recogniser, keys in RECOGNISED_BY.items():
        assert set(keys) <= listed, recogniser
    assert VOLUME_TYPE == "data"


def test_the_check_names_what_is_missing_and_meta_only_files(
        tmp_path: Path) -> None:
    disc = data_disc(tmp_path / "disc", NEWER, ["s1"])
    assert missing_data_disc_contents(disc, ["s1"], test_media=True) == []
    # Production media carry the LCSAS source too.
    assert missing_data_disc_contents(disc, ["s1"]) == ["missing lcsas_src/"]
    (disc / "catalog.db").unlink()
    (disc / "metadata" / "s1" / "keys").rmdir()
    (disc / "metadata" / "s1" / "LCSAS_PACKS.txt").unlink()  # #1231
    sentinel = disc / META_ONLY[0]
    sentinel.parent.mkdir(parents=True)
    sentinel.write_text("#!/bin/sh\n")
    got = missing_data_disc_contents(disc, ["s1", "s2"], test_media=True)
    assert "missing catalog.db" in got
    assert "missing metadata/s1/keys/" in got
    assert "missing metadata/s2/config" in got
    assert "missing metadata/s1/LCSAS_PACKS.txt" in got
    assert any(p.startswith(f"{META_ONLY[0]} is a META disc file")
               for p in got), got


def test_volume_info_json_says_data(tmp_path: Path) -> None:
    write_volume_info(tmp_path, NEWER)
    info = json.loads((tmp_path / "volume_info.json").read_text())
    assert info["type"] == "data" and info["label"] == NEWER


# ── restore.sh ──────────────────────────────────────────────────────


@pytest.mark.parametrize("typed", [True, False], ids=["typed", "old-untyped"])
@pytest.mark.parametrize("with_txt", [True, False],
                         ids=["VOLUME_INFO.txt", "json-label-only"])
def test_restore_sh_takes_a_disc_from_the_list(
        tmp_path: Path, typed: bool, with_txt: bool) -> None:
    """The newer disc's copy of the set wins: restore.sh took both for
    data discs and read both labels (from VOLUME_INFO.txt, else from
    volume_info.json), whether or not the JSON has a type key."""
    recovery = _two_sets(tmp_path)
    media = tmp_path / "media"
    old = data_disc(media / "AAA", OLDER, [DOCS_ID], typed=typed)
    new = data_disc(media / "ZZZ", NEWER, [DOCS_ID], typed=typed)
    for disc, tag in ((old, "old"), (new, "new")):
        _set(disc, DOCS_ID, DOCS, tag=tag)
        if not with_txt:
            (disc / "VOLUME_INFO.txt").unlink()
    # The older disc's catalog is the newer file: only the labels rank.
    os.utime(old / "catalog.db", (2_000_000_000, 2_000_000_000))
    os.utime(new / "catalog.db", (1_000_000_000, 1_000_000_000))
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS))
    assert res.returncode == 0, res.stderr
    assert f"repo={new}/metadata/{DOCS_ID} " in _runs(tmp_path)[0], res.stderr


# ── tier 1 (disc_locator.c) ─────────────────────────────────────────


@pytest.mark.parametrize("typed", [True, False], ids=["typed", "old-untyped"])
def test_tier1_names_a_disc_from_the_list(tmp_path: Path, typed: bool) -> None:
    """The disc rescanned after ENTER is named by the label in its
    volume_info.json, with or without the type key."""
    _require_binary()
    cmd, staged, mount_parent, target, files = _setup(tmp_path)
    write_volume_info(staged, NEWER, typed=typed)
    fill_from_list(staged, [])
    run = _Run(cmd + ["--auto-mount", "off"])
    try:
        run.wait_for_prompt()
        os.rename(staged, mount_parent / staged.name)
        run.type("\n")
        rc = run.finish()
    finally:
        run.reap()
    out = run.output()
    assert rc == 0, f"binary exited {rc}:\n{out}"
    _verify_restore(target, files)
    assert f"[lcsas-restore] mounted the disc labelled {NEWER} at " in out, out
    assert "mounted the META disc" not in out, out
