"""#1098 item 2: after RS03 is added, the stage checks it is there.

An augmented image is exactly ``smallest_fitting_medium_bytes`` of the
ISO it was made from, with dvdisaster's ECC header in the sector right
after the ISO data.  A runner that exits 0 without writing the parity
(or writes part of it) used to leave a disc with no bit-rot protection.
"""

from __future__ import annotations

import subprocess
from collections import namedtuple
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from lcsas.burn import iso_checks
from lcsas.burn.iso_checks import (
    RS03_HEADER_MAGIC,
    EccMissingError,
    check_rs03_augmented,
)
from lcsas.burn.operator import NullOperatorPrompt
from lcsas.burn.orchestrator import BurnOrchestrator
from lcsas.config.media import MediaType
from lcsas.db.connection import get_memory_connection
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all
from lcsas.db.volumes import list_volumes
from lcsas.ecc.dvdisaster import (
    SubprocessDVDisasterRunner,
    smallest_fitting_medium_bytes,
)
from tests.unit.test_session_pipeline import _make_config, _seed_packs

# tests/unit/conftest.py stubs the check for other unit tests; these put
# the real one back.
_REAL_CHECK = BurnOrchestrator._check_ecc_added


@pytest.fixture(autouse=True)
def _real_check(monkeypatch):
    monkeypatch.setattr(BurnOrchestrator, "_check_ecc_added", _REAL_CHECK)

_DATA = 380_928  # a real small ISO (186 sectors)
_CD_RS03 = 735_836_160  # what dvdisaster 0.79.10 made of it


def _augmented(path: Path, data: int, size: int, header: bytes) -> Path:
    """A sparse stand-in for an augmented image."""
    with open(path, "wb") as f:
        f.truncate(size)
        f.seek(data)
        f.write(header)
    return path


class TestCheckRs03Augmented:
    def test_the_layout_dvdisaster_writes_passes(self, tmp_path):
        assert smallest_fitting_medium_bytes(_DATA) == _CD_RS03
        iso = _augmented(tmp_path / "a.iso", _DATA, _CD_RS03,
                         RS03_HEADER_MAGIC + b"\x00\x00\x00\x01")
        check_rs03_augmented(iso, _DATA, "VOL_1")

    def test_an_image_not_augmented_is_refused(self, tmp_path):
        iso = tmp_path / "a.iso"
        iso.write_bytes(b"\x00" * _DATA)
        with pytest.raises(EccMissingError, match="not the 735,836,160") as exc:
            check_rs03_augmented(iso, _DATA, "VOL_1")
        assert "VOL_1" in str(exc.value)
        assert "dvdisaster" in exc.value.recovery_hint

    def test_a_short_image_is_refused(self, tmp_path):
        iso = _augmented(tmp_path / "a.iso", _DATA, _CD_RS03 - 2048,
                         RS03_HEADER_MAGIC)
        with pytest.raises(EccMissingError, match="bytes, not the"):
            check_rs03_augmented(iso, _DATA, "VOL_1")

    def test_padding_with_no_header_is_refused(self, tmp_path):
        iso = _augmented(tmp_path / "a.iso", _DATA, _CD_RS03, b"\x00" * 16)
        with pytest.raises(EccMissingError, match="no RS03 header"):
            check_rs03_augmented(iso, _DATA, "VOL_1")


# -- through stage() on ECC media -----------------------------------------------

_Usage = namedtuple("_Usage", "total used free")
_SMALL_RS03 = 64 * 1024  # stands in for a full medium in these tests


class _Dvdisaster(SubprocessDVDisasterRunner):
    """The real runner class (so the check applies), no binary run."""

    def __init__(self, *, add_ecc: bool) -> None:
        super().__init__()
        self.add_ecc = add_ecc
        self.sizes: list[int] = []

    def augment_iso(self, iso_path, timeout=7200):
        data = Path(iso_path).stat().st_size
        self.sizes.append(data)
        if self.add_ecc:  # else: exits 0 having written nothing
            _augmented(Path(iso_path), data,
                       iso_checks.smallest_fitting_medium_bytes(data),
                       RS03_HEADER_MAGIC)


@pytest.fixture
def cd700(tmp_path, monkeypatch):
    # CD700 budgets a 737 MB image; the fake ISO is 2 KB.
    monkeypatch.setattr("lcsas.burn.orchestrator.shutil.disk_usage",
                        lambda _p: _Usage(10**13, 0, 10**13))
    monkeypatch.setattr(iso_checks, "smallest_fitting_medium_bytes",
                        lambda n: _SMALL_RS03)
    config = _make_config(tmp_path, num_repos=1, media=MediaType.CD700)
    conn = get_memory_connection()
    create_all(conn)
    for name in config.repositories:
        register_repo(conn, name, name.title(),
                      str(config.repositories[name].mirror_path))
    _seed_packs(conn, config, num_packs=2, pack_size=50)
    xorriso = MagicMock()

    def _create_iso(source_dir, output_iso, volume_label, **kwargs):
        Path(output_iso).write_bytes(b"\x00" * 2048)
        return Path(output_iso)

    xorriso.create_iso.side_effect = _create_iso
    yield config, conn, xorriso
    conn.close()


def test_stage_passes_when_ecc_is_there(cd700):
    config, conn, xorriso = cd700
    dvd = _Dvdisaster(add_ecc=True)
    orch = BurnOrchestrator(config, conn, xorriso, dvd,
                            prompt=NullOperatorPrompt())
    [manifest] = orch.stage().manifests
    assert dvd.sizes == [2048]
    assert manifest.iso_size_bytes == _SMALL_RS03


def test_stage_fails_when_the_runner_added_no_ecc(cd700):
    config, conn, xorriso = cd700
    orch = BurnOrchestrator(config, conn, xorriso, _Dvdisaster(add_ecc=False),
                            prompt=NullOperatorPrompt())
    with pytest.raises(EccMissingError):
        orch.stage()
    assert list_volumes(conn) == []
    assert not list(config.staging_path.rglob("*.iso"))


def test_a_failed_augment_leaves_no_image(cd700, monkeypatch):
    """#1228: dvdisaster works on the unfinished image itself, so a run
    that fails leaves it half done: the stage removes it, and there is
    never a <label>.iso."""
    config, conn, xorriso = cd700
    images = []

    def _half_done(cmd, **_kw):
        image = Path(cmd[cmd.index("-i") + 1])
        images.append(image)
        with open(image, "ab") as fh:
            fh.write(b"x" * 4096)
        assert not image.with_suffix(".iso").exists()
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr("lcsas.ecc.dvdisaster.subprocess.run", _half_done)
    orch = BurnOrchestrator(config, conn, xorriso,
                            SubprocessDVDisasterRunner(),
                            prompt=NullOperatorPrompt())
    with pytest.raises(subprocess.CalledProcessError):
        orch.stage()
    [image] = images
    assert image.suffix == ".unfinished"
    left = [p for p in config.staging_path.rglob("*")
            if p.suffix in (".iso", ".unfinished", ".tmp")]
    assert left == []
    assert conn.execute("SELECT COUNT(*) FROM volumes").fetchone()[0] == 0
