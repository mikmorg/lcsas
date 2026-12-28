"""Tests for restore/executor.py — cache assembly and restore execution."""

from __future__ import annotations

import errno
import hashlib
import os
from unittest.mock import MagicMock

import pytest

from lcsas.restore.executor import RestoreExecutor
from lcsas.utils.hashing import sha256_file
from tests.unit.failing_open import fail_open


@pytest.fixture
def mock_rustic():
    return MagicMock()


@pytest.fixture
def executor(mock_rustic):
    return RestoreExecutor(mock_rustic)


@pytest.fixture
def metadata_source(tmp_path):
    """Create a fake metadata source with index/snapshots/keys/config."""
    src = tmp_path / "metadata_src"
    for subdir in ["index", "snapshots", "keys"]:
        d = src / subdir
        d.mkdir(parents=True)
        (d / "data.json").write_text('{"test": true}')
    (src / "config").write_text('{"version": 2}')
    return src


# =========================================================================
# prepare_cache()
# =========================================================================


class TestPrepareCache:
    def test_creates_cache_structure(self, executor, metadata_source, tmp_path):
        """Creates cache dir with data/, index/, snapshots/, keys/, config."""
        cache = tmp_path / "cache"
        executor.prepare_cache(cache, metadata_source)

        assert cache.is_dir()
        assert (cache / "data").is_dir()
        assert (cache / "index").is_dir()
        assert (cache / "snapshots").is_dir()
        assert (cache / "keys").is_dir()
        assert (cache / "config").is_file()

    def test_copies_metadata_contents(self, executor, metadata_source, tmp_path):
        """Metadata files are actually copied."""
        cache = tmp_path / "cache"
        executor.prepare_cache(cache, metadata_source)

        assert (cache / "index" / "data.json").read_text() == '{"test": true}'
        assert (cache / "config").read_text() == '{"version": 2}'

    def test_a_kept_cache_gets_the_newer_metadata(self, executor, metadata_source, tmp_path):
        """#1226: a cache reused after a new backup kept the index and the
        snapshot list of its first run, and rustic did not find the new
        snapshot.  The packs stay."""
        cache = tmp_path / "cache"
        executor.prepare_cache(cache, metadata_source)
        (cache / "data" / "ab").mkdir()
        (cache / "data" / "ab" / "pack").write_bytes(b"ingested")

        (metadata_source / "index" / "data.json").unlink()
        (metadata_source / "index" / "newer").write_text("newer index")
        (metadata_source / "snapshots" / "newer").write_text("newer snapshot")
        (metadata_source / "config").write_text('{"version": 2, "n": 2}')
        executor.prepare_cache(cache, metadata_source)

        assert [p.name for p in (cache / "index").iterdir()] == ["newer"]
        assert (cache / "snapshots" / "newer").read_text() == "newer snapshot"
        assert (cache / "config").read_text() == '{"version": 2, "n": 2}'
        assert (cache / "data" / "ab" / "pack").read_bytes() == b"ingested"
        assert sorted(p.name for p in cache.iterdir()) == [
            "config", "data", "index", "keys", "snapshots"]

    def test_a_half_filled_folder_is_filled(self, executor, metadata_source, tmp_path):
        """#1226: an index/ left empty by a copy that was stopped was
        never filled again."""
        cache = tmp_path / "cache"
        (cache / "index").mkdir(parents=True)
        (cache / ".index.new").mkdir()  # left by a run that was killed
        executor.prepare_cache(cache, metadata_source)
        assert (cache / "index" / "data.json").is_file()
        assert not (cache / ".index.new").exists()

    def test_a_read_only_source_can_be_taken_twice(self, executor, metadata_source, tmp_path):
        """A disc's folders and files are read-only, and so are their
        copies."""
        cache = tmp_path / "cache"
        folders = [metadata_source / d for d in ("index", "snapshots", "keys")]
        for d in folders:
            (d / "data.json").chmod(0o444)
            d.chmod(0o555)
        try:
            executor.prepare_cache(cache, metadata_source)
            executor.prepare_cache(cache, metadata_source)
            assert (cache / "keys" / "data.json").is_file()
        finally:
            for d in (*folders, *(cache / d.name for d in folders)):
                if d.is_dir():
                    d.chmod(0o755)

    @pytest.mark.parametrize("fails", ["copy", "swap"])
    def test_a_failed_refresh_leaves_the_old_metadata(
        self, executor, metadata_source, tmp_path, monkeypatch, fails,
    ):
        cache = tmp_path / "cache"
        executor.prepare_cache(cache, metadata_source)
        for d in ("index", "snapshots", "keys"):
            (metadata_source / d / "data.json").write_text("newer")
        if fails == "copy":  # the last thing copied
            def no_space(_src, _dst):
                raise OSError(errno.ENOSPC, "No space left on device")
            monkeypatch.setattr("lcsas.restore.executor.copy_file", no_space)
        else:  # the last thing put in place
            real = os.rename

            def refuses(src, dst):
                if str(src).endswith(".config.new"):
                    raise OSError(errno.EIO, "Input/output error")
                real(src, dst)
            monkeypatch.setattr("lcsas.restore.executor.os.rename", refuses)

        with pytest.raises(OSError):
            executor.prepare_cache(cache, metadata_source)

        for d in ("index", "snapshots", "keys"):
            assert (cache / d / "data.json").read_text() == '{"test": true}', d
        assert (cache / "config").read_text() == '{"version": 2}'
        assert sorted(p.name for p in cache.iterdir()) == [
            "config", "data", "index", "keys", "snapshots"]

    def test_the_cache_as_its_own_source_is_left_alone(self, executor, metadata_source):
        before = (metadata_source / "index").stat().st_ino
        executor.prepare_cache(metadata_source, metadata_source)
        assert (metadata_source / "index").stat().st_ino == before
        assert (metadata_source / "index" / "data.json").is_file()

    def test_missing_subdir_raises(self, executor, tmp_path):
        """Missing source subdirectories raise FileNotFoundError with a clear message."""
        cache = tmp_path / "cache"
        source = tmp_path / "partial_metadata"
        source.mkdir()
        # Only create index/, skip snapshots/ and keys/
        (source / "index").mkdir()
        (source / "index" / "data.json").write_text("{}")

        with pytest.raises(FileNotFoundError, match="snapshots"):
            executor.prepare_cache(cache, source)

    def test_missing_all_subdirs_raises(self, executor, tmp_path):
        """Completely missing metadata raises FileNotFoundError."""
        cache = tmp_path / "cache"
        source = tmp_path / "empty_metadata"
        source.mkdir()

        with pytest.raises(FileNotFoundError, match="every disc"):
            executor.prepare_cache(cache, source)

    def test_missing_config_raises(self, executor, tmp_path):
        """Missing repository config raises FileNotFoundError with a clear message."""
        cache = tmp_path / "cache"
        source = tmp_path / "meta_no_config"
        source.mkdir()
        # Create all metadata subdirs but no config file
        for subdir in ("index", "snapshots", "keys"):
            (source / subdir).mkdir()

        with pytest.raises(FileNotFoundError, match="config"):
            executor.prepare_cache(cache, source)


