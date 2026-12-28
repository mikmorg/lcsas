"""#1223: ``lcsas meta build --iso FILE`` makes the META disc's ISO image.

The guides gave a hand-typed xorriso line: a mistyped label made a disc
nobody is told to look for, and the image had no error correction.  The
tools are faked here; tests/integration/test_burn_pipeline_checks.py makes
a real image.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.burn.iso_checks import RS03_HEADER_MAGIC
from lcsas.cli.commands import meta as meta_cmd
from lcsas.cli.main import main
from lcsas.ecc.dvdisaster import (
    RS03_SECTOR_BYTES,
    SubprocessDVDisasterRunner,
    smallest_fitting_medium_bytes,
)
from lcsas.exceptions import BinaryError
from lcsas.iso.xorriso import (
    XORRISO_DEFAULT_PADDING_BYTES,
    SubprocessXorrisoRunner,
)
from lcsas.meta.builder import MetaVolumeBuilder

_DATA = 200 * RS03_SECTOR_BYTES


class _Tools:
    """Stands in for the build, the check, xorriso and dvdisaster, and
    records the order they run in."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[str] = []
        self.labels: list[str] = []
        self.paddings: list[int | None] = []
        self.data = _DATA
        self.gate_missing: list[str] = []
        self.verify_rc = 0
        self.ecc_works = True
        tools = self

        def build(builder: MetaVolumeBuilder) -> Path:
            tools.calls.append("build")
            builder.output_dir.mkdir(parents=True, exist_ok=True)
            (builder.output_dir / "restore.sh").write_text("#!/bin/sh\n")
            return builder.output_dir

        def verify(args: object) -> int:
            tools.calls.append(f"verify strict={args.strict}")  # type: ignore[attr-defined]
            return tools.verify_rc

        def create_iso(
            _self: object, source: Path, output: Path, label: str,
            expected_bytes: int = 0, padding_bytes: int | None = None,
        ) -> Path:
            assert (source / "restore.sh").is_file()
            tools.calls.append("xorriso")
            tools.labels.append(label)
            tools.paddings.append(padding_bytes)
            size = tools.data
            if padding_bytes is not None:
                size += padding_bytes - XORRISO_DEFAULT_PADDING_BYTES
            with open(output, "wb") as f:
                f.truncate(size)
            return output

        def augment_iso(_self: object, iso: Path) -> None:
            tools.calls.append("dvdisaster")
            if not tools.ecc_works:
                return
            data = iso.stat().st_size
            with open(iso, "r+b") as f:  # sparse
                f.truncate(smallest_fitting_medium_bytes(data))
                f.seek(data)
                f.write(RS03_HEADER_MAGIC)

        monkeypatch.setattr(MetaVolumeBuilder, "build", build)
        monkeypatch.setattr(MetaVolumeBuilder, "changed_tier1_binaries",
                            lambda self: [])
        monkeypatch.setattr(MetaVolumeBuilder, "unlisted_recovery_files",
                            lambda self: [])
        monkeypatch.setattr(MetaVolumeBuilder, "missing_required_contents",
                            lambda self: tools.gate_missing)
        monkeypatch.setattr(MetaVolumeBuilder, "missing_recommended_contents",
                            lambda self: [])
        monkeypatch.setattr(meta_cmd, "cmd_meta_verify", verify)
        monkeypatch.setattr(SubprocessXorrisoRunner, "create_iso", create_iso)
        monkeypatch.setattr(SubprocessDVDisasterRunner, "augment_iso",
                            augment_iso)


@pytest.fixture
def tools(monkeypatch: pytest.MonkeyPatch) -> _Tools:
    # Hashing 700 MB of zeros is not this test's business.
    monkeypatch.setattr("lcsas.utils.hashing.sha256_file",
                        lambda _path: "f" * 64)
    return _Tools(monkeypatch)


def _build(tmp_path: Path, *extra: str) -> int:
    return main(["meta", "build", "--output", str(tmp_path / "meta"),
                 "--iso", str(tmp_path / "meta.iso"), *extra])


def _names(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir())


def test_the_image_is_made_after_every_check(
    tools: _Tools, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level("INFO"):
        assert _build(tmp_path) == 0
    assert tools.calls == ["build", "verify strict=True", "xorriso",
                           "dvdisaster"]
    assert tools.labels == ["LCSAS_META"]
    assert _names(tmp_path) == ["meta", "meta.iso"]
    assert (tmp_path / "meta.iso").stat().st_size == (
        smallest_fitting_medium_bytes(_DATA))
    assert f"SHA-256:   {'f' * 64}" in caplog.text
    assert f"lcsas burn-iso {tmp_path / 'meta.iso'}" in caplog.text


def test_an_image_near_a_cds_size_is_padded_for_its_error_correction(
    tools: _Tools, tmp_path: Path,
) -> None:
    """#732: just under the size of a CD, RS03 would have 8 of 255
    sectors.  The META disc is close to that size."""
    tools.data = 700_000_000 // RS03_SECTOR_BYTES * RS03_SECTOR_BYTES
    assert smallest_fitting_medium_bytes(tools.data) < 800_000_000
    assert _build(tmp_path) == 0
    assert tools.labels == ["LCSAS_META", "LCSAS_META"]
    assert tools.paddings[0] is None
    assert (tmp_path / "meta.iso").stat().st_size > 4_000_000_000


@pytest.mark.parametrize("fault", ["gate", "verify", "ecc"])
def test_no_image_is_left_when_something_is_wrong(
    tools: _Tools, tmp_path: Path, fault: str,
) -> None:
    if fault == "gate":
        tools.gate_missing = ["restore.bat"]
    elif fault == "verify":
        tools.verify_rc = 1
    else:
        tools.ecc_works = False
    assert _build(tmp_path) == 1
    assert _names(tmp_path) == ["meta"]
    assert ("xorriso" in tools.calls) is (fault == "ecc")


def test_a_missing_tool_stops_it_before_the_build(
    tools: _Tools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(xorriso: object, dvdisaster: object, *, apply_ecc: bool) -> None:
        assert apply_ecc
        raise BinaryError("Required tool 'dvdisaster' not found on PATH.")

    monkeypatch.setattr("lcsas.burn.tool_versions.check_tool_versions", refuse)
    assert _build(tmp_path) == 1
    assert tools.calls == []


@pytest.mark.parametrize(("iso", "words"), [
    ("there.iso", "is already there"),
    ("nowhere/meta.iso", "there is no folder"),
    ("meta/meta.iso", "inside the output folder"),
])
def test_a_path_that_cannot_work_stops_it_before_the_build(
    tools: _Tools, tmp_path: Path, iso: str, words: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    (tmp_path / "there.iso").write_bytes(b"another image")
    (tmp_path / "meta").mkdir()
    assert main(["meta", "build", "--output", str(tmp_path / "meta"),
                 "--iso", str(tmp_path / iso)]) == 1
    assert words in caplog.text and "Nothing was built" in caplog.text
    assert tools.calls == []
    assert (tmp_path / "there.iso").read_bytes() == b"another image"


def test_without_iso_nothing_more_is_run(tools: _Tools, tmp_path: Path) -> None:
    assert main(["meta", "build", "--output", str(tmp_path / "meta")]) == 0
    assert tools.calls == ["build"]
