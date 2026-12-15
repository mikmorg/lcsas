"""Tests for the pure-Python restic restore fallback.

These tests create **synthetic restic repositories** using the same
encryption scheme as real restic/rustic, then verify that the fallback
restorer can decrypt and extract the data correctly.

The test repo contains:
    - A key file (scrypt-encrypted master key)
    - An encrypted config file
    - An index file mapping blobs → packs
    - A snapshot pointing to a tree
    - A pack file with tree + data blobs

This proves end-to-end correctness: key derivation → decryption →
index parsing → tree traversal → file extraction.
"""

from __future__ import annotations

import base64
import dataclasses
import errno
import hashlib
import io
import json
import os
import re
import stat
from pathlib import Path

import pytest

from lcsas.restore._aes_pure import (
    aes_ctr,
    aes_encrypt_block,
    key_schedule,
)
from lcsas.restore.restic_fallback import (
    EXIT_READER_QUIT,
    IntegrityError,
    MasterKey,
    PurePythonRestorer,
    RestoreAbortedError,
    _ascii_lower,
    _clamp_r,
    _clear_read_only,
    _constant_time_eq,
    _decrypt_authenticated,
    _NodeFailed,
    _parse_timestamp,
    _partial_name,
    _poly1305_mac,
    _target_error_reason,
)

# ── Test Helpers ─────────────────────────────────────────────────

PASSWORD = b"test-password-for-unit-tests"

# Fixed master key for deterministic tests
MASTER_ENCRYPT = bytes(range(32))                         # 32 bytes
MASTER_MAC_K = bytes(range(16, 32))                       # 16 bytes
MASTER_MAC_R = bytes([
    # Pre-clamped-compatible r key (some bits will be cleared by clamping)
    0x85, 0xd6, 0xbe, 0x78, 0x57, 0x55, 0x6d, 0x33,
    0x7f, 0x44, 0x52, 0xfe, 0x42, 0xd5, 0x06, 0xa8,
])


def _encrypt_data(
    encrypt_key: bytes,
    mac_k: bytes,
    mac_r: bytes,
    plaintext: bytes,
    iv: bytes | None = None,
) -> bytes:
    """Encrypt data using restic's authenticated encryption scheme.

    Returns: IV (16) || ciphertext || MAC (16)
    """
    if iv is None:
        iv = os.urandom(16)

    ciphertext = aes_ctr(encrypt_key, iv, plaintext)

    # Compute Poly1305-AES MAC: s = AES-128(mac_k, iv)
    mac_rk = key_schedule(mac_k)
    s = aes_encrypt_block(iv, mac_rk)
    tag = _poly1305_mac(mac_r, s, ciphertext)

    return iv + ciphertext + tag


def _make_key_file(
    master_key: MasterKey,
    password: bytes,
    tmp_path: Path,
) -> Path:
    """Create a restic-format key file encrypted with *password*.

    Uses scrypt with small N for fast tests.
    """
    # Small N for test speed (real restic uses 2^15 = 32768)
    n = 1024
    r = 8
    p = 1
    salt = os.urandom(64)

    derived = hashlib.scrypt(password, salt=salt, n=n, r=r, p=p, dklen=64)
    kek_encrypt = derived[:32]
    kek_mac_k = derived[32:48]
    kek_mac_r = derived[48:64]

    master_json = json.dumps({
        "encrypt": base64.b64encode(master_key.encrypt).decode(),
        "mac": {
            "k": base64.b64encode(master_key.mac_k).decode(),
            "r": base64.b64encode(master_key.mac_r).decode(),
        },
    }).encode()

    encrypted_master = _encrypt_data(kek_encrypt, kek_mac_k, kek_mac_r, master_json)

    key_doc = {
        "created": "2026-01-15T10:00:00Z",
        "username": "test",
        "hostname": "testhost",
        "kdf": "scrypt",
        "N": n,
        "r": r,
        "p": p,
        "salt": base64.b64encode(salt).decode(),
        "data": base64.b64encode(encrypted_master).decode(),
    }

    keys_dir = tmp_path / "keys"
    keys_dir.mkdir(parents=True, exist_ok=True)
    # A 64-character hex id, as rustic names its key files (#1200).
    key_file = keys_dir / ("abcdef1234567890" * 4)
    key_file.write_text(json.dumps(key_doc))
    return key_file


def _encrypt_with_master(plaintext: bytes) -> bytes:
    """Encrypt with the fixed test master key."""
    return _encrypt_data(MASTER_ENCRYPT, MASTER_MAC_K, MASTER_MAC_R, plaintext)


def _build_test_repo(tmp_path: Path) -> Path:
    """Build a complete synthetic restic repository.

    Creates a repo containing one snapshot with:
        /hello.txt           → "Hello, World!\\n"
        /subdir/nested.txt   → "Nested file content.\\n"
    """
    repo = tmp_path / "repo"
    repo.mkdir()

    mk = MasterKey(encrypt=MASTER_ENCRYPT, mac_k=MASTER_MAC_K, mac_r=MASTER_MAC_R)
    _make_key_file(mk, PASSWORD, repo)

    # ── Create blobs ─────────────────────────────────────────────
    file1_content = b"Hello, World!\n"
    file2_content = b"Nested file content.\n"

    file1_id = hashlib.sha256(file1_content).hexdigest()
    file2_id = hashlib.sha256(file2_content).hexdigest()

    # Tree for /subdir/
    subdir_tree = json.dumps({
        "nodes": [{
            "name": "nested.txt",
            "type": "file",
            "mode": 0o644,
            "mtime": "2026-01-15T10:00:00.000000000Z",
            "atime": "2026-01-15T10:00:00.000000000Z",
            "ctime": "2026-01-15T10:00:00.000000000Z",
            "uid": 1000, "gid": 1000,
            "size": len(file2_content),
            "content": [file2_id],
        }],
    }).encode()
    subdir_tree_id = hashlib.sha256(subdir_tree).hexdigest()

    # Root tree
    root_tree = json.dumps({
        "nodes": [
            {
                "name": "hello.txt",
                "type": "file",
                "mode": 0o644,
                "mtime": "2026-01-15T10:00:00.000000000Z",
                "atime": "2026-01-15T10:00:00.000000000Z",
                "ctime": "2026-01-15T10:00:00.000000000Z",
                "uid": 1000, "gid": 1000,
                "size": len(file1_content),
                "content": [file1_id],
            },
            {
                "name": "subdir",
                "type": "dir",
                "subtree": subdir_tree_id,
            },
        ],
    }).encode()
    root_tree_id = hashlib.sha256(root_tree).hexdigest()

    # ── Build a pack file ────────────────────────────────────────
    # Encrypt each blob and concatenate
    blobs_info: list[dict] = []
    pack_data = bytearray()

    for blob_content, blob_id, blob_type in [
        (file1_content, file1_id, "data"),
        (file2_content, file2_id, "data"),
        (subdir_tree, subdir_tree_id, "tree"),
        (root_tree, root_tree_id, "tree"),
    ]:
        encrypted_blob = _encrypt_with_master(blob_content)
        offset = len(pack_data)
        pack_data.extend(encrypted_blob)
        blobs_info.append({
            "id": blob_id,
            "type": blob_type,
            "offset": offset,
            "length": len(encrypted_blob),
        })

    # Pack header (encrypted entry list) — not used by our fallback
    # (we use index files instead), but build it for completeness.
    # Just write the pack data as-is (no need for pack header).
    pack_id = hashlib.sha256(bytes(pack_data)).hexdigest()

    # Write pack file in two-level layout
    data_dir = repo / "data" / pack_id[:2]
    data_dir.mkdir(parents=True)
    (data_dir / pack_id).write_bytes(bytes(pack_data))

    # ── Create index file ────────────────────────────────────────
    index_doc = json.dumps({
        "packs": [{
            "id": pack_id,
            "blobs": blobs_info,
        }],
    }).encode()

    index_dir = repo / "index"
    index_dir.mkdir()
    index_id = hashlib.sha256(index_doc).hexdigest()
    (index_dir / index_id).write_bytes(_encrypt_with_master(index_doc))

    # ── Create snapshot ──────────────────────────────────────────
    snapshot_doc = json.dumps({
        "time": "2026-01-15T10:30:00.000000000Z",
        "tree": root_tree_id,
        "paths": ["/home/test"],
        "hostname": "testhost",
        "username": "test",
        "tags": ["unit-test"],
        "program_version": "lcsas-test 0.1",
    }).encode()

    snap_dir = repo / "snapshots"
    snap_dir.mkdir()
    snap_id = hashlib.sha256(snapshot_doc).hexdigest()
    (snap_dir / snap_id).write_bytes(_encrypt_with_master(snapshot_doc))

    # ── Create config ────────────────────────────────────────────
    config_doc = json.dumps({
        "version": 2,
        "id": "test-repo-id-1234567890abcdef",
        "chunker_polynomial": "3DA3358B4DC173",
    }).encode()
    (repo / "config").write_bytes(_encrypt_with_master(config_doc))

    return repo


# ── Poly1305 Tests ───────────────────────────────────────────────

class TestPoly1305:
    def test_rfc8439_vector(self):
        """RFC 8439 §2.5.2 Poly1305 test vector (raw Poly1305, not AES).

        Key r = 85:d6:be:78:57:55:6d:33:7f:44:52:fe:42:d5:06:a8
        Key s = 01:03:80:8a:fb:0d:b2:fd:4a:bf:f6:af:41:49:f5:1b
        Message = "Cryptographic Forum Research Group"
        Tag = a8:06:1d:c1:30:51:36:c6:c2:2b:8b:af:0c:01:27:a9
        """
        r = bytes.fromhex("85d6be7857556d337f4452fe42d506a8")
        s = bytes.fromhex("0103808afb0db2fd4abff6af4149f51b")
        msg = b"Cryptographic Forum Research Group"
        expected = bytes.fromhex("a8061dc1305136c6c22b8baf0c0127a9")

        tag = _poly1305_mac(r, s, msg)
        assert tag == expected

    def test_empty_message(self):
        """MAC of empty message should be deterministic."""
        r = bytes(16)
        s = bytes(16)
        tag = _poly1305_mac(r, s, b"")
        assert len(tag) == 16

    def test_clamp_r_clears_bits(self):
        """Verify clamping zeroes the required bits per RFC 8439."""
        r = bytes(range(16))
        clamped = _clamp_r(r)
        r_bytes = clamped.to_bytes(16, "little")
        # Per Poly1305 spec: top 4 bits of bytes 3, 7, 11, 15 cleared
        # and bottom 2 bits of bytes 4, 8, 12 cleared
        assert r_bytes[3] & 0xF0 == 0
        assert r_bytes[4] & 0x03 == 0
        assert r_bytes[8] & 0x03 == 0
        assert r_bytes[12] & 0x03 == 0


# ── Authenticated Encryption Tests ──────────────────────────────

class TestAuthenticatedEncryption:

    def test_encrypt_decrypt_round_trip(self):
        """Data encrypted then decrypted yields original."""
        plaintext = b"Test data for authenticated encryption"
        encrypted = _encrypt_data(
            MASTER_ENCRYPT, MASTER_MAC_K, MASTER_MAC_R, plaintext
        )
        decrypted = _decrypt_authenticated(
            MASTER_ENCRYPT, MASTER_MAC_K, MASTER_MAC_R, encrypted
        )
        assert decrypted == plaintext

    def test_wrong_key_fails(self):
        """Decryption with wrong MAC key raises IntegrityError."""
        plaintext = b"Secret data"
        encrypted = _encrypt_data(
            MASTER_ENCRYPT, MASTER_MAC_K, MASTER_MAC_R, plaintext
        )
        wrong_mac_k = bytes(16)  # Different MAC key → tag mismatch
        with pytest.raises(IntegrityError, match="MAC verification failed"):
            _decrypt_authenticated(MASTER_ENCRYPT, wrong_mac_k, MASTER_MAC_R, encrypted)

    def test_tampered_data_fails(self):
        """Flipping a ciphertext bit causes MAC failure."""
        plaintext = b"Important data"
        encrypted = bytearray(_encrypt_data(
            MASTER_ENCRYPT, MASTER_MAC_K, MASTER_MAC_R, plaintext
        ))
        # Flip a bit in the ciphertext (not IV or MAC)
        encrypted[20] ^= 0x01
        with pytest.raises(IntegrityError, match="MAC verification failed"):
            _decrypt_authenticated(
                MASTER_ENCRYPT, MASTER_MAC_K, MASTER_MAC_R, bytes(encrypted)
            )

    def test_too_short_data_fails(self):
        """Data shorter than minimum (33 bytes) raises IntegrityError."""
        with pytest.raises(IntegrityError, match="too short"):
            _decrypt_authenticated(
                MASTER_ENCRYPT, MASTER_MAC_K, MASTER_MAC_R, bytes(32)
            )

    def test_large_data_round_trip(self):
        """Multi-block encryption/decryption works."""
        plaintext = bytes(range(256)) * 100  # 25600 bytes
        encrypted = _encrypt_data(
            MASTER_ENCRYPT, MASTER_MAC_K, MASTER_MAC_R, plaintext
        )
        decrypted = _decrypt_authenticated(
            MASTER_ENCRYPT, MASTER_MAC_K, MASTER_MAC_R, encrypted
        )
        assert decrypted == plaintext


# ── Constant-Time Comparison ────────────────────────────────────

class TestConstantTimeEq:
    def test_equal(self):
        assert _constant_time_eq(b"abc", b"abc")

    def test_not_equal(self):
        assert not _constant_time_eq(b"abc", b"abd")

    def test_different_length(self):
        assert not _constant_time_eq(b"abc", b"ab")


# ── Timestamp Parser ────────────────────────────────────────────

class TestParseTimestamp:
    def test_nanosecond_precision(self):
        ts = _parse_timestamp("2026-01-15T10:30:00.123456789Z")
        assert isinstance(ts, float)
        assert ts > 0

    def test_no_fractional(self):
        ts = _parse_timestamp("2026-01-15T10:30:00Z")
        assert isinstance(ts, float)

    def test_microsecond_precision(self):
        ts = _parse_timestamp("2026-01-15T10:30:00.123456Z")
        assert isinstance(ts, float)

    # #659: the UTC offset is kept, and a short fraction still parses.
    @staticmethod
    def _utc(*args: int) -> float:
        from datetime import datetime, timezone
        return datetime(*args, tzinfo=timezone.utc).timestamp()  # noqa: UP017

    def test_offset_is_kept(self):
        ts = _parse_timestamp("2026-01-02T03:04:05.123456789+02:00")
        assert ts == self._utc(2026, 1, 2, 1, 4, 5, 123456)

    def test_negative_offset_is_kept(self):
        ts = _parse_timestamp("2026-01-02T03:04:05-05:00")
        assert ts == self._utc(2026, 1, 2, 8, 4, 5)

    def test_three_digit_fraction(self):
        ts = _parse_timestamp("2026-01-02T03:04:05.123+02:00")
        assert ts == self._utc(2026, 1, 2, 1, 4, 5, 123000)

    def test_no_fraction_with_offset(self):
        ts = _parse_timestamp("2026-01-02T03:04:05+02:00")
        assert ts == self._utc(2026, 1, 2, 1, 4, 5)

    def test_zulu_and_no_offset_are_utc(self):
        want = self._utc(2026, 1, 2, 3, 4, 5, 500000)
        assert _parse_timestamp("2026-01-02T03:04:05.5Z") == want
        assert _parse_timestamp("2026-01-02T03:04:05.5") == want

    @pytest.mark.parametrize("bad", ["", "garbage", "2026-01-02"])
    def test_malformed_raises_value_error(self, bad):
        with pytest.raises(ValueError):
            _parse_timestamp(bad)

    def test_restored_mtime_is_the_recorded_instant(self, tmp_path):
        # Before #659 the offset was dropped (mtime off by two hours) and
        # a 3-digit fraction left the file with the time of the restore.
        repo = tmp_path / "repo"
        repo.mkdir()
        r = PurePythonRestorer(repo_path=repo, password=PASSWORD)
        f = tmp_path / "f"
        f.write_bytes(b"x")
        r._apply_metadata(
            {"mtime": "2026-01-02T03:04:05.123+02:00",
             "atime": "2026-01-02T03:04:05.123456789+02:00"},
            f,
        )
        st = f.stat()
        # 2026-01-02T01:04:05 UTC; utime takes a float, so allow 1 us.
        assert abs(st.st_mtime - 1767315845.123) < 1e-6
        assert abs(st.st_atime - 1767315845.123456) < 1e-6


class TestSnapshotOrder:
    """#663: "latest" is the newest instant, not the greatest string."""

    def _restorer_with_times(
        self, tmp_path: Path, times: dict[str, str],
    ) -> PurePythonRestorer:
        repo = tmp_path / "repo"
        (repo / "snapshots").mkdir(parents=True)
        for name in times:
            (repo / "snapshots" / name).write_bytes(b"")
        r = PurePythonRestorer(repo_path=repo, password=PASSWORD)

        def _fake_read(path: Path) -> dict[str, str]:
            return {"time": times[path.name], "tree": "t" + path.name}

        r._read_json_file = _fake_read  # type: ignore[method-assign]
        r._load_snapshots()
        return r

    def test_mixed_offsets_pick_the_later_instant(self, tmp_path):
        # 01:30-04:00 is 05:30 UTC; 01:10-05:00 is 06:10 UTC.  As strings
        # the first sorts last; as instants the second is newer.
        r = self._restorer_with_times(tmp_path, {
            "aa" * 32: "2026-11-01T01:10:00-05:00",
            "bb" * 32: "2026-11-01T01:30:00-04:00",
        })
        assert r._latest_snapshot().snapshot_id == "aa" * 32

    def test_utc_container_next_to_local_host(self, tmp_path):
        r = self._restorer_with_times(tmp_path, {
            "aa" * 32: "2026-06-01T12:00:00.5Z",
            "bb" * 32: "2026-06-01T13:30:00+02:00",  # 11:30 UTC
            "cc" * 32: "2026-06-01T08:15:00.25-04:00",  # 12:15 UTC
        })
        assert [s.snapshot_id[:2] for s in r._snapshots] == ["bb", "aa", "cc"]

    def test_unparseable_time_is_never_latest(self, tmp_path):
        r = self._restorer_with_times(tmp_path, {
            "aa" * 32: "2026-06-01T12:00:00Z",
            "bb" * 32: "",
            "cc" * 32: "not a time",
        })
        assert r._latest_snapshot().snapshot_id == "aa" * 32