# =========================================================================
# ingest_volume()
# =========================================================================


class TestIngestVolume:
    def _setup_volume(self, tmp_path, layout="flat"):
        """Create a simulated mounted volume with pack files."""
        mount = tmp_path / "volume"
        data_dir = mount / "data"
        data_dir.mkdir(parents=True)

        sha1 = "a" * 64
        sha2 = "b" * 64
        sha3 = "c" * 64

        if layout == "flat":
            (data_dir / sha1).write_bytes(b"pack1_data")
            (data_dir / sha2).write_bytes(b"pack2_data")
        elif layout == "two_level":
            (data_dir / sha1[:2]).mkdir()
            (data_dir / sha1[:2] / sha1).write_bytes(b"pack1_data")
            (data_dir / sha2[:2]).mkdir()
            (data_dir / sha2[:2] / sha2).write_bytes(b"pack2_data")

        return mount, [sha1, sha2, sha3]

    def test_flat_layout_ingest(self, executor, tmp_path):
        """Ingest packs from flat data layout."""
        mount, shas = self._setup_volume(tmp_path, layout="flat")
        cache = tmp_path / "cache"
        cache.mkdir()

        result = executor.ingest_volume(cache, mount, [shas[0], shas[1]], verify=False)
        assert result.ingested == 2
        assert (cache / "data" / shas[0][:2] / shas[0]).exists()
        assert (cache / "data" / shas[1][:2] / shas[1]).exists()

    def test_two_level_layout_ingest(self, executor, tmp_path):
        """Ingest packs from two-level hash-prefix layout."""
        mount, shas = self._setup_volume(tmp_path, layout="two_level")
        cache = tmp_path / "cache"
        cache.mkdir()

        result = executor.ingest_volume(cache, mount, [shas[0], shas[1]], verify=False)
        assert result.ingested == 2

    def test_missing_pack_not_counted(self, executor, tmp_path):
        """Pack not on volume is reported as failed (not counted as ingested)."""
        mount, shas = self._setup_volume(tmp_path, layout="flat")
        cache = tmp_path / "cache"
        cache.mkdir()

        # Pass collect_failures=True so missing pack is added to failed list
        result = executor.ingest_volume(
            cache, mount, [shas[2]], verify=False, collect_failures=True
        )  # sha3 doesn't exist
        assert result.ingested == 0
        assert shas[2] in result.failed

    def test_already_cached_skipped(self, executor, tmp_path):
        """Pack already in cache is skipped (not re-copied)."""
        mount, shas = self._setup_volume(tmp_path, layout="flat")
        cache = tmp_path / "cache"
        (cache / "data").mkdir(parents=True)
        # Pre-populate cache with sha1 in two-level layout
        prefix = cache / "data" / shas[0][:2]
        prefix.mkdir(parents=True)
        (prefix / shas[0]).write_bytes(b"already_here")

        result = executor.ingest_volume(cache, mount, [shas[0], shas[1]], verify=False)
        assert result.ingested == 1  # only sha2 ingested
        # sha1 should NOT be overwritten
        assert (cache / "data" / shas[0][:2] / shas[0]).read_bytes() == b"already_here"

    def test_mixed_found_and_missing(self, executor, tmp_path):
        """Returns correct count when some packs found, some not."""
        mount, shas = self._setup_volume(tmp_path, layout="flat")
        cache = tmp_path / "cache"
        cache.mkdir()

        result = executor.ingest_volume(
            cache, mount, [shas[0], shas[2]], verify=False, collect_failures=True
        )
        assert result.ingested == 1  # sha1 found, sha3 missing

    def test_duplicate_required_packs(self, executor, tmp_path):
        """Duplicate SHA-256 entries should not double-count ingested packs."""
        mount, shas = self._setup_volume(tmp_path, layout="flat")
        cache = tmp_path / "cache"
        cache.mkdir()

        # Pass sha1 twice
        result = executor.ingest_volume(
            cache, mount, [shas[0], shas[0]], verify=False,
        )
        # First copy ingested; second skipped (already exists)
        assert result.ingested == 1

    def test_verify_true_good_pack_copied_and_counted(self, executor, tmp_path):
        """verify=True: pack whose content hashes to expected SHA is ingested
        and the post-copy debug log (line 302) is exercised."""
        pack_data = b"pack_verify_test"
        real_sha = hashlib.sha256(pack_data).hexdigest()

        mount = tmp_path / "volume"
        data_dir = mount / "data"
        data_dir.mkdir(parents=True)
        (data_dir / real_sha).write_bytes(pack_data)

        cache = tmp_path / "cache"
        cache.mkdir()

        result = executor.ingest_volume(cache, mount, [real_sha], verify=True)
        assert result.ingested == 1
        assert (cache / "data" / real_sha[:2] / real_sha).read_bytes() == pack_data

    def test_corrupt_cached_pack_removed_and_reingested(self, executor, tmp_path):
        """verify=True + already-cached corrupt file: corrupt file is removed
        and re-ingested from volume (lines 253-260)."""
        pack_data = b"pack_verify_test"
        real_sha = hashlib.sha256(pack_data).hexdigest()

        mount = tmp_path / "volume"
        data_dir = mount / "data"
        data_dir.mkdir(parents=True)
        (data_dir / real_sha).write_bytes(pack_data)

        cache = tmp_path / "cache"
        prefix = cache / "data" / real_sha[:2]
        prefix.mkdir(parents=True)
        # Pre-populate cache with CORRUPT content (won't hash to real_sha)
        corrupt_file = prefix / real_sha
        corrupt_file.write_bytes(b"corrupt_bytes_that_do_not_match")

        result = executor.ingest_volume(cache, mount, [real_sha], verify=True)
        # Should have re-ingested the good copy
        assert result.ingested == 1
        assert corrupt_file.read_bytes() == pack_data

    def test_cached_valid_pack_skipped_with_verify(self, executor, tmp_path):
        """verify=True + already-cached valid file: file kept, not re-copied
        (line 264 — the 'else: continue' branch after re-verify passes)."""
        pack_data = b"pack_verify_test"
        real_sha = hashlib.sha256(pack_data).hexdigest()

        mount = tmp_path / "volume"
        data_dir = mount / "data"
        data_dir.mkdir(parents=True)
        (data_dir / real_sha).write_bytes(pack_data)

        cache = tmp_path / "cache"
        prefix = cache / "data" / real_sha[:2]
        prefix.mkdir(parents=True)
        # Pre-populate cache with the CORRECT content
        (prefix / real_sha).write_bytes(pack_data)

        result = executor.ingest_volume(cache, mount, [real_sha], verify=True)
        # Already present and valid — counted as 0 newly ingested (skipped)
        assert result.ingested == 0
        # File content must be untouched
        assert (prefix / real_sha).read_bytes() == pack_data

    def test_zero_byte_cached_pack_removed_and_reingested(self, executor, tmp_path):
        """verify=False + zero-byte cached file: file is removed and re-ingested
        from volume (lines 268-273)."""
        mount = tmp_path / "volume"
        data_dir = mount / "data"
        data_dir.mkdir(parents=True)
        sha = "a" * 64
        (data_dir / sha).write_bytes(b"real_pack_data")

        cache = tmp_path / "cache"
        prefix = cache / "data" / sha[:2]
        prefix.mkdir(parents=True)
        # Pre-populate cache with a ZERO-BYTE file (simulates aborted copy)
        (prefix / sha).write_bytes(b"")

        result = executor.ingest_volume(cache, mount, [sha], verify=False)
        assert result.ingested == 1
        assert (prefix / sha).read_bytes() == b"real_pack_data"

    def test_missing_pack_raises_without_collect_failures(self, executor, tmp_path):
        """Pack not found on volume raises PackCorruptionError when
        collect_failures=False (line 317)."""
        from lcsas.restore.executor import PackCorruptionError

        mount = tmp_path / "volume"
        (mount / "data").mkdir(parents=True)
        absent_sha = "f" * 64

        cache = tmp_path / "cache"
        cache.mkdir()

        with pytest.raises(PackCorruptionError, match=absent_sha):
            executor.ingest_volume(
                cache, mount, [absent_sha],
                verify=False, collect_failures=False,
            )


