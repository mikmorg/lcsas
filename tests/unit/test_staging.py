"""Tests for staging builder and repository metadata / disc catalog injection."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from lcsas.config.settings import LCSASConfig, RepositoryConfig
from lcsas.db.connection import get_connection
from lcsas.db.models import Pack, Volume
from lcsas.db.schema import create_all
from lcsas.staging.builder import (
    CorruptPacksError,
    MirrorUnavailableError,
    MissingPacksError,
    StagingBuilder,
)
from lcsas.staging.metadata import HolographicInjector


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


class TestStagingBuilder:
    def _make_pack(self, sha256: str, size: int = 100) -> Pack:
        return Pack(
            pack_id=1, sha256=sha256, size_bytes=size,
            repo_id="test", is_pruned=False, created_at="",
        )

    def test_initialize(self, tmp_path):
        root = tmp_path / "staging"
        builder = StagingBuilder(root)
        builder.initialize()
        assert root.is_dir()
        assert (root / "data").is_dir()

    def test_stage_packs_flat_layout(self, tmp_path):
        # Create mirror with flat layout
        content_a, content_b = b"content_a", b"content_b"
        sha_a, sha_b = _sha(content_a), _sha(content_b)
        mirror_data = tmp_path / "mirror" / "data"
        mirror_data.mkdir(parents=True)
        (mirror_data / sha_a).write_bytes(content_a)
        (mirror_data / sha_b).write_bytes(content_b)

        staging_root = tmp_path / "staging"
        builder = StagingBuilder(staging_root)
        builder.initialize()

        packs = [
            self._make_pack(sha_a, size=len(content_a)),
            self._make_pack(sha_b, size=len(content_b)),
        ]
        staged = builder.stage_packs(packs, mirror_data)

        assert staged == 2
        # Two-level layout on staging: data/<prefix>/<hash>
        assert (staging_root / "data" / sha_a[:2] / sha_a).exists()
        assert (staging_root / "data" / sha_b[:2] / sha_b).exists()

    def test_stage_packs_two_level_layout(self, tmp_path):
        # Create mirror with two-level layout
        content = b"data"
        sha = _sha(content)
        mirror_data = tmp_path / "mirror" / "data"
        (mirror_data / sha[:2]).mkdir(parents=True)
        (mirror_data / sha[:2] / sha).write_bytes(content)

        staging_root = tmp_path / "staging"
        builder = StagingBuilder(staging_root)
        builder.initialize()

        packs = [self._make_pack(sha, size=len(content))]
        staged = builder.stage_packs(packs, mirror_data)
        assert staged == 1

    def test_stage_missing_pack_raises(self, tmp_path):
        mirror_data = tmp_path / "mirror" / "data"
        mirror_data.mkdir(parents=True)

        staging_root = tmp_path / "staging"
        builder = StagingBuilder(staging_root)
        builder.initialize()

        packs = [self._make_pack("nonexistent")]
        with pytest.raises(MissingPacksError, match="nonexistent"):
            builder.stage_packs(packs, mirror_data)

    def test_symlink_pack_treated_as_missing(self, tmp_path):
        """Symlink pack files are rejected to prevent path injection attacks."""
        mirror_data = tmp_path / "mirror" / "data"
        mirror_data.mkdir(parents=True)

        # Create a real file and a symlink pointing somewhere else
        target = tmp_path / "outside_mirror_file.bin"
        target.write_bytes(b"secret_content")
        symlink = mirror_data / "aabbcc"
        symlink.symlink_to(target)

        staging_root = tmp_path / "staging"
        builder = StagingBuilder(staging_root)
        builder.initialize()

        packs = [self._make_pack("aabbcc")]
        with pytest.raises(MissingPacksError, match="aabbcc"):
            builder.stage_packs(packs, mirror_data)

        # Destination should not have been created
        assert not (staging_root / "data" / "aa" / "aabbcc").exists()

    def test_cleanup(self, tmp_path):
        staging_root = tmp_path / "staging"
        builder = StagingBuilder(staging_root)
        builder.initialize()
        (staging_root / "data" / "file.bin").write_bytes(b"x")
        builder.cleanup()
        assert not staging_root.exists()


class TestHolographicInjector:
    def test_inject_metadata(self, tmp_mirror, tmp_path):
        staging_root = tmp_path / "staging"
        staging_root.mkdir()

        injector = HolographicInjector(staging_root)
        injector.inject_metadata({"test_repo": tmp_mirror})

        meta = staging_root / "metadata" / "test_repo"
        assert (meta / "index").is_dir()
        assert (meta / "snapshots").is_dir()
        assert (meta / "keys").is_dir()
        assert (meta / "config").is_file()

    def test_a_metadata_folder_already_there_is_never_written_over(
        self, tmp_mirror, tmp_path,
    ):
        """#1228: each volume is staged in a new folder, so the folders
        are copied once.  A second copy is refused, not swapped in."""
        staging_root = tmp_path / "staging"
        staging_root.mkdir()
        index = staging_root / "metadata" / "test_repo" / "index"
        index.mkdir(parents=True)
        (index / "old").write_text("kept")

        with pytest.raises(FileExistsError):
            HolographicInjector(staging_root).inject_metadata(
                {"test_repo": tmp_mirror})

        assert [p.name for p in index.iterdir()] == ["old"]
        assert (index / "old").read_text() == "kept"

    def test_inject_metadata_raises_when_repo_config_missing(self, tmp_path):
        """BURN-01: a required repo whose mirror lacks config+keys fails loud.

        Repos with packs on the volume must keep the disc self-describing;
        an unmounted/bare mirror root raises instead of silently injecting
        nothing.
        """
        staging_root = tmp_path / "staging"
        staging_root.mkdir()
        bare_mirror = tmp_path / "bare_mirror"
        bare_mirror.mkdir()  # exists, but has neither config nor keys/

        injector = HolographicInjector(staging_root)
        with pytest.raises(MirrorUnavailableError, match="test_repo"):
            injector.inject_metadata(
                {"test_repo": bare_mirror}, required_repos={"test_repo"}
            )

    def test_inject_metadata_non_required_repo_still_skipped(self, tmp_path):
        """Repos without packs on this volume keep the lenient skip.

        With nothing to copy, no metadata/<repo_id>/ folder is made at all:
        an empty folder on a disc only confuses the restore scripts' set
        menu (rc6: it used to be created empty).
        """
        staging_root = tmp_path / "staging"
        staging_root.mkdir()
        bare_mirror = tmp_path / "bare_mirror"
        bare_mirror.mkdir()

        injector = HolographicInjector(staging_root)
        injector.inject_metadata({"test_repo": bare_mirror})  # must not raise
        assert not (staging_root / "metadata" / "test_repo").exists()

    def test_inject_catalog(self, tmp_path):
        staging_root = tmp_path / "staging"
        staging_root.mkdir()
        db_file = tmp_path / "catalog.db"
        db_file.write_text("fake db")

        injector = HolographicInjector(staging_root)
        injector.inject_catalog(db_file)

        assert (staging_root / "catalog.db").read_text() == "fake db"

    def test_inject_catalog_switches_a_wal_copy_to_a_rollback_journal(self, tmp_path):
        """#534: a WAL catalog cannot be opened on a read-only disc."""
        import sqlite3

        staging_root = tmp_path / "staging"
        staging_root.mkdir()
        db_file = tmp_path / "catalog.db"
        conn = sqlite3.connect(db_file)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE t (x)")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        HolographicInjector(staging_root).inject_catalog(db_file)
        conn.close()

        dst = staging_root / "catalog.db"
        assert dst.read_bytes()[18:20] == b"\x01\x01"
        assert sorted(p.name for p in staging_root.iterdir()) == ["catalog.db"]
        ro = sqlite3.connect(f"file:{dst}?mode=ro", uri=True)
        try:
            assert ro.execute("SELECT x FROM t").fetchall() == [(1,)]
        finally:
            ro.close()

    def test_write_volume_info(self, tmp_path):
        staging_root = tmp_path / "staging"
        staging_root.mkdir()

        vol = Volume(
            volume_id=1, label="TEST_001", uuid="test-uuid-123",
            media_type="TEST_TINY", capacity_bytes=1048576,
            used_bytes=0, location="Home", status="STAGING",
            created_at="2026-01-01", closed_at=None, verified_at=None,
        )

        injector = HolographicInjector(staging_root)
        injector.write_volume_info(vol)

        info_path = staging_root / "volume_info.json"
        assert info_path.exists()
        info = json.loads(info_path.read_text())
        assert info["uuid"] == "test-uuid-123"
        assert info["label"] == "TEST_001"
        assert info["media_type"] == "TEST_TINY"

    def test_write_volume_info_with_packs(self, tmp_path):
        """volume_info.json includes pack_count, total_bytes, repos, manifest."""
        staging_root = tmp_path / "staging"
        staging_root.mkdir()

        vol = Volume(
            volume_id=1, label="TEST_001", uuid="test-uuid-123",
            media_type="TEST_TINY", capacity_bytes=1048576,
            used_bytes=3000, location="Home", status="STAGING",
            created_at="2026-01-01", closed_at=None, verified_at=None,
        )
        packs = [
            Pack(pack_id=1, sha256="aaa111", size_bytes=1000,
                 repo_id="family", is_pruned=False, created_at=""),
            Pack(pack_id=2, sha256="bbb222", size_bytes=2000,
                 repo_id="work", is_pruned=False, created_at=""),
        ]

        injector = HolographicInjector(staging_root)
        injector.write_volume_info(vol, packs=packs)

        info = json.loads((staging_root / "volume_info.json").read_text())
        assert info["pack_count"] == 2
        assert info["total_bytes"] == 3000
        assert info["repositories"] == ["family", "work"]
        assert info["sha256_manifest"] == ["aaa111", "bbb222"]

    def test_write_volume_info_no_packs_omits_manifest(self, tmp_path):
        """When no packs are provided, manifest fields are absent."""
        staging_root = tmp_path / "staging"
        staging_root.mkdir()

        vol = Volume(
            volume_id=1, label="TEST_001", uuid="u",
            media_type="TEST_TINY", capacity_bytes=1048576,
            used_bytes=0, location="Home", status="STAGING",
            created_at="2026-01-01", closed_at=None, verified_at=None,
        )

        injector = HolographicInjector(staging_root)
        injector.write_volume_info(vol)

        info = json.loads((staging_root / "volume_info.json").read_text())
        assert "pack_count" not in info
        assert "sha256_manifest" not in info

    def test_write_restore_instructions(self, tmp_path):
        """RESTORE_INSTRUCTIONS.txt is written to staging root."""
        staging_root = tmp_path / "staging"
        staging_root.mkdir()

        injector = HolographicInjector(staging_root)
        injector.write_restore_instructions()

        txt = (staging_root / "RESTORE_INSTRUCTIONS.txt").read_text()
        assert "LCSAS Data Disc" in txt
        assert "encryption PASSWORD" in txt
        assert "rustic" in txt

    def test_restore_instructions_no_placeholder_url(self, tmp_path):
        """RESTORE_INSTRUCTIONS.txt must not contain placeholder URLs."""
        staging_root = tmp_path / "staging"
        staging_root.mkdir()

        injector = HolographicInjector(staging_root)
        injector.write_restore_instructions()

        txt = (staging_root / "RESTORE_INSTRUCTIONS.txt").read_text()
        assert "your-org" not in txt
        assert "github.com/your-org" not in txt

    def test_restore_instructions_get_help_advice(self, tmp_path):
        """RESTORE_INSTRUCTIONS.txt should tell users to seek professional help."""
        staging_root = tmp_path / "staging"
        staging_root.mkdir()

        injector = HolographicInjector(staging_root)
        injector.write_restore_instructions()

        txt = (staging_root / "RESTORE_INSTRUCTIONS.txt").read_text()
        assert "computer professional" in txt

    def test_write_start_here_with_config(self, tmp_path):
        """START_HERE.txt generated from config survivability fields."""
        staging_root = tmp_path / "staging"
        staging_root.mkdir()

        config = LCSASConfig(
            mirror_base_path=tmp_path / "mirror",
            staging_path=tmp_path / "staging",
            db_path=tmp_path / "db.db",
            archive_owner="John Smith",
            archive_description="Family photos and videos 2000-2025",
            key_storage_hints="Paper copy in the home safe",
            technical_contact="Jane Smith (jane@example.com)",
            repositories={
                "family": RepositoryConfig(
                    name="family",
                    mirror_path=tmp_path / "mirror" / "family",
                    password_file=Path("/keys/family.key"),
                ),
            },
        )

        injector = HolographicInjector(staging_root)
        injector.write_start_here(config)

        txt = (staging_root / "START_HERE.txt").read_text()
        assert "John Smith" in txt
        assert "Family photos and videos 2000-2025" in txt
        assert "Paper copy in the home safe" in txt
        assert "Jane Smith" in txt
        assert "START HERE" in txt
        assert "WITHOUT THE PASSWORD" in txt
        assert "family" in txt  # repo name

    def test_write_start_here_defaults(self, tmp_path):
        """START_HERE.txt uses reasonable defaults when config fields are empty."""
        staging_root = tmp_path / "staging"
        staging_root.mkdir()

        config = LCSASConfig(
            mirror_base_path=tmp_path / "mirror",
            staging_path=tmp_path / "staging",
            db_path=tmp_path / "db.db",
        )

        injector = HolographicInjector(staging_root)
        injector.write_start_here(config)

        txt = (staging_root / "START_HERE.txt").read_text()
        assert "START HERE" in txt
        assert "WITHOUT THE PASSWORD" in txt
        assert "computer professional" in txt

    def test_start_here_and_key_info_password_wording(self, tmp_path):
        """FUP-03: the three heir-facing files must not claim the password is
        'NOT on any disc (for security)' and must carry the new
        password-locked-key-files + offline-guessing warning."""
        staging_root = tmp_path / "staging"
        staging_root.mkdir()

        config = LCSASConfig(
            mirror_base_path=tmp_path / "mirror",
            staging_path=tmp_path / "staging",
            db_path=tmp_path / "db.db",
            repositories={
                "family": RepositoryConfig(
                    name="family",
                    mirror_path=tmp_path / "mirror" / "family",
                    password_file=Path("/keys/family.key"),
                ),
            },
        )

        injector = HolographicInjector(staging_root)
        injector.write_start_here(config)
        injector.write_key_info(config)
        injector.write_restore_instructions()

        start_here = (staging_root / "START_HERE.txt").read_text()
        key_info = (staging_root / "PASSWORD_INFO.txt").read_text()
        restore = (staging_root / "RESTORE_INSTRUCTIONS.txt").read_text()

        for txt in (start_here, key_info, restore):
            # Old false-comfort wording is gone.
            assert "NOT on any disc (for security)" not in txt
            assert "NOT stored on any disc for security" not in txt
            # New honest wording present.
            assert "password-locked key files" in txt
            assert "DISC_CONFIDENTIALITY.md" in txt
        # The brute-force warning must appear in the heir-facing files.
        assert "guess" in start_here.lower()
        assert "guess" in key_info.lower()
        assert "guess" in restore.lower()

    def test_write_key_info_with_repos(self, tmp_path):
        """PASSWORD_INFO.txt lists repos and password file names."""
        staging_root = tmp_path / "staging"
        staging_root.mkdir()

        config = LCSASConfig(
            mirror_base_path=tmp_path / "mirror",
            staging_path=tmp_path / "staging",
            db_path=tmp_path / "db.db",
            key_storage_hints="In the safe deposit box",
            repositories={
                "family": RepositoryConfig(
                    name="family",
                    mirror_path=tmp_path / "mirror" / "family",
                    password_file=Path("/keys/family.key"),
                ),
                "work": RepositoryConfig(
                    name="work",
                    mirror_path=tmp_path / "mirror" / "work",
                ),
            },
        )

        injector = HolographicInjector(staging_root)
        injector.write_key_info(config)

        txt = (staging_root / "PASSWORD_INFO.txt").read_text()
        assert "family" in txt
        assert "work" in txt
        assert "Key ID" not in txt  # #1222: heirs never handle keys
        assert "family.key" in txt
        assert "safe deposit box" in txt

    def test_write_key_info_no_repos(self, tmp_path):
        """PASSWORD_INFO.txt handles empty repositories gracefully."""
        staging_root = tmp_path / "staging"
        staging_root.mkdir()

        config = LCSASConfig(
            mirror_base_path=tmp_path / "mirror",
            staging_path=tmp_path / "staging",
            db_path=tmp_path / "db.db",
        )

        injector = HolographicInjector(staging_root)
        injector.write_key_info(config)

        txt = (staging_root / "PASSWORD_INFO.txt").read_text()
        assert "PASSWORD INFORMATION" in txt
        assert "No backup sets are configured." in txt

    def test_write_config_summary_with_repos(self, tmp_path):
        """CONFIG_SUMMARY.txt includes config fields and repo names."""
        staging_root = tmp_path / "staging"
        staging_root.mkdir()

        config = LCSASConfig(
            mirror_base_path=tmp_path / "mirror",
            staging_path=tmp_path / "staging",
            db_path=tmp_path / "db.db",
            archive_owner="Alice Smith",
            archive_description="Family archive 2000-2025",
            technical_contact="bob@example.com",
            repositories={
                "photos": RepositoryConfig(
                    name="photos",
                    mirror_path=tmp_path / "mirror" / "photos",
                    password_file=Path("/keys/photos.key"),
                ),
            },
        )

        injector = HolographicInjector(staging_root)
        injector.write_config_summary(config)

        txt = (staging_root / "CONFIG_SUMMARY.txt").read_text()
        assert "CONFIGURATION SUMMARY" in txt
        assert "Alice Smith" in txt
        assert "Family archive 2000-2025" in txt
        assert "bob@example.com" in txt
        assert "photos" in txt
        # Filesystem paths should NOT appear
        assert str(tmp_path) not in txt
        assert "Filesystem paths are omitted" in txt

    def test_write_config_summary_minimal(self, tmp_path):
        """CONFIG_SUMMARY.txt handles empty config gracefully."""
        staging_root = tmp_path / "staging"
        staging_root.mkdir()

        config = LCSASConfig(
            mirror_base_path=tmp_path / "mirror",
            staging_path=tmp_path / "staging",
            db_path=tmp_path / "db.db",
        )

        injector = HolographicInjector(staging_root)
        injector.write_config_summary(config)

        txt = (staging_root / "CONFIG_SUMMARY.txt").read_text()
        assert "CONFIGURATION SUMMARY" in txt
        assert "Media type:" in txt
        assert "Filesystem paths are omitted" in txt
        # #699: the ignored redundancy knob is not shown as protection.
        assert "ECC:             dvdisaster RS03" in txt
        assert "ECC redundancy" not in txt

    def test_write_disc_care(self, tmp_path):
        """DISC_CARE.txt contains storage guidance."""
        staging_root = tmp_path / "staging"
        staging_root.mkdir()

        injector = HolographicInjector(staging_root)
        injector.write_disc_care()

        txt = (staging_root / "DISC_CARE.txt").read_text()
        assert "DISC CARE" in txt
        assert "HANDLING" in txt
        assert "STORAGE" in txt
        assert "ENVIRONMENT" in txt
        assert "15-25" in txt  # temperature range
        assert "M-DISC" in txt
        assert "PERIODIC VERIFICATION" in txt


