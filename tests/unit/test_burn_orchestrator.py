"""Tests for burn/orchestrator.py — the central pipeline."""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from lcsas.burn.operator import NullOperatorPrompt
from lcsas.burn.orchestrator import (
    BurnManifest,
    BurnOrchestrator,
    UnreadableMirrorError,
)
from lcsas.config.media import MediaType
from lcsas.config.settings import LCSASConfig, RepositoryConfig
from lcsas.db.connection import get_memory_connection
from lcsas.db.packs import register_pack
from lcsas.db.queries import get_unarchived_packs
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all
from lcsas.db.volume_packs import get_pack_ids_for_volume
from lcsas.db.volumes import get_volume_by_id, list_volumes
from lcsas.exceptions import StagingError
from lcsas.iso.xorriso import MediaStatus
from lcsas.staging.builder import (
    CorruptPacksError,
    MirrorUnavailableError,
    MissingPacksError,
    StagingBuilder,
)
from tests.unit.test_session_pipeline import _wire_drive_identity
from tests.unit.tiny_media import tiny_pack_size
from tests.unit.volume_status import update_status

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _pack_bytes(i: int, size: int) -> bytes:
    """Deterministic, per-index-distinct content of exactly *size* bytes.

    Staging hash-verifies pack content against the catalog SHA-256
    (BURN-02), so seeded mirror files must really hash to their names.
    """
    seed = f"{i:08x}".encode()
    return (seed * (size // len(seed) + 1))[:size]


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()

def _make_config(tmp_path: Path) -> LCSASConfig:
    """Build a minimal config for testing."""
    mirror = tmp_path / "mirror"
    staging = tmp_path / "staging"
    db_path = tmp_path / "catalog.db"
    mirror.mkdir(parents=True, exist_ok=True)
    staging.mkdir(parents=True, exist_ok=True)

    # Create a fake mirror repo data dir with pack files
    data_dir = mirror / "family" / "data"
    data_dir.mkdir(parents=True)

    repo_cfg = RepositoryConfig(
        name="family",
        mirror_path=mirror / "family",
    )

    return LCSASConfig(
        mirror_base_path=mirror,
        staging_path=staging,
        db_path=db_path,
        default_media_type=MediaType.TEST_TINY,
        metadata_reserve_bytes=1000,
        label_prefix="TEST",
        repositories={"family": repo_cfg},
        # Fake mirror, no real restic crypto: skip the FMT-03 decode proof.
        allow_unverified_repo_format=True,
    )


def _readable_metadata(mirror: Path) -> None:
    """A mirror's repository metadata as ``rustic init`` leaves it:
    ``config``, a key file and ``index/`` + ``snapshots/``.  Stage refuses
    an active repository whose mirror lacks any of them (owner decision
    Q6, rc14: ``mirror_metadata_problem``)."""
    for subdir in ("index", "snapshots", "keys"):
        (mirror / subdir).mkdir(parents=True, exist_ok=True)
    (mirror / "keys" / ("ce" * 32)).write_text("{}")
    (mirror / "config").write_text('{"version": 2}')


def _seed_db_and_mirror(conn, config: LCSASConfig, num_packs: int = 5):
    """Register a repo and packs in the DB, and create matching files on disk."""
    # Ensure db_path parent exists so inject_catalog can copy it
    config.db_path.parent.mkdir(parents=True, exist_ok=True)
    config.db_path.write_bytes(b"sqlite_placeholder")

    register_repo(conn, "family", "Family Photos", str(config.repositories["family"].mirror_path))
    data_dir = config.repositories["family"].mirror_path / "data"

    # Create packs and mirror files (content must hash to the registered
    # sha — staging verifies it, BURN-02)
    packs = []
    for i in range(1, num_packs + 1):
        content = _pack_bytes(i, 100 * i)
        sha = _sha(content)
        p = register_pack(conn, sha256=sha, size_bytes=100 * i, repo_id="family")
        packs.append(p)
        # Put a file in the mirror's data dir
        pack_file = data_dir / sha
        pack_file.write_bytes(content)

    # Also create metadata dirs for holographic injection
    _readable_metadata(config.repositories["family"].mirror_path)

    return packs


def _fake_create_iso(source_dir, output_iso, volume_label, **kwargs):
    """Write a real (tiny) ISO so stage() has an image to hash and the
    post-burn hash compare (FMA-03) has bytes; they match the fake device
    reader of ``orch_env``."""
    Path(output_iso).parent.mkdir(parents=True, exist_ok=True)
    Path(output_iso).write_bytes(b"fake-iso-data")
    return Path(output_iso)


def _fake_xorriso() -> MagicMock:
    xorriso = MagicMock()
    xorriso.create_iso.side_effect = _fake_create_iso
    return xorriso


def _stage_one(orch: BurnOrchestrator, **kwargs) -> BurnManifest:
    """stage() a session of exactly one volume; return its manifest.

    The volume's staging tree stays on disk beside its ISO, so tests read
    the disc files from ``manifest.staging_path``.
    """
    result = orch.stage(**kwargs)
    assert len(result.manifests) == 1, result.manifests
    return result.manifests[0]


@pytest.fixture
def orch_env(tmp_path):
    """Create a complete orchestrator test environment."""
    config = _make_config(tmp_path)
    conn = get_memory_connection()
    create_all(conn)
    packs = _seed_db_and_mirror(conn, config)

    xorriso = _fake_xorriso()
    _wire_drive_identity(xorriso)
    dvdisaster = MagicMock()

    # BURN-04: deterministic fake device reader matching the b"fake-iso-data"
    # ISOs written by _fake_create_iso / _create_staged_session (the unit
    # suite must never touch a real optical device).
    def fake_device_reader(device: str, length_bytes: int) -> str:
        return hashlib.sha256(b"fake-iso-data"[:length_bytes]).hexdigest()

    # FUP-01: non-interactive by default so existing real-burn-path tests
    # never block on the TTY; the operator-protocol tests below build their
    # own orchestrator with a recording FakeOperatorPrompt.
    orch = BurnOrchestrator(config, conn, xorriso, dvdisaster,
                            device_reader=fake_device_reader,
                            prompt=NullOperatorPrompt())
    return {
        "orch": orch,
        "config": config,
        "conn": conn,
        "packs": packs,
        "xorriso": xorriso,
        "dvdisaster": dvdisaster,
    }


# =========================================================================
# BurnOrchestrator.stage() — one volume (ported from the removed prepare()
# tests, #699)
# =========================================================================


class TestStageOneVolume:
    def test_stage_one_volume_happy_path(self, orch_env):
        """stage() selects packs, builds the staging tree, registers the
        volume as STAGING and links its packs."""
        orch = orch_env["orch"]
        conn = orch_env["conn"]

        manifest = _stage_one(orch)

        assert manifest.volume_label.startswith("TEST_")
        assert manifest.total_data_bytes > 0
        assert len(manifest.selected_packs) > 0
        assert manifest.staging_path.is_dir()
        assert manifest.media_type == MediaType.TEST_TINY
        info = (manifest.staging_path / "VOLUME_INFO.txt").read_text()
        assert manifest.volume_label in info

        vol = get_volume_by_id(conn, manifest.volume_id)
        assert vol.status == "STAGING"

        linked = get_pack_ids_for_volume(conn, manifest.volume_id)
        assert len(linked) == len(manifest.selected_packs)

    def test_stage_nothing_left_after_durable_volume_raises(self, orch_env):
        """ValueError once every pack is on a durable volume."""
        orch = orch_env["orch"]

        # Packs on a STAGING volume stay re-selectable under FMA-01
        # semantics, so mark the volume durable.
        manifest = _stage_one(orch)
        update_status(orch_env["conn"], manifest.volume_id, "BURNING")
        update_status(orch_env["conn"], manifest.volume_id, "BURNED")
        with pytest.raises(ValueError, match="No packs need staging"):
            orch.stage()

    def test_stage_packs_too_large_raises(self, tmp_path):
        """ValueError when a pack can never fit the media."""
        config = _make_config(tmp_path)
        conn = get_memory_connection()
        create_all(conn)
        register_repo(conn, "family", "Family", str(config.repositories["family"].mirror_path))
        _readable_metadata(config.repositories["family"].mirror_path)

        huge_size = MediaType.TEST_TINY.capacity_bytes + 1
        register_pack(conn, sha256="huge_pack", size_bytes=huge_size, repo_id="family")

        config.db_path.parent.mkdir(parents=True, exist_ok=True)
        config.db_path.write_bytes(b"x")

        orch = BurnOrchestrator(config, conn, _fake_xorriso(), MagicMock())
        with pytest.raises(ValueError, match="exceed.*usable"):
            orch.stage()

    def test_stage_volume_label_sequencing(self, orch_env):
        """A later session's volume takes the next label number."""
        orch = orch_env["orch"]
        conn = orch_env["conn"]

        m1 = _stage_one(orch)
        # Mark volume as verified so packs become "archived"
        update_status(conn, m1.volume_id, "VERIFIED", force=True)

        data_dir = orch_env["config"].repositories["family"].mirror_path / "data"
        for i in range(6, 9):
            content = _pack_bytes(i, 50)
            sha = _sha(content)
            register_pack(conn, sha256=sha, size_bytes=50, repo_id="family")
            (data_dir / sha).write_bytes(content)

        m2 = _stage_one(orch)
        seq1 = int(m1.volume_label.split("_")[-1])
        seq2 = int(m2.volume_label.split("_")[-1])
        assert seq2 == seq1 + 1

    def test_stage_tree_has_data_volume_info_and_catalog(self, orch_env):
        """The staging tree holds the packs, volume_info.json and the
        disc catalog."""
        config = orch_env["config"]
        config.db_path.write_bytes(b"sqlite3_data")

        manifest = _stage_one(orch_env["orch"])

        data_dir = manifest.staging_path / "data"
        assert data_dir.is_dir()
        assert len(list(data_dir.iterdir())) > 0
        assert (manifest.staging_path / "volume_info.json").is_file()
        assert (manifest.staging_path / "catalog.db").is_file()


# =========================================================================
# Post-burn verify and burn failure (ported from the removed execute()
# tests, #699; the others have twins in test_session_pipeline.py)
# =========================================================================


class TestVerifyAndBurnFailure:
    def test_verify_rehashes_when_recorded_hash_empty(self, orch_env, tmp_path):
        """A re-burn of a VERIFIED volume from a pre-Phase-13 session has
        iso_sha256='' while its ISO is still on disk.  Verify must RE-HASH
        the ISO and do the full read-back comparison, not downgrade to
        readability-only (which would pass any readable disc).  A
        never-burned volume with no hash is refused earlier, by the
        burn plan (#665)."""
        from lcsas.db.models import SessionVolume
        from lcsas.utils.hashing import sha256_file

        config = orch_env["config"]
        conn = orch_env["conn"]
        xorriso = orch_env["xorriso"]
        xorriso.verify_disc = MagicMock(return_value=True)

        manifest = _stage_one(orch_env["orch"])
        label = manifest.volume_label
        xorriso.read_disc_volume_id = MagicMock(return_value=label)

        iso = tmp_path / "vol.iso"
        iso.write_bytes(b"the burned disc image contents " * 4096)
        real_hash = sha256_file(iso)

        # Legacy row: hash empty, but the ISO is still on disk.
        sv = SessionVolume(
            session_id="s", volume_id=manifest.volume_id,
            iso_path=str(iso), iso_sha256="", iso_size_bytes=None,
        )

        # Wrong device content: the OLD code downgraded to a readability
        # pass (returned True); the re-hash must now FAIL loud.
        orch_bad = BurnOrchestrator(
            config, conn, xorriso, orch_env["dvdisaster"],
            device_reader=lambda device, length: "0" * 64,
        )
        assert orch_bad._verify_burned_disc(
            sv, label, "/dev/sr0", None, iso) is False

        # Correct device content → re-hash matches → real PASS.
        orch_ok = BurnOrchestrator(
            config, conn, xorriso, orch_env["dvdisaster"],
            device_reader=lambda device, length: real_hash,
        )
        assert orch_ok._verify_burned_disc(
            sv, label, "/dev/sr0", None, iso) is True

    def test_burn_failure_returns_volume_to_staging(self, orch_env):
        """If the physical burn fails, the volume goes back to STAGING."""
        orch = orch_env["orch"]
        conn = orch_env["conn"]
        xorriso = orch_env["xorriso"]
        manifest = _stage_one(orch)

        xorriso.burn_iso.side_effect = subprocess.CalledProcessError(1, "xorriso")

        with pytest.raises(subprocess.CalledProcessError):
            orch.burn_session(location="Home_Shelf", skip_burn=False)

        vol = get_volume_by_id(conn, manifest.volume_id)
        assert vol.status == "STAGING"


# =========================================================================
# BurnOrchestrator._get_mirror_paths()
# =========================================================================


class TestGetMirrorPaths:
    def test_with_configured_repos(self, orch_env):
        orch = orch_env["orch"]
        paths = orch._get_mirror_paths()
        assert "family" in paths
        assert paths["family"] == orch_env["config"].repositories["family"].mirror_path

    def test_fallback_to_mirror_base(self, tmp_path):
        """When no repos configured, falls back to mirror_base_path."""
        config = LCSASConfig(
            mirror_base_path=tmp_path / "mirror",
            staging_path=tmp_path / "staging",
            db_path=tmp_path / "db.sqlite",
            repositories={},
        )
        conn = get_memory_connection()
        create_all(conn)
        orch = BurnOrchestrator(config, conn, MagicMock(), MagicMock())
        paths = orch._get_mirror_paths()
        assert "default" in paths
        assert paths["default"] == tmp_path / "mirror"


# =========================================================================
# BurnOrchestrator.stage() — multi-volume session staging
# =========================================================================


class TestStage:
    """Unit tests for the session-based stage() method."""

    def test_stage_dry_run_no_side_effects(self, orch_env):
        """dry_run=True returns a plan with no DB writes or file system changes."""
        orch = orch_env["orch"]
        xorriso = orch_env["xorriso"]
        dvdisaster = orch_env["dvdisaster"]

        result = orch.stage(dry_run=True)

        assert result.session_id == "dry-run"
        assert result.manifests == []
        assert result.iso_paths == []
        # No ISO creation or ECC calls in dry-run
        xorriso.create_iso.assert_not_called()
        dvdisaster.augment_iso.assert_not_called()

    def test_stage_dry_run_returns_stage_result(self, orch_env):
        """dry_run=True returns a StageResult even without executing."""
        from lcsas.burn.orchestrator import StageResult
        orch = orch_env["orch"]
        result = orch.stage(dry_run=True)
        assert isinstance(result, StageResult)
        assert result.session_id == "dry-run"

    def test_stage_no_packs_raises(self, tmp_path):
        """stage() raises ValueError when there are no unarchived packs."""
        config = _make_config(tmp_path)
        conn = get_memory_connection()
        create_all(conn)

        # No packs registered at all — stage() should find nothing to stage.
        orch = BurnOrchestrator(config, conn, MagicMock(), MagicMock())
        with pytest.raises(ValueError, match="No packs need staging"):
            orch.stage()

    def test_stage_creates_session_and_volumes(self, orch_env):
        """stage() with real packs creates a session and staged volumes."""
        from lcsas.db.sessions import get_session_volumes

        orch = orch_env["orch"]

        def fake_create_iso(source_dir, output_iso, volume_label, **kwargs):
            output_iso.write_bytes(b"fake-iso-data")

        orch_env["xorriso"].create_iso.side_effect = fake_create_iso

        result = orch.stage()

        assert result.session_id != "dry-run"
        assert len(result.manifests) >= 1
        # Session recorded in DB
        session_vols = get_session_volumes(orch_env["conn"], result.session_id)
        assert len(session_vols) >= 1

    def test_session_row_committed_before_dir(self, orch_env, monkeypatch):
        """FUP-02: the burn_sessions row is committed before its dir exists.

        Closes the staging-clean TOCTOU: any session-named dir on disk has a
        non-CLEANED row, so detect_orphaned_staging can never flag an
        in-flight stage.  We wrap ensure_dir and, when it creates the session
        root, assert the row is already queryable.
        """
        import lcsas.burn.orchestrator as orch_mod

        orch = orch_env["orch"]
        conn = orch_env["conn"]
        staging_root = orch_env["config"].staging_path
        real_ensure_dir = orch_mod.ensure_dir
        checked = {"session_dir_seen": False}

        def spy_ensure_dir(path):
            # The session root is a direct child of staging_path (volume dirs
            # are nested one level deeper).
            if path.parent == staging_root:
                row = conn.execute(
                    "SELECT status FROM burn_sessions WHERE staging_dir = ?",
                    (str(path),),
                ).fetchone()
                assert row is not None, (
                    "session dir created before burn_sessions row committed"
                )
                assert row["status"] != "CLEANED"
                checked["session_dir_seen"] = True
            return real_ensure_dir(path)

        monkeypatch.setattr(orch_mod, "ensure_dir", spy_ensure_dir)

        def fake_create_iso(source_dir, output_iso, volume_label, **kwargs):
            output_iso.write_bytes(b"fake-iso-data")

        orch_env["xorriso"].create_iso.side_effect = fake_create_iso

        orch.stage()
        assert checked["session_dir_seen"], "session dir was never created"

    def test_stage_passes_burn_session_position(self, orch_env, monkeypatch):
        """#491: VOLUME_INFO.txt gets "volume N of M" from stage()."""
        from lcsas.staging.metadata import HolographicInjector

        seen: list[tuple[int, int] | None] = []
        real = HolographicInjector.write_volume_info

        def spy(self, volume, packs=(), burn_session_position=None, **kw):
            seen.append(burn_session_position)
            return real(self, volume, packs=packs,
                        burn_session_position=burn_session_position, **kw)

        monkeypatch.setattr(HolographicInjector, "write_volume_info", spy)

        def fake_create_iso(source_dir, output_iso, volume_label, **kwargs):
            output_iso.write_bytes(b"fake-iso-data")

        orch_env["xorriso"].create_iso.side_effect = fake_create_iso
        result = orch_env["orch"].stage()

        n = len(result.manifests)
        assert n >= 1
        assert seen == [(i + 1, n) for i in range(n)]

    def test_stage_with_repo_filter(self, orch_env):
        """stage() with repo_ids filter only stages packs from that repo."""
        orch = orch_env["orch"]

        def fake_create_iso(source_dir, output_iso, volume_label, **kwargs):
            output_iso.write_bytes(b"fake-iso-data")

        orch_env["xorriso"].create_iso.side_effect = fake_create_iso
        result = orch.stage(repo_ids=["family"])
        assert len(result.manifests) >= 1

    def test_stage_insufficient_disk_space_raises(self, orch_env):
        """stage() raises OSError when staging directory has insufficient space."""
        import unittest.mock

        orch = orch_env["orch"]
        with unittest.mock.patch("shutil.disk_usage") as mock_usage:
            mock_usage.return_value = unittest.mock.MagicMock(free=0)
            with pytest.raises(OSError, match="Insufficient disk space"):
                orch.stage()


# =========================================================================
# BURN-01: stage() must fail loud when a repo mirror is unavailable
# =========================================================================


def _make_two_repo_env(tmp_path):
    """Two registered repos, packs in both, fully-built mirrors on disk."""
    mirror = tmp_path / "mirror"
    staging = tmp_path / "staging"
    staging.mkdir(parents=True, exist_ok=True)

    conn = get_memory_connection()
    create_all(conn)

    repos = {}
    for name in ("family", "work"):
        repo_dir = mirror / name
        (repo_dir / "data").mkdir(parents=True)
        _readable_metadata(repo_dir)
        repos[name] = RepositoryConfig(name=name, mirror_path=repo_dir)
        register_repo(conn, name, name.title(), str(repo_dir))

    config = LCSASConfig(
        mirror_base_path=mirror,
        staging_path=staging,
        db_path=tmp_path / "catalog.db",
        default_media_type=MediaType.TEST_TINY,
        metadata_reserve_bytes=1000,
        label_prefix="TEST",
        repositories=repos,
        # Fake mirrors, no real restic crypto: skip the FMT-03 decode proof.
        allow_unverified_repo_format=True,
    )
    config.db_path.write_bytes(b"sqlite_placeholder")

    packs = []
    for i, repo in enumerate(["family", "work", "family", "work"], start=1):
        content = _pack_bytes(i, 100)
        sha = _sha(content)
        packs.append(register_pack(conn, sha256=sha, size_bytes=100, repo_id=repo))
        (mirror / repo / "data" / sha).write_bytes(content)

    orch = BurnOrchestrator(config, conn, MagicMock(), MagicMock())
    return orch, config, conn, packs


class TestStageFailsLoudOnMissingMirror:
    """BURN-01: a missing mirror must abort staging before any catalog write."""

    def test_stage_raises_when_repo_data_dir_missing(self, tmp_path):
        """One repo's data/ vanishes (e.g. NFS automount drop) → fail loud."""
        orch, config, conn, packs = _make_two_repo_env(tmp_path)

        shutil.rmtree(config.repositories["work"].mirror_path / "data")

        with pytest.raises(MirrorUnavailableError, match="work"):
            orch.stage()

        # Nothing committed: no volume row, every pack still unarchived.
        assert list_volumes(conn) == []
        assert len(get_unarchived_packs(conn)) == len(packs)

    def test_stage_raises_when_mirror_path_unregistered(self, tmp_path):
        """A DB repo row pointing at a nonexistent mirror path → fail loud.

        Q6 (rc14): the up-front check of every active repository's
        mirror refuses it, before the per-pack check.
        """
        orch, config, conn, packs = _make_two_repo_env(tmp_path)

        register_repo(conn, "ghost", "Ghost", str(tmp_path / "no-such-mirror"))
        register_pack(conn, sha256="f" * 64, size_bytes=100, repo_id="ghost")

        with pytest.raises(UnreadableMirrorError, match="'Ghost'"):
            orch.stage()

        assert list_volumes(conn) == []
        assert len(get_unarchived_packs(conn)) == len(packs) + 1

    def test_stage_asserts_staged_count_equals_selected(self, tmp_path, monkeypatch):
        """Post-stage invariant catches a silent partial stage before commit."""
        orch, config, conn, packs = _make_two_repo_env(tmp_path)

        real_stage_packs = StagingBuilder.stage_packs

        def partial_stage(self, repo_packs, mirror_data_dir, **kw):
            # Silently drop the last pack — simulates a miscounting
            # stage_packs regression that does not raise on its own.
            return real_stage_packs(self, repo_packs[:-1], mirror_data_dir,
                                    **kw)

        monkeypatch.setattr(StagingBuilder, "stage_packs", partial_stage)

        with pytest.raises(MissingPacksError):
            orch.stage()

        assert list_volumes(conn) == []
        assert len(get_unarchived_packs(conn)) == len(packs)


# =========================================================================
# BURN-02: a corrupt mirror pack must abort staging before any catalog write
# =========================================================================


class TestStageCorruptPackCommitsNothing:
    """BURN-02: bit-rot on the mirror fails loud; the catalog stays untouched."""

    def test_stage_corrupt_pack_commits_nothing(self, tmp_path):
        orch, config, conn, packs = _make_two_repo_env(tmp_path)

        # Flip one byte of one seeded pack's mirror file (size unchanged —
        # only the content hash can catch this).
        victim = packs[0]
        victim_path = (
            config.repositories[victim.repo_id].mirror_path
            / "data" / victim.sha256
        )
        rotted = bytearray(victim_path.read_bytes())
        rotted[0] ^= 0xFF
        victim_path.write_bytes(bytes(rotted))

        with pytest.raises(CorruptPacksError, match="CORRUPT") as excinfo:
            orch.stage()

        # #1299: the owner reads the file to repair, and that no disc
        # holds it, not "Unexpected error".
        text = str(excinfo.value)
        assert isinstance(excinfo.value, StagingError)
        assert (f"{victim.sha256}  (data/{victim.sha256[:2]}/"
                f"{victim.sha256}, on no disc)") in text
        assert "rustic repair index" in text
        assert "Copy a pack that is on a disc" not in text

        # Nothing committed: no volume row, every pack still unarchived.
        assert list_volumes(conn) == []
        assert len(get_unarchived_packs(conn)) == len(packs)

    def test_the_message_names_the_discs_with_a_good_copy(self):
        """#1299: a re-stage of a pack that discs hold."""
        from lcsas.packs.mirror_damage import CorruptMirrorPacksError

        sha = "ab" * 32
        text = str(CorruptMirrorPacksError(
            "photos", [(sha, "cd" * 32)],
            {sha: ["LCSAS_BD25_2026_0001", "LCSAS_BD25_2026_0004"]}))
        assert "Mirror of 'photos' is damaged: 1 pack file(s)" in text
        assert (f"data/ab/{sha}, on disc(s) LCSAS_BD25_2026_0001, "
                "LCSAS_BD25_2026_0004") in text
        assert "Copy a pack that is on a disc back from it" in text
        assert "on no disc" not in text


# =========================================================================
# BurnOrchestrator.burn_session()
# =========================================================================


class TestBurnSession:
    """Unit tests for the session-based burn_session() method."""

    def _create_staged_session(self, orch_env):
        """Stage packs and return the session ID."""
        orch = orch_env["orch"]

        def fake_create_iso(source_dir, output_iso, volume_label, **kwargs):
            output_iso.write_bytes(b"fake-iso-data")

        orch_env["xorriso"].create_iso.side_effect = fake_create_iso
        result = orch.stage()
        return result.session_id

    def test_burn_session_skip_burn_succeeds(self, orch_env):
        """burn_session(skip_burn=True) records volume copies without burning."""
        from lcsas.db.volume_copies import get_copies_for_volume

        session_id = self._create_staged_session(orch_env)
        orch = orch_env["orch"]
        conn = orch_env["conn"]

        receipts = orch.burn_session(
            session_ref=session_id,
            location="Home_Shelf",
            skip_burn=True,
        )

        assert len(receipts) >= 1
        for receipt in receipts:
            copies = get_copies_for_volume(conn, receipt.volume_id)
            assert any(c.location == "Home_Shelf" for c in copies)

    def test_burn_records_iso_sha256_on_copy(self, orch_env):
        """FMA-10/FMA-04: a verified burn writes the copy row with the
        same non-NULL iso_sha256 the session volume recorded at stage —
        the portable SHA-256 verify fallback depends on it surviving."""
        from lcsas.db.sessions import get_session_volumes
        from lcsas.db.volume_copies import get_copies_for_volume

        session_id = self._create_staged_session(orch_env)
        orch = orch_env["orch"]
        conn = orch_env["conn"]
        xorriso = orch_env["xorriso"]

        xorriso.verify_disc.return_value = True
        xorriso.burn_iso.return_value = None

        receipts = orch.burn_session(
            session_ref=session_id,
            location="Home_Shelf",
            skip_burn=False,
        )
        assert receipts

        sv = {s.volume_id: s for s in get_session_volumes(conn, session_id)}
        for receipt in receipts:
            assert receipt.verify_passed
            stage_hash = sv[receipt.volume_id].iso_sha256
            assert stage_hash  # stage recorded a real hash
            copies = get_copies_for_volume(conn, receipt.volume_id)
            home = [c for c in copies if c.location == "Home_Shelf"]
            assert home, "no copy recorded at the burn location"
            assert home[0].iso_sha256 == stage_hash

    def test_burn_session_latest_resolves(self, orch_env):
        """burn_session('latest') finds the most recent session."""
        self._create_staged_session(orch_env)
        orch = orch_env["orch"]
        receipts = orch.burn_session(session_ref="latest", skip_burn=True)
        assert isinstance(receipts, list)

    def test_burn_session_reburn_skips_status_transitions(self, orch_env):
        """Re-burn case: when volume is VERIFIED, skip status→BURNING transition."""
        from tests.unit.volume_status import update_status

        session_id = self._create_staged_session(orch_env)
        orch = orch_env["orch"]
        conn = orch_env["conn"]
        xorriso = orch_env["xorriso"]

        # Get the volume from the session
        from lcsas.db.sessions import get_session_volumes
        vols = get_session_volumes(conn, session_id)
        volume_id = vols[0].volume_id

        # Mark it as VERIFIED (simulate a prior burn)
        update_status(conn, volume_id, "VERIFIED", force=True)

        # Mock xorriso methods
        xorriso.verify_disc.return_value = True
        xorriso.burn_iso.return_value = None

        # Burn again (re-burn to different location)
        receipts = orch.burn_session(
            session_ref=session_id,
            location="Remote_Archive",
            skip_burn=False,
        )

        # Should succeed and still be VERIFIED (not transitioned to BURNING)
        assert len(receipts) >= 1
        vol_after = get_volume_by_id(conn, volume_id)
        assert vol_after.status == "VERIFIED"

    def test_burn_session_verify_fail_on_reburn_records_event(self, orch_env):
        """Re-burn with verify failure records VERIFY_FAIL_REBURN event."""
        from lcsas.db.volume_events import get_events_for_volume
        from tests.unit.volume_status import update_status

        session_id = self._create_staged_session(orch_env)
        orch = orch_env["orch"]
        conn = orch_env["conn"]
        xorriso = orch_env["xorriso"]

        # Get volume and mark as VERIFIED (simulating a prior successful burn)
        from lcsas.db.sessions import get_session_volumes
        vols = get_session_volumes(conn, session_id)
        volume_id = vols[0].volume_id
        update_status(conn, volume_id, "VERIFIED", force=True)

        # Mock: burn succeeds, but verify fails
        orch._device_reader = _unreadable_disc  # #1081
        xorriso.burn_iso.return_value = None

        # Burn again to a different location (re-burn)
        receipts = orch.burn_session(
            session_ref=session_id,
            location="Remote_Archive",
            skip_burn=False,
        )

        # VERIFY_FAIL_REBURN event should be recorded
        events = get_events_for_volume(conn, volume_id)
        event_types = {e.event_type for e in events}
        assert "VERIFY_FAIL_REBURN" in event_types

        # Verify receipt indicates failure
        assert any(not r.verify_passed for r in receipts)

    def test_reburn_verify_fail_preserves_prior_copy(self, orch_env):
        """FMA-04: a verify-failed re-burn at the SAME location must leave
        the prior good copy row byte-identical (hash, burn_date) — a
        failed attempt to refresh a copy must not destroy the evidence
        of the copy that already exists."""
        from lcsas.db.sessions import get_session_volumes
        from lcsas.db.volume_copies import get_copies_for_volume
        from lcsas.db.volume_events import get_events_for_volume

        session_id = self._create_staged_session(orch_env)
        orch = orch_env["orch"]
        conn = orch_env["conn"]
        xorriso = orch_env["xorriso"]

        # First burn: verified copy at Home_Shelf. skip_burn keeps the
        # ISO on disk so the re-burn below has an image to burn from.
        orch.burn_session(session_ref=session_id, location="Home_Shelf",
                          skip_burn=True)

        vols = get_session_volumes(conn, session_id)
        volume_id = vols[0].volume_id
        before = get_copies_for_volume(conn, volume_id)
        assert len(before) == 1
        assert before[0].iso_sha256  # stage recorded a real hash

        # Re-burn to the SAME location, verify fails.
        orch._device_reader = _unreadable_disc  # #1081
        xorriso.burn_iso.return_value = None
        receipts = orch.burn_session(session_ref=session_id,
                                     location="Home_Shelf", skip_burn=False)
        assert any(not r.verify_passed for r in receipts)

        after = get_copies_for_volume(conn, volume_id)
        assert len(after) == 1
        assert after[0].status == "ACTIVE"
        assert after[0].iso_sha256 == before[0].iso_sha256
        assert after[0].burn_date == before[0].burn_date

        events = get_events_for_volume(conn, volume_id)
        assert "VERIFY_FAIL_REBURN" in {e.event_type for e in events}


# =========================================================================
# #483: a failed post-burn verify returns the volume to STAGING
# =========================================================================


class TestFailedVerifyParity:
    """#483: burn_session() used to leave a volume whose disc failed
    post-burn verification BURNED.  BURNED is durable (FMA-01), so the
    packs counted as archived with no verified disc behind them, and
    ``lcsas stage`` never offered them again.  It now returns the volume to
    STAGING, records no copy, and puts its packs back in the unarchived
    pool.  (The single-volume execute() path it was once compared with was
    removed in #699.)"""

    @staticmethod
    def _failing_orch(orch_env, failure):
        """The orchestrator whose next post-burn verify fails as *failure*."""
        xorriso = orch_env["xorriso"]
        if failure == "readback":
            orch_env["orch"]._device_reader = _unreadable_disc  # #1081
        elif failure == "wrong_disc":
            xorriso.read_disc_volume_id = MagicMock(return_value="SOME_OTHER_DISC")
        else:  # hash_mismatch: readable, right label, wrong bytes
            return BurnOrchestrator(
                orch_env["config"], orch_env["conn"], xorriso,
                orch_env["dvdisaster"],
                device_reader=lambda device, length: "0" * 64,
                prompt=NullOperatorPrompt(),
            )
        return orch_env["orch"]

    def _via_burn_session(self, orch_env, failure) -> list[int]:
        orch = self._failing_orch(orch_env, failure)

        def fake_create_iso(source_dir, output_iso, volume_label, **kwargs):
            output_iso.write_bytes(b"fake-iso-data")

        orch_env["xorriso"].create_iso.side_effect = fake_create_iso
        session_id = orch.stage().session_id
        receipts = orch.burn_session(
            session_ref=session_id, location="Home_Shelf", skip_burn=False,
        )
        assert receipts
        assert not any(r.verify_passed for r in receipts)
        return [r.volume_id for r in receipts]

    @pytest.mark.parametrize("failure", ["readback", "wrong_disc", "hash_mismatch"])
    def test_failed_verify_returns_the_volume_to_staging(
        self, orch_env, failure,
    ):
        from lcsas.db.volume_copies import get_copies_for_volume

        conn = orch_env["conn"]
        volume_ids = self._via_burn_session(orch_env, failure)

        unarchived = {p.pack_id for p in get_unarchived_packs(conn)}
        for volume_id in volume_ids:
            vol = get_volume_by_id(conn, volume_id)
            assert vol.status == "STAGING", failure
            assert vol.closed_at is None
            assert get_copies_for_volume(conn, volume_id) == []
            pack_ids = get_pack_ids_for_volume(conn, volume_id)
            assert pack_ids
            assert set(pack_ids) <= unarchived, (
                "a failed disc's packs must go back to the stage pool"
            )


class TestReburnVerifyFailOnV5Catalog:
    """FMA-02: a catalog still on schema v5 (v4-era volume_events CHECK,
    no VERIFY_FAIL_REBURN) crashed with IntegrityError exactly when a bad
    re-burn needed recording.  Opening it through ensure_schema migrates
    it so the event lands cleanly."""

    def test_reburn_verify_fail_on_v5_catalog(self, tmp_path):
        from lcsas.db.schema import (
            CURRENT_SCHEMA_VERSION,
            ensure_schema,
            get_schema_version,
        )
        from lcsas.db.sessions import get_session_volumes
        from lcsas.db.volume_events import get_events_for_volume
        from tests.unit.test_db_schema import seed_v5_catalog

        config = _make_config(tmp_path)
        conn = get_memory_connection()
        seed_v5_catalog(conn)
        assert get_schema_version(conn) == 5

        # Prove the fixture bites: the v5 CHECK rejects the event type
        # (this is today's production crash without auto-migration).
        conn.execute(
            "INSERT INTO volumes (label, uuid, media_type, capacity_bytes) "
            "VALUES ('PROBE', 'probe-uuid', 'BD25', 1)"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO volume_events (volume_id, event_type) "
                "SELECT volume_id, 'VERIFY_FAIL_REBURN' FROM volumes "
                "WHERE label = 'PROBE'"
            )
        conn.rollback()

        ensure_schema(conn)
        assert get_schema_version(conn) == CURRENT_SCHEMA_VERSION

        _seed_db_and_mirror(conn, config)
        xorriso = MagicMock()

        def _fake_create_iso(source_dir, output_iso, volume_label, **kwargs):
            Path(output_iso).parent.mkdir(parents=True, exist_ok=True)
            Path(output_iso).write_bytes(b"fake-iso-data")
            return Path(output_iso)

        xorriso.create_iso.side_effect = _fake_create_iso
        _wire_drive_identity(xorriso)

        def fake_device_reader(device: str, length_bytes: int) -> str:
            return hashlib.sha256(b"fake-iso-data"[:length_bytes]).hexdigest()

        orch = BurnOrchestrator(config, conn, xorriso, MagicMock(),
                                device_reader=fake_device_reader,
                                prompt=NullOperatorPrompt())

        session_id = orch.stage().session_id
        vols = get_session_volumes(conn, session_id)
        volume_id = vols[0].volume_id
        update_status(conn, volume_id, "VERIFIED", force=True)

        # Re-burn whose post-burn verify fails.
        orch._device_reader = _unreadable_disc  # #1081
        xorriso.burn_iso.return_value = None
        receipts = orch.burn_session(
            session_ref=session_id,
            location="Remote_Archive",
            skip_burn=False,
        )

        # The unhappy path records cleanly on the migrated catalog.
        events = get_events_for_volume(conn, volume_id)
        assert "VERIFY_FAIL_REBURN" in {e.event_type for e in events}
        assert any(not r.verify_passed for r in receipts)


# =========================================================================
# KEY-08: password-split drift abort + override
# =========================================================================


class TestEscrowDrift:
    """Burn/stage must abort when config key_split/K/N drifts from the record."""

    @staticmethod
    def _split_orch(orch_env, *, key_split, k=2, n=5, allow_drift=False):
        """Rebuild the orchestrator with a key_split-aware config."""
        import dataclasses

        base = orch_env["config"]
        cfg = dataclasses.replace(
            base, key_split=key_split, key_threshold=k, key_shares=n,
        )
        return BurnOrchestrator(
            cfg, orch_env["conn"], orch_env["xorriso"], orch_env["dvdisaster"],
            allow_escrow_drift=allow_drift,
        )

    def test_config_true_no_record_aborts(self, orch_env):
        """split=true but no recorded split → abort naming both sides."""
        from lcsas.db.password_state import SplitDriftError

        orch = self._split_orch(orch_env, key_split=True)
        with pytest.raises(SplitDriftError) as ei:
            _stage_one(orch)
        msg = str(ei.value)
        assert "split=true" in msg
        assert "no split" in msg
        # Named by the repository's catalog name, not its repo_id (#571).
        assert "password split drift for repository 'Family Photos':" in msg

    def test_record_but_config_false_aborts(self, orch_env):
        """A recorded split with key_split=false → abort (superseded key)."""
        from lcsas.db.password_state import SplitDriftError
        from tests.unit.split_rows import write_split_row

        write_split_row(orch_env["conn"], "family", 3, 5, 12345)
        orch = self._split_orch(orch_env, key_split=False)
        with pytest.raises(SplitDriftError) as ei:
            _stage_one(orch)
        msg = str(ei.value)
        assert "split=false" in msg
        assert "3-of-5" in msg

    def test_kn_mismatch_aborts(self, orch_env):
        """split=true 2-of-5 but record is 3-of-5 → abort."""
        from lcsas.db.password_state import SplitDriftError
        from tests.unit.split_rows import write_split_row

        write_split_row(orch_env["conn"], "family", 3, 5, 999)
        orch = self._split_orch(orch_env, key_split=True, k=2, n=5)
        with pytest.raises(SplitDriftError) as ei:
            _stage_one(orch)
        msg = str(ei.value)
        assert "2-of-5" in msg
        assert "3-of-5" in msg

    def test_consistent_split_proceeds(self, orch_env):
        """split=true 3-of-5 matching the record → no abort."""
        from tests.unit.split_rows import write_split_row

        write_split_row(orch_env["conn"], "family", 3, 5, 777)
        orch = self._split_orch(orch_env, key_split=True, k=3, n=5)
        manifest = _stage_one(orch)  # must not raise
        assert manifest.volume_id > 0

    def test_allow_drift_proceeds_and_logs_event(self, orch_env):
        """--allow-split-drift proceeds and records a NOTE volume event."""
        from lcsas.db.volume_events import get_events_for_volume

        orch = self._split_orch(orch_env, key_split=True, allow_drift=True)
        manifest = _stage_one(orch)  # drift present, but override set
        events = get_events_for_volume(orch_env["conn"], manifest.volume_id)
        notes = [e for e in events if e.event_type == "NOTE"]
        assert any(e.detail.startswith("split drift override: ")
                   for e in notes)
        # #1009: no internal label in what the owner reads.
        assert not any("KEY-08" in e.detail for e in notes)

    def test_refusal_leaves_no_session_behind(self, orch_env):
        """#747: a real stage refused for drift creates no burn session
        row and nothing in the staging area (the check ran only per
        volume, after the session and its directory existed)."""
        from lcsas.db.password_state import SplitDriftError

        staging = orch_env["config"].staging_path
        staging.mkdir(parents=True, exist_ok=True)
        before = sorted(staging.iterdir())
        orch = self._split_orch(orch_env, key_split=True)
        with pytest.raises(SplitDriftError):
            orch.stage()
        conn = orch_env["conn"]
        assert conn.execute(
            "SELECT COUNT(*) FROM burn_sessions").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM volumes").fetchone()[0] == 0
        assert sorted(staging.iterdir()) == before


@pytest.fixture
def uuid_orch_env(tmp_path):
    """Like ``orch_env``, but ``family`` is registered under a UUID repo_id,
    the way ``lcsas repo add`` registers every repository (#571)."""
    from lcsas.utils.labels import generate_uuid

    config = _make_config(tmp_path)
    conn = get_memory_connection()
    create_all(conn)
    config.db_path.parent.mkdir(parents=True, exist_ok=True)
    config.db_path.write_bytes(b"sqlite_placeholder")
    repo_id = generate_uuid()
    assert repo_id != "family"
    mirror = config.repositories["family"].mirror_path
    register_repo(conn, repo_id, "family", str(mirror))
    for i in range(1, 4):
        content = _pack_bytes(i, 100 * i)
        sha = _sha(content)
        register_pack(conn, sha256=sha, size_bytes=100 * i, repo_id=repo_id)
        (mirror / "data" / sha).write_bytes(content)
    _readable_metadata(mirror)
    return {
        "config": config,
        "conn": conn,
        "repo_id": repo_id,
        "xorriso": _fake_xorriso(),
        "dvdisaster": MagicMock(),
    }


class TestEscrowDriftUuidRepo:
    """#571: splits are found by the packs' catalog repo_id (a UUID), and a
    record that an earlier build left under the repository's name still
    counts once the catalog is upgraded (#1220)."""

    _split_orch = staticmethod(TestEscrowDrift._split_orch)

    @staticmethod
    def _start_here(manifest) -> str:
        return (manifest.staging_path / "START_HERE.txt").read_text(
            encoding="utf-8"
        )

    def test_split_under_repo_id_passes_and_reaches_disc_text(
        self, uuid_orch_env
    ):
        from tests.unit.split_rows import write_split_row

        env = uuid_orch_env
        write_split_row(env["conn"], env["repo_id"], 3, 5, 777)
        orch = self._split_orch(env, key_split=True, k=3, n=5)
        manifest = _stage_one(orch)  # must not raise
        text = self._start_here(manifest)
        assert "YOUR PASSWORD IS SPLIT INTO 5 SHARE CARDS" in text
        assert "You need ANY 3 of them." in text

    def test_legacy_name_keyed_record_passes_preflight(self, uuid_orch_env):
        from tests.unit.split_rows import upgrade_split_rows, write_split_row

        env = uuid_orch_env
        write_split_row(env["conn"], "family", 3, 5, 777)  # pre-#571 shape
        assert upgrade_split_rows(env["conn"]) == []
        orch = self._split_orch(env, key_split=True, k=3, n=5)
        manifest = _stage_one(orch)  # must not raise
        assert manifest.volume_id > 0

    def test_legacy_name_keyed_record_reaches_disc_text(self, uuid_orch_env):
        """Config says 2-of-5; the legacy record says 3-of-4; with the drift
        override the disc text still follows the record."""
        from tests.unit.split_rows import upgrade_split_rows, write_split_row

        env = uuid_orch_env
        write_split_row(env["conn"], "family", 3, 4, 777)
        assert upgrade_split_rows(env["conn"]) == []
        orch = self._split_orch(env, key_split=True, k=2, n=5,
                                allow_drift=True)
        text = self._start_here(_stage_one(orch))
        assert "YOUR PASSWORD IS SPLIT INTO 4 SHARE CARDS" in text
        assert "You need ANY 3 of them." in text
        assert "any 2" not in text.lower()

    def test_legacy_record_with_config_false_aborts(self, uuid_orch_env):
        from lcsas.db.password_state import SplitDriftError
        from tests.unit.split_rows import upgrade_split_rows, write_split_row

        env = uuid_orch_env
        write_split_row(env["conn"], "family", 3, 5, 12345)
        assert upgrade_split_rows(env["conn"]) == []
        orch = self._split_orch(env, key_split=False)
        with pytest.raises(SplitDriftError) as ei:
            _stage_one(orch)
        msg = str(ei.value)
        assert "password split drift for repository 'family':" in msg
        assert "split=false" in msg
        assert "3-of-5" in msg

    def test_drift_message_names_repository_not_uuid(self, uuid_orch_env):
        from lcsas.db.password_state import SplitDriftError

        env = uuid_orch_env
        orch = self._split_orch(env, key_split=True)
        with pytest.raises(SplitDriftError) as ei:
            _stage_one(orch)
        msg = str(ei.value)
        assert "password split drift for repository 'family':" in msg
        assert "'lcsas --config ... password split --repo family'" in msg
        assert env["repo_id"] not in msg


# =========================================================================
# FUP-01: operator burn protocol — checkpoints, blank-check, eject, receipts
# =========================================================================


class FakeOperatorPrompt:
    """Recording prompt: stores every checkpoint message, never blocks."""

    def __init__(self) -> None:
        self.messages: list[str] = []

    def checkpoint(self, message: str) -> None:
        self.messages.append(message)


def _seed_multi_vol(conn, config, num_packs=5, pack_size=None):
    """Seed packs sized so a TEST_TINY (2 MB) session needs >1 volume:
    two fit a volume beside its disc metadata (#1284)."""
    if pack_size is None:
        pack_size = tiny_pack_size(2)
    config.db_path.parent.mkdir(parents=True, exist_ok=True)
    config.db_path.write_bytes(b"sqlite_placeholder")
    register_repo(conn, "family", "Family Photos",
                  str(config.repositories["family"].mirror_path))
    data_dir = config.repositories["family"].mirror_path / "data"
    for i in range(1, num_packs + 1):
        content = _pack_bytes(i, pack_size)
        sha = _sha(content)
        register_pack(conn, sha256=sha, size_bytes=pack_size, repo_id="family")
        (data_dir / sha).write_bytes(content)
    _readable_metadata(config.repositories["family"].mirror_path)


@pytest.fixture
def multi_vol_env(tmp_path):
    """Three-volume session on TEST_TINY (5 packs, two fit a volume
    beside its measured disc metadata, #811 → 3 discs)."""
    config = _make_config(tmp_path)
    conn = get_memory_connection()
    create_all(conn)
    _seed_multi_vol(conn, config)

    xorriso = MagicMock()

    def _fake_create_iso(source_dir, output_iso, volume_label, **kwargs):
        Path(output_iso).parent.mkdir(parents=True, exist_ok=True)
        Path(output_iso).write_bytes(b"\x00" * 4096)
        return Path(output_iso)

    xorriso.create_iso.side_effect = _fake_create_iso
    _wire_drive_identity(xorriso)
    xorriso.verify_disc = MagicMock(return_value=True)
    xorriso.media_status = MagicMock(return_value=MediaStatus.BLANK)
    dvdisaster = MagicMock()

    def _device_reader(device, length):
        return hashlib.sha256((b"\x00" * 4096)[:length]).hexdigest()

    return {
        "config": config, "conn": conn,
        "xorriso": xorriso, "dvdisaster": dvdisaster,
        "device_reader": _device_reader,
    }


def _make_orch(env, prompt):
    return BurnOrchestrator(
        env["config"], env["conn"], env["xorriso"], env["dvdisaster"],
        device_reader=env["device_reader"], prompt=prompt,
    )


class TestOperatorProtocol:
    """FUP-01 mitigations 1, 2, 4 (mitigation 3 is BURN-04/FMA-03)."""

    def test_burn_session_checkpoints_between_volumes(self, multi_vol_env):
        """3-volume interactive session: one swap prompt + one labeling
        prompt per volume, eject after each, exact labels in messages."""
        prompt = FakeOperatorPrompt()
        orch = _make_orch(multi_vol_env, prompt)
        result = orch.stage()
        labels = [m.volume_label for m in result.manifests]
        assert len(labels) >= 3

        ejected: list[str] = []
        import lcsas.burn.orchestrator as orch_mod
        orig = orch_mod.eject_tray
        orch_mod.eject_tray = lambda device: (ejected.append(device), True)[1]
        try:
            receipts = orch.burn_session(
                result.session_id, "Offsite_Safe", skip_burn=False,
                interactive=True,
            )
        finally:
            orch_mod.eject_tray = orig

        assert all(r.verify_passed for r in receipts)
        # One swap prompt per volume, naming "Disc i of N" and the label.
        swaps = [m for m in prompt.messages if "Insert a BLANK disc" in m]
        assert len(swaps) == len(labels)
        for i, label in enumerate(labels, start=1):
            assert any(f"Disc {i} of {len(labels)}" in m and label in m
                       for m in swaps), f"no swap prompt for disc {i}"
        # One labeling prompt per volume, with the exact label + location.
        label_msgs = [m for m in prompt.messages if "write on it now" in m]
        assert len(label_msgs) == len(labels)
        for label in labels:
            assert any(label in m and "Offsite_Safe" in m for m in label_msgs)
        # Tray ejected once per burned disc.
        assert len(ejected) == len(labels)

    def test_burn_session_no_prompt_flag(self, multi_vol_env):
        """interactive=False: prompt never called (protects cdemu/CI)."""
        prompt = FakeOperatorPrompt()
        orch = _make_orch(multi_vol_env, prompt)
        result = orch.stage()

        orch.burn_session(result.session_id, "Home_Shelf",
                          skip_burn=False, interactive=False)
        assert prompt.messages == []

    def test_skip_burn_implies_non_interactive(self, multi_vol_env):
        """skip_burn=True forces non-interactive even with interactive=True."""
        prompt = FakeOperatorPrompt()
        orch = _make_orch(multi_vol_env, prompt)
        result = orch.stage()
        orch.burn_session(result.session_id, "Home_Shelf",
                          skip_burn=True, interactive=True)
        assert prompt.messages == []

    def test_burn_refuses_closed_media(self, multi_vol_env):
        """media_status=closed: burn_iso never runs, error names the device
        and says insert a blank disc, volume stays STAGING, no copy."""
        from lcsas.db.volume_copies import get_copies_for_volume
        from lcsas.db.volumes import get_volume_by_id

        multi_vol_env["xorriso"].media_status = MagicMock(
            return_value=MediaStatus.CLOSED,
        )
        prompt = FakeOperatorPrompt()
        orch = _make_orch(multi_vol_env, prompt)
        result = orch.stage()
        vid = result.manifests[0].volume_id

        with pytest.raises(ValueError) as ei:
            orch.burn_session(result.session_id, "Home_Shelf",
                              skip_burn=False, interactive=True)
        msg = str(ei.value)
        assert multi_vol_env["config"].optical_device in msg
        assert "blank disc" in msg.lower()
        multi_vol_env["xorriso"].burn_iso.assert_not_called()
        vol = get_volume_by_id(multi_vol_env["conn"], vid)
        assert vol.status == "STAGING"
        assert get_copies_for_volume(multi_vol_env["conn"], vid) == []

    def test_verify_fails_on_volume_id_mismatch(self, multi_vol_env):
        """read_disc_volume_id returns the wrong label → verify fails, a
        VERIFY_FAIL event names both labels, and no ACTIVE copy is recorded."""
        from lcsas.db.volume_copies import get_copies_for_volume
        from lcsas.db.volume_events import get_events_for_volume

        multi_vol_env["xorriso"].read_disc_volume_id = MagicMock(
            return_value="WRONG-LABEL-9999",
        )
        prompt = FakeOperatorPrompt()
        orch = _make_orch(multi_vol_env, prompt)
        result = orch.stage()
        vid = result.manifests[0].volume_id
        label = result.manifests[0].volume_label

        receipts = orch.burn_session(
            result.session_id, "Home_Shelf",
            skip_burn=False, interactive=True,
        )
        assert all(not r.verify_passed for r in receipts)
        events = get_events_for_volume(multi_vol_env["conn"], vid)
        fails = [e for e in events if e.event_type == "VERIFY_FAIL"]
        assert any("WRONG-LABEL-9999" in e.detail and label in e.detail
                   for e in fails)
        # BURN-05: a failed disc is never recorded as a copy.
        assert get_copies_for_volume(multi_vol_env["conn"], vid) == []

    def test_receipt_written_per_volume(self, multi_vol_env):
        """Kill the burn on volume 2 of N: volume 1's durable receipt exists."""
        result_holder = {}
        prompt = FakeOperatorPrompt()
        orch = _make_orch(multi_vol_env, prompt)
        result = orch.stage()
        result_holder["labels"] = [m.volume_label for m in result.manifests]

        calls = {"n": 0}

        def _burn(iso_path, device="/dev/sr0"):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("simulated burn failure on disc 2")

        multi_vol_env["xorriso"].burn_iso = MagicMock(side_effect=_burn)
        # _wire_drive_identity reads burn_iso.call_args; keep it wired.
        _wire_drive_identity(multi_vol_env["xorriso"])

        with pytest.raises(RuntimeError):
            orch.burn_session(result.session_id, "Home_Shelf",
                              skip_burn=False, interactive=True)

        receipts_dir = multi_vol_env["config"].db_path.parent / "receipts"
        first_label = result_holder["labels"][0]
        written = list(receipts_dir.glob(f"*{first_label}*Home_Shelf*.json"))
        assert written, "volume 1 receipt missing after mid-session crash"

    def test_mid_session_burn_failure_marks_session_partial(self, multi_vol_env):
        """R4-C4 (#494): disc 2 of N fails to burn.  The session is PARTIAL,
        disc 1 keeps its VERIFIED status and its copy, and disc 2 goes back
        to STAGING with no copy.  (This replaces round-4 T24, which set
        PARTIAL itself and then asserted it.)"""
        from lcsas.db.sessions import get_session
        from lcsas.db.volume_copies import get_copies_for_volume

        conn = multi_vol_env["conn"]
        orch = _make_orch(multi_vol_env, FakeOperatorPrompt())
        result = orch.stage()
        assert len(result.manifests) >= 2, "fixture must stage several discs"
        first, second = (m.volume_label for m in result.manifests[:2])

        calls = {"n": 0}

        def _burn(iso_path, device="/dev/sr0"):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("simulated burn failure on disc 2")

        multi_vol_env["xorriso"].burn_iso = MagicMock(side_effect=_burn)
        _wire_drive_identity(multi_vol_env["xorriso"])

        with pytest.raises(RuntimeError, match="disc 2"):
            orch.burn_session(result.session_id, "Home_Shelf",
                              skip_burn=False, interactive=True)

        assert get_session(conn, result.session_id).status == "PARTIAL"
        by_label = {v.label: v for v in list_volumes(conn)}
        assert by_label[first].status == "VERIFIED"
        first_copies = get_copies_for_volume(conn, by_label[first].volume_id)
        assert [c.location for c in first_copies] == ["Home_Shelf"]
        assert by_label[second].status == "STAGING"
        assert get_copies_for_volume(conn, by_label[second].volume_id) == []

    def test_first_disc_burn_failure_does_not_mark_partial(self, multi_vol_env):
        """Nothing burned yet, so the session is not PARTIAL."""
        from lcsas.db.sessions import get_session

        conn = multi_vol_env["conn"]
        orch = _make_orch(multi_vol_env, FakeOperatorPrompt())
        result = orch.stage()
        before = get_session(conn, result.session_id).status
        multi_vol_env["xorriso"].burn_iso = MagicMock(
            side_effect=RuntimeError("simulated burn failure on disc 1"))
        _wire_drive_identity(multi_vol_env["xorriso"])

        with pytest.raises(RuntimeError, match="disc 1"):
            orch.burn_session(result.session_id, "Home_Shelf",
                              skip_burn=False, interactive=True)

        assert get_session(conn, result.session_id).status == before != "PARTIAL"



class TestPerRepoKeySplit:
    """#587: one archive holds a split repository and an unsplit one."""

    @staticmethod
    def _mixed_orch(orch_env, *, k=2, n=3):
        import dataclasses

        base = orch_env["config"]
        family = dataclasses.replace(
            base.repositories["family"],
            key_split=True, key_threshold=k, key_shares=n,
        )
        documents = RepositoryConfig(
            name="documents", mirror_path=base.mirror_base_path / "documents",
        )
        # #1184: the disc pages list the sets the catalog holds, so
        # documents is registered, as 'repo add' does, with a readable
        # mirror (every active repository's metadata goes on each disc).
        (documents.mirror_path / "data").mkdir(parents=True)
        _readable_metadata(documents.mirror_path)
        register_repo(orch_env["conn"], "documents", "documents",
                      str(documents.mirror_path))
        cfg = dataclasses.replace(
            base, key_split=False,
            repositories={"family": family, "documents": documents},
        )
        return BurnOrchestrator(
            cfg, orch_env["conn"], orch_env["xorriso"], orch_env["dvdisaster"],
        )

    def test_mixed_archive_burns_and_names_each_repository(self, orch_env):
        from tests.unit.split_rows import write_split_row

        write_split_row(orch_env["conn"], "family", 2, 3, 4242)
        manifest = _stage_one(self._mixed_orch(orch_env))  # no drift
        start = (manifest.staging_path / "START_HERE.txt").read_text(
            encoding="utf-8"
        )
        info = (manifest.staging_path / "PASSWORD_INFO.txt").read_text(
            encoding="utf-8"
        )
        for text in (start, info):
            # #1217: by its catalog name, as the disc's marker has it.
            assert "Family Photos : any 2 of 3 share cards" in text
            assert "(documents) has an ordinary password" in text
        assert "Password: SPLIT into 3 share cards (any 2 rebuild it)" in info

    def test_mixed_archive_still_catches_per_repo_drift(self, orch_env):
        from lcsas.db.password_state import SplitDriftError
        from tests.unit.split_rows import write_split_row

        write_split_row(orch_env["conn"], "family", 2, 3, 4242)
        with pytest.raises(SplitDriftError) as ei:
            _stage_one(self._mixed_orch(orch_env, k=3, n=5))
        assert "[repos.family] or [defaults]" in str(ei.value)


def _unreadable_disc(device: str, length_bytes: int) -> str:
    """#1081: a disc that cannot be read back.  The post-burn check is the
    SHA-256 read-back alone (it reads every byte), so a failed read-back
    stands in for the -check_media failure these tests used to fake."""
    raise OSError(f"read error on {device}")