# =========================================================================
# execute_restore()
# =========================================================================


class TestExecuteRestore:
    def test_delegates_to_rustic_runner(self, executor, mock_rustic, tmp_path):
        """Should call rustic.restore() with correct arguments."""
        cache = tmp_path / "cache"
        target = tmp_path / "target"
        pw_file = tmp_path / "password.txt"
        pw_file.write_text("testpass")

        executor.execute_restore(cache, "abc123", target, pw_file)

        mock_rustic.restore.assert_called_once_with(
            snapshot_id="abc123",
            repo_path=cache,
            password_file=pw_file,
            target_path=target,
        )

    def test_resume_skips_existing_correct_file(self, executor, mock_rustic, tmp_path):
        """Issue #92 — interrupted restores must not start over on re-run.

        The executor must NOT remove or truncate pre-existing files in the
        target directory before calling rustic.  Rustic 0.11.2 skips files
        whose size+mtime already match the snapshot, so the resume is only
        correct if the executor leaves the target untouched.

        We pre-create a file in the target directory with a known content,
        call execute_restore, then assert: (a) rustic.restore was called
        exactly once (no pre-clobber loop before the call), and (b) the
        pre-existing file was not overwritten by the executor itself.
        """
        cache = tmp_path / "cache"
        cache.mkdir()
        target = tmp_path / "target"
        target.mkdir()

        # Simulate a partially-restored file from a previous interrupted run.
        already_restored = target / "some_file.dat"
        sentinel_content = b"already restored content"
        already_restored.write_bytes(sentinel_content)

        pw_file = tmp_path / "password.txt"
        pw_file.write_text("testpass")

        executor.execute_restore(cache, "snap123", target, pw_file)

        # Executor must have called rustic exactly once (no retries or cleanup).
        mock_rustic.restore.assert_called_once()

        # The executor must not have clobbered the pre-existing file —
        # that is rustic's responsibility based on size+mtime comparison.
        assert already_restored.exists(), (
            "executor removed pre-existing file before calling rustic; "
            "interrupted restores would start over (Issue #92)"
        )
        assert already_restored.read_bytes() == sentinel_content, (
            "executor overwrote pre-existing file content before calling rustic"
        )