class TestPartialStagedPack:
    """Test for T17: partial staging file (non-zero, wrong size) re-stages (R3-M6)."""

    def _make_pack(self, sha256: str, size: int) -> Pack:
        return Pack(
            pack_id=1, sha256=sha256, size_bytes=size,
            repo_id="test", is_pruned=False, created_at="",
        )

    def test_partial_staged_pack_re_stages(self, tmp_path):
        """Partially-written pack (wrong size) is re-staged from source."""
        # Create mirror with full pack
        mirror_data = tmp_path / "mirror" / "data"
        mirror_data.mkdir(parents=True)
        full_content = b"x" * 1000
        sha = _sha(full_content)
        (mirror_data / sha).write_bytes(full_content)

        # Create staging with partial file (half size)
        staging_root = tmp_path / "staging"
        staging_root.mkdir()
        builder = StagingBuilder(staging_root)
        builder.initialize()

        prefix_dir = staging_root / "data" / sha[:2]
        prefix_dir.mkdir(parents=True, exist_ok=True)
        partial_path = prefix_dir / sha
        partial_path.write_bytes(b"x" * 500)  # Only half the expected size

        # Stage the pack (should detect partial and re-stage)
        pack = self._make_pack(sha, size=1000)
        staged = builder.stage_packs([pack], mirror_data)

        assert staged == 1
        # File should now be full size
        assert partial_path.stat().st_size == 1000
        assert partial_path.read_bytes() == full_content