# ── Key Derivation Tests ────────────────────────────────────────

class TestKeyDerivation:
    def test_load_master_key(self, tmp_path):
        """Key file decryption recovers the original master key."""
        mk = MasterKey(
            encrypt=MASTER_ENCRYPT,
            mac_k=MASTER_MAC_K,
            mac_r=MASTER_MAC_R,
        )
        _make_key_file(mk, PASSWORD, tmp_path)

        from lcsas.restore.restic_fallback import try_keys
        recovered = try_keys(tmp_path / "keys", PASSWORD)

        assert recovered.encrypt == mk.encrypt
        assert recovered.mac_k == mk.mac_k
        assert recovered.mac_r == mk.mac_r

    def test_wrong_password_fails(self, tmp_path):
        """Wrong password fails to decrypt key file."""
        mk = MasterKey(
            encrypt=MASTER_ENCRYPT,
            mac_k=MASTER_MAC_K,
            mac_r=MASTER_MAC_R,
        )
        _make_key_file(mk, PASSWORD, tmp_path)

        from lcsas.restore.restic_fallback import try_keys
        with pytest.raises(IntegrityError, match="wrong password"):
            try_keys(tmp_path / "keys", b"wrong-password")


class TestScryptParameterLimits:
    """#470: the key file's scrypt N/r/p are refused, not run, when they
    are not integers or exceed the work or memory cap.  They are read
    before any MAC check, so a corrupt key file must not hang tier-3."""

    @pytest.mark.parametrize(
        ("n", "r", "p"),
        [
            (16384, 8, 1 << 20),     # work, via p
            (1 << 21, 8, 1),         # memory just over 2 GiB
            (1 << 22, 1, 9),         # work one step over the cap
            (16, 1 << 22, 1),        # work, via r
            (3, 8, 1),               # N not a power of two
            (1, 8, 1),               # N below 2
            (-32768, 8, 1),
            (32768, 0, 1),
            (32768, 8, 0),
            (32768.0, 8, 1),         # float from JSON
            (True, 8, 1),            # bool, an int subclass
            (32768, "8", 1),
            (32768, 8, None),
        ],
    )
    def test_out_of_range_is_refused_fast(self, tmp_path, n, r, p):
        import time

        from lcsas.restore.restic_fallback import _load_master_key, try_keys
        mk = MasterKey(encrypt=MASTER_ENCRYPT, mac_k=MASTER_MAC_K, mac_r=MASTER_MAC_R)
        key_file = _make_key_file(mk, PASSWORD, tmp_path)
        doc = json.loads(key_file.read_text())
        doc.update(N=n, r=r, p=p)
        key_file.write_text(json.dumps(doc))

        start = time.monotonic()
        with pytest.raises(IntegrityError, match=r"corrupt key file\?") as exc:
            _load_master_key(key_file, PASSWORD)
        assert str(key_file) in str(exc.value)
        with pytest.raises(IntegrityError, match=r"corrupt key file\?"):
            try_keys(tmp_path / "keys", PASSWORD)
        assert time.monotonic() - start < 5, "refused, but only after running"

    @pytest.mark.parametrize(
        ("n", "r", "p"),
        [
            (32768, 8, 1),           # restic default
            (1 << 20, 8, 1),         # restic/rustic maximum, ~1 GiB
            (1 << 22, 1, 8),         # work exactly at the cap
            (1 << 23, 1, 1),         # 1 GiB with r=1
            (1024, 8, 16),           # RFC 7914 vector 2
        ],
    )
    def test_in_range_gets_a_maxmem_hashlib_accepts(self, n, r, p):
        """The old 2 * 128*r*(N+p+2) exceeded INT_MAX at restic's own
        maximum, which hashlib rejects with ValueError.  Only the limit
        is checked here; the KDF itself is not run."""
        from lcsas.restore.restic_fallback import _scrypt_maxmem
        maxmem = _scrypt_maxmem(n, r, p)
        assert 128 * r * (n + p + 2) <= maxmem <= 2**31 - 1


# ── Full Restore Tests ──────────────────────────────────────────

class TestPurePythonRestorer:
    """End-to-end tests with a synthetic restic repository."""

    @pytest.fixture
    def repo(self, tmp_path):
        return _build_test_repo(tmp_path)

    @pytest.fixture
    def password_file(self, tmp_path):
        pf = tmp_path / "password.txt"
        pf.write_bytes(PASSWORD + b"\n")
        return pf

    def test_verify_key(self, repo, password_file):
        """Verify that the correct password is accepted."""
        restorer = PurePythonRestorer(repo, password_file=password_file)
        assert restorer.verify_key()

    def test_verify_key_wrong_password(self, repo, tmp_path):
        """Wrong password is rejected."""
        pf = tmp_path / "wrong.txt"
        pf.write_bytes(b"wrong-password\n")
        restorer = PurePythonRestorer(repo, password_file=pf)
        assert not restorer.verify_key()

    def test_list_snapshots(self, repo, password_file):
        """Snapshot listing returns the test snapshot."""
        restorer = PurePythonRestorer(repo, password_file=password_file)
        snaps = restorer.list_snapshots()
        assert len(snaps) == 1
        assert snaps[0].hostname == "testhost"
        assert snaps[0].paths == ["/home/test"]

    def test_repo_info(self, repo, password_file):
        """Repo info returns config and blob count."""
        restorer = PurePythonRestorer(repo, password_file=password_file)
        info = restorer.repo_info()
        assert info["repository_id"] == "test-repo-id-1234567890abcdef"
        assert info["version"] == 2
        assert info["snapshots"] == 1
        assert info["indexed_blobs"] == 4  # 2 data + 2 tree

    def test_full_restore(self, repo, password_file, tmp_path):
        """Complete restore recovers all files correctly."""
        target = tmp_path / "restored"
        restorer = PurePythonRestorer(repo, password_file=password_file)
        snap = restorer.restore(target=target)

        assert snap.hostname == "testhost"

        # Verify file contents
        hello = target / "hello.txt"
        assert hello.is_file()
        assert hello.read_text() == "Hello, World!\n"

        nested = target / "subdir" / "nested.txt"
        assert nested.is_file()
        assert nested.read_text() == "Nested file content.\n"

    def test_restore_with_password_bytes(self, repo, tmp_path):
        """Can provide password as raw bytes instead of file."""
        target = tmp_path / "restored"
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer.restore(target=target)

        assert (target / "hello.txt").read_text() == "Hello, World!\n"

    def test_restore_creates_target_dir(self, repo, password_file, tmp_path):
        """Target directory is created automatically."""
        target = tmp_path / "deep" / "nested" / "output"
        restorer = PurePythonRestorer(repo, password_file=password_file)
        restorer.restore(target=target)
        assert target.is_dir()
        assert (target / "hello.txt").is_file()

    def test_restore_by_snapshot_prefix(self, repo, password_file, tmp_path):
        """Can restore by snapshot ID prefix."""
        restorer = PurePythonRestorer(repo, password_file=password_file)
        snaps = restorer.list_snapshots()
        prefix = snaps[0].snapshot_id[:8]

        target = tmp_path / "restored"
        snap = restorer.restore(target=target, snapshot_id=prefix)
        assert snap.snapshot_id == snaps[0].snapshot_id

    def test_restore_nonexistent_snapshot_fails(self, repo, password_file, tmp_path):
        """Requesting a non-existent snapshot raises ValueError."""
        restorer = PurePythonRestorer(repo, password_file=password_file)
        with pytest.raises(ValueError, match="not found"):
            restorer.restore(target=tmp_path / "out", snapshot_id="nonexistent")

    def test_no_password_raises(self, repo):
        """Must provide either password_file or password."""
        with pytest.raises(ValueError, match="password"):
            PurePythonRestorer(repo)


# ── Permission Restoration Test ──────────────────────────────────

class TestPermissionRestore:
    """Test that file and directory permissions are correctly restored."""

    def test_executable_permission_restored(self, tmp_path):
        """A file with mode 0o755 should be restored with that permission."""
        repo = tmp_path / "repo"
        repo.mkdir()

        mk = MasterKey(encrypt=MASTER_ENCRYPT, mac_k=MASTER_MAC_K, mac_r=MASTER_MAC_R)
        _make_key_file(mk, PASSWORD, repo)

        # File with 0o755 (executable)
        script_content = b"#!/bin/bash\necho hello\n"
        script_id = hashlib.sha256(script_content).hexdigest()

        root_tree = json.dumps({
            "nodes": [{
                "name": "run.sh",
                "type": "file",
                "mode": 0o755,
                "mtime": "2026-01-01T00:00:00.000000000Z",
                "atime": "2026-01-01T00:00:00.000000000Z",
                "ctime": "2026-01-01T00:00:00.000000000Z",
                "uid": 1000, "gid": 1000,
                "size": len(script_content),
                "content": [script_id],
            }],
        }).encode()
        root_tree_id = hashlib.sha256(root_tree).hexdigest()

        blobs_info: list[dict] = []
        pack_data = bytearray()
        for content, blob_id, btype in [
            (script_content, script_id, "data"),
            (root_tree, root_tree_id, "tree"),
        ]:
            enc = _encrypt_with_master(content)
            blobs_info.append({
                "id": blob_id, "type": btype,
                "offset": len(pack_data), "length": len(enc),
            })
            pack_data.extend(enc)

        pack_id = hashlib.sha256(bytes(pack_data)).hexdigest()
        data_dir = repo / "data" / pack_id[:2]
        data_dir.mkdir(parents=True)
        (data_dir / pack_id).write_bytes(bytes(pack_data))

        idx_doc = json.dumps({"packs": [{"id": pack_id, "blobs": blobs_info}]}).encode()
        idx_dir = repo / "index"
        idx_dir.mkdir()
        idx_id = hashlib.sha256(idx_doc).hexdigest()
        (idx_dir / idx_id).write_bytes(_encrypt_with_master(idx_doc))

        snap_doc = json.dumps({
            "time": "2026-01-01T00:00:00.000000000Z",
            "tree": root_tree_id,
            "paths": ["/test"],
            "hostname": "testhost",
            "username": "test",
        }).encode()
        snap_dir = repo / "snapshots"
        snap_dir.mkdir()
        snap_id = hashlib.sha256(snap_doc).hexdigest()
        (snap_dir / snap_id).write_bytes(_encrypt_with_master(snap_doc))

        config_doc = json.dumps({"version": 2, "id": "perm-test"}).encode()
        (repo / "config").write_bytes(_encrypt_with_master(config_doc))

        # Restore
        target = tmp_path / "restored"
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer.restore(target=target)

        run_sh = target / "run.sh"
        assert run_sh.is_file()
        assert run_sh.read_bytes() == script_content
        mode = run_sh.stat().st_mode & 0o7777
        # Must have at least owner-execute bit set
        assert mode & 0o100, f"Expected executable mode, got {oct(mode)}"
        # Full mode check (owner bits match; group/other depend on umask)
        assert mode & 0o700 == 0o755 & 0o700, f"Owner bits wrong: {oct(mode)}"


# ── Flat Layout Test ─────────────────────────────────────────────

class TestFlatLayout:
    """Test that the restorer handles flat data/ layout (LCSAS disc style)."""

    def test_flat_layout_restore(self, tmp_path):
        """Restorer works when pack files are in flat layout."""
        repo = _build_test_repo(tmp_path)

        # Reorganize data/ from two-level to flat layout
        data_dir = repo / "data"
        pack_files = list(data_dir.rglob("*"))
        pack_files = [p for p in pack_files if p.is_file()]
        for pf in pack_files:
            flat_path = data_dir / pf.name
            if flat_path != pf:
                pf.rename(flat_path)

        # Remove empty prefix directories
        import contextlib
        for d in data_dir.iterdir():
            if d.is_dir():
                with contextlib.suppress(OSError):
                    d.rmdir()

        # Restore should still work
        target = tmp_path / "restored"
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer.restore(target=target)
        assert (target / "hello.txt").read_text() == "Hello, World!\n"


# ── Symlink Test ─────────────────────────────────────────────────

class TestSymlinkRestore:
    """Test symbolic link restoration."""

    def test_restore_symlink(self, tmp_path):
        """Symlinks in tree nodes are recreated."""
        repo = _build_test_repo(tmp_path)

        # We need to modify the repo to include a symlink.
        # The simplest approach: create a new tree with a symlink node,
        # add it to a new pack, update the index, and create a new snapshot.

        # File content
        file_content = b"Link target content\n"
        file_id = hashlib.sha256(file_content).hexdigest()

        # Root tree with file + symlink
        root_tree = json.dumps({
            "nodes": [
                {
                    "name": "target.txt",
                    "type": "file",
                    "mode": 0o644,
                    "content": [file_id],
                },
                {
                    "name": "link.txt",
                    "type": "symlink",
                    "linktarget": "target.txt",
                },
            ],
        }).encode()
        root_tree_id = hashlib.sha256(root_tree).hexdigest()

        # Build pack
        pack_data = bytearray()
        blobs_info = []

        for content, blob_id, btype in [
            (file_content, file_id, "data"),
            (root_tree, root_tree_id, "tree"),
        ]:
            enc = _encrypt_with_master(content)
            offset = len(pack_data)
            pack_data.extend(enc)
            blobs_info.append({
                "id": blob_id, "type": btype,
                "offset": offset, "length": len(enc),
            })

        pack_id = hashlib.sha256(bytes(pack_data)).hexdigest()
        pack_dir = repo / "data" / pack_id[:2]
        pack_dir.mkdir(parents=True, exist_ok=True)
        (pack_dir / pack_id).write_bytes(bytes(pack_data))

        # Add to index
        new_index = json.dumps({"packs": [{"id": pack_id, "blobs": blobs_info}]}).encode()
        idx_id = hashlib.sha256(new_index).hexdigest()
        (repo / "index" / idx_id).write_bytes(_encrypt_with_master(new_index))

        # New snapshot
        snap_doc = json.dumps({
            "time": "2026-02-15T10:00:00Z",
            "tree": root_tree_id,
            "paths": ["/test"],
            "hostname": "testhost",
        }).encode()
        snap_id = hashlib.sha256(snap_doc).hexdigest()
        (repo / "snapshots" / snap_id).write_bytes(_encrypt_with_master(snap_doc))

        # Restore the latest snapshot (the symlink one)
        target = tmp_path / "restored_symlink"
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer.restore(target=target)

        assert (target / "target.txt").read_text() == "Link target content\n"
        assert (target / "link.txt").is_symlink()
        assert os.readlink(str(target / "link.txt")) == "target.txt"


# ── Hardlink Deduplication Test ──────────────────────────────────