# =========================================================================
# Phase 21.2.b — portable SHA-256 verify (xorriso-free)
# =========================================================================


class TestVerifyIsoSha256:
    """Standalone verify_iso_sha256 helper — detect-only integrity check."""

    def _good_iso(self, tmp_path):
        iso = tmp_path / "good.iso"
        iso.write_bytes(b"this is a fake ISO" * 100)
        return iso, sha256_file(iso)

    def test_match_returns_true(self, tmp_path):
        from lcsas.restore.executor import verify_iso_sha256
        iso, sha = self._good_iso(tmp_path)
        assert verify_iso_sha256(iso, sha) is True

    def test_mismatch_returns_false(self, tmp_path, caplog):
        from lcsas.restore.executor import verify_iso_sha256
        iso, _ = self._good_iso(tmp_path)
        bogus = "0" * 64
        assert verify_iso_sha256(iso, bogus) is False
        assert "FAILED" in caplog.text

    def test_case_insensitive(self, tmp_path):
        """Hex compares are case-insensitive — operators paste from
        wherever, restore tooling shouldn't fail on uppercase A vs
        lowercase a."""
        from lcsas.restore.executor import verify_iso_sha256
        iso, sha = self._good_iso(tmp_path)
        assert verify_iso_sha256(iso, sha.upper()) is True

    def test_missing_file_returns_false(self, tmp_path):
        from lcsas.restore.executor import verify_iso_sha256
        assert verify_iso_sha256(tmp_path / "absent.iso", "0" * 64) is False

    def test_malformed_expected_hash_returns_false(self, tmp_path):
        from lcsas.restore.executor import verify_iso_sha256
        iso, _ = self._good_iso(tmp_path)
        # Too short.
        assert verify_iso_sha256(iso, "abc") is False
        # Wrong length.
        assert verify_iso_sha256(iso, "f" * 63) is False
        # Contains a non-hex character.
        assert verify_iso_sha256(iso, "g" * 64) is False


