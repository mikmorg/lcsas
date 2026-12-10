"""#1098 item 1: the packs inside a mastered ISO must hash to their IDs.

Staged packs are hardlinks to the live mirror, so a pack can change
between ``stage_packs``' hash and xorriso's read of it.  After mastering,
``_master_volume`` lists where each pack lies in the image (one
``xorriso -exec report_lba`` run) and hashes those bytes in the same read
that hashes the whole image.

The stage tests use a :class:`SubprocessXorrisoRunner` subclass that
writes a controlled image (no xorriso binary): the check runs only for
the real runner class, as the tool version pre-flight does.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from lcsas.burn import iso_checks
from lcsas.burn.iso_checks import (
    IsoPackError,
    check_pack_hashes,
    hash_image_and_extents,
    pack_extents_in_iso,
)
from lcsas.burn.operator import NullOperatorPrompt
from lcsas.burn.orchestrator import BurnOrchestrator, unfinished_iso_path
from lcsas.db.connection import get_memory_connection
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all
from lcsas.db.volumes import list_volumes
from lcsas.iso.xorriso import SubprocessXorrisoRunner, parse_report_lba
from tests.unit.test_session_pipeline import _make_config, _seed_packs

# tests/unit/conftest.py stubs the check for other unit tests; these put
# the real one back.
_REAL_CHECK = BurnOrchestrator._iso_pack_extents


@pytest.fixture(autouse=True)
def _real_check(monkeypatch):
    monkeypatch.setattr(BurnOrchestrator, "_iso_pack_extents", _REAL_CHECK)

# Real xorriso 1.5.6 output of -find /data -type f -exec report_lba --.
_REPORT = """\
Report layout: xt , Startlba ,   Blocks , Filesize , ISO image path
File data lba:  0 ,       33 ,        3 ,     5000 , '/data/ab/abcdef'
File data lba:  0 ,       32 ,        0 ,        0 , '/data/ab/empty'
"""


class TestParseReportLba:
    def test_real_output(self):
        assert parse_report_lba(_REPORT) == {
            "/data/ab/abcdef": [(33 * 2048, 5000)],
            "/data/ab/empty": [(32 * 2048, 0)],
        }

    def test_extents_in_extent_order(self):
        out = ("File data lba:  1 ,  900 , 1 , 10 , '/x'\n"
               "File data lba:  0 ,  100 , 1 , 20 , '/x'\n")
        assert parse_report_lba(out) == {"/x": [(100 * 2048, 20),
                                                (900 * 2048, 10)]}

    def test_unknown_lines_give_nothing(self):
        assert parse_report_lba("xorriso : NOTE : something else\n") == {}


class TestHashImageAndExtents:
    def test_whole_and_ranges_across_reads(self, tmp_path, monkeypatch):
        # Tiny reads so ranges straddle many read boundaries.
        monkeypatch.setattr(iso_checks, "_READ_BYTES", 7)
        data = os.urandom(1000)
        path = tmp_path / "img"
        path.write_bytes(data)
        extents = {"a": [(0, 10)], "b": [(13, 400)], "c": [(500, 6), (900, 100)]}
        whole, parts = hash_image_and_extents(path, extents)
        assert whole == hashlib.sha256(data).hexdigest()
        assert parts == {
            "a": hashlib.sha256(data[0:10]).hexdigest(),
            "b": hashlib.sha256(data[13:413]).hexdigest(),
            "c": hashlib.sha256(data[500:506] + data[900:1000]).hexdigest(),
        }

    def test_range_past_the_end_hashes_wrong_not_missing(self, tmp_path):
        data = b"x" * 100
        path = tmp_path / "img"
        path.write_bytes(data)
        _, parts = hash_image_and_extents(path, {"a": [(50, 100)]})
        assert parts["a"] != hashlib.sha256(b"x" * 100).hexdigest()
        assert parts["a"] == hashlib.sha256(b"x" * 50).hexdigest()


class TestPackExtentsInIso:
    def test_missing_pack_is_refused(self):
        sha = "ab" * 32
        with pytest.raises(IsoPackError, match="1 of its 2 pack"):
            pack_extents_in_iso({f"/data/ab/{sha}": [(0, 5)]},
                                [sha, "cd" * 32], "VOL_1")

    def test_no_packs_is_refused(self):
        with pytest.raises(IsoPackError, match="no packs"):
            pack_extents_in_iso({"/data/ab/x": [(0, 5)]}, [], "VOL_1")

    def test_finds_the_staging_layout(self):
        sha = "ab" * 32
        assert pack_extents_in_iso({f"/data/ab/{sha}": [(0, 5)]},
                                   [sha], "VOL_1") == {sha: [(0, 5)]}

    def test_hash_mismatch_is_refused(self):
        good = hashlib.sha256(b"good").hexdigest()
        check_pack_hashes("VOL_1", {good: good})
        with pytest.raises(IsoPackError, match="do not match") as exc:
            check_pack_hashes("VOL_1", {good: "0" * 64})
        assert good[:12] in str(exc.value)
        assert "rustic check --read-data" in exc.value.recovery_hint


# -- through stage() -----------------------------------------------------------

class _ImageXorriso(SubprocessXorrisoRunner):
    """Masters a controlled image: each file under data/ at a 2048-aligned
    offset, as xorriso lays them out, and reports those extents.

    ``before_read`` runs on the staging tree just before the files are
    read (a writer touching the mirror mid-stage); ``skip`` leaves one
    file out of the image.
    """

    def __init__(self) -> None:
        super().__init__()
        self.listing: dict[str, list[tuple[int, int]]] = {}
        self.before_read = None
        self.skip: str | None = None

    def create_iso(self, source_dir, output_iso, volume_label, **_kw):
        if self.before_read is not None:
            self.before_read(source_dir)
        image = bytearray(b"\x00" * 32 * 2048)
        self.listing = {}
        for f in sorted((source_dir / "data").rglob("*")):
            if not f.is_file() or f.name == self.skip:
                continue
            content = f.read_bytes()
            self.listing["/" + f.relative_to(source_dir).as_posix()] = [
                (len(image), len(content))]
            image += content + b"\x00" * (-len(content) % 2048)
        Path(output_iso).write_bytes(bytes(image))
        return Path(output_iso)

    def file_extents(self, iso_path, iso_dir="/data", timeout=600):
        assert iso_dir == "/data"
        return self.listing


@pytest.fixture
def staged(tmp_path, monkeypatch):
    config = _make_config(tmp_path, num_repos=1)
    conn = get_memory_connection()
    create_all(conn)
    for name in config.repositories:
        register_repo(conn, name, name.title(),
                      str(config.repositories[name].mirror_path))
    packs = _seed_packs(conn, config, num_packs=3, pack_size=3000)
    xorriso = _ImageXorriso()
    orch = BurnOrchestrator(config, conn, xorriso, MagicMock(),
                            prompt=NullOperatorPrompt())
    yield orch, xorriso, conn, packs
    conn.close()


def test_a_good_iso_stages(staged):
    orch, xorriso, conn, packs = staged
    result = orch.stage()
    [manifest] = result.manifests
    assert len(xorriso.listing) == len(packs)
    assert manifest.iso_path is not None and manifest.iso_path.exists()
    assert list_volumes(conn)[0].status == "STAGING"


def test_a_pack_changed_in_the_mirror_after_staging_is_refused(staged):
    orch, xorriso, conn, packs = staged
    victim = packs[1].sha256

    def _writer_touches_the_mirror(source_dir: Path) -> None:
        # In place: the staged file is the mirror's inode (a hardlink).
        staged_file = source_dir / "data" / victim[:2] / victim
        with open(staged_file, "r+b") as f:
            f.write(b"CHANGED")

    xorriso.before_read = _writer_touches_the_mirror
    with pytest.raises(IsoPackError, match="do not match") as exc:
        orch.stage()
    assert victim[:12] in str(exc.value)
    # Nothing burnable is left: no volume, no ISO.
    assert list_volumes(conn) == []
    assert not list(orch._config.staging_path.rglob("*.iso"))
    assert not list(orch._config.staging_path.rglob("*.unfinished"))


def test_a_pack_missing_from_the_iso_is_refused(staged):
    orch, xorriso, conn, packs = staged
    xorriso.skip = packs[0].sha256
    with pytest.raises(IsoPackError, match="not in the mastered ISO"):
        orch.stage()
    assert list_volumes(conn) == []


def test_unfinished_path_helper_still_used(staged):
    """The checks run on the working name, before the final rename."""
    orch, xorriso, conn, packs = staged
    seen: list[Path] = []
    real = xorriso.file_extents

    def _spy(iso_path, iso_dir="/data", timeout=600):
        seen.append(Path(iso_path))
        return real(iso_path, iso_dir, timeout)

    xorriso.file_extents = _spy
    [manifest] = orch.stage().manifests
    assert seen == [unfinished_iso_path(manifest.iso_path)]