class TestHardlinkRestore:
    """Test hardlink deduplication during tree restore."""

    def test_hardlinks_share_inode(self, tmp_path):
        """Two file nodes with same inode+links>1 become hardlinks."""
        repo = _build_test_repo(tmp_path)

        file_content = b"Shared hardlink content\n"
        file_id = hashlib.sha256(file_content).hexdigest()

        # Root tree: two files with shared inode
        root_tree = json.dumps({
            "nodes": [
                {
                    "name": "original.txt",
                    "type": "file",
                    "mode": 0o644,
                    "inode": 999999,
                    "links": 2,
                    "content": [file_id],
                },
                {
                    "name": "hardlink.txt",
                    "type": "file",
                    "mode": 0o644,
                    "inode": 999999,
                    "links": 2,
                    "content": [file_id],
                },
            ],
        }).encode()
        root_tree_id = hashlib.sha256(root_tree).hexdigest()

        # Build pack
        pack_data = bytearray()
        blobs_info = []
        for content, blob_id, btype in [
            (file_content, file_id, "data"),
            (root_tree, root_tree_id, "tree"),
        ]:
            enc = _encrypt_with_master(content)
            offset = len(pack_data)
            pack_data.extend(enc)
            blobs_info.append({
                "id": blob_id, "type": btype,
                "offset": offset, "length": len(enc),
            })

        pack_id = hashlib.sha256(bytes(pack_data)).hexdigest()
        pack_dir = repo / "data" / pack_id[:2]
        pack_dir.mkdir(parents=True, exist_ok=True)
        (pack_dir / pack_id).write_bytes(bytes(pack_data))

        # Index + snapshot
        new_index = json.dumps({"packs": [{"id": pack_id, "blobs": blobs_info}]}).encode()
        idx_id = hashlib.sha256(new_index).hexdigest()
        (repo / "index" / idx_id).write_bytes(_encrypt_with_master(new_index))

        snap_doc = json.dumps({
            "time": "2026-03-01T10:00:00Z",
            "tree": root_tree_id,
            "paths": ["/test"],
            "hostname": "testhost",
        }).encode()
        snap_id = hashlib.sha256(snap_doc).hexdigest()
        (repo / "snapshots" / snap_id).write_bytes(_encrypt_with_master(snap_doc))

        # Restore
        target = tmp_path / "restored_hardlink"
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer.restore(target=target)

        orig = target / "original.txt"
        link = target / "hardlink.txt"

        assert orig.read_text() == "Shared hardlink content\n"
        assert link.read_text() == "Shared hardlink content\n"

        # Both files share the same inode (hardlinked)
        assert orig.stat().st_ino == link.stat().st_ino

    def test_single_link_no_hardlink(self, tmp_path):
        """Files with links=1 or no inode are not hardlinked."""
        repo = _build_test_repo(tmp_path)

        file_content = b"Not a hardlink\n"
        file_id = hashlib.sha256(file_content).hexdigest()

        root_tree = json.dumps({
            "nodes": [
                {
                    "name": "file_a.txt",
                    "type": "file",
                    "mode": 0o644,
                    "inode": 12345,
                    "links": 1,
                    "content": [file_id],
                },
                {
                    "name": "file_b.txt",
                    "type": "file",
                    "mode": 0o644,
                    "inode": 12345,
                    "links": 1,
                    "content": [file_id],
                },
            ],
        }).encode()
        root_tree_id = hashlib.sha256(root_tree).hexdigest()

        pack_data = bytearray()
        blobs_info = []
        for content, blob_id, btype in [
            (file_content, file_id, "data"),
            (root_tree, root_tree_id, "tree"),
        ]:
            enc = _encrypt_with_master(content)
            offset = len(pack_data)
            pack_data.extend(enc)
            blobs_info.append({
                "id": blob_id, "type": btype,
                "offset": offset, "length": len(enc),
            })

        pack_id = hashlib.sha256(bytes(pack_data)).hexdigest()
        pack_dir = repo / "data" / pack_id[:2]
        pack_dir.mkdir(parents=True, exist_ok=True)
        (pack_dir / pack_id).write_bytes(bytes(pack_data))

        new_index = json.dumps({"packs": [{"id": pack_id, "blobs": blobs_info}]}).encode()
        idx_id = hashlib.sha256(new_index).hexdigest()
        (repo / "index" / idx_id).write_bytes(_encrypt_with_master(new_index))

        snap_doc = json.dumps({
            "time": "2026-03-02T10:00:00Z",
            "tree": root_tree_id,
            "paths": ["/test"],
            "hostname": "testhost",
        }).encode()
        snap_id = hashlib.sha256(snap_doc).hexdigest()
        (repo / "snapshots" / snap_id).write_bytes(_encrypt_with_master(snap_doc))

        target = tmp_path / "restored_no_hardlink"
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer.restore(target=target)

        a = target / "file_a.txt"
        b = target / "file_b.txt"
        assert a.read_text() == "Not a hardlink\n"
        assert b.read_text() == "Not a hardlink\n"

        # Different inodes — not hardlinked
        assert a.stat().st_ino != b.stat().st_ino

    def test_hardlink_across_directories_restored_as_link(self, tmp_path):
        """Hardlinked files in two sibling dirs restore as one inode (RST-08).

        The shared hardlink_map must span the whole traversal, not reset
        per directory, or the second occurrence is fully re-copied.
        """
        repo = _build_test_repo(tmp_path)

        file_content = b"Cross-directory hardlink\n"
        file_id = hashlib.sha256(file_content).hexdigest()

        # Two subtrees, each holding one node with the SAME inode.
        sub_a = json.dumps({
            "nodes": [{
                "name": "file.txt", "type": "file", "mode": 0o644,
                "inode": 424242, "device_id": 7, "links": 2,
                "content": [file_id],
            }],
        }).encode()
        sub_a_id = hashlib.sha256(sub_a).hexdigest()
        sub_b = json.dumps({
            "nodes": [{
                "name": "file.txt", "type": "file", "mode": 0o644,
                "inode": 424242, "device_id": 7, "links": 2,
                "content": [file_id],
            }],
        }).encode()
        sub_b_id = hashlib.sha256(sub_b).hexdigest()

        root_tree = json.dumps({
            "nodes": [
                {"name": "dir_a", "type": "dir", "mode": 0o755,
                 "subtree": sub_a_id},
                {"name": "dir_b", "type": "dir", "mode": 0o755,
                 "subtree": sub_b_id},
            ],
        }).encode()
        root_tree_id = hashlib.sha256(root_tree).hexdigest()

        pack_data = bytearray()
        blobs_info = []
        for content, blob_id, btype in [
            (file_content, file_id, "data"),
            (sub_a, sub_a_id, "tree"),
            (sub_b, sub_b_id, "tree"),
            (root_tree, root_tree_id, "tree"),
        ]:
            enc = _encrypt_with_master(content)
            offset = len(pack_data)
            pack_data.extend(enc)
            blobs_info.append({
                "id": blob_id, "type": btype,
                "offset": offset, "length": len(enc),
            })

        pack_id = hashlib.sha256(bytes(pack_data)).hexdigest()
        pack_dir = repo / "data" / pack_id[:2]
        pack_dir.mkdir(parents=True, exist_ok=True)
        (pack_dir / pack_id).write_bytes(bytes(pack_data))

        new_index = json.dumps(
            {"packs": [{"id": pack_id, "blobs": blobs_info}]}
        ).encode()
        idx_id = hashlib.sha256(new_index).hexdigest()
        (repo / "index" / idx_id).write_bytes(_encrypt_with_master(new_index))

        snap_doc = json.dumps({
            "time": "2026-03-03T10:00:00Z",
            "tree": root_tree_id,
            "paths": ["/test"],
            "hostname": "testhost",
        }).encode()
        snap_id = hashlib.sha256(snap_doc).hexdigest()
        (repo / "snapshots" / snap_id).write_bytes(_encrypt_with_master(snap_doc))

        target = tmp_path / "restored_xdir_hardlink"
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer.restore(target=target)

        a = target / "dir_a" / "file.txt"
        b = target / "dir_b" / "file.txt"
        assert a.read_text() == "Cross-directory hardlink\n"
        assert b.read_text() == "Cross-directory hardlink\n"
        # One inode, two names across directories.
        assert a.stat().st_ino == b.stat().st_ino
        assert a.stat().st_nlink == 2

    def test_hardlink_same_inode_different_device_not_linked(self, tmp_path):
        """Equal inode on different source devices must NOT be linked (RST-08)."""
        repo = _build_test_repo(tmp_path)

        file_content = b"Same inode, different device\n"
        file_id = hashlib.sha256(file_content).hexdigest()

        root_tree = json.dumps({
            "nodes": [
                {"name": "on_dev1.txt", "type": "file", "mode": 0o644,
                 "inode": 555, "device_id": 1, "links": 2,
                 "content": [file_id]},
                {"name": "on_dev2.txt", "type": "file", "mode": 0o644,
                 "inode": 555, "device_id": 2, "links": 2,
                 "content": [file_id]},
            ],
        }).encode()
        root_tree_id = hashlib.sha256(root_tree).hexdigest()

        pack_data = bytearray()
        blobs_info = []
        for content, blob_id, btype in [
            (file_content, file_id, "data"),
            (root_tree, root_tree_id, "tree"),
        ]:
            enc = _encrypt_with_master(content)
            offset = len(pack_data)
            pack_data.extend(enc)
            blobs_info.append({
                "id": blob_id, "type": btype,
                "offset": offset, "length": len(enc),
            })

        pack_id = hashlib.sha256(bytes(pack_data)).hexdigest()
        pack_dir = repo / "data" / pack_id[:2]
        pack_dir.mkdir(parents=True, exist_ok=True)
        (pack_dir / pack_id).write_bytes(bytes(pack_data))

        new_index = json.dumps(
            {"packs": [{"id": pack_id, "blobs": blobs_info}]}
        ).encode()
        idx_id = hashlib.sha256(new_index).hexdigest()
        (repo / "index" / idx_id).write_bytes(_encrypt_with_master(new_index))

        snap_doc = json.dumps({
            "time": "2026-03-04T10:00:00Z",
            "tree": root_tree_id,
            "paths": ["/test"],
            "hostname": "testhost",
        }).encode()
        snap_id = hashlib.sha256(snap_doc).hexdigest()
        (repo / "snapshots" / snap_id).write_bytes(_encrypt_with_master(snap_doc))

        target = tmp_path / "restored_xdev"
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer.restore(target=target)

        a = target / "on_dev1.txt"
        b = target / "on_dev2.txt"
        assert a.read_text() == "Same inode, different device\n"
        assert b.read_text() == "Same inode, different device\n"
        # Different source devices → two independent files.
        assert a.stat().st_ino != b.stat().st_ino


# ── Unsupported Node Type Test ───────────────────────────────────

class TestUnsupportedNodeType:
    """#783: special files are made as rustic makes them; one this system
    will not make is listed without failing; an unknown type is an error.
    (Before #783 every special file was skipped with a warning.)"""

    def test_device_node_skipped(self, tmp_path, capsys):
        """A FIFO is made; a device needs root, so without it the device
        is listed (not a failure); an unknown type is a failure; other
        files are still restored."""
        repo = _build_test_repo(tmp_path)

        file_content = b"Good file\n"
        file_id = hashlib.sha256(file_content).hexdigest()

        root_tree = json.dumps({
            "nodes": [
                {
                    "name": "good.txt",
                    "type": "file",
                    "mode": 0o644,
                    "content": [file_id],
                },
                {
                    "name": "mydevice",
                    "type": "dev",
                },
                {
                    "name": "myfifo",
                    "type": "fifo",
                },
                {
                    "name": "mydoor",
                    "type": "door",
                },
            ],
        }).encode()
        root_tree_id = hashlib.sha256(root_tree).hexdigest()

        pack_data = bytearray()
        blobs_info = []
        for content, blob_id, btype in [
            (file_content, file_id, "data"),
            (root_tree, root_tree_id, "tree"),
        ]:
            enc = _encrypt_with_master(content)
            offset = len(pack_data)
            pack_data.extend(enc)
            blobs_info.append({
                "id": blob_id, "type": btype,
                "offset": offset, "length": len(enc),
            })

        pack_id = hashlib.sha256(bytes(pack_data)).hexdigest()
        pack_dir = repo / "data" / pack_id[:2]
        pack_dir.mkdir(parents=True, exist_ok=True)
        (pack_dir / pack_id).write_bytes(bytes(pack_data))

        new_index = json.dumps({"packs": [{"id": pack_id, "blobs": blobs_info}]}).encode()
        idx_id = hashlib.sha256(new_index).hexdigest()
        (repo / "index" / idx_id).write_bytes(_encrypt_with_master(new_index))

        snap_doc = json.dumps({
            "time": "2026-03-03T10:00:00Z",
            "tree": root_tree_id,
            "paths": ["/test"],
            "hostname": "testhost",
        }).encode()
        snap_id = hashlib.sha256(snap_doc).hexdigest()
        (repo / "snapshots" / snap_id).write_bytes(_encrypt_with_master(snap_doc))

        target = tmp_path / "restored_unsupported"
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer.restore(target=target)

        # Good file was restored
        assert (target / "good.txt").read_text() == "Good file\n"
        captured = capsys.readouterr()
        manifest = (target / "RESTORE_FAILURES.txt").read_text()
        if hasattr(os, "mkfifo"):
            assert stat.S_ISFIFO(os.lstat(target / "myfifo").st_mode)
        if os.name != "nt" and os.geteuid() == 0:
            assert stat.S_ISBLK(os.lstat(target / "mydevice").st_mode)
            assert restorer.skipped == 0
        else:
            assert not os.path.lexists(target / "mydevice")
            assert "special file (block device) not created" in manifest
            assert "special file(s) were not restored" in captured.err
            assert restorer.skipped >= 1
        # The unknown type is the one failure.
        assert not os.path.lexists(target / "mydoor")
        assert "unknown item type: door" in manifest
        assert restorer.failures == 1
        assert "ERROR: 1 item(s) were NOT restored." in captured.err


    def test_node_with_no_type_is_not_restored(self, tmp_path, capsys):
        """A node with no "type" is an error, as in tier 1: listed as
        "unknown item type: ?", not restored as a file (it used to be
        read as one), and not counted as a file to restore."""
        repo = _build_test_repo(tmp_path)

        file_content = b"Untyped content\n"
        file_id = hashlib.sha256(file_content).hexdigest()
        root_tree = json.dumps({
            "nodes": [
                {"name": "typed.txt", "type": "file", "mode": 0o644,
                 "content": [file_id]},
                {"name": "untyped", "mode": 0o644, "content": [file_id]},
            ],
        }).encode()
        root_tree_id = hashlib.sha256(root_tree).hexdigest()

        pack_data = bytearray()
        blobs_info = []
        for content, blob_id, btype in [
            (file_content, file_id, "data"),
            (root_tree, root_tree_id, "tree"),
        ]:
            enc = _encrypt_with_master(content)
            blobs_info.append({
                "id": blob_id, "type": btype,
                "offset": len(pack_data), "length": len(enc),
            })
            pack_data.extend(enc)
        pack_id = hashlib.sha256(bytes(pack_data)).hexdigest()
        pack_dir = repo / "data" / pack_id[:2]
        pack_dir.mkdir(parents=True, exist_ok=True)
        (pack_dir / pack_id).write_bytes(bytes(pack_data))
        new_index = json.dumps(
            {"packs": [{"id": pack_id, "blobs": blobs_info}]}
        ).encode()
        idx_id = hashlib.sha256(new_index).hexdigest()
        (repo / "index" / idx_id).write_bytes(_encrypt_with_master(new_index))
        snap_doc = json.dumps({
            "time": "2026-03-04T10:00:00Z",
            "tree": root_tree_id,
            "paths": ["/test"],
            "hostname": "testhost",
        }).encode()
        snap_id = hashlib.sha256(snap_doc).hexdigest()
        (repo / "snapshots" / snap_id).write_bytes(
            _encrypt_with_master(snap_doc)
        )

        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._ensure_loaded()
        snap = restorer._find_snapshot(snap_id)
        assert restorer._count_files(snap.tree) == 1
        target = tmp_path / "restored_untyped"
        restorer.restore(target=target, snapshot_id=snap_id)
        assert (target / "typed.txt").read_bytes() == file_content
        assert not os.path.lexists(target / "untyped")
        manifest = (target / "RESTORE_FAILURES.txt").read_text()
        assert "untyped\tunknown item type: ?\t" in manifest
        assert restorer.failures == 1


# ── Extended Attributes Test ─────────────────────────────────────

class TestXattrRestore:
    """Test extended attribute restoration."""

    @pytest.mark.skipif(
        not hasattr(os, "setxattr"),
        reason="xattr support unavailable on this platform",
    )
    def test_xattr_applied(self, tmp_path):
        """Extended attributes from tree nodes are applied to restored files."""
        repo = _build_test_repo(tmp_path)

        file_content = b"File with xattrs\n"
        file_id = hashlib.sha256(file_content).hexdigest()

        xattr_value = b"custom-value-123"

        root_tree = json.dumps({
            "nodes": [
                {
                    "name": "tagged.txt",
                    "type": "file",
                    "mode": 0o644,
                    "content": [file_id],
                    "extended_attributes": [
                        {
                            "name": "user.test_attr",
                            "value": base64.b64encode(xattr_value).decode(),
                        },
                    ],
                },
            ],
        }).encode()
        root_tree_id = hashlib.sha256(root_tree).hexdigest()

        pack_data = bytearray()
        blobs_info = []
        for content, blob_id, btype in [
            (file_content, file_id, "data"),
            (root_tree, root_tree_id, "tree"),
        ]:
            enc = _encrypt_with_master(content)
            offset = len(pack_data)
            pack_data.extend(enc)
            blobs_info.append({
                "id": blob_id, "type": btype,
                "offset": offset, "length": len(enc),
            })

        pack_id = hashlib.sha256(bytes(pack_data)).hexdigest()
        pack_dir = repo / "data" / pack_id[:2]
        pack_dir.mkdir(parents=True, exist_ok=True)
        (pack_dir / pack_id).write_bytes(bytes(pack_data))

        new_index = json.dumps({"packs": [{"id": pack_id, "blobs": blobs_info}]}).encode()
        idx_id = hashlib.sha256(new_index).hexdigest()
        (repo / "index" / idx_id).write_bytes(_encrypt_with_master(new_index))

        snap_doc = json.dumps({
            "time": "2026-03-04T10:00:00Z",
            "tree": root_tree_id,
            "paths": ["/test"],
            "hostname": "testhost",
        }).encode()
        snap_id = hashlib.sha256(snap_doc).hexdigest()
        (repo / "snapshots" / snap_id).write_bytes(_encrypt_with_master(snap_doc))

        target = tmp_path / "restored_xattr"
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer.restore(target=target)

        tagged = target / "tagged.txt"
        assert tagged.read_text() == "File with xattrs\n"

        # Verify xattr was set
        actual = os.getxattr(str(tagged), "user.test_attr")
        assert actual == xattr_value

    def test_xattr_no_crash_without_support(self, tmp_path, monkeypatch):
        """xattr code path is graceful when os.setxattr is unavailable."""
        repo = _build_test_repo(tmp_path)

        file_content = b"No xattr support\n"
        file_id = hashlib.sha256(file_content).hexdigest()

        root_tree = json.dumps({
            "nodes": [
                {
                    "name": "noattr.txt",
                    "type": "file",
                    "mode": 0o644,
                    "content": [file_id],
                    "extended_attributes": [
                        {
                            "name": "user.missing",
                            "value": base64.b64encode(b"val").decode(),
                        },
                    ],
                },
            ],
        }).encode()
        root_tree_id = hashlib.sha256(root_tree).hexdigest()

        pack_data = bytearray()
        blobs_info = []
        for content, blob_id, btype in [
            (file_content, file_id, "data"),
            (root_tree, root_tree_id, "tree"),
        ]:
            enc = _encrypt_with_master(content)
            offset = len(pack_data)
            pack_data.extend(enc)
            blobs_info.append({
                "id": blob_id, "type": btype,
                "offset": offset, "length": len(enc),
            })

        pack_id = hashlib.sha256(bytes(pack_data)).hexdigest()
        pack_dir = repo / "data" / pack_id[:2]
        pack_dir.mkdir(parents=True, exist_ok=True)
        (pack_dir / pack_id).write_bytes(bytes(pack_data))

        new_index = json.dumps({"packs": [{"id": pack_id, "blobs": blobs_info}]}).encode()
        idx_id = hashlib.sha256(new_index).hexdigest()
        (repo / "index" / idx_id).write_bytes(_encrypt_with_master(new_index))

        snap_doc = json.dumps({
            "time": "2026-03-05T10:00:00Z",
            "tree": root_tree_id,
            "paths": ["/test"],
            "hostname": "testhost",
        }).encode()
        snap_id = hashlib.sha256(snap_doc).hexdigest()
        (repo / "snapshots" / snap_id).write_bytes(_encrypt_with_master(snap_doc))

        # Remove setxattr to simulate platform without support
        monkeypatch.delattr(os, "setxattr", raising=False)

        target = tmp_path / "restored_no_xattr"
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer.restore(target=target)

        # File restored successfully despite no xattr support
        assert (target / "noattr.txt").read_text() == "No xattr support\n"