# =========================================================================
# collect_failures mode
# =========================================================================

class TestIngestCollectFailures:
    """Tests for ingest_volume with collect_failures=True."""

    def test_collect_failures_returns_result(self, executor, tmp_path):
        """collect_failures=True returns an IngestionResult."""
        from lcsas.restore.executor import IngestionResult

        mount = tmp_path / "volume" / "data"
        mount.mkdir(parents=True)
        sha = "a" * 64
        (mount / sha).write_bytes(b"pack_data")

        cache = tmp_path / "cache"
        cache.mkdir()

        result = executor.ingest_volume(
            cache, tmp_path / "volume", [sha],
            verify=False, collect_failures=True,
        )
        assert isinstance(result, IngestionResult)
        assert result.ingested == 1
        assert result.failed == []

    def test_corrupt_pack_collected_not_raised(self, executor, tmp_path):
        """Corrupt pack is added to failed list, not raised."""
        mount = tmp_path / "volume" / "data"
        mount.mkdir(parents=True)
        # Use a sha that won't match the content
        fake_sha = "deadbeef" * 8  # 64 chars
        (mount / fake_sha).write_bytes(b"corrupt_data")

        cache = tmp_path / "cache"
        cache.mkdir()

        result = executor.ingest_volume(
            cache, tmp_path / "volume", [fake_sha],
            verify=True, collect_failures=True,
        )
        assert result.ingested == 0
        assert fake_sha in result.failed
        # The corrupt file should have been removed
        assert not (cache / "data" / fake_sha[:2] / fake_sha).exists()

    def test_corrupt_pack_raises_without_collect(self, executor, tmp_path):
        """Without collect_failures, corrupt pack raises PackCorruptionError."""
        from lcsas.restore.executor import PackCorruptionError

        mount = tmp_path / "volume" / "data"
        mount.mkdir(parents=True)
        fake_sha = "deadbeef" * 8
        (mount / fake_sha).write_bytes(b"corrupt_data")

        cache = tmp_path / "cache"
        cache.mkdir()

        with pytest.raises(PackCorruptionError):
            executor.ingest_volume(
                cache, tmp_path / "volume", [fake_sha],
                verify=True, collect_failures=False,
            )

    def test_mixed_good_and_corrupt(self, executor, tmp_path):
        """Mix of good (verify=False) and corrupt packs."""
        mount = tmp_path / "volume" / "data"
        mount.mkdir(parents=True)

        # Good pack (content matches sha — use verify=False for simplicity)
        good_sha = "a" * 64
        (mount / good_sha).write_bytes(b"good_data")

        # Corrupt pack
        bad_sha = "deadbeef" * 8
        (mount / bad_sha).write_bytes(b"bad_data")

        cache = tmp_path / "cache"
        cache.mkdir()

        # With verify=False, both succeed
        result = executor.ingest_volume(
            cache, tmp_path / "volume", [good_sha, bad_sha],
            verify=False, collect_failures=True,
        )
        assert result.ingested == 2
        assert result.failed == []


