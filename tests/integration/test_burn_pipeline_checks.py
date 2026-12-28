"""#1098: the stage's post-master checks, with the real tools.

Real rustic repositories, real xorriso and (on CD700) real dvdisaster,
through ``BurnOrchestrator.stage`` as ``lcsas stage`` runs it:

- a good stage passes the pack read-back (every pack in the ISO hashes
  to its ID, located with ``xorriso -exec report_lba``);
- a pack overwritten in place after ``stage_packs`` checked it (the
  staged file is the mirror's inode) fails the stage, and nothing
  burnable is left;
- on CD700 (TEST_TINY gets no ECC) real dvdisaster augments the ISO and
  the RS03 check passes on it, and fails on the same image with its ECC
  header zeroed or cut short;
- ``burn_iso`` streams real xorriso's output while it burns (to a
  ``stdio:`` file target: no drive needed);
- ``meta build --iso``'s image has its label and RS03 data (#1223).
"""
from __future__ import annotations

import hashlib
import logging
import platform
from pathlib import Path

import pytest

from lcsas.burn.iso_checks import (
    EccMissingError,
    IsoPackError,
    check_rs03_augmented,
)
from lcsas.burn.orchestrator import BurnOrchestrator
from lcsas.config.media import MediaType
from lcsas.ecc.dvdisaster import (
    LcsasEccRunner,
    SubprocessDVDisasterRunner,
    smallest_fitting_medium_bytes,
)
from lcsas.iso.xorriso import SubprocessXorrisoRunner
from lcsas.meta.image import write_meta_image
from lcsas.utils.hashing import sha256_file
from tests.integration.scratch_install import ScratchInstall

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_rustic,
    pytest.mark.requires_xorriso,
]


@pytest.fixture
def inst(tmp_path: Path) -> ScratchInstall:
    inst = ScratchInstall(tmp_path, repos=("alpha",))
    inst.backup("alpha", "f1.bin", size=60000)
    inst.add_repos()
    assert inst.lcsas("scan") == 0
    return inst


def _pack_ids(inst: ScratchInstall) -> set[str]:
    return {str(r[0]) for r in inst.query("SELECT sha256 FROM packs")}


def _spy_extents(orch: BurnOrchestrator) -> list[dict[str, object]]:
    """Record what the real ``file_extents`` returns."""
    seen: list[dict[str, object]] = []
    real = orch._xorriso.file_extents  # type: ignore[attr-defined]

    def _spy(iso_path, iso_dir="/data", timeout=600):
        out = real(iso_path, iso_dir, timeout)
        seen.append(out)
        return out

    orch._xorriso.file_extents = _spy  # type: ignore[attr-defined]
    return seen


def test_a_good_stage_reads_every_pack_back(inst: ScratchInstall) -> None:
    packs = _pack_ids(inst)
    assert packs
    with inst.orchestrator() as orch:
        seen = _spy_extents(orch)
        result = orch.stage()
    [manifest] = result.manifests
    [listing] = seen
    assert {Path(p).name for p in listing} == packs
    assert manifest.iso_path is not None and manifest.iso_path.is_file()


def test_a_pack_changed_after_staging_fails_the_stage(
    inst: ScratchInstall,
) -> None:
    with inst.orchestrator() as orch:
        real_create = orch._xorriso.create_iso
        changed: list[str] = []

        def _create(source_dir, output_iso, volume_label, **kw):
            # A writer touches the mirror between stage_packs' hash and
            # xorriso's read: overwrite in place, so the staged hardlink
            # (the mirror's inode) changes too.
            victim = next(p for p in sorted((source_dir / "data").rglob("*"))
                          if p.is_file())
            with open(victim, "r+b") as f:
                f.seek(100)
                f.write(b"\xff" * 16)
            changed.append(victim.name)
            return real_create(source_dir, output_iso, volume_label, **kw)

        orch._xorriso.create_iso = _create  # type: ignore[method-assign]
        with pytest.raises(IsoPackError, match="do not match") as exc:
            orch.stage()
    assert changed and changed[0][:12] in str(exc.value)
    assert inst.labels() == []
    assert not list(inst.staging.rglob("*.iso"))
    assert not list(inst.staging.rglob("*.unfinished"))