# ── zstd Decompression Tests ─────────────────────────────────────

class TestDecompressZstd:
    """Cover the _decompress_zstd paths (lines 87-97)."""

    def test_zstd_installed_path_with_max_output_size(self):
        """Lines 87-97: zstd library path exercised with max_output_size > 0."""
        from lcsas.restore.restic_fallback import _HAS_ZSTD, _decompress_zstd
        if not _HAS_ZSTD:
            pytest.skip("zstandard not installed")
        import zstandard as zstd  # type: ignore[import-not-found]
        original = b"hello zstd world" * 100
        cctx = zstd.ZstdCompressor()
        compressed = cctx.compress(original)
        result = _decompress_zstd(compressed, max_output_size=len(original) * 2)
        assert result == original

    def test_zstd_installed_path_no_limit(self):
        """Lines 92-93: zstd path no-limit decompression."""
        from lcsas.restore.restic_fallback import _HAS_ZSTD, _decompress_zstd
        if not _HAS_ZSTD:
            pytest.skip("zstandard not installed")
        import zstandard as zstd  # type: ignore[import-not-found]
        original = b"test data " * 500
        cctx = zstd.ZstdCompressor()
        compressed = cctx.compress(original)
        result = _decompress_zstd(compressed)
        assert result == original

    def test_zstd_installed_fallback_limit(self):
        """Lines 94-97: fallback decompress when content size unknown in frame."""
        from lcsas.restore.restic_fallback import _HAS_ZSTD, _decompress_zstd
        if not _HAS_ZSTD:
            pytest.skip("zstandard not installed")
        import zstandard as zstd  # type: ignore[import-not-found]
        original = b"fallback size test " * 1000
        # Compress without content_size in frame header to trigger ZstdError on
        # dctx.decompress(data) without limit, then catch and retry with cap.
        cctx = zstd.ZstdCompressor(write_content_size=False)
        compressed = cctx.compress(original)
        # dctx.decompress() without limit raises ZstdError when no content_size
        # is stored; our code catches that and falls back with a generous cap.
        result = _decompress_zstd(compressed)
        assert result == original

    def test_pure_python_zstd_fallback_round_trip(self):
        """The pure-Python zstd backend round-trips real zstd frames.

        RST-04: when ``zstandard`` is absent the fallback decompresses via
        the vendored pure-Python decoder instead of raising.  This exercises
        that backend directly (independent of whether this host has the
        native package).
        """
        try:
            import zstandard as zstd  # type: ignore[import-not-found]
        except ImportError:
            pytest.skip("need zstandard to PRODUCE a frame to decode")
        from lcsas.restore._zstd_pure import decompress as pure_decompress
        original = b"the quick brown fox 0123 " * 400
        compressed = zstd.ZstdCompressor(level=9).compress(original)
        assert pure_decompress(compressed, len(original) * 4) == original


def _build_zstd_repo(tmp_path: Path) -> tuple[Path, bytes]:
    """Build a restic repo whose data blob is zstd-compressed (repo v2).

    Returns (repo_path, original_file_content).  The blob carries a
    compression-type prefix byte + zstd frame and the index entry sets
    ``uncompressed_length`` — the discriminator the fallback uses to
    decompress.
    """
    import zstandard as zstd  # type: ignore[import-not-found]

    repo = tmp_path / "zrepo"
    repo.mkdir()
    mk = MasterKey(encrypt=MASTER_ENCRYPT, mac_k=MASTER_MAC_K, mac_r=MASTER_MAC_R)
    _make_key_file(mk, PASSWORD, repo)

    # A compressible file so the blob is genuinely zstd-encoded.
    file_content = b"the quick brown fox jumps over the lazy dog. " * 200
    file_id = hashlib.sha256(file_content).hexdigest()

    root_tree = json.dumps({
        "nodes": [{
            "name": "big.txt",
            "type": "file",
            "mode": 0o644,
            "mtime": "2026-01-15T10:00:00.000000000Z",
            "uid": 1000, "gid": 1000,
            "size": len(file_content),
            "content": [file_id],
        }],
    }).encode()
    root_tree_id = hashlib.sha256(root_tree).hexdigest()

    # A compressed pack BLOB is the raw zstd frame (no compression-type
    # prefix byte — that prefix belongs to repository FILES like index /
    # snapshot, not to in-pack blobs).  The index entry's
    # ``uncompressed_length`` is the discriminator.
    compressed_blob = zstd.ZstdCompressor(level=9).compress(file_content)

    pack_data = bytearray()
    blobs_info: list[dict] = []
    # data blob (compressed) then tree blob (uncompressed)
    enc = _encrypt_with_master(compressed_blob)
    blobs_info.append({
        "id": file_id, "type": "data",
        "offset": 0, "length": len(enc),
        "uncompressed_length": len(file_content),
    })
    pack_data.extend(enc)
    enc_tree = _encrypt_with_master(root_tree)
    blobs_info.append({
        "id": root_tree_id, "type": "tree",
        "offset": len(pack_data), "length": len(enc_tree),
    })
    pack_data.extend(enc_tree)

    pack_id = hashlib.sha256(bytes(pack_data)).hexdigest()
    data_dir = repo / "data" / pack_id[:2]
    data_dir.mkdir(parents=True)
    (data_dir / pack_id).write_bytes(bytes(pack_data))

    index_doc = json.dumps(
        {"packs": [{"id": pack_id, "blobs": blobs_info}]}
    ).encode()
    index_dir = repo / "index"
    index_dir.mkdir()
    (index_dir / hashlib.sha256(index_doc).hexdigest()).write_bytes(
        _encrypt_with_master(index_doc)
    )

    snapshot_doc = json.dumps({
        "time": "2026-01-15T10:30:00.000000000Z",
        "tree": root_tree_id,
        "paths": ["/home/test"],
        "hostname": "testhost",
    }).encode()
    snap_dir = repo / "snapshots"
    snap_dir.mkdir()
    (snap_dir / hashlib.sha256(snapshot_doc).hexdigest()).write_bytes(
        _encrypt_with_master(snapshot_doc)
    )

    config_doc = json.dumps({"version": 2, "id": "ztest-repo-id"}).encode()
    (repo / "config").write_bytes(_encrypt_with_master(config_doc))
    return repo, file_content


class TestZstdFallbackRestore:
    """RST-04: full restore of a zstd-compressed repo via the pure backend."""

    def test_zstd_fallback_used_without_zstandard(self, tmp_path, monkeypatch):
        """A zstd-compressed snapshot restores byte-identical via the pure
        backend, simulating a host where ``zstandard`` is absent."""
        pytest.importorskip("zstandard")  # needed only to PRODUCE the repo
        from lcsas.restore import restic_fallback
        from lcsas.restore._zstd_pure import decompress as pure_decompress

        repo, original = _build_zstd_repo(tmp_path)

        # Force the no-native-zstd path: route _decompress_zstd through the
        # pure-Python decoder regardless of what this host has installed.
        monkeypatch.setattr(
            restic_fallback, "_decompress_zstd",
            lambda data, max_output_size=0: pure_decompress(data, max_output_size),
        )

        target = tmp_path / "out"
        restorer = restic_fallback.PurePythonRestorer(
            repo_path=repo, password=PASSWORD, interactive=False,
        )
        restorer.restore(target=target)
        assert (target / "big.txt").read_bytes() == original
        assert restorer.failures == 0


# ── try_keys Error Path Tests ───────────────────────────────────

class TestTryKeysErrorPaths:
    """Cover try_keys edge cases (lines 281, 286)."""

    def test_empty_keys_dir_raises(self, tmp_path):
        """Line 281: IntegrityError raised when keys directory is empty."""
        from lcsas.restore.restic_fallback import try_keys
        keys_dir = tmp_path / "keys"
        keys_dir.mkdir()
        with pytest.raises(IntegrityError, match="No key files found"):
            try_keys(keys_dir, b"any-password")

    def test_keys_dir_with_only_subdir_raises(self, tmp_path):
        """Line 286: non-file entries are skipped, then IntegrityError raised."""
        from lcsas.restore.restic_fallback import try_keys
        keys_dir = tmp_path / "keys"
        keys_dir.mkdir()
        # Create a subdirectory — not a file — so the loop skips it
        (keys_dir / "subdir").mkdir()
        with pytest.raises(IntegrityError, match="wrong password"):
            try_keys(keys_dir, b"any-password")


# ── Corrupt key files (#481) ─────────────────────────────────────


def _corrupt_key_bytes(kind: str) -> bytes:
    """Bytes of a damaged key file; each kind trips a different parser."""
    salt = base64.b64encode(b"s" * 64).decode()
    docs: dict[str, object] = {
        "bad-b64-salt": {"salt": "abc", "N": 1024, "r": 8, "p": 1, "data": "AAAA"},
        "salt-not-str": {"salt": 5, "N": 1024, "r": 8, "p": 1, "data": "AAAA"},
        "missing-data": {"salt": salt, "N": 1024, "r": 8, "p": 1},
        "not-an-object": [1, 2, 3],
        "string-doc": "salt",
        "scrypt-out-of-range": {"salt": salt, "N": 3, "r": 8, "p": 1, "data": "AAAA"},
    }
    if kind == "non-utf8":
        return b'{"salt": "\xff\xfe", "data": "AAAA"}'
    if kind == "truncated-json":
        return b'{"salt": "c2FsdA==", "N": 10'
    return json.dumps(docs[kind]).encode()


CORRUPT_KINDS = [
    "bad-b64-salt", "salt-not-str", "missing-data", "not-an-object",
    "string-doc", "scrypt-out-of-range", "non-utf8", "truncated-json",
]


def _key_file_around(master_json: bytes, password: bytes, path: Path) -> None:
    """Write a key file the password opens, carrying *master_json* as-is."""
    salt = os.urandom(64)
    derived = hashlib.scrypt(password, salt=salt, n=1024, r=8, p=1, dklen=64)
    data = _encrypt_data(derived[:32], derived[32:48], derived[48:64], master_json)
    path.write_text(json.dumps({
        "N": 1024, "r": 8, "p": 1,
        "salt": base64.b64encode(salt).decode(),
        "data": base64.b64encode(data).decode(),
    }))


class TestCorruptKeyFiles:
    """#481: a damaged key file is skipped, never mistaken for a wrong
    password and never allowed to escape try_keys.  Tier-1 already
    skips one (repo.c); a bit-rotted file that sorts first must not hide
    the good key behind it."""

    @pytest.mark.parametrize("kind", CORRUPT_KINDS)
    def test_corrupt_file_sorting_first_is_skipped(self, tmp_path, kind):
        from lcsas.restore.restic_fallback import try_keys
        mk = MasterKey(encrypt=MASTER_ENCRYPT, mac_k=MASTER_MAC_K, mac_r=MASTER_MAC_R)
        good = _make_key_file(mk, PASSWORD, tmp_path)
        bad = good.parent / "0000-corrupt"
        bad.write_bytes(_corrupt_key_bytes(kind))
        assert sorted(good.parent.iterdir())[0] == bad

        recovered = try_keys(good.parent, PASSWORD)
        assert recovered == mk

    @pytest.mark.parametrize("kind", CORRUPT_KINDS)
    def test_corrupt_file_alone_is_reported_as_corrupt(self, tmp_path, kind):
        from lcsas.restore.restic_fallback import (
            KeyFileCorruptError,
            NoKeyUnlockedError,
            _load_master_key,
            try_keys,
        )
        keys = tmp_path / "keys"
        keys.mkdir()
        bad = keys / "0000-corrupt"
        bad.write_bytes(_corrupt_key_bytes(kind))

        with pytest.raises(KeyFileCorruptError, match=r"corrupt key file\?") as one:
            _load_master_key(bad, PASSWORD)
        assert str(bad) in str(one.value)

        with pytest.raises(NoKeyUnlockedError) as exc:
            try_keys(keys, PASSWORD)
        assert isinstance(exc.value, IntegrityError)
        assert exc.value.rejected == []
        assert [p for p, _ in exc.value.corrupt] == [bad]
        assert "unreadable or corrupt" in str(exc.value)
        assert "wrong password" not in str(exc.value)

    def test_unreadable_file_is_skipped(self, tmp_path):
        if os.geteuid() == 0:
            pytest.skip("root reads a mode-000 file anyway")
        from lcsas.restore.restic_fallback import try_keys
        mk = MasterKey(encrypt=MASTER_ENCRYPT, mac_k=MASTER_MAC_K, mac_r=MASTER_MAC_R)
        good = _make_key_file(mk, PASSWORD, tmp_path)
        bad = good.parent / "0000-unreadable"
        bad.write_text(good.read_text())
        bad.chmod(0)
        try:
            assert try_keys(good.parent, PASSWORD) == mk
        finally:
            bad.chmod(0o600)

    def test_malformed_master_key_inside_is_corrupt(self, tmp_path):
        """The MAC passes (right password) but the payload isn't a master
        key: corrupt, not a wrong password."""
        from lcsas.restore.restic_fallback import KeyFileCorruptError, _load_master_key
        kf = tmp_path / "k"
        _key_file_around(b'{"encrypt": "AAAA"}', PASSWORD, kf)
        with pytest.raises(KeyFileCorruptError, match="password is right"):
            _load_master_key(kf, PASSWORD)

    def test_wrong_password_is_not_corrupt(self, tmp_path):
        from lcsas.restore.restic_fallback import KeyFileCorruptError, _load_master_key
        mk = MasterKey(encrypt=MASTER_ENCRYPT, mac_k=MASTER_MAC_K, mac_r=MASTER_MAC_R)
        kf = _make_key_file(mk, PASSWORD, tmp_path)
        with pytest.raises(IntegrityError) as exc:
            _load_master_key(kf, b"wrong-password")
        assert not isinstance(exc.value, KeyFileCorruptError)

    def test_wrong_password_with_a_corrupt_file_names_both(self, tmp_path):
        from lcsas.restore.restic_fallback import NoKeyUnlockedError, try_keys
        mk = MasterKey(encrypt=MASTER_ENCRYPT, mac_k=MASTER_MAC_K, mac_r=MASTER_MAC_R)
        good = _make_key_file(mk, PASSWORD, tmp_path)
        bad = good.parent / "0000-corrupt"
        bad.write_bytes(_corrupt_key_bytes("bad-b64-salt"))

        with pytest.raises(NoKeyUnlockedError, match="wrong password") as exc:
            try_keys(good.parent, b"wrong-password")
        assert exc.value.rejected == [good]
        assert [p for p, _ in exc.value.corrupt] == [bad]
        assert "1 more could not be read" in str(exc.value)


# ── _decrypt_file Compression Tests ─────────────────────────────

class TestDecryptFileCompressionPaths:
    """Cover _decrypt_file repo-v2 prefix handling (lines 485, 488)."""

    def test_decrypt_file_zstd_prefix(self, tmp_path):
        """Line 485: v2 file with \\x02 prefix + zstd frame is decompressed."""
        from lcsas.restore.restic_fallback import _HAS_ZSTD, PurePythonRestorer
        if not _HAS_ZSTD:
            pytest.skip("zstandard not installed")
        import zstandard as zstd  # type: ignore[import-not-found]

        mk = MasterKey(encrypt=MASTER_ENCRYPT, mac_k=MASTER_MAC_K, mac_r=MASTER_MAC_R)
        repo = tmp_path / "repo"
        repo.mkdir()
        _make_key_file(mk, PASSWORD, repo)

        # Build a v2-style compressed file: \x02 + zstd frame
        original_json = json.dumps({"version": 2, "id": "zstd-test"}).encode()
        cctx = zstd.ZstdCompressor()
        compressed = cctx.compress(original_json)
        v2_payload = b"\x02" + compressed

        enc = _encrypt_data(MASTER_ENCRYPT, MASTER_MAC_K, MASTER_MAC_R, v2_payload)
        config_path = repo / "config"
        config_path.write_bytes(enc)

        # Just loading the config via repo_info exercises _decrypt_file with zstd
        (repo / "index").mkdir()
        (repo / "snapshots").mkdir()

        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._load_key()
        restorer._blob_index = {}
        restorer._snapshots = []

        result = json.loads(restorer._decrypt_file(config_path))
        assert result["id"] == "zstd-test"

    def test_decrypt_file_strip_prefix_only(self, tmp_path):
        """Line 488: v2 file with \\x00 prefix (uncompressed) strips byte."""
        mk = MasterKey(encrypt=MASTER_ENCRYPT, mac_k=MASTER_MAC_K, mac_r=MASTER_MAC_R)
        repo = tmp_path / "repo"
        repo.mkdir()
        _make_key_file(mk, PASSWORD, repo)

        original_json = json.dumps({"key": "value"}).encode()
        # Prefix \x00 means uncompressed v2 — just strip the byte
        v2_payload = b"\x00" + original_json
        enc = _encrypt_data(MASTER_ENCRYPT, MASTER_MAC_K, MASTER_MAC_R, v2_payload)

        config_path = repo / "config"
        config_path.write_bytes(enc)

        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._load_key()
        restorer._blob_index = {}
        restorer._snapshots = []

        result = json.loads(restorer._decrypt_file(config_path))
        assert result["key"] == "value"

    def test_decrypt_file_prefix_x01_strip(self, tmp_path):
        """Line 488: v2 file with \\x01 prefix (uncompressed variant) strips byte."""
        mk = MasterKey(encrypt=MASTER_ENCRYPT, mac_k=MASTER_MAC_K, mac_r=MASTER_MAC_R)
        repo = tmp_path / "repo"
        repo.mkdir()
        _make_key_file(mk, PASSWORD, repo)

        original_json = json.dumps({"x01": True}).encode()
        v2_payload = b"\x01" + original_json
        enc = _encrypt_data(MASTER_ENCRYPT, MASTER_MAC_K, MASTER_MAC_R, v2_payload)

        config_path = repo / "config"
        config_path.write_bytes(enc)

        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._load_key()
        restorer._blob_index = {}
        restorer._snapshots = []

        result = json.loads(restorer._decrypt_file(config_path))
        assert result["x01"] is True


