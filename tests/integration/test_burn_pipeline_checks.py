"""#1098: the stage's post-master checks, with the real tools.

Real rustic repositories, real xorriso and (on CD700) real dvdisaster,
through ``BurnOrchestrator.stage`` as ``lcsas stage`` runs it:

- a good stage passes the pack read-back (every pack in the ISO hashes
  to its ID, located with ``xorriso -exec report_lba``);
- a pack overwritten in place after ``stage_packs`` checked it (the
  staged file is the mirror's inode) fails the stage, and nothing
  burnable is left.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.burn.iso_checks import IsoPackError
from lcsas.burn.orchestrator import BurnOrchestrator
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