class TestDiscReadErrors:
    """#1219: a scratched disc gives a read error (EIO), which ended the
    whole restore; it fails only the pack it is in."""

    @pytest.fixture
    def packs(self, tmp_path):
        data = tmp_path / "volume" / "data"
        data.mkdir(parents=True)
        shas = []
        for content in (b"first pack", b"second pack"):
            sha = hashlib.sha256(content).hexdigest()
            (data / sha).write_bytes(content)
            shas.append(sha)
        return shas

    def test_the_other_packs_are_still_copied(
        self, executor, tmp_path, packs, monkeypatch,
    ):
        cache = tmp_path / "cache"
        fail_open(monkeypatch, tmp_path / "volume" / "data" / packs[0],
                  errno.EIO)
        result = executor.ingest_volume(
            cache, tmp_path / "volume", packs, collect_failures=True)
        assert (result.ingested, result.failed) == (1, [packs[0]])
        # Nothing is left of the half-read one.
        assert [p.name for p in cache.rglob("*") if p.is_file()] == [packs[1]]

    def test_a_damaged_folder_is_a_read_error_too(
        self, executor, tmp_path, packs, monkeypatch,
    ):
        def find(data_dir, sha256):
            if sha256 == packs[0]:
                raise OSError(errno.EIO, "Input/output error")
            return data_dir / sha256

        monkeypatch.setattr("lcsas.restore.executor.find_pack_file", find)
        result = executor.ingest_volume(
            tmp_path / "cache", tmp_path / "volume", packs,
            collect_failures=True)
        assert (result.ingested, result.failed) == (1, [packs[0]])

    def test_without_collect_it_raises(
        self, executor, tmp_path, packs, monkeypatch,
    ):
        from lcsas.restore.executor import PackCorruptionError

        fail_open(monkeypatch, tmp_path / "volume" / "data" / packs[0],
                  errno.EIO)
        with pytest.raises(PackCorruptionError, match="cannot be read"):
            executor.ingest_volume(
                tmp_path / "cache", tmp_path / "volume", packs)

    @pytest.mark.parametrize("code", [errno.ENOSPC, errno.EIO])
    def test_an_error_of_the_cache_disk_still_stops(
        self, executor, tmp_path, packs, monkeypatch, code,
    ):
        """No other disc helps when the restore's own disk fails."""
        cache = tmp_path / "cache"
        fail_open(
            monkeypatch,
            cache / "data" / packs[0][:2] / f"{packs[0]}.copy_tmp", code)
        with pytest.raises(OSError) as caught:
            executor.ingest_volume(
                cache, tmp_path / "volume", packs, collect_failures=True)
        assert caught.value.errno == code
        assert not [p for p in cache.rglob("*") if p.is_file()]


# =========================================================================
# verify_cache_completeness()
# =========================================================================