# ── _load_index Error Path Tests ─────────────────────────────────

class TestLoadIndexErrorPaths:
    """Cover _load_index error paths (lines 496, 511, 516)."""

    def test_missing_index_dir_raises(self, tmp_path):
        """Line 496: FileNotFoundError when index directory absent."""
        repo = tmp_path / "repo"
        repo.mkdir()
        _make_key_file(
            MasterKey(encrypt=MASTER_ENCRYPT, mac_k=MASTER_MAC_K, mac_r=MASTER_MAC_R),
            PASSWORD, repo,
        )
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._load_key()
        with pytest.raises(FileNotFoundError, match="Index directory not found"):
            restorer._load_index()

    def test_index_dir_non_file_skipped(self, tmp_path):
        """Line 506: non-file entry in index directory is skipped gracefully."""
        repo = _build_test_repo(tmp_path)
        # Add a subdirectory inside the index dir
        (repo / "index" / "subdir").mkdir()
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._load_key()
        # Should not crash — subdir is silently skipped
        restorer._load_index()
        assert restorer._blob_index is not None
        assert len(restorer._blob_index) == 4  # original 4 blobs still indexed

    def test_superseded_index_skipped(self, tmp_path):
        """Lines 511, 516: blob from superseded index is not indexed."""
        repo = _build_test_repo(tmp_path)
        index_dir = repo / "index"

        # Find the existing (good) index file name
        existing_index_files = sorted(index_dir.iterdir())
        assert len(existing_index_files) == 1
        existing_name = existing_index_files[0].name

        # Create an additional blob for a "superseded" scenario.
        # The second index supersedes the first — blobs from first are dropped.
        dummy_blob_id = "a" * 64
        superseding_doc = json.dumps({
            "supersedes": [existing_name],
            "packs": [{"id": "b" * 64, "blobs": []}],
        }).encode()
        superseding_id = hashlib.sha256(superseding_doc).hexdigest()
        (index_dir / superseding_id).write_bytes(
            _encrypt_with_master(superseding_doc)
        )

        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._load_key()
        restorer._load_index()
        # The original pack's blobs should be gone (superseded)
        assert dummy_blob_id not in (restorer._blob_index or {})
        # No blobs at all since superseding index has empty packs
        assert restorer._blob_index == {}


# ── _load_snapshots Error Path Tests ────────────────────────────

class TestLoadSnapshotsErrorPaths:
    """Cover _load_snapshots error paths (lines 536, 541)."""

    def test_missing_snapshots_dir_raises(self, tmp_path):
        """Line 536: FileNotFoundError when snapshots directory absent."""
        repo = tmp_path / "repo"
        repo.mkdir()
        _make_key_file(
            MasterKey(encrypt=MASTER_ENCRYPT, mac_k=MASTER_MAC_K, mac_r=MASTER_MAC_R),
            PASSWORD, repo,
        )
        (repo / "index").mkdir()
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._load_key()
        restorer._blob_index = {}
        with pytest.raises(FileNotFoundError, match="Snapshots directory not found"):
            restorer._load_snapshots()

    def test_snapshot_dir_with_subdir_skipped(self, tmp_path):
        """Line 541: non-file entries in snapshots directory are skipped."""
        repo = _build_test_repo(tmp_path)
        # Put a subdirectory inside snapshots/ — it should be silently skipped
        (repo / "snapshots" / "subdir").mkdir()
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        snaps = restorer.list_snapshots()
        # Only the real snapshot, not the directory
        assert len(snaps) == 1


# ── _latest_snapshot / _find_snapshot Error Paths ───────────────

class TestSnapshotLookupErrorPaths:
    """Cover snapshot lookup error paths (lines 563, 572, 581)."""

    def test_latest_snapshot_empty_raises(self, tmp_path):
        """Line 563: ValueError when no snapshots exist."""
        repo = _build_test_repo(tmp_path)
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._ensure_loaded()
        # Wipe snapshots in memory
        restorer._snapshots = []
        with pytest.raises(ValueError, match="No snapshots found"):
            restorer._latest_snapshot()

    def test_find_snapshot_exact_match(self, tmp_path):
        """Line 572: exact snapshot_id match returns snapshot."""
        repo = _build_test_repo(tmp_path)
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        snaps = restorer.list_snapshots()
        exact_id = snaps[0].snapshot_id
        found = restorer._find_snapshot(exact_id)
        assert found.snapshot_id == exact_id

    def test_find_snapshot_ambiguous_prefix_raises(self, tmp_path):
        """Line 581: ambiguous prefix raises ValueError."""
        repo = _build_test_repo(tmp_path)
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._ensure_loaded()
        # Inject two fake snapshots with IDs sharing a common prefix
        from lcsas.restore.restic_fallback import SnapshotMeta
        restorer._snapshots = [
            SnapshotMeta(snapshot_id="aabbcc0001", time="2026-01-01T00:00:00Z", tree="t1"),
            SnapshotMeta(snapshot_id="aabbcc0002", time="2026-01-02T00:00:00Z", tree="t2"),
        ]
        with pytest.raises(ValueError, match="Ambiguous snapshot prefix"):
            restorer._find_snapshot("aabbcc")


# ── Pack search / _read_blob Error Paths ─────────────────────────

class TestReadBlobErrorPaths:
    """Cover the pack search's and _read_blob's error paths."""

    def test_pack_file_not_found_raises(self, tmp_path):
        """FileNotFoundError when the pack file is missing.

        Uses ``interactive=False`` to opt out of the #234 disc-swap
        prompt loop -- this test pins the non-interactive raise contract.
        """
        repo = _build_test_repo(tmp_path)
        restorer = PurePythonRestorer(repo, password=PASSWORD, interactive=False)
        restorer._ensure_loaded()
        assert restorer._blob_index
        for pack in (repo / "data").rglob("*"):
            if pack.is_file():
                pack.unlink()
        with pytest.raises(FileNotFoundError, match="Pack file not found"):
            restorer._read_blob(next(iter(restorer._blob_index)))

    def test_blob_not_in_index_raises(self, tmp_path):
        """Line 619: KeyError when blob_id absent from index."""
        repo = _build_test_repo(tmp_path)
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._ensure_loaded()
        with pytest.raises(KeyError, match="Blob not found in index"):
            restorer._read_blob("b" * 64)

    def test_blob_hash_mismatch_raises(self, tmp_path):
        """Line 640: IntegrityError when blob content hash doesn't match blob_id."""
        from lcsas.restore.restic_fallback import BlobLocation
        repo = _build_test_repo(tmp_path)
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._ensure_loaded()

        # Create a pack file with content that won't match its blob_id
        garbage_content = b"wrong content"
        encrypted = _encrypt_data(MASTER_ENCRYPT, MASTER_MAC_K, MASTER_MAC_R, garbage_content)
        fake_pack_id = "c" * 64
        pack_dir = repo / "data" / fake_pack_id[:2]
        pack_dir.mkdir(parents=True, exist_ok=True)
        pack_file = pack_dir / fake_pack_id
        pack_file.write_bytes(encrypted)

        # Inject a fake blob_id that won't match SHA-256 of garbage_content
        fake_blob_id = "d" * 64
        assert restorer._blob_index is not None
        restorer._blob_index[fake_blob_id] = BlobLocation(
            pack_id=fake_pack_id,
            offset=0,
            length=len(encrypted),
            blob_type="data",
        )

        with pytest.raises(IntegrityError, match="Blob content hash mismatch"):
            restorer._read_blob(fake_blob_id)

    def test_read_blob_zstd_compressed(self, tmp_path):
        """Lines 634-635: zstd-compressed pack blob is decompressed correctly."""
        from lcsas.restore.restic_fallback import _HAS_ZSTD, BlobLocation
        if not _HAS_ZSTD:
            pytest.skip("zstandard not installed")
        import zstandard as zstd  # type: ignore[import-not-found]

        repo = _build_test_repo(tmp_path)
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._ensure_loaded()

        # Build a zstd-compressed blob (no type prefix for pack blobs)
        original_content = b"compressed pack blob content"
        blob_id = hashlib.sha256(original_content).hexdigest()
        cctx = zstd.ZstdCompressor()
        compressed = cctx.compress(original_content)

        # Encrypt compressed data (pack blobs start directly with zstd magic)
        encrypted = _encrypt_data(MASTER_ENCRYPT, MASTER_MAC_K, MASTER_MAC_R, compressed)
        fake_pack_id = "e" * 64
        pack_dir = repo / "data" / fake_pack_id[:2]
        pack_dir.mkdir(parents=True, exist_ok=True)
        pack_file = pack_dir / fake_pack_id
        pack_file.write_bytes(encrypted)

        assert restorer._blob_index is not None
        restorer._blob_index[blob_id] = BlobLocation(
            pack_id=fake_pack_id,
            offset=0,
            length=len(encrypted),
            blob_type="data",
            uncompressed_length=len(original_content),
        )

        result = restorer._read_blob(blob_id)
        assert result == original_content

    def test_read_blob_corrupt_zstd_frame_raises_integrity_not_zstderror(
        self, tmp_path
    ):
        """#374: a blob that decrypts (MAC-valid) but whose zstd frame is
        corrupt must surface as IntegrityError -- a 'bad blob' the tolerant
        tier-3 restore records and skips -- NOT a raw ZstdError that escapes
        and aborts the whole last-resort restore."""
        from lcsas.restore.restic_fallback import (
            _ZSTD_MAGIC,
            BlobLocation,
            IntegrityError,
        )

        repo = _build_test_repo(tmp_path)
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._ensure_loaded()

        # Valid zstd magic + garbage body → decompression raises, whichever
        # decoder (native or pure) is active.  MAC-valid: we encrypt it.
        corrupt = _ZSTD_MAGIC + b"\xff" * 64
        blob_id = hashlib.sha256(b"intended-original-content").hexdigest()
        encrypted = _encrypt_data(
            MASTER_ENCRYPT, MASTER_MAC_K, MASTER_MAC_R, corrupt
        )
        pack_id = "d" * 64
        pack_dir = repo / "data" / pack_id[:2]
        pack_dir.mkdir(parents=True, exist_ok=True)
        (pack_dir / pack_id).write_bytes(encrypted)

        assert restorer._blob_index is not None
        restorer._blob_index[blob_id] = BlobLocation(
            pack_id=pack_id,
            offset=0,
            length=len(encrypted),
            blob_type="data",
            uncompressed_length=100,  # index says compressed → decompress it
        )

        # IntegrityError (not ZstdError): if a raw ZstdError escaped, this
        # pytest.raises would not match and the test would error out.
        with pytest.raises(IntegrityError):
            restorer._read_blob(blob_id)

    def test_uncompressed_blob_with_zstd_magic_roundtrips(self, tmp_path):
        """RST-02: a blob whose *content* is a zstd frame, stored uncompressed
        (index entry has no uncompressed_length), must be returned verbatim —
        never decompressed.  Pre-fix this raised IntegrityError."""
        from lcsas.restore.restic_fallback import _HAS_ZSTD, BlobLocation
        if not _HAS_ZSTD:
            pytest.skip("zstandard not installed")
        import zstandard as zstd  # type: ignore[import-not-found]

        repo = _build_test_repo(tmp_path)
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._ensure_loaded()

        # The stored content is itself a real zstd frame (an archived .zst
        # file). Restic auto-compression keeps it uncompressed, so the blob
        # id is the SHA-256 of this zstd-framed content.
        cctx = zstd.ZstdCompressor()
        original_content = cctx.compress(b"this is the inner payload of a .zst file")
        assert original_content[:4] == b"\x28\xb5\x2f\xfd"
        blob_id = hashlib.sha256(original_content).hexdigest()

        encrypted = _encrypt_data(
            MASTER_ENCRYPT, MASTER_MAC_K, MASTER_MAC_R, original_content
        )
        fake_pack_id = "f" * 64
        pack_dir = repo / "data" / fake_pack_id[:2]
        pack_dir.mkdir(parents=True, exist_ok=True)
        (pack_dir / fake_pack_id).write_bytes(encrypted)

        assert restorer._blob_index is not None
        restorer._blob_index[blob_id] = BlobLocation(
            pack_id=fake_pack_id,
            offset=0,
            length=len(encrypted),
            blob_type="data",
            uncompressed_length=None,  # index silent => stored uncompressed
        )

        result = restorer._read_blob(blob_id)
        assert result == original_content

    def test_compressed_blob_decompresses_via_index_hint(self, tmp_path):
        """RST-02 regression guard: a compressed blob whose decompressed form
        happens to also start with the zstd magic still decompresses, driven
        purely by the index uncompressed_length hint."""
        from lcsas.restore.restic_fallback import _HAS_ZSTD, BlobLocation
        if not _HAS_ZSTD:
            pytest.skip("zstandard not installed")
        import zstandard as zstd  # type: ignore[import-not-found]

        repo = _build_test_repo(tmp_path)
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._ensure_loaded()

        # Inner content is itself a zstd frame; the blob is then compressed
        # again, so BOTH the stored bytes and the decompressed bytes begin
        # with the magic. Only the index hint disambiguates.
        cctx = zstd.ZstdCompressor()
        original_content = cctx.compress(b"inner zstd payload that is recompressed")
        assert original_content[:4] == b"\x28\xb5\x2f\xfd"
        blob_id = hashlib.sha256(original_content).hexdigest()
        compressed = cctx.compress(original_content)
        assert compressed[:4] == b"\x28\xb5\x2f\xfd"

        encrypted = _encrypt_data(
            MASTER_ENCRYPT, MASTER_MAC_K, MASTER_MAC_R, compressed
        )
        fake_pack_id = "0" * 64
        pack_dir = repo / "data" / fake_pack_id[:2]
        pack_dir.mkdir(parents=True, exist_ok=True)
        (pack_dir / fake_pack_id).write_bytes(encrypted)

        assert restorer._blob_index is not None
        restorer._blob_index[blob_id] = BlobLocation(
            pack_id=fake_pack_id,
            offset=0,
            length=len(encrypted),
            blob_type="data",
            uncompressed_length=len(original_content),
        )

        result = restorer._read_blob(blob_id)
        assert result == original_content

    def test_legacy_index_no_hint_magic_fallback(self, tmp_path):
        """RST-02: index-silent legacy path — a genuinely compressed blob with
        no uncompressed_length still decompresses, because the raw bytes do not
        hash to the blob id, so the magic-sniff fallback fires."""
        from lcsas.restore.restic_fallback import _HAS_ZSTD, BlobLocation
        if not _HAS_ZSTD:
            pytest.skip("zstandard not installed")
        import zstandard as zstd  # type: ignore[import-not-found]

        repo = _build_test_repo(tmp_path)
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._ensure_loaded()

        original_content = b"legacy compressed blob, index has no hint"
        blob_id = hashlib.sha256(original_content).hexdigest()
        cctx = zstd.ZstdCompressor()
        compressed = cctx.compress(original_content)

        encrypted = _encrypt_data(
            MASTER_ENCRYPT, MASTER_MAC_K, MASTER_MAC_R, compressed
        )
        fake_pack_id = "1" * 64
        pack_dir = repo / "data" / fake_pack_id[:2]
        pack_dir.mkdir(parents=True, exist_ok=True)
        (pack_dir / fake_pack_id).write_bytes(encrypted)

        assert restorer._blob_index is not None
        restorer._blob_index[blob_id] = BlobLocation(
            pack_id=fake_pack_id,
            offset=0,
            length=len(encrypted),
            blob_type="data",
            uncompressed_length=None,  # legacy index: silent
        )

        result = restorer._read_blob(blob_id)
        assert result == original_content


# ── _restore_tree Security / Error Path Tests ────────────────────