@pytest.mark.requires_dvdisaster
def test_a_cd700_stage_gets_rs03_and_the_check_sees_it(
    inst: ScratchInstall,
) -> None:
    with inst.orchestrator() as orch:
        dvd = orch._dvdisaster
        real_augment = dvd.augment_iso
        data_sizes: list[int] = []

        def _augment(iso_path, *a, **kw):
            data_sizes.append(Path(iso_path).stat().st_size)
            return real_augment(iso_path, *a, **kw)

        dvd.augment_iso = _augment  # type: ignore[method-assign]
        seen = _spy_extents(orch)
        result = orch.stage(media_type=MediaType.CD700)
    [manifest] = result.manifests
    [data] = data_sizes
    iso = manifest.iso_path
    assert iso is not None
    # The real augmented image: the exact RS03 size, and the pack
    # read-back ran on it after ECC.
    assert manifest.iso_size_bytes == smallest_fitting_medium_bytes(data)
    assert {Path(p).name for p in seen[0]} == _pack_ids(inst)
    check_rs03_augmented(iso, data, manifest.volume_label)

    with open(iso, "r+b") as f:  # the ECC header zeroed
        f.seek(data)
        f.write(b"\x00" * 16)
    with pytest.raises(EccMissingError, match="no RS03 header"):
        check_rs03_augmented(iso, data, manifest.volume_label)
    with open(iso, "r+b") as f:  # cut short
        f.truncate(data + 10 * 2048)
    with pytest.raises(EccMissingError, match="bytes, not the"):
        check_rs03_augmented(iso, data, manifest.volume_label)


def test_burn_iso_streams_real_xorriso_output(
    inst: ScratchInstall, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    with inst.orchestrator() as orch:
        [manifest] = orch.stage().manifests
        iso = manifest.iso_path
        assert iso is not None
        disc = tmp_path / "disc.img"
        with caplog.at_level(logging.INFO, logger="lcsas"):
            orch._xorriso.burn_iso(iso, f"stdio:{disc}", progress_interval=0)
    text = caplog.text
    # xorriso's own lines reach the log as the burn runs.  No "MB
    # written" check: a 1 MB image can finish before xorriso's first
    # progress line (CI does); tests/unit/test_burn_iso_progress.py
    # covers those lines.
    assert "xorriso: Beginning to write data track." in text, text
    assert "completed successfully" in text, text
    data = iso.read_bytes()
    with open(disc, "rb") as f:
        burned = f.read(len(data))
    assert hashlib.sha256(burned).digest() == hashlib.sha256(data).digest()


@pytest.mark.requires_dvdisaster
def test_the_meta_image_has_its_label_and_can_be_repaired(
    tmp_path: Path,
) -> None:
    """#1223: ``meta build --iso`` with the real tools: the label an heir
    looks for, RS03 error correction, and the disc's own ``lcsas-ecc``
    repairs a damaged image from it."""
    ecc_bin = (Path(__file__).resolve().parents[2]
               / "recovery" / "bin" / "x86_64" / "lcsas-ecc")
    if platform.machine() != "x86_64" or not ecc_bin.is_file():
        pytest.skip("the committed x86_64 lcsas-ecc does not run here")
    tree = tmp_path / "meta"
    tree.mkdir()
    (tree / "restore.sh").write_text("#!/bin/sh\n")
    (tree / "blob.bin").write_bytes(bytes(range(256)) * 4096)
    iso = tmp_path / "meta.iso"
    write_meta_image(tree, iso, SubprocessXorrisoRunner(),
                     SubprocessDVDisasterRunner())
    assert sorted(p.name for p in tmp_path.iterdir()) == ["meta", "meta.iso"]
    with open(iso, "rb") as f:
        f.seek(16 * 2048 + 40)
        assert f.read(32).decode("ascii").strip() == "LCSAS_META"

    good = sha256_file(iso)
    with open(iso, "r+b") as f:  # eight sectors lost
        f.seek(100 * 2048)
        f.write(b"\xff" * (8 * 2048))
    assert sha256_file(iso) != good
    assert LcsasEccRunner(str(ecc_bin)).repair_iso(iso) is True
    assert sha256_file(iso) == good