class TestVerifyCacheCompleteness:
    """Tests for the static verify_cache_completeness method."""

    def test_all_present_returns_empty(self, tmp_path):
        """Returns empty list when every required pack exists."""
        cache = tmp_path / "cache"
        data = cache / "data"
        sha1 = "a" * 64
        sha2 = "b" * 64
        for sha in (sha1, sha2):
            d = data / sha[:2]
            d.mkdir(parents=True, exist_ok=True)
            (d / sha).write_bytes(b"pack")

        missing = RestoreExecutor.verify_cache_completeness(
            cache, [sha1, sha2],
        )
        assert missing == []

    def test_missing_packs_returned(self, tmp_path):
        """Returns the SHA-256 hashes of missing packs."""
        cache = tmp_path / "cache"
        data = cache / "data"
        present = "a" * 64
        absent = "b" * 64
        d = data / present[:2]
        d.mkdir(parents=True)
        (d / present).write_bytes(b"pack")

        missing = RestoreExecutor.verify_cache_completeness(
            cache, [present, absent],
        )
        assert missing == [absent]

    def test_empty_required_returns_empty(self, tmp_path):
        """No required packs → nothing missing."""
        cache = tmp_path / "cache"
        (cache / "data").mkdir(parents=True)
        assert RestoreExecutor.verify_cache_completeness(cache, []) == []

    def test_all_missing(self, tmp_path):
        """Everything missing when data/ is empty."""
        cache = tmp_path / "cache"
        (cache / "data").mkdir(parents=True)
        sha1 = "a" * 64
        sha2 = "b" * 64
        missing = RestoreExecutor.verify_cache_completeness(
            cache, [sha1, sha2],
        )
        assert set(missing) == {sha1, sha2}

    def test_no_data_dir(self, tmp_path):
        """All packs missing when data/ directory doesn't exist at all."""
        cache = tmp_path / "cache"
        cache.mkdir()
        # Deliberately do NOT create cache/data/
        sha = "a" * 64
        missing = RestoreExecutor.verify_cache_completeness(cache, [sha])
        assert missing == [sha]

    def test_duplicate_required_packs_handled(self, tmp_path):
        """Duplicate SHA-256 entries don't cause errors."""
        cache = tmp_path / "cache"
        data = cache / "data"
        sha = "a" * 64
        d = data / sha[:2]
        d.mkdir(parents=True)
        (d / sha).write_bytes(b"pack")

        # Pass the same hash twice
        missing = RestoreExecutor.verify_cache_completeness(
            cache, [sha, sha],
        )
        assert missing == []

    def test_verify_hashes_detects_corrupt_cached_pack(self, tmp_path):
        """verify_hashes=True: file present but content doesn't match its
        SHA-256 name → returned in missing list (lines 369-375)."""
        cache = tmp_path / "cache"
        data = cache / "data"

        real_data = b"pack_verify_test"
        real_sha = hashlib.sha256(real_data).hexdigest()

        d = data / real_sha[:2]
        d.mkdir(parents=True)
        # Write CORRUPT content — won't hash to real_sha
        (d / real_sha).write_bytes(b"corrupted_bytes_do_not_match_sha")

        missing = RestoreExecutor.verify_cache_completeness(
            cache, [real_sha], verify_hashes=True,
        )
        assert real_sha in missing, (
            f"Corrupt cached pack should be in missing list, got: {missing!r}"
        )

    def test_verify_hashes_passes_good_pack(self, tmp_path):
        """verify_hashes=True: file whose content actually matches its SHA-256
        name is NOT reported as missing."""
        cache = tmp_path / "cache"
        data = cache / "data"

        real_data = b"pack_verify_test"
        real_sha = hashlib.sha256(real_data).hexdigest()

        d = data / real_sha[:2]
        d.mkdir(parents=True)
        (d / real_sha).write_bytes(real_data)

        missing = RestoreExecutor.verify_cache_completeness(
            cache, [real_sha], verify_hashes=True,
        )
        assert missing == []


class TestPackCorruptionError:
    def test_bad_hash_raises_and_deletes(self, tmp_path):
        from lcsas.restore.executor import PackCorruptionError, RestoreExecutor

        mock_runner = MagicMock()
        executor = RestoreExecutor(mock_runner)

        vol = tmp_path / "volume" / "data"
        vol.mkdir(parents=True)
        fake_sha = "bb" * 32
        (vol / fake_sha).write_bytes(b"wrong content")

        cache = tmp_path / "cache"
        cache.mkdir()

        with pytest.raises(PackCorruptionError):
            executor.ingest_volume(cache, tmp_path / "volume", [fake_sha], verify=True)

        # Verify the bad file was deleted
        dst = cache / "data" / fake_sha[:2] / fake_sha
        assert not dst.exists()

    def test_skip_verify_skips_check(self, tmp_path):
        from lcsas.restore.executor import RestoreExecutor

        mock_runner = MagicMock()
        executor = RestoreExecutor(mock_runner)

        vol = tmp_path / "volume" / "data"
        vol.mkdir(parents=True)
        fake_sha = "cc" * 32
        (vol / fake_sha).write_bytes(b"whatever")

        cache = tmp_path / "cache"
        cache.mkdir()

        result = executor.ingest_volume(
            cache, tmp_path / "volume", [fake_sha], verify=False,
        )
        assert result.ingested == 1