class TestRestoreTreeSecurityPaths:
    """Cover _restore_tree security and error paths (lines 664-668, 706-727)."""

    def _build_repo_with_tree(self, tmp_path: Path, tree_nodes: list) -> tuple:
        """Helper: build repo with custom root tree nodes."""
        repo = tmp_path / "repo"
        repo.mkdir()
        mk = MasterKey(encrypt=MASTER_ENCRYPT, mac_k=MASTER_MAC_K, mac_r=MASTER_MAC_R)
        _make_key_file(mk, PASSWORD, repo)

        file_content = b"safe file\n"
        file_id = hashlib.sha256(file_content).hexdigest()

        root_tree = json.dumps({"nodes": tree_nodes}).encode()
        root_tree_id = hashlib.sha256(root_tree).hexdigest()

        pack_data = bytearray()
        blobs_info = []
        for content, bid, btype in [
            (file_content, file_id, "data"),
            (root_tree, root_tree_id, "tree"),
        ]:
            enc = _encrypt_with_master(content)
            blobs_info.append({"id": bid, "type": btype,
                                "offset": len(pack_data), "length": len(enc)})
            pack_data.extend(enc)

        pack_id = hashlib.sha256(bytes(pack_data)).hexdigest()
        pack_dir = repo / "data" / pack_id[:2]
        pack_dir.mkdir(parents=True)
        (pack_dir / pack_id).write_bytes(bytes(pack_data))

        idx_doc = json.dumps({"packs": [{"id": pack_id, "blobs": blobs_info}]}).encode()
        idx_dir = repo / "index"
        idx_dir.mkdir()
        idx_id = hashlib.sha256(idx_doc).hexdigest()
        (idx_dir / idx_id).write_bytes(_encrypt_with_master(idx_doc))

        snap_doc = json.dumps({
            "time": "2026-04-01T00:00:00Z",
            "tree": root_tree_id,
            "paths": ["/test"],
            "hostname": "testhost",
        }).encode()
        snap_dir = repo / "snapshots"
        snap_dir.mkdir()
        snap_id = hashlib.sha256(snap_doc).hexdigest()
        (snap_dir / snap_id).write_bytes(_encrypt_with_master(snap_doc))

        config_doc = json.dumps({"version": 2, "id": "tree-test"}).encode()
        (repo / "config").write_bytes(_encrypt_with_master(config_doc))

        return repo, file_id

    def test_path_traversal_node_skipped(self, tmp_path, capsys):
        """A node with '../' in its name is refused and counted (#781)."""
        repo, _ = self._build_repo_with_tree(tmp_path, [
            {"name": "../escape.txt", "type": "file", "content": []},
            {"name": "safe.txt", "type": "file", "content": []},
        ])
        target = tmp_path / "restored"
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer.restore(target=target)
        # Traversal node must not be created
        assert not (tmp_path / "escape.txt").exists()
        captured = capsys.readouterr()
        assert "NOT RESTORED" in captured.err
        assert restorer.failures == 1
        assert (target / "safe.txt").exists()

    def test_symlink_absolute_target_restored(self, tmp_path):
        """#782: an absolute target is restored as stored (was skipped)."""
        repo, _ = self._build_repo_with_tree(tmp_path, [
            {"name": "abs.link", "type": "symlink", "linktarget": "/etc/passwd"},
        ])
        target = tmp_path / "restored"
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer.restore(target=target)
        assert os.readlink(str(target / "abs.link")) == "/etc/passwd"
        assert restorer.failures == 0

    def test_symlink_escaping_target_restored(self, tmp_path):
        """#782: a relative target that points out of the target folder
        is restored as stored, as tier 1 and rustic do (RST-06 skipped
        it; the protection is now that nothing is written through a
        link, #784)."""
        repo, _ = self._build_repo_with_tree(tmp_path, [
            {"name": "escape.link", "type": "symlink",
             "linktarget": "../../../../etc"},
        ])
        target = tmp_path / "restored"
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer.restore(target=target)
        assert os.readlink(str(target / "escape.link")) == "../../../../etc"
        assert restorer.failures == 0
        assert not (target / "RESTORE_FAILURES.txt").exists()

    def test_symlink_overwrites_existing_file(self, tmp_path):
        """Lines 724-727: pre-existing file at symlink path is replaced."""
        repo, _ = self._build_repo_with_tree(tmp_path, [
            {"name": "actual.txt", "type": "file", "content": []},
            {"name": "link.txt", "type": "symlink", "linktarget": "actual.txt"},
        ])
        target = tmp_path / "restored"
        target.mkdir(parents=True, exist_ok=True)
        # Pre-create a regular file where the symlink should land
        (target / "link.txt").write_text("pre-existing")

        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer.restore(target=target)
        assert (target / "link.txt").is_symlink()
        assert os.readlink(str(target / "link.txt")) == "actual.txt"

    def test_symlink_overwrites_existing_dir(self, tmp_path):
        """#784: a folder where the snapshot has a link is never removed
        (it may hold anything); the link is reported as not restored.
        (Before #784 tier 3 deleted the folder and its contents.)"""
        repo, _ = self._build_repo_with_tree(tmp_path, [
            {"name": "actual.txt", "type": "file", "content": []},
            {"name": "link.txt", "type": "symlink", "linktarget": "actual.txt"},
        ])
        target = tmp_path / "restored"
        target.mkdir(parents=True, exist_ok=True)
        # Pre-create a directory where the symlink should land
        (target / "link.txt").mkdir()
        (target / "link.txt" / "keep").write_text("keep")

        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer.restore(target=target)
        assert not (target / "link.txt").is_symlink()
        assert (target / "link.txt" / "keep").read_text() == "keep"
        assert restorer.failures == 1
        manifest = (target / "RESTORE_FAILURES.txt").read_text()
        assert "a folder with this name is already there" in manifest


# ── Hardlink Fallback (OSError) Test ─────────────────────────────

class TestHardlinkOSErrorFallback:
    """Cover hardlink OSError fallback path (lines 682-685)."""

    def test_hardlink_oserror_falls_back_to_copy(self, tmp_path, monkeypatch, capsys):
        """Lines 682-685: os.link OSError causes fallback to normal file restore."""
        repo = _build_test_repo(tmp_path)

        file_content = b"hardlink fallback content\n"
        file_id = hashlib.sha256(file_content).hexdigest()

        root_tree = json.dumps({
            "nodes": [
                {
                    "name": "orig.txt",
                    "type": "file",
                    "mode": 0o644,
                    "inode": 7777,
                    "links": 2,
                    "content": [file_id],
                },
                {
                    "name": "hl.txt",
                    "type": "file",
                    "mode": 0o644,
                    "inode": 7777,
                    "links": 2,
                    "content": [file_id],
                },
            ],
        }).encode()
        root_tree_id = hashlib.sha256(root_tree).hexdigest()

        pack_data = bytearray()
        blobs_info = []
        for content, bid, btype in [
            (file_content, file_id, "data"),
            (root_tree, root_tree_id, "tree"),
        ]:
            enc = _encrypt_with_master(content)
            blobs_info.append({"id": bid, "type": btype,
                                "offset": len(pack_data), "length": len(enc)})
            pack_data.extend(enc)

        pack_id = hashlib.sha256(bytes(pack_data)).hexdigest()
        pack_dir = repo / "data" / pack_id[:2]
        pack_dir.mkdir(parents=True, exist_ok=True)
        (pack_dir / pack_id).write_bytes(bytes(pack_data))

        idx_doc = json.dumps({"packs": [{"id": pack_id, "blobs": blobs_info}]}).encode()
        idx_id = hashlib.sha256(idx_doc).hexdigest()
        (repo / "index" / idx_id).write_bytes(_encrypt_with_master(idx_doc))

        snap_doc = json.dumps({
            "time": "2026-05-01T00:00:00Z",
            "tree": root_tree_id,
            "paths": ["/test"],
            "hostname": "testhost",
        }).encode()
        snap_id = hashlib.sha256(snap_doc).hexdigest()
        (repo / "snapshots" / snap_id).write_bytes(_encrypt_with_master(snap_doc))

        # Force os.link to fail to trigger fallback
        def _raise_link(*a: object, **kw: object) -> None:
            raise OSError("cross-device")
        monkeypatch.setattr(os, "link", _raise_link)

        target = tmp_path / "restored_hl_fallback"
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer.restore(target=target)

        # Both files should be restored even though hardlinking failed
        assert (target / "orig.txt").read_bytes() == file_content
        assert (target / "hl.txt").read_bytes() == file_content
        # They should NOT share an inode (copied, not linked)
        assert (target / "orig.txt").stat().st_ino != (target / "hl.txt").stat().st_ino

        captured = capsys.readouterr()
        assert "Hardlink" in captured.err


# ── _count_files Edge Cases ──────────────────────────────────────

class TestCountFilesEdgeCases:
    """Cover _count_files edge cases (lines 768, 773-776)."""

    def test_count_files_dedup_visited(self, tmp_path):
        """Line 768: shared subtree blob counted only once."""
        repo = _build_test_repo(tmp_path)
        file_content = b"shared subtree\n"
        file_id = hashlib.sha256(file_content).hexdigest()

        # Build a shared subtree
        subtree = json.dumps({
            "nodes": [{"name": "file.txt", "type": "file", "content": [file_id]}]
        }).encode()
        subtree_id = hashlib.sha256(subtree).hexdigest()

        # Root tree has two dirs pointing at the SAME subtree
        root_tree = json.dumps({
            "nodes": [
                {"name": "dir_a", "type": "dir", "subtree": subtree_id},
                {"name": "dir_b", "type": "dir", "subtree": subtree_id},
            ]
        }).encode()
        root_tree_id = hashlib.sha256(root_tree).hexdigest()

        pack_data = bytearray()
        blobs_info = []
        for content, bid, btype in [
            (file_content, file_id, "data"),
            (subtree, subtree_id, "tree"),
            (root_tree, root_tree_id, "tree"),
        ]:
            enc = _encrypt_with_master(content)
            blobs_info.append({"id": bid, "type": btype,
                                "offset": len(pack_data), "length": len(enc)})
            pack_data.extend(enc)

        pack_id = hashlib.sha256(bytes(pack_data)).hexdigest()
        pack_dir = repo / "data" / pack_id[:2]
        pack_dir.mkdir(parents=True, exist_ok=True)
        (pack_dir / pack_id).write_bytes(bytes(pack_data))

        idx_doc = json.dumps({"packs": [{"id": pack_id, "blobs": blobs_info}]}).encode()
        idx_id = hashlib.sha256(idx_doc).hexdigest()
        (repo / "index" / idx_id).write_bytes(_encrypt_with_master(idx_doc))

        snap_doc = json.dumps({
            "time": "2026-06-01T00:00:00Z",
            "tree": root_tree_id,
            "paths": ["/test"],
            "hostname": "testhost",
        }).encode()
        snap_id = hashlib.sha256(snap_doc).hexdigest()
        (repo / "snapshots" / snap_id).write_bytes(_encrypt_with_master(snap_doc))

        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._ensure_loaded()
        # Should count 1 (not 2) because subtree is visited only once
        count = restorer._count_files(root_tree_id)
        assert count == 1

    def test_count_files_missing_tree_returns_partial(self, tmp_path):
        """Lines 773-776: missing/corrupt tree blob causes early return."""
        repo = _build_test_repo(tmp_path)
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._ensure_loaded()
        # Request count for a tree blob that doesn't exist — should return 0
        count = restorer._count_files("f" * 64)
        assert count == 0


class TestProgressPrePassReadError:
    """#481: an unreadable tree blob (EIO from a scratched disc) must not
    abort the restore in the progress pre-pass, which runs by default,
    before _restore_tree's tolerant handling ever sees it."""

    @staticmethod
    def _eio_on_subdir_tree(restorer, monkeypatch):
        import errno
        real = restorer._read_blob

        def read_blob(blob_id):
            data = real(blob_id)
            if b'"nested.txt"' in data:
                raise OSError(errno.EIO, "Input/output error")
            return data

        monkeypatch.setattr(restorer, "_read_blob", read_blob)

    def test_count_files_stops_at_the_unreadable_tree(self, tmp_path, monkeypatch):
        repo = _build_test_repo(tmp_path)
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._ensure_loaded()
        self._eio_on_subdir_tree(restorer, monkeypatch)
        root = restorer._latest_snapshot().tree
        assert restorer._count_files(root) == 1

    def test_restore_with_progress_on_restores_the_rest(self, tmp_path, monkeypatch):
        monkeypatch.setenv("LCSAS_PROGRESS", "1")
        repo = _build_test_repo(tmp_path)
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        assert restorer._progress_enabled
        restorer._ensure_loaded()
        self._eio_on_subdir_tree(restorer, monkeypatch)

        target = tmp_path / "out"
        restorer.restore(target=target)

        assert (target / "hello.txt").read_bytes() == b"Hello, World!\n"
        assert not (target / "subdir" / "nested.txt").exists()
        assert restorer.failures == 1
        assert "Input/output error" in (target / "RESTORE_FAILURES.txt").read_text()


# ── _emit_progress Tests ─────────────────────────────────────────

class TestEmitProgress:
    """Cover _emit_progress paths (lines 795, 811, 818)."""

    def test_emit_progress_disabled_early_return(self, tmp_path):
        """Line 795: _emit_progress returns immediately when progress disabled."""
        repo = _build_test_repo(tmp_path)
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._progress_enabled = False
        # Should return immediately (line 795) without doing anything
        restorer._progress_done_files = 99
        restorer._emit_progress(force=True)
        # Progress counters unchanged proves we returned early
        assert restorer._progress_last_emit_files == 0

    def test_emit_progress_force_no_files_skipped(self, tmp_path, capsys):
        """Line 810-811: force=True with 0 files done emits nothing."""
        repo = _build_test_repo(tmp_path)
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._progress_enabled = True
        restorer._progress_done_files = 0
        restorer._progress_done_bytes = 0
        restorer._progress_last_emit_files = 0
        restorer._progress_last_emit_bytes = 0
        # Should not crash or emit
        restorer._emit_progress(force=True)
        assert "Progress:" not in capsys.readouterr().err

    def test_emit_progress_with_total(self, tmp_path, capsys):
        """Line 811: progress line shows N/M format when total > 0."""
        import lcsas.restore.restic_fallback as fb
        repo = _build_test_repo(tmp_path)
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._progress_enabled = True
        restorer._progress_done_files = 3
        restorer._progress_done_bytes = 1024
        restorer._progress_last_emit_files = 0
        restorer._progress_last_emit_bytes = 0
        restorer._progress_total_files = 10
        # Patch threshold to 0 so it fires
        old_fi = fb._PROGRESS_FILES_INTERVAL
        old_bi = fb._PROGRESS_BYTES_INTERVAL
        fb._PROGRESS_FILES_INTERVAL = 0
        fb._PROGRESS_BYTES_INTERVAL = 0
        try:
            restorer._emit_progress()
        finally:
            fb._PROGRESS_FILES_INTERVAL = old_fi
            fb._PROGRESS_BYTES_INTERVAL = old_bi
        captured = capsys.readouterr()
        assert "3/10" in captured.err

    def test_emit_progress_without_total(self, tmp_path, capsys):
        """Line 818: progress line shows N-only format when total == 0."""
        import lcsas.restore.restic_fallback as fb
        repo = _build_test_repo(tmp_path)
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._progress_enabled = True
        restorer._progress_done_files = 5
        restorer._progress_done_bytes = 2048
        restorer._progress_last_emit_files = 0
        restorer._progress_last_emit_bytes = 0
        restorer._progress_total_files = 0
        old_fi = fb._PROGRESS_FILES_INTERVAL
        old_bi = fb._PROGRESS_BYTES_INTERVAL
        fb._PROGRESS_FILES_INTERVAL = 0
        fb._PROGRESS_BYTES_INTERVAL = 0
        try:
            restorer._emit_progress()
        finally:
            fb._PROGRESS_FILES_INTERVAL = old_fi
            fb._PROGRESS_BYTES_INTERVAL = old_bi
        captured = capsys.readouterr()
        assert "5 files restored" in captured.err
        assert "5/0" not in captured.err


# ── _apply_metadata OSError Tests ────────────────────────────────

class TestApplyMetadataOSErrors:
    """Cover _apply_metadata OSError handling (lines 828-829, 839-840, 852-853)."""

    def test_chmod_oserror_logged(self, tmp_path, monkeypatch, capsys):
        """Lines 828-829: chmod OSError is caught and logged."""
        repo = _build_test_repo(tmp_path)
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._ensure_loaded()

        test_file = tmp_path / "testfile.txt"
        test_file.write_bytes(b"data")

        def _raise_chmod(*a: object, **kw: object) -> None:
            raise OSError("perm denied")
        monkeypatch.setattr(os, "chmod", _raise_chmod)

        # Should not raise
        restorer._apply_metadata({"mode": 0o644}, test_file)
        captured = capsys.readouterr()
        assert "Could not set permissions" in captured.err

    def test_utime_oserror_logged(self, tmp_path, monkeypatch, capsys):
        """Lines 839-840: utime OSError is caught and logged."""
        repo = _build_test_repo(tmp_path)
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._ensure_loaded()

        test_file = tmp_path / "testfile.txt"
        test_file.write_bytes(b"data")

        def _raise_utime(*a: object, **kw: object) -> None:
            raise OSError("utime denied")
        monkeypatch.setattr(os, "utime", _raise_utime)

        restorer._apply_metadata({"mtime": "2026-01-01T00:00:00Z"}, test_file)
        captured = capsys.readouterr()
        assert "Could not set timestamps" in captured.err

    def test_setxattr_oserror_logged(self, tmp_path, monkeypatch, capsys):
        """Lines 852-853: setxattr OSError is caught and logged."""
        repo = _build_test_repo(tmp_path)
        restorer = PurePythonRestorer(repo, password=PASSWORD)
        restorer._ensure_loaded()

        test_file = tmp_path / "testfile.txt"
        test_file.write_bytes(b"data")

        monkeypatch.setattr(os, "setxattr",
                            lambda *a, **kw: (_ for _ in ()).throw(OSError("xattr denied")),
                            raising=False)

        node = {
            "extended_attributes": [
                {"name": "user.test", "value": base64.b64encode(b"val").decode()},
            ],
        }
        restorer._apply_metadata(node, test_file)
        captured = capsys.readouterr()
        assert "Could not set xattr" in captured.err


# ── _parse_timestamp Fallback Tests ─────────────────────────────

class TestParseTimestampFallback:
    """Cover the _parse_timestamp strptime fallback path."""

    def test_fallback_parse_nonstandard_format(self):
        # datetime.fromisoformat REJECTS non-zero-padded month/day even on
        # 3.11+ (verified: "2026-1-5T..." -> ValueError); the strptime
        # fallback accepts it.  The branch is live, not dead code.
        from lcsas.restore.restic_fallback import _parse_timestamp
        ts = _parse_timestamp("2026-1-5T10:30:00Z")
        assert isinstance(ts, float)
        assert ts > 0


# ── RST-03: tolerant tier-3 traversal ────────────────────────────