class TestStagePackContentVerification:
    """BURN-02: every staged pack's bytes must hash to its pack ID.

    The dst is a hardlink to the mirror inode, so the staging-time hash
    checks the actual mirror bytes — the only live copy — before they
    are replicated to every disc at every location.
    """

    def _make_pack(self, sha256: str, size: int) -> Pack:
        return Pack(
            pack_id=1, sha256=sha256, size_bytes=size,
            repo_id="test", is_pruned=False, created_at="",
        )

    def test_stage_rejects_pack_with_corrupt_content(self, tmp_path):
        """A mirror pack whose bytes don't hash to its filename aborts staging."""
        good_content = b"the bytes rustic originally wrote"
        sha = _sha(good_content)
        rotted = b"the bytes after silent NAS bit-rot!"  # same name, wrong bytes

        mirror_data = tmp_path / "mirror" / "data"
        mirror_data.mkdir(parents=True)
        (mirror_data / sha).write_bytes(rotted)

        staging_root = tmp_path / "staging"
        builder = StagingBuilder(staging_root)
        builder.initialize()

        pack = self._make_pack(sha, size=len(rotted))
        with pytest.raises(CorruptPacksError, match="CORRUPT") as excinfo:
            builder.stage_packs([pack], mirror_data)

        assert excinfo.value.corrupt == [(sha, _sha(rotted))]
        # The corrupt file must not linger in the staging tree.
        assert not (staging_root / "data" / sha[:2] / sha).exists()

    def test_fresh_hardlink_is_hash_verified(self, tmp_path):
        """Fresh stage of a corrupt source raises; good siblings still staged."""
        good = b"valid pack content"
        good_sha = _sha(good)
        bad = b"corrupt pack content"
        bad_sha = _sha(b"what the corrupt pack SHOULD contain")

        mirror_data = tmp_path / "mirror" / "data"
        mirror_data.mkdir(parents=True)
        (mirror_data / good_sha).write_bytes(good)
        (mirror_data / bad_sha).write_bytes(bad)

        builder = StagingBuilder(tmp_path / "staging")
        builder.initialize()

        packs = [
            self._make_pack(good_sha, size=len(good)),
            self._make_pack(bad_sha, size=len(bad)),
        ]
        with pytest.raises(CorruptPacksError, match=bad_sha[:12]):
            builder.stage_packs(packs, mirror_data)

    def test_preexisting_large_staged_pack_is_hash_verified(self, tmp_path, monkeypatch):
        """Pre-existing dst is hash-checked at ANY size (the 500 MB skip is gone).

        Uses a sparse 600 MB file (above the deleted threshold) and a mock
        on ``sha256_file`` to pin that the content check actually runs.
        """
        size = 600_000_000  # > the removed 500_000_000 threshold
        sha = "c" * 64

        mirror_data = tmp_path / "mirror" / "data"
        mirror_data.mkdir(parents=True)
        with open(mirror_data / sha, "wb") as f:
            f.truncate(size)  # sparse — no real disk usage

        staging_root = tmp_path / "staging"
        builder = StagingBuilder(staging_root)
        builder.initialize()

        dst = staging_root / "data" / sha[:2] / sha
        dst.parent.mkdir(parents=True)
        with open(dst, "wb") as f:
            f.truncate(size)  # pre-existing dst with the correct size

        mock_hash = MagicMock(return_value=sha)
        monkeypatch.setattr("lcsas.staging.builder.sha256_file", mock_hash)

        pack = self._make_pack(sha, size=size)
        staged = builder.stage_packs([pack], mirror_data)

        assert staged == 1
        mock_hash.assert_called_once()
        assert mock_hash.call_args[0][0] == dst

    def test_happy_path_hashes_each_pack_exactly_once(self, tmp_path, monkeypatch):
        """Acceptance: every staged pack is read+hashed exactly once."""
        from lcsas.utils.hashing import sha256_file as real_sha256_file

        contents = [b"pack one content", b"pack two content", b"pack three"]
        mirror_data = tmp_path / "mirror" / "data"
        mirror_data.mkdir(parents=True)
        packs = []
        for c in contents:
            sha = _sha(c)
            (mirror_data / sha).write_bytes(c)
            packs.append(self._make_pack(sha, size=len(c)))

        builder = StagingBuilder(tmp_path / "staging")
        builder.initialize()

        mock_hash = MagicMock(side_effect=real_sha256_file)
        monkeypatch.setattr("lcsas.staging.builder.sha256_file", mock_hash)

        staged = builder.stage_packs(packs, mirror_data)

        assert staged == len(contents)
        assert mock_hash.call_count == len(contents)

    def test_corrupt_preexisting_dst_restaged_from_good_source(self, tmp_path):
        """A bit-rotted leftover in staging is re-staged from a good mirror copy."""
        content = b"y" * 1000
        sha = _sha(content)

        mirror_data = tmp_path / "mirror" / "data"
        mirror_data.mkdir(parents=True)
        (mirror_data / sha).write_bytes(content)

        staging_root = tmp_path / "staging"
        builder = StagingBuilder(staging_root)
        builder.initialize()

        dst = staging_root / "data" / sha[:2] / sha
        dst.parent.mkdir(parents=True)
        dst.write_bytes(b"z" * 1000)  # right size, wrong bytes

        pack = self._make_pack(sha, size=1000)
        staged = builder.stage_packs([pack], mirror_data)

        assert staged == 1
        assert dst.read_bytes() == content


