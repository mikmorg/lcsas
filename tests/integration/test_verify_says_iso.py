"""#1005: ``lcsas verify`` without ``--disc`` says that it read no disc.

``lcsas verify LABEL`` and ``lcsas verify --all`` check the ISO image in
the staging area.  They printed ``ECC verify: PASS`` and ``2 passed``,
and no line said that no disc was read, so an owner checking a damaged
disc read PASS; once the ISO was cleaned away, ``ISO file not found``
read as the disc failing.

A real install: real rustic, ISOs mastered by xorriso and checked by
whatever ECC tool the host has.  The disc check reads the volume's own
ISO file as the drive (``--device``), so nothing here touches a real
drive.
"""
from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.integration.scratch_install import ScratchInstall

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_rustic,
    pytest.mark.requires_xorriso,
]


class _World:
    def __init__(self, root: Path) -> None:
        inst = ScratchInstall(root / "install", repos=("family",))
        inst.backup("family", "a.bin")
        inst.add_repos()
        assert inst.lcsas("scan") == 0
        assert inst.lcsas("stage") == 0
        for session in inst.sessions():
            inst.mark_burned(session)
        self.inst = inst
        (self.label,) = inst.labels()
        self.iso = inst.disc_trees()[self.label].parent / f"{self.label}.iso"
        assert self.iso.is_file()


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> _World:
    return _World(tmp_path_factory.mktemp("verify-says-iso"))


@pytest.fixture
def iso_gone(world: _World) -> Iterator[None]:
    """The ISO cleaned out of the staging area, as after ``stage --clean``."""
    away = world.iso.with_suffix(".away")
    world.iso.rename(away)
    try:
        yield
    finally:
        away.rename(world.iso)


def _run(
    world: _World, caplog: pytest.LogCaptureFixture, *argv: str,
) -> tuple[int, list[str]]:
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc = world.inst.lcsas("verify", *argv)
    return rc, [r.getMessage() for r in caplog.records]


def test_one_volume_iso_check_ends_by_saying_no_disc_was_read(
    world: _World, caplog: pytest.LogCaptureFixture,
) -> None:
    rc, lines = _run(world, caplog, world.label)
    assert rc == 0, lines
    assert f"Verifying ISO: {world.iso}" in lines
    assert lines[-1] == (
        "Checked the ISO image in the staging area. No disc was read. "
        f"To read a disc back: lcsas verify {world.label} --disc "
        "[--location NAME]"
    )


def test_an_iso_named_with_iso_is_named_in_the_line(
    world: _World, caplog: pytest.LogCaptureFixture,
) -> None:
    rc, lines = _run(world, caplog, world.label, "--iso", str(world.iso))
    assert rc == 0, lines
    assert lines[-1] == (
        f"Checked the ISO image at {world.iso}. No disc was read. "
        f"To read a disc back: lcsas verify {world.label} --disc "
        "[--location NAME]"
    )


def test_all_iso_check_ends_by_saying_no_disc_was_read(
    world: _World, caplog: pytest.LogCaptureFixture,
) -> None:
    rc, lines = _run(world, caplog, "--all")
    assert rc == 0, lines
    assert "Verification complete: 1 passed, 0 failed, 0 skipped" in lines
    assert lines[-1] == (
        "Checked the ISO images in the staging area. No disc was read. "
        "To read the discs back: lcsas verify --all --disc"
    )


def test_all_at_a_location_keeps_the_location_in_the_command(
    world: _World, caplog: pytest.LogCaptureFixture,
) -> None:
    rc, lines = _run(world, caplog, "--all", "--location", "Home_Shelf")
    assert rc == 0, lines
    assert lines[-1].endswith(
        "To read the discs back: lcsas verify --all --disc "
        "--location Home_Shelf"
    )


def test_a_missing_iso_does_not_read_as_a_failed_disc(
    world: _World, iso_gone: None, caplog: pytest.LogCaptureFixture,
) -> None:
    rc, lines = _run(world, caplog, world.label)
    assert rc == 1
    assert lines == [
        f"ISO file not found: {world.iso}",
        f"No disc was read. To read a disc back: lcsas verify {world.label} "
        "--disc [--location NAME]",
    ]


def test_all_with_every_iso_gone_says_no_disc_was_read(
    world: _World, iso_gone: None, caplog: pytest.LogCaptureFixture,
) -> None:
    rc, lines = _run(world, caplog, "--all")
    assert rc == 1
    assert "No volumes were actually verified (all skipped)." in lines
    # Nothing was checked, so the line does not claim an ISO was.
    assert lines[-1] == (
        "No disc was read. To read the discs back: lcsas verify --all --disc"
    )


def test_a_disc_check_does_not_carry_the_line(
    world: _World, caplog: pytest.LogCaptureFixture,
) -> None:
    """``--disc`` reads the "drive" (here the volume's own ISO file)."""
    rc, lines = _run(
        world, caplog, world.label, "--disc", "--device", str(world.iso),
    )
    assert rc == 0, lines
    assert "  Device hash verify: PASS" in lines
    text = "\n".join(lines)
    assert "No disc was read" not in text
    assert "Checked the ISO image" not in text