def _build_multifile_repo(
    tmp_path: Path,
    *,
    files: dict[str, bytes],
    corrupt_blob: str | None = None,
    drop_from_index: str | None = None,
    chunked: dict[str, list[bytes]] | None = None,
) -> Path:
    """Build a synthetic repo with several single-blob top-level files.

    *files* maps relative name -> content (one data blob each).
    *chunked* maps relative name -> list of chunk contents (a multi-blob
    file); its keys must not also appear in *files*.

    Optional corruption hooks:
      * corrupt_blob: flip a byte in the named file's (first) data blob
        inside the pack so its MAC fails -> IntegrityError on read.
      * drop_from_index: omit the named file's (first) data blob from
        the index -> KeyError on read.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    mk = MasterKey(encrypt=MASTER_ENCRYPT, mac_k=MASTER_MAC_K, mac_r=MASTER_MAC_R)
    _make_key_file(mk, PASSWORD, repo)

    chunked = chunked or {}

    # Assemble (name -> ordered list of (content, blob_id)).
    file_blobs: dict[str, list[tuple[bytes, str]]] = {}
    for name, content in files.items():
        file_blobs[name] = [(content, hashlib.sha256(content).hexdigest())]
    for name, chunks in chunked.items():
        file_blobs[name] = [
            (c, hashlib.sha256(c).hexdigest()) for c in chunks
        ]

    nodes = []
    for name, blobs in file_blobs.items():
        nodes.append({
            "name": name,
            "type": "file",
            "mode": 0o644,
            "mtime": "2026-01-15T10:00:00.000000000Z",
            "atime": "2026-01-15T10:00:00.000000000Z",
            "ctime": "2026-01-15T10:00:00.000000000Z",
            "uid": 1000, "gid": 1000,
            "size": sum(len(c) for c, _ in blobs),
            "content": [bid for _, bid in blobs],
        })
    root_tree = json.dumps({"nodes": nodes}).encode()
    root_tree_id = hashlib.sha256(root_tree).hexdigest()

    # Build the pack: all data blobs, then the tree blob.
    blobs_info: list[dict] = []
    pack_data = bytearray()
    # offset of the first byte of each named file's first data blob,
    # so we can corrupt it precisely.
    first_blob_span: dict[str, tuple[int, int]] = {}

    for name, blobs in file_blobs.items():
        for idx, (content, blob_id) in enumerate(blobs):
            enc = _encrypt_with_master(content)
            offset = len(pack_data)
            if idx == 0:
                first_blob_span[name] = (offset, len(enc))
            if drop_from_index != name or idx != 0:
                blobs_info.append({
                    "id": blob_id, "type": "data",
                    "offset": offset, "length": len(enc),
                })
            pack_data.extend(enc)

    enc_tree = _encrypt_with_master(root_tree)
    blobs_info.append({
        "id": root_tree_id, "type": "tree",
        "offset": len(pack_data), "length": len(enc_tree),
    })
    pack_data.extend(enc_tree)

    if corrupt_blob is not None:
        off, _ln = first_blob_span[corrupt_blob]
        # Flip a byte well inside the ciphertext body (past the 16-byte IV)
        # so the Poly1305 MAC check fails -> IntegrityError.
        pos = off + 20
        pack_data[pos] ^= 0xFF

    pack_id = hashlib.sha256(bytes(pack_data)).hexdigest()
    data_dir = repo / "data" / pack_id[:2]
    data_dir.mkdir(parents=True)
    (data_dir / pack_id).write_bytes(bytes(pack_data))

    index_doc = json.dumps({
        "packs": [{"id": pack_id, "blobs": blobs_info}],
    }).encode()
    index_dir = repo / "index"
    index_dir.mkdir()
    index_id = hashlib.sha256(index_doc).hexdigest()
    (index_dir / index_id).write_bytes(_encrypt_with_master(index_doc))

    snapshot_doc = json.dumps({
        "time": "2026-01-15T10:30:00.000000000Z",
        "tree": root_tree_id,
        "paths": ["/home/test"],
        "hostname": "testhost",
        "username": "test",
    }).encode()
    snap_dir = repo / "snapshots"
    snap_dir.mkdir()
    snap_id = hashlib.sha256(snapshot_doc).hexdigest()
    (snap_dir / snap_id).write_bytes(_encrypt_with_master(snapshot_doc))

    config_doc = json.dumps({
        "version": 2, "id": "rst03-test", "chunker_polynomial": "3DA3358B4DC173",
    }).encode()
    (repo / "config").write_bytes(_encrypt_with_master(config_doc))
    return repo


class TestRestoreAborts:
    """#658: q / end of input at the disc prompt and a full disk stop the
    WHOLE restore at once; a damaged file still fails only itself."""

    FILES = {
        "a.txt": b"alpha content\n",
        "b.txt": b"bravo content\n",
        "c.txt": b"charlie content\n",
    }

    def _restorer(
        self, tmp_path: Path, prompt_in: str = "", **kw,
    ) -> PurePythonRestorer:
        """*prompt_in*: what the reader types at the disc prompt."""
        repo = _build_multifile_repo(tmp_path, files=self.FILES, **kw)
        return PurePythonRestorer(
            repo, password=PASSWORD, interactive=True,
            prompt_in=io.StringIO(prompt_in).readline,
        )

    @staticmethod
    def _on_a_missing_disc(r: PurePythonRestorer, blob_ids: set[str]) -> None:
        """The index puts these blobs in a pack on a disc that is never
        inserted, so reading one asks for that disc."""
        r._ensure_loaded()
        assert r._blob_index is not None
        for blob_id in blob_ids:
            r._blob_index[blob_id] = dataclasses.replace(
                r._blob_index[blob_id], pack_id="ff" * 32,
            )

    def _data_packs_missing(self, r: PurePythonRestorer) -> None:
        """Every data blob asks for a disc that is never inserted."""
        data_ids = {hashlib.sha256(c).hexdigest() for c in self.FILES.values()}
        self._on_a_missing_disc(r, data_ids)

    @pytest.mark.parametrize(("stdin", "said"), [
        # #1008: q says nothing of its own ("aborted by user" is gone);
        # the CLI says the restore stopped.
        ("q\n", None),
        ("", "input ended"),
    ])
    def test_stop_at_prompt_ends_restore_at_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
        stdin: str, said: str | None,
    ):
        r = self._restorer(tmp_path, prompt_in=stdin)
        self._data_packs_missing(r)
        target = tmp_path / "out"
        with pytest.raises(RestoreAbortedError) as ei:
            r.restore(target=target)
        assert ei.value.exit_code == EXIT_READER_QUIT
        err = capsys.readouterr().err
        # One prompt, one stop: not a prompt per remaining file.
        assert err.count("is required for the next file") == 1
        if said:
            assert err.count(said) == 1
        assert "aborted by user" not in err
        assert "pack not found" not in err and "FAILED" not in err
        assert str(ei.value) == ("Stopped at the disc prompt.  Files "
                                 "restored so far are kept.")
        assert r.failures == 0
        assert sorted(p.name for p in target.iterdir()) == []

    def test_disk_full_while_writing_ends_restore(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import errno

        import lcsas.restore.restic_fallback as fb

        r = self._restorer(tmp_path)
        calls = []

        def _full(src, dst):
            calls.append(dst)
            raise OSError(errno.ENOSPC, "No space left on device", str(src))

        monkeypatch.setattr(fb.os, "replace", _full)
        target = tmp_path / "out"
        with pytest.raises(RestoreAbortedError) as ei:
            r.restore(target=target)
        assert len(calls) == 1, "must stop at the first full write"
        assert ei.value.exit_code == 74  # EX_IOERR, as tier 1
        msg = str(ei.value)
        assert f"filesystem that holds {target} is full" in msg
        assert "No space left on device" in msg
        # The partial file is removed (frees its space) and nothing else
        # was attempted or recorded as a per-file failure.
        assert list(target.iterdir()) == []
        assert r.failures == 0

    def test_disk_full_outside_the_file_write_ends_restore(
        self, tmp_path: Path
    ):
        # ENOSPC raised by the per-node path (mkdir, symlink, the file's
        # parent dir) reaches the _restore_tree handler: also an abort.
        import errno

        r = self._restorer(tmp_path)
        calls = []

        def _full(node, path):
            calls.append(path)
            raise OSError(errno.EDQUOT, "Disk quota exceeded")

        r._restore_file = _full  # type: ignore[method-assign]
        with pytest.raises(RestoreAbortedError) as ei:
            r.restore(target=tmp_path / "out")
        assert len(calls) == 1
        assert ei.value.exit_code == 74  # EX_IOERR, as tier 1
        assert "Disk quota exceeded" in str(ei.value)

    def test_other_write_error_fails_only_that_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import errno

        import lcsas.restore.restic_fallback as fb

        r = self._restorer(tmp_path)
        real_replace = os.replace

        def _eio_on_b(src, dst):
            if str(dst).endswith("b.txt"):
                raise OSError(errno.EIO, "Input/output error")
            real_replace(src, dst)

        monkeypatch.setattr(fb.os, "replace", _eio_on_b)
        target = tmp_path / "out"
        r.restore(target=target)  # no abort
        assert r.failures == 1
        assert (target / "a.txt").read_bytes() == self.FILES["a.txt"]
        assert (target / "c.txt").read_bytes() == self.FILES["c.txt"]

    def test_damaged_file_fails_only_that_file(self, tmp_path: Path):
        r = self._restorer(tmp_path, corrupt_blob="b.txt")
        target = tmp_path / "out"
        r.restore(target=target)  # no abort
        assert r.failures == 1
        assert not (target / "b.txt").exists()
        assert (target / "a.txt").read_bytes() == self.FILES["a.txt"]
        assert (target / "c.txt").read_bytes() == self.FILES["c.txt"]

    def test_failures_before_a_stop_are_still_listed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # a.txt is damaged (recorded), then q at the prompt for b.txt:
        # RESTORE_FAILURES.txt still names a.txt.
        r = self._restorer(tmp_path, prompt_in="q\n", corrupt_blob="a.txt")
        b_id = hashlib.sha256(self.FILES["b.txt"]).hexdigest()
        self._on_a_missing_disc(r, {b_id})
        target = tmp_path / "out"
        with pytest.raises(RestoreAbortedError):
            r.restore(target=target)
        assert "a.txt" in (target / "RESTORE_FAILURES.txt").read_text()


class TestTolerantTraversal:
    """RST-03: one bad blob must not abort the whole tier-3 restore."""

    @pytest.fixture
    def password_file(self, tmp_path):
        pf = tmp_path / "password.txt"
        pf.write_bytes(PASSWORD + b"\n")
        return pf

    def test_restore_continues_past_corrupt_blob(self, tmp_path, password_file):
        files = {
            "a.txt": b"alpha content\n",
            "b.txt": b"bravo content\n",
            "c.txt": b"charlie content\n",
        }
        repo = _build_multifile_repo(tmp_path, files=files, corrupt_blob="b.txt")
        target = tmp_path / "out"
        r = PurePythonRestorer(repo, password_file=password_file)
        r.restore(target=target)

        # The other two files restored byte-identical.
        assert (target / "a.txt").read_bytes() == files["a.txt"]
        assert (target / "c.txt").read_bytes() == files["c.txt"]
        # The bad file is absent (no truncated file at the final path).
        assert not (target / "b.txt").exists()
        # Exactly one recorded failure.
        assert r.failures == 1
        manifest = (target / "RESTORE_FAILURES.txt").read_text()
        assert "b.txt" in manifest
        # #909: the reason tier 1 gives too, with the pack's id.
        assert re.search(r"b\.txt\tpack damaged: [0-9a-f]{64}\t", manifest)

    def test_restore_continues_past_missing_index_blob(
        self, tmp_path, password_file
    ):
        files = {
            "a.txt": b"alpha\n",
            "b.txt": b"bravo\n",
            "c.txt": b"charlie\n",
        }
        repo = _build_multifile_repo(
            tmp_path, files=files, drop_from_index="b.txt"
        )
        target = tmp_path / "out"
        r = PurePythonRestorer(repo, password_file=password_file)
        r.restore(target=target)

        assert (target / "a.txt").read_bytes() == files["a.txt"]
        assert (target / "c.txt").read_bytes() == files["c.txt"]
        assert not (target / "b.txt").exists()
        assert r.failures == 1
        manifest = (target / "RESTORE_FAILURES.txt").read_text()
        assert "b.txt" in manifest
        # #909: the reason tier 1 gives too, with the blob's id.
        assert re.search(r"b\.txt\tblob not in index: [0-9a-f]{64}\t",
                         manifest)

    @pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0,
                        reason="needs a non-root POSIX user (DAC)")
    def test_pack_found_but_unreadable_is_listed_as_unreadable(
        self, tmp_path, password_file, capsys
    ):
        # #909: a copy of the pack is there but cannot be read (mode
        # 000).  The search sets it aside and ends "not found", but the
        # row says "pack unreadable", as tier 1's does; the on-screen
        # message is still "Pack file not found".
        files = {"a.txt": b"alpha\n"}
        repo = _build_multifile_repo(tmp_path, files=files)
        packs = [p for p in (repo / "data").rglob("*") if p.is_file()]
        assert packs
        for p in packs:
            p.chmod(0)
        target = tmp_path / "out"
        try:
            r = PurePythonRestorer(repo, password_file=password_file,
                                   interactive=False)
            r.restore(target=target)
        finally:
            for p in packs:
                p.chmod(0o600)
        manifest = (target / "RESTORE_FAILURES.txt").read_text()
        assert re.search(r"\tpack unreadable: [0-9a-f]{64}\t", manifest), (
            manifest)
        assert "pack not found" not in manifest
        assert "Pack file not found" in capsys.readouterr().err

    def test_partial_file_not_left_behind(self, tmp_path, password_file):
        # A 2-chunk file whose SECOND chunk is corrupt: the first chunk
        # is written to the partial file (#1058), the second read
        # fails, and nothing must remain at the final path or as litter.
        good = {"a.txt": b"alpha\n"}
        chunked = {"big.txt": [b"first-chunk-data!!", b"second-chunk-data"]}
        # Corrupt the second chunk of big.txt by targeting its blob.
        # _build_multifile_repo only exposes first-blob corruption, so
        # corrupt the second chunk manually below.
        repo = _build_multifile_repo(
            tmp_path, files=good, chunked=chunked
        )
        # Locate and corrupt big.txt's second data blob in the pack.
        second_chunk = chunked["big.txt"][1]
        second_id = hashlib.sha256(second_chunk).hexdigest()
        _corrupt_blob_in_pack(repo, second_id)

        target = tmp_path / "out"
        r = PurePythonRestorer(repo, password_file=password_file)
        r.restore(target=target)

        assert (target / "a.txt").read_bytes() == good["a.txt"]
        # No final file and no partial litter for the failed chunked file.
        assert not (target / "big.txt").exists()
        assert not (target / ".lcsas-ffa9d0dd71bf7bd7.partial").exists()
        assert sorted(p.name for p in target.iterdir()) == [
            "RESTORE_FAILURES.txt", "a.txt"]
        assert r.failures == 1

    def test_strict_mode_still_raises(self, tmp_path, password_file):
        files = {"a.txt": b"alpha\n", "b.txt": b"bravo\n"}
        repo = _build_multifile_repo(tmp_path, files=files, corrupt_blob="b.txt")
        target = tmp_path / "out"
        r = PurePythonRestorer(repo, password_file=password_file, strict=True)
        with pytest.raises(IntegrityError):
            r.restore(target=target)

    def test_clean_restore_writes_no_manifest(self, tmp_path, password_file):
        files = {"a.txt": b"alpha\n", "b.txt": b"bravo\n"}
        repo = _build_multifile_repo(tmp_path, files=files)
        target = tmp_path / "out"
        r = PurePythonRestorer(repo, password_file=password_file)
        r.restore(target=target)
        assert r.failures == 0
        assert not (target / "RESTORE_FAILURES.txt").exists()


def _corrupt_blob_in_pack(repo: Path, blob_id: str) -> None:
    """Flip a ciphertext byte of *blob_id* in the repo's single pack.

    Reads the (encrypted) index to find the blob's offset/length, then
    XORs a byte inside the ciphertext body so the MAC check fails.
    """
    # The repo has exactly one index file and one pack.
    index_dir = repo / "index"
    index_file = next(index_dir.iterdir())
    enc_index = index_file.read_bytes()
    index_json = json.loads(_decrypt_test(enc_index))
    pack = index_json["packs"][0]
    loc = next(b for b in pack["blobs"] if b["id"] == blob_id)
    pack_id = pack["id"]
    pack_path = repo / "data" / pack_id[:2] / pack_id
    data = bytearray(pack_path.read_bytes())
    pos = loc["offset"] + 20  # inside ciphertext, past the 16-byte IV
    data[pos] ^= 0xFF
    pack_path.write_bytes(bytes(data))


def _decrypt_test(encrypted: bytes) -> bytes:
    """Decrypt with the fixed test master key (mirror of restorer)."""
    return _decrypt_authenticated(
        MASTER_ENCRYPT, MASTER_MAC_K, MASTER_MAC_R, encrypted
    )


# ── RST-04: import-time no-zstandard wiring (lines 101-120) ───────
#
# The ``except ImportError`` block in restic_fallback wires the vendored
# pure-Python zstd decoder and defines the one-time-warning ``_decompress_zstd``.
# It runs ONLY at import time, and ONLY when ``import zstandard`` fails. This
# test host HAS native zstandard, so the block is never reached by the rest of
# the suite. The heir's bare machine WON'T have zstandard — this is the path that
# actually runs for them, so it must be proven correct.
#
# We can't simply ``del sys.modules['zstandard']`` and re-import: native
# zstandard is already loaded, and import machinery may re-find it. Instead we
# spawn a fresh ``python3`` whose ``sys.meta_path`` rejects ``zstandard`` BEFORE
# restic_fallback is imported, forcing the ImportError branch. The zstd frame is
# produced HERE with native zstandard and handed to the child, which decompresses
# it through the pure path and must return byte-identical plaintext. A subprocess
# keeps the block-zstandard hack from polluting the rest of the suite.

_NO_ZSTANDARD_CHILD = r'''
import sys
import importlib.abc


class _BlockZstandard(importlib.abc.MetaPathFinder):
    """Make ``import zstandard`` raise ImportError, as on a bare host."""

    def find_spec(self, name, path, target=None):
        if name == "zstandard" or name.startswith("zstandard."):
            raise ImportError("zstandard blocked for tier-3 fallback test")
        return None


sys.meta_path.insert(0, _BlockZstandard())

# Confirm the block really bites before importing the module under test.
try:
    import zstandard  # noqa: F401
    print("FAIL: zstandard import unexpectedly succeeded", file=sys.stderr)
    sys.exit(2)
except ImportError:
    pass

import io
import contextlib

# Capture stderr across import + first decompress to assert the one-time
# "slow built-in zstd decoder" warning fires exactly once.
err = io.StringIO()
with contextlib.redirect_stderr(err):
    from lcsas.restore import restic_fallback as fb

    # The ImportError branch must have run at import time.
    assert fb._HAS_ZSTD is False, "expected _HAS_ZSTD False without zstandard"
    assert fb._warned_pure_zstd is False, "warning must not fire before first use"

    compressed = sys.stdin.buffer.read()
    with open(sys.argv[1], "rb") as fh:
        expected = fh.read()

    out1 = fb._decompress_zstd(compressed, max_output_size=len(expected) * 4)
    out2 = fb._decompress_zstd(compressed, max_output_size=len(expected) * 4)

assert out1 == expected, "pure-path decompression not byte-identical"
assert out2 == expected, "second pure-path decompression not byte-identical"
assert fb._warned_pure_zstd is True, "warning flag must flip True after first use"

warnings = err.getvalue().count("slow built-in zstd decoder")
assert warnings == 1, f"expected one-time warning, saw {warnings}"

print("OK")
'''


class TestNoZstandardImportWiring:
    """RST-04: prove the ``except ImportError`` wiring (lines 101-120).

    Runs in a subprocess so blocking ``zstandard`` cannot pollute the rest of
    the suite, which relies on native zstandard being importable.
    """

    def test_pure_path_decompresses_without_zstandard(self, tmp_path):
        import subprocess
        import sys

        zstd = pytest.importorskip("zstandard")  # only to PRODUCE a frame

        original = b"heir's bare-machine restore payload 0123456789 " * 500
        compressed = zstd.ZstdCompressor(level=9).compress(original)

        expected_file = tmp_path / "expected.bin"
        expected_file.write_bytes(original)

        result = subprocess.run(
            [sys.executable, "-c", _NO_ZSTANDARD_CHILD, str(expected_file)],
            input=compressed,
            capture_output=True,
            timeout=120,
        )
        assert result.returncode == 0, (
            "child failed:\n"
            f"stdout={result.stdout!r}\n"
            f"stderr={result.stderr.decode(errors='replace')}"
        )
        assert result.stdout.strip() == b"OK"

    def test_pure_path_in_process_reload(self, tmp_path, capsys):
        """In-process variant: reload restic_fallback with ``zstandard`` blocked.

        The subprocess test above is the polution-proof correctness proof; this
        one additionally exercises lines 101-120 within THIS interpreter so the
        coverage tool records them. State (``sys.modules``, ``sys.meta_path``) is
        fully restored in a finally block and the module re-imported clean, so
        every later test still sees native zstandard.
        """
        import importlib
        import importlib.abc
        import sys

        zstd = pytest.importorskip("zstandard")  # only to PRODUCE a frame
        original = b"in-process bare-host payload " * 400
        compressed = zstd.ZstdCompressor(level=9).compress(original)

        class _BlockZstandard(importlib.abc.MetaPathFinder):
            def find_spec(self, name, path, target=None):  # type: ignore[no-untyped-def]
                if name == "zstandard" or name.startswith("zstandard."):
                    raise ImportError("zstandard blocked for tier-3 test")
                return None

        from lcsas.restore import restic_fallback as fb

        # Snapshot the original module namespace BEFORE any reload.  A
        # plain importlib.reload re-binds the module's class objects
        # (IntegrityError, _NodeFailed, PurePythonRestorer, …) in place,
        # so reloading again in the finally would leak NEW class identities
        # to every later test in the session — any test that raises one of
        # these and relies on the module's own ``except`` catching it would
        # then break on identity mismatch.  Restoring this snapshot keeps
        # the live module's classes identical to the ones imported at the
        # top of this file.
        orig_dict = dict(fb.__dict__)

        saved_zstd_mods = {
            name: mod
            for name, mod in sys.modules.items()
            if name == "zstandard" or name.startswith("zstandard.")
        }
        finder = _BlockZstandard()
        try:
            for name in saved_zstd_mods:
                del sys.modules[name]
            sys.meta_path.insert(0, finder)

            reloaded = importlib.reload(fb)
            assert reloaded._HAS_ZSTD is False
            assert reloaded._warned_pure_zstd is False

            out = reloaded._decompress_zstd(
                compressed, max_output_size=len(original) * 4
            )
            assert out == original
            assert reloaded._warned_pure_zstd is True
            # Warning is emitted once; a second call must not re-warn.
            capsys.readouterr()
            reloaded._decompress_zstd(compressed, max_output_size=len(original) * 4)
            assert "slow built-in zstd decoder" not in capsys.readouterr().err
        finally:
            sys.meta_path.remove(finder)
            for name in list(sys.modules):
                if name == "zstandard" or name.startswith("zstandard."):
                    del sys.modules[name]
            sys.modules.update(saved_zstd_mods)
            # Restore the ORIGINAL module namespace (native zstandard, and
            # the original class identities) rather than reloading again —
            # see the orig_dict snapshot note above.
            fb.__dict__.clear()
            fb.__dict__.update(orig_dict)

        # Sanity: the live module is back on the native fast path.
        from lcsas.restore import restic_fallback as fb_after
        assert fb_after._HAS_ZSTD is True


# ── Tier-3 helper branch coverage (cycle 18) ─────────────────────────
#
# Exercise the tolerant/interactive/error-recovery branches of
# PurePythonRestorer directly with monkeypatched I/O — the paths the
# end-to-end happy-path repo tests never reach.


def _bare_restorer(tmp_path: Path, **kw) -> PurePythonRestorer:
    """A restorer constructed for white-box helper tests (no real repo
    load — private methods are driven directly)."""
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    return PurePythonRestorer(repo_path=repo, password=PASSWORD, **kw)


class TestFailureManifestWriteError:
    def test_oserror_writing_manifest_is_swallowed(
        self, tmp_path: Path, capsys
    ):
        # target is a regular FILE, so target/RESTORE_FAILURES.txt can't
        # be created -> OSError caught + logged, never propagated
        # (restic_fallback.py:564-567).
        r = _bare_restorer(tmp_path)
        r._failures = [("some/file", "blobid", "corrupt blob")]
        r._rows = list(r._failures)  # #783: the manifest lists _rows
        not_a_dir = tmp_path / "afile"
        not_a_dir.write_text("x")
        r._write_failure_manifest(not_a_dir)  # must not raise
        assert "Could not write" in capsys.readouterr().err


class TestTolerantRestoreFailureRecording:
    def test_restore_tree_records_unreadable_tree_blob(self, tmp_path: Path):
        # Tolerant mode: a tree blob that won't read records ONE subtree
        # failure and returns (restic_fallback.py:1111-1112).
        r = _bare_restorer(tmp_path, strict=False)

        def _boom(_blob_id):
            raise IntegrityError("corrupt tree blob")

        r._read_blob = _boom
        r._restore_tree("treedeadbeef", tmp_path / "out")  # must not raise
        assert len(r._failures) == 1

    def test_restore_tree_strict_reraises_tree_blob_error(self, tmp_path: Path):
        r = _bare_restorer(tmp_path, strict=True)

        def _boom(_blob_id):
            raise IntegrityError("corrupt tree blob")

        r._read_blob = _boom
        with pytest.raises(IntegrityError):
            r._restore_tree("treedeadbeef", tmp_path / "out")

    def test_restore_file_records_metadata_failure(self, tmp_path: Path):
        # Blob reads fine but _apply_metadata raises -> the outside-the-
        # per-blob-guard branch records the failure, cleans the partial,
        # and raises _NodeFailed (restic_fallback.py:1264-1271).
        r = _bare_restorer(tmp_path, strict=False)
        r._read_blob = lambda _bid: b"file-bytes"

        def _meta_boom(_node, _path):
            raise OSError("chmod failed")

        r._apply_metadata = _meta_boom
        out = tmp_path / "out" / "file.bin"
        with pytest.raises(_NodeFailed):
            r._restore_file({"content": ["blob1"]}, out)
        assert len(r._failures) == 1
        # Partial scratch file cleaned up; final path never created.
        assert not out.exists()
        assert not out.with_name(_partial_name(out.name)).exists()
        assert list(out.parent.iterdir()) == []


# #952: the backup's date as the heir reads it.  The same cases as
# recovery/tests/test_repo.c's for tier 1's lcsas_snapshot_date_text.
@pytest.mark.parametrize(("when", "want"), [
    ("2026-11-21T14:02:33.123456789+01:00", "2026-11-21 14:02"),
    ("2026-01-02T03:04:05Z", "2026-01-02 03:04"),
    ("2026-01-02 03:04:05-05:00", "2026-01-02 03:04"),
    ("2026-01-02T03:04", "2026-01-02 03:04"),
    ("2026-01-02", "2026-01-02"),
    ("2026-01-02T3:04:05Z", "2026-01-02T3:04:05Z"),
    ("yesterday", "yesterday"),
    ("", "(no date recorded)"),
])
def test_backup_date(when: str, want: str) -> None:
    from lcsas.restore.restic_fallback import backup_date

    assert backup_date(when) == want


# #1058: the partial file's name, the same as tier 1's (test_tree.c,
# test_1058_partial_name, pins the same vectors).
@pytest.mark.parametrize(("name", "want"), [
    ("b", ".lcsas-3e23e8160039594a.partial"),
    (os.fsdecode(b"caf\xe9"), ".lcsas-dafd66c0b98965e6.partial"),
])
def test_partial_name_is_tier1s(name: str, want: str) -> None:
    assert _partial_name(name) == want
    assert len(want) == 31


def test_a_name_of_255_bytes_is_restored(tmp_path: Path) -> None:
    """#1058: "<name>.lcsas-partial" passed NAME_MAX for a name of 242
    bytes or more, so the file could never be restored."""
    from tests.unit.tier3_repo_builder import build_repo

    long_name = "a" * 251 + ".txt"
    repo = build_repo(tmp_path, {long_name: b"hello", "short.txt": b"ok"})
    target = tmp_path / "out"
    r = PurePythonRestorer(repo, password=PASSWORD)
    r.restore(target=target)
    assert r.failures == 0
    assert (target / long_name).read_bytes() == b"hello"
    assert (target / "short.txt").read_bytes() == b"ok"



# #1059: the reasons tier 1 gives (test_tree.c, test_1059_reasons).
@pytest.mark.parametrize(("err", "writing", "want"), [
    (errno.ENAMETOOLONG, False,
     "the name is too long for the target file system"),
    (errno.EFBIG, True, "the file is too big for the target file system"),
    (errno.EINVAL, True, "the file is too big for the target file system"),
    (errno.EINVAL, False, "the target file system cannot hold this name"),
    (errno.EILSEQ, False, "the target file system cannot hold this name"),
    (errno.ENOSPC, True, None),
    (errno.EIO, False, None),
    (None, False, None),
])
def test_target_error_reason_is_tier1s(
        err: int | None, writing: bool, want: str | None) -> None:
    assert _target_error_reason(err, writing=writing) == want


@pytest.mark.parametrize("err", [errno.EINVAL, errno.EILSEQ])
def test_a_name_the_target_cannot_hold_is_listed(
        err: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#1059: FAT32 refuses ':' with EINVAL, a name in another encoding
    with EILSEQ.  The file is listed with a plain reason (not
    "OSError: ..."), and the restore goes on."""
    from tests.unit.tier3_repo_builder import build_repo

    repo = build_repo(tmp_path, {"a:b.txt": b"x", "z.txt": b"z"})
    target = tmp_path / "out"
    real_replace = os.replace

    def replace(src: object, dst: object) -> None:
        if str(dst).endswith("a:b.txt"):
            raise OSError(err, os.strerror(err), str(dst))
        real_replace(src, dst)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "replace", replace)
    r = PurePythonRestorer(repo, password=PASSWORD)
    r.restore(target=target)
    assert r.failures == 1
    rows = (target / "RESTORE_FAILURES.txt").read_text().splitlines()
    assert (f"{target}/a:b.txt\t"
            "the target file system cannot hold this name\t") in rows
    assert not (target / "a:b.txt").exists()
    assert not any(p.name.endswith(".partial") for p in target.iterdir())
    assert (target / "z.txt").read_bytes() == b"z"