# ── #491 (UX_CONCERNS 010): plain-text VOLUME_INFO.txt on every data disc ──


def _volume(created_at: str = "2026-10-30 12:34:56") -> Volume:
    return Volume(
        volume_id=7, label="LCSAS_BD25_2026_0003", uuid="u-3",
        media_type="BD25", capacity_bytes=25_025_314_816,
        used_bytes=0, location="Home", status="STAGING",
        created_at=created_at, closed_at=None, verified_at=None,
    )


def _packs() -> list[Pack]:
    return [
        Pack(pack_id=1, sha256="a" * 64, size_bytes=2_000_000_000,
             repo_id="family", is_pruned=False, created_at=""),
        Pack(pack_id=2, sha256="b" * 64, size_bytes=500_000_000,
             repo_id="family", is_pruned=False, created_at=""),
        Pack(pack_id=3, sha256="c" * 64, size_bytes=1_500_000,
             repo_id="work", is_pruned=False, created_at=""),
    ]


class TestVolumeInfoTxt:
    def test_written_with_the_json(self, tmp_path):
        """write_volume_info writes the text twin next to volume_info.json."""
        from lcsas import __version__

        root = tmp_path / "staging"
        root.mkdir()
        HolographicInjector(root).write_volume_info(
            _volume(), packs=_packs(), burn_session_position=(2, 3),
        )
        assert (root / "volume_info.json").is_file()
        text = (root / "VOLUME_INFO.txt").read_text(encoding="utf-8")

        assert "Label:         LCSAS_BD25_2026_0003" in text
        assert "Volume:        2 of 3 in its burn session" in text
        # #818: a date and time as a person writes them, in minutes.
        assert "Prepared on:   2026-10-30 12:34 UTC\n" in text
        assert f"Made with:     LCSAS version {__version__}" in text
        assert "Media type:    BD25 (25.0 GB BD-R)" in text
        assert "family (2 packs, 2.5 GB)" in text
        assert "work (1 pack, 1.5 MB)" in text
        assert "Packs:         3 packs, 2.5 GB in all" in text
        assert "START_HERE.txt" in text
        # Written at staging time: it must not claim a burn date.
        assert "burned on" not in text.lower()
        assert "before the disc was burned" in " ".join(text.split())

    def test_session_position_unknown(self, tmp_path):
        """Without a burn session (prepare) the Volume line is left out."""
        root = tmp_path / "staging"
        root.mkdir()
        HolographicInjector(root).write_volume_info(_volume(), packs=_packs())
        text = (root / "VOLUME_INFO.txt").read_text(encoding="utf-8")
        assert "Volume:" not in text
        assert "burn session" not in text
        # The lines around it are still there.
        assert "Label:         LCSAS_BD25_2026_0003\n  Prepared on:" in text

    @pytest.mark.parametrize(
        ("created_at", "shown"),
        [
            # What the catalog writes since #730.
            ("2026-11-16T14:17:11.996+00:00", "2026-11-16 14:17 UTC"),
            # Another offset is shown in UTC.
            ("2026-11-16T16:17:11.996+02:00", "2026-11-16 14:17 UTC"),
            # SQLite CURRENT_TIMESTAMP (before #730): naive UTC.
            ("2026-11-16 14:17:11", "2026-11-16 14:17 UTC"),
            # Unreadable: shown as it is, never made up.
            ("sometime: soon", "sometime: soon"),
            ("", "(not recorded)"),
        ],
    )
    def test_prepared_on_is_written_for_a_person(
        self, tmp_path, created_at, shown,
    ):
        """#818: "Prepared on" was the raw catalog timestamp
        (2026-11-16T14:17:11.996+00:00).  The heir reads this line; no
        program does (they read created_at in volume_info.json, which
        keeps the catalog's text)."""
        root = tmp_path / "staging"
        root.mkdir()
        HolographicInjector(root).write_volume_info(
            _volume(created_at=created_at)
        )
        text = (root / "VOLUME_INFO.txt").read_text(encoding="utf-8")
        assert f"  Prepared on:   {shown}\n" in text
        info = json.loads((root / "volume_info.json").read_text())
        assert info["created_at"] == created_at

    def test_no_packs_and_unknown_media(self, tmp_path):
        """Callers that pass no packs still get a readable file."""
        root = tmp_path / "staging"
        root.mkdir()
        vol = dataclasses.replace(
            _volume(created_at="2026-01-01"), media_type="FUTURE_DISC",
        )
        HolographicInjector(root).write_volume_info(vol)
        text = (root / "VOLUME_INFO.txt").read_text(encoding="utf-8")
        assert "Media type:    FUTURE_DISC" in text
        assert "Prepared on:   2026-01-01\n" in text  # not a full timestamp: no UTC
        assert "Packs:         (not listed in this file)" in text

    def test_start_here_and_instructions_mention_it(self, tmp_path):
        root = tmp_path / "staging"
        root.mkdir()
        config = LCSASConfig(
            mirror_base_path=tmp_path / "mirror",
            staging_path=tmp_path / "staging",
            db_path=tmp_path / "db.db",
        )
        injector = HolographicInjector(root)
        injector.write_start_here(config)
        injector.write_restore_instructions()
        assert "VOLUME_INFO.txt" in (root / "START_HERE.txt").read_text()
        assert "VOLUME_INFO.txt" in (root / "RESTORE_INSTRUCTIONS.txt").read_text()


# ── #491 item 11: PASSWORD_INFO.txt says "one password" only when true ──


def _key_info(tmp_path: Path, files: dict[str, Path | None]) -> str:
    root = tmp_path / "staging"
    root.mkdir()
    config = LCSASConfig(
        mirror_base_path=tmp_path / "mirror",
        staging_path=tmp_path / "staging",
        db_path=tmp_path / "db.db",
        repositories={
            name: RepositoryConfig(
                name=name, mirror_path=tmp_path / "mirror" / name, password_file=pw,
            )
            for name, pw in files.items()
        },
    )
    HolographicInjector(root).write_key_info(config)
    return " ".join((root / "PASSWORD_INFO.txt").read_text().split())


_SHARED = "uses the same password file"
_OWN = "Each backup set listed above has its own password file."
_NEED = "You need the password of the backup set you want to restore."


class TestPasswordInfoSharedSentence:
    def test_shared_file_says_one_password_opens_all(self, tmp_path):
        text = _key_info(tmp_path, {
            "family": Path("/keys/archive.key"),
            "work": Path("/keys/archive.key"),
        })
        assert _SHARED in text
        assert "opens all of them" in text
        assert _OWN not in text

    def test_shared_file_compared_after_normalising(self, tmp_path):
        text = _key_info(tmp_path, {
            "family": Path("/keys/archive.key"),
            "work": Path("/keys/./sub/../archive.key"),
        })
        assert _SHARED in text

    def test_different_files_say_each_has_its_own(self, tmp_path):
        text = _key_info(tmp_path, {
            "family": Path("/keys/family.key"),
            "work": Path("/keys/work.key"),
        })
        assert _OWN in text
        assert "the password of the backup set you want to restore" in text
        assert _SHARED not in text
        # The old unconditional sentence is gone.
        assert "likely works for all" not in text

    def test_same_file_name_in_different_folders_is_not_shared(self, tmp_path):
        text = _key_info(tmp_path, {
            "family": Path("/home/alice/pw.txt"),
            "work": Path("/home/bob/pw.txt"),
        })
        assert _OWN in text
        assert _SHARED not in text

    def test_unconfigured_file_claims_nothing(self, tmp_path):
        """A repository with no password file set proves neither claim."""
        text = _key_info(tmp_path, {
            "family": Path("/keys/archive.key"),
            "work": None,
        })
        assert _NEED in text
        assert _OWN not in text
        assert _SHARED not in text

    def test_partly_shared_files_claim_nothing(self, tmp_path):
        """Two repositories share a file and a third has its own."""
        text = _key_info(tmp_path, {
            "family": Path("/keys/archive.key"),
            "photos": Path("/keys/archive.key"),
            "work": Path("/keys/work.key"),
        })
        assert _NEED in text
        assert _OWN not in text
        assert _SHARED not in text

    def test_single_repository_has_no_note(self, tmp_path):
        text = _key_info(tmp_path, {"family": Path("/keys/archive.key")})
        assert "NOTE:" not in text
        assert _OWN not in text
        assert _SHARED not in text