# ── #1068: names that differ only in upper/lower case ──────────────

_CLASH = ("same name as another item in this folder apart from "
          "upper/lower case or trailing dots and spaces; this "
          "computer treats them as one")


def test_ascii_lower_folds_a_to_z_only() -> None:
    """Tier 1 folds bytes A-Z; str.casefold would also fold "\u00c9"
    and "\u00df", so the readers would disagree."""
    assert _ascii_lower("ReadMe.TXT") == "readme.txt"
    assert _ascii_lower("\u00c9T\u00c9") == "\u00c9t\u00c9"
    assert _ascii_lower("STRASSE\u00df") == "strasse\u00df"


def _ignore_case_target(target: Path, *more: str) -> None:
    """A folder that treats README and *more* as one name, as Windows
    and macOS do: hard links to one finished README (empty, with the
    builder's mtime, so a resume keeps it)."""
    target.mkdir()
    readme = target / "README"
    readme.write_bytes(b"")
    t = 1768471200  # 2026-01-15T10:00:00Z, tier3_repo_builder's mtime
    os.utime(readme, (t, t))
    for name in more:
        os.link(readme, target / name)


def test_a_case_clash_is_listed(tmp_path: Path) -> None:
    """#1068: README then readme on a file system that ignores case: the
    second was written over the first (or kept as "already restored")
    with no row and exit 0.  Now it is listed, README is untouched, and
    a folder Readme is listed as a folder."""
    from tests.unit.tier3_repo_builder import build_repo

    repo = build_repo(tmp_path, {"README": b"", "Readme": {"in": b"x"},
                                 "readme": b"other", "z.txt": b"z"})
    target = tmp_path / "out"
    _ignore_case_target(target, "readme", "Readme")
    r = PurePythonRestorer(repo, password=PASSWORD)
    r.restore(target=target)
    assert r.failures == 2
    rows = (target / "RESTORE_FAILURES.txt").read_text().splitlines()
    assert f"{target}/Readme/\t{_CLASH}\t" in rows
    assert f"{target}/readme\t{_CLASH}\t" in rows
    assert (target / "README").stat().st_nlink == 3
    assert (target / "README").read_bytes() == b""
    assert (target / "z.txt").read_bytes() == b"z"


def test_names_kept_apart_both_restore(tmp_path: Path) -> None:
    """#1068: where the file system keeps README and readme apart (here,
    and on a resume here), both are restored and nothing is listed."""
    from tests.unit.tier3_repo_builder import build_repo

    repo = build_repo(tmp_path, {"README": b"A", "readme": b"b"})
    target = tmp_path / "out"
    for _ in range(2):
        r = PurePythonRestorer(repo, password=PASSWORD)
        r.restore(target=target)
        assert r.failures == 0
        assert (target / "README").read_bytes() == b"A"
        assert (target / "readme").read_bytes() == b"b"


def test_a_trailing_dot_or_space_clash_is_listed(tmp_path: Path) -> None:
    """#1129: FAT32 and exFAT drop a trailing dot or space, so "dot."
    opened "dot" and its bytes replaced dot's, with no row.  Hard links
    stand in for that file system, as for #1068."""
    from tests.unit.tier3_repo_builder import build_repo

    repo = build_repo(tmp_path, {"README": b"", "README ": {"in": b"x"},
                                 "README.": b"other", "readme .": b"o",
                                 "z.txt": b"z"})
    target = tmp_path / "out"
    _ignore_case_target(target, "README ", "README.", "readme .")
    r = PurePythonRestorer(repo, password=PASSWORD)
    r.restore(target=target)
    assert r.failures == 3
    rows = (target / "RESTORE_FAILURES.txt").read_text().splitlines()
    for name in ("README /", "README.", "readme ."):
        assert f"{target}/{name}\t{_CLASH}\t" in rows
    assert (target / "README").stat().st_nlink == 4
    assert (target / "README").read_bytes() == b""
    assert (target / "z.txt").read_bytes() == b"z"


def test_trailing_dots_kept_apart_all_restore(tmp_path: Path) -> None:
    """#1129: where the file system keeps "dot", "dot." and "dot "
    apart (here, and on a resume here), all are restored."""
    from tests.unit.tier3_repo_builder import build_repo

    tree = {"dot": b"A", "dot.": b"b", "dot ": b"c", "...": b"d", ". .": b"e"}
    repo = build_repo(tmp_path, tree)
    target = tmp_path / "out"
    for _ in range(2):
        r = PurePythonRestorer(repo, password=PASSWORD)
        r.restore(target=target)
        assert r.failures == 0
        for name, data in tree.items():
            assert (target / name).read_bytes() == data


def test_clear_read_only(tmp_path: Path) -> None:
    """#1068: on Windows a read-only file is made writable before a new
    copy replaces it (os.replace fails on it there)."""
    f = tmp_path / "f"
    f.write_bytes(b"x")
    f.chmod(0o444)
    _clear_read_only(f)
    assert f.stat().st_mode & stat.S_IWRITE
    _clear_read_only(tmp_path / "missing")  # nothing there: no error