def _mem_conn() -> sqlite3.Connection:
    conn = get_connection(":memory:")
    create_all(conn)
    return conn


class TestOrphanedStagingCleanup:
    def test_detect_no_orphans(self, tmp_path):
        from lcsas.config.settings import LCSASConfig
        from lcsas.staging.cleanup import detect_orphaned_staging

        staging = tmp_path / "staging"
        staging.mkdir()
        cfg = LCSASConfig(
            mirror_base_path=tmp_path, staging_path=staging, db_path=tmp_path / "db",
        )
        conn = _mem_conn()
        result = detect_orphaned_staging(cfg, conn)
        assert result == []

    def test_detect_orphan_dir(self, tmp_path):
        from lcsas.config.settings import LCSASConfig
        from lcsas.staging.cleanup import detect_orphaned_staging

        staging = tmp_path / "staging"
        staging.mkdir()
        (staging / "2025-01-01T00-00-00.000000+00-00-deadbeef").mkdir()
        cfg = LCSASConfig(
            mirror_base_path=tmp_path, staging_path=staging, db_path=tmp_path / "db",
        )
        conn = _mem_conn()

        result = detect_orphaned_staging(cfg, conn)
        assert len(result) == 1
        assert result[0].name == "2025-01-01T00-00-00.000000+00-00-deadbeef"

    def test_active_session_not_detected(self, tmp_path):
        from lcsas.config.settings import LCSASConfig
        from lcsas.staging.cleanup import detect_orphaned_staging

        staging = tmp_path / "staging"
        staging.mkdir()
        active_dir = staging / "active"
        active_dir.mkdir()
        cfg = LCSASConfig(
            mirror_base_path=tmp_path, staging_path=staging, db_path=tmp_path / "db",
        )
        conn = _mem_conn()

        # Add an active session pointing to this dir
        conn.execute(
            "INSERT INTO burn_sessions (session_id, media_type, status, staging_dir) "
            "VALUES (?, ?, ?, ?)",
            ("s1", "TEST_TINY", "STAGED", str(active_dir)),
        )
        conn.commit()

        result = detect_orphaned_staging(cfg, conn)
        assert result == []

    def test_unmanaged_entries_are_reported(self, tmp_path):
        """#486: stray files and legacy single-volume dirs are listed;
        session dirs, and what is in them, aren't (#1228: the ECC step
        leaves no file of its own there any more)."""
        from lcsas.config.settings import LCSASConfig
        from lcsas.staging.cleanup import detect_unmanaged_staging

        staging = tmp_path / "staging"
        staging.mkdir()
        (staging / "LCSAS-TINY-0003.iso").write_bytes(b"iso")
        (staging / "LCSAS-TINY-0003.iso.ecc.tmp").write_bytes(b"tmp")
        (staging / "LCSAS-TINY-0003").mkdir()             # execute() layout
        orphan = staging / "2025-01-01T00-00-00.000000+00-00-deadbeef"
        orphan.mkdir()
        active = staging / "2025-02-02T00-00-00.000000+00-00-cafef00d"
        (active / "sub").mkdir(parents=True)
        (active / "V1.iso").write_bytes(b"iso")
        (active / "sub" / "V2.unfinished").write_bytes(b"killed augment")
        cfg = LCSASConfig(
            mirror_base_path=tmp_path, staging_path=staging, db_path=staging / "catalog.db",
        )
        (staging / "catalog.db").write_bytes(b"")          # catalog lives here
        conn = _mem_conn()
        conn.execute(
            "INSERT INTO burn_sessions (session_id, media_type, status, staging_dir) "
            "VALUES ('s1', 'TEST_TINY', 'STAGED', ?)",
            (str(active),),
        )
        conn.commit()

        found = {p.relative_to(staging).as_posix()
                 for p in detect_unmanaged_staging(cfg, conn)}
        assert found == {
            "LCSAS-TINY-0003",
            "LCSAS-TINY-0003.iso",
            "LCSAS-TINY-0003.iso.ecc.tmp",
        }

    @pytest.mark.parametrize("held", [
        "session.json", "LCSAS_BD25_2026_0007.iso", None,
        # Work of a killed stage: no finished ISO, nothing to burn.
        "LCSAS_BD25_2026_0007.unfinished",
    ])
    @pytest.mark.parametrize("row", [
        None, "CLEANED", "CLEANED, no path", "CLEANED, moved",
        "STAGED", "STAGED, no path", "STAGED, moved",
    ])
    def test_a_session_the_catalog_does_not_know(self, tmp_path, held, row):
        """#1227: its staged work may wait for a burn, so it is listed and
        never removed.  A folder with none of it, and what a CLEANED
        session left behind, may be removed.  A session the catalog does
        know is known by its ID too: the staging area may have moved since
        the path was recorded."""
        from lcsas.config.settings import LCSASConfig
        from lcsas.staging.cleanup import (
            detect_orphaned_staging,
            detect_unmanaged_staging,
        )

        session_id = "2025-01-01T00:00:00.000000+00:00-deadbeef"
        staging = tmp_path / "staging"
        folder = staging / session_id.replace(":", "-")
        (folder / "LCSAS_BD25_2026_0007").mkdir(parents=True)
        if held:
            (folder / held).write_bytes(b"x")
        cfg = LCSASConfig(
            mirror_base_path=tmp_path, staging_path=staging,
            db_path=tmp_path / "db",
        )
        conn = _mem_conn()
        if row:
            status, _, path = row.partition(", ")
            # #958: a catalog rebuilt from discs has no staging_dir.
            recorded = {
                "": folder, "no path": "",
                "moved": tmp_path / "old" / "staging" / folder.name,
            }[path]
            conn.execute(
                "INSERT INTO burn_sessions "
                "(session_id, media_type, status, staging_dir) "
                "VALUES (?, 'BD25', ?, ?)",
                (session_id, status, str(recorded)),
            )
            conn.commit()

        kept = row is None and held in (
            "session.json", "LCSAS_BD25_2026_0007.iso")
        open_session = row is not None and row.startswith("STAGED")
        assert detect_orphaned_staging(cfg, conn) == (
            [] if kept or open_session else [folder])
        assert detect_unmanaged_staging(cfg, conn) == ([folder] if kept else [])

    def test_clean_orphaned(self, tmp_path):
        from lcsas.staging.cleanup import clean_orphaned_staging

        orphan = tmp_path / "orphan"
        orphan.mkdir()
        (orphan / "file.iso").write_bytes(b"data")

        count = clean_orphaned_staging([orphan])
        assert count == 1
        assert not orphan.exists()
