"""Test python_reader.py as a subprocess.

Proves that the auto-generated standalone restorer script can be
invoked as a subprocess using only Python 3 stdlib and correctly
restore data from a synthetic restic repository.

This catches packaging/concatenation regressions — the script must
parse correctly as Python, locate all functions it needs, and
produce correct output without any LCSAS package imports.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from lcsas.restore import restic_fallback
from lcsas.restore._aes_fast import AesCtrBackend, FastAesCtr, select_aes_ctr_backend
from lcsas.restore._aes_pure import (
    aes_ctr,
    aes_encrypt_block,
    key_schedule,
)
from lcsas.restore.restic_fallback import (
    MasterKey,
    _poly1305_mac,
)
from lcsas.restore.standalone_builder import build_standalone

# ── Test helpers (same synthetic repo builder as test_chaos.py) ──

PASSWORD = b"standalone-subprocess-test-pw"
MASTER_ENCRYPT = bytes(range(32))
MASTER_MAC_K = bytes(range(16, 32))
MASTER_MAC_R = bytes([
    0x85, 0xd6, 0xbe, 0x78, 0x57, 0x55, 0x6d, 0x33,
    0x7f, 0x44, 0x52, 0xfe, 0x42, 0xd5, 0x06, 0xa8,
])


def _encrypt_data(
    encrypt_key: bytes,
    mac_k: bytes,
    mac_r: bytes,
    plaintext: bytes,
) -> bytes:
    iv = os.urandom(16)
    ciphertext = aes_ctr(encrypt_key, iv, plaintext)
    mac_rk = key_schedule(mac_k)
    s = aes_encrypt_block(iv, mac_rk)
    tag = _poly1305_mac(mac_r, s, ciphertext)
    return iv + ciphertext + tag


def _encrypt_with_master(plaintext: bytes) -> bytes:
    return _encrypt_data(MASTER_ENCRYPT, MASTER_MAC_K, MASTER_MAC_R, plaintext)


def _build_repo_and_script(
    tmp_path: Path,
    *,
    corrupt_first_blob: bool = False,
    file_content: bytes = b"Standalone subprocess test data!\n",
    extra_nodes: list[dict] | None = None,
) -> tuple[Path, Path, Path]:
    """Build a synthetic repo + the python_reader.py script.

    Returns (repo_dir, password_file, script_path).

    If *corrupt_first_blob*, the file data blob's ciphertext is flipped
    in the pack so its MAC check fails on read (RST-03 skip path).

    *extra_nodes* are appended to the root tree's node list verbatim
    (e.g. an escaping-symlink node for the RST-06 guard test).
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    mk = MasterKey(encrypt=MASTER_ENCRYPT, mac_k=MASTER_MAC_K, mac_r=MASTER_MAC_R)

    # Key file
    n, r, p = 1024, 8, 1
    salt = os.urandom(64)
    derived = hashlib.scrypt(PASSWORD, salt=salt, n=n, r=r, p=p, dklen=64)
    master_json = json.dumps({
        "encrypt": base64.b64encode(mk.encrypt).decode(),
        "mac": {
            "k": base64.b64encode(mk.mac_k).decode(),
            "r": base64.b64encode(mk.mac_r).decode(),
        },
    }).encode()
    enc_master = _encrypt_data(derived[:32], derived[32:48], derived[48:64], master_json)
    key_doc = {
        "created": "2026-01-01T00:00:00Z",
        "username": "test", "hostname": "testhost",
        "kdf": "scrypt", "N": n, "r": r, "p": p,
        "salt": base64.b64encode(salt).decode(),
        "data": base64.b64encode(enc_master).decode(),
    }
    keys_dir = repo / "keys"
    keys_dir.mkdir()
    (keys_dir / "testkey01").write_text(json.dumps(key_doc))

    # Data blobs
    file_id = hashlib.sha256(file_content).hexdigest()

    root_nodes: list[dict] = [{
        "name": "standalone_test.txt",
        "type": "file",
        "mode": 0o644,
        "mtime": "2026-01-01T00:00:00.000000000Z",
        "atime": "2026-01-01T00:00:00.000000000Z",
        "ctime": "2026-01-01T00:00:00.000000000Z",
        "uid": 1000, "gid": 1000,
        "size": len(file_content),
        "content": [file_id],
    }]
    if extra_nodes:
        root_nodes.extend(extra_nodes)
    root_tree = json.dumps({"nodes": root_nodes}).encode()
    root_tree_id = hashlib.sha256(root_tree).hexdigest()

    # Pack
    blobs_info: list[dict] = []
    pack_data = bytearray()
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

    if corrupt_first_blob:
        # The file data blob is first in the pack; flip a byte inside its
        # ciphertext body (past the 16-byte IV) so the MAC check fails.
        pack_data[20] ^= 0xFF

    pack_id = hashlib.sha256(bytes(pack_data)).hexdigest()
    data_dir = repo / "data" / pack_id[:2]
    data_dir.mkdir(parents=True)
    (data_dir / pack_id).write_bytes(bytes(pack_data))

    # Index
    idx_doc = json.dumps({"packs": [{"id": pack_id, "blobs": blobs_info}]}).encode()
    idx_dir = repo / "index"
    idx_dir.mkdir()
    idx_id = hashlib.sha256(idx_doc).hexdigest()
    (idx_dir / idx_id).write_bytes(_encrypt_with_master(idx_doc))

    # Snapshot
    snap_doc = json.dumps({
        "time": "2026-01-01T01:00:00.000000000Z",
        "tree": root_tree_id,
        "paths": ["/test"],
        "hostname": "testhost",
        "username": "test",
    }).encode()
    snap_dir = repo / "snapshots"
    snap_dir.mkdir()
    snap_id = hashlib.sha256(snap_doc).hexdigest()
    (snap_dir / snap_id).write_bytes(_encrypt_with_master(snap_doc))

    # Config
    config_doc = json.dumps({"version": 2, "id": "standalone_test"}).encode()
    (repo / "config").write_bytes(_encrypt_with_master(config_doc))

    # Password file
    pw_file = tmp_path / "password.txt"
    pw_file.write_bytes(PASSWORD)

    # Generate python_reader.py
    script = tmp_path / "python_reader.py"
    script.write_text(build_standalone())
    os.chmod(str(script), 0o755)

    return repo, pw_file, script


# =====================================================================
# Tests
# =====================================================================


class TestStandaloneSubprocess:
    """Run python_reader.py as a subprocess against a synthetic repo."""

    def test_restore_via_subprocess(self, tmp_path):
        """The standalone script restores data correctly as a subprocess."""
        repo, pw_file, script = _build_repo_and_script(tmp_path)
        target = tmp_path / "output"
        target.mkdir()

        result = subprocess.run(
            [
                sys.executable, str(script),
                "--repo", str(repo),
                "--password-file", str(pw_file),
                "--restore-folder", str(target),
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 0, (
            f"Standalone restorer failed:\nstdout: {result.stdout}\n"
            f"stderr: {result.stderr}"
        )
        restored = target / "standalone_test.txt"
        contents = list(target.rglob('*'))
        assert restored.is_file(), f"Expected file not found. Dir contents: {contents}"
        assert restored.read_bytes() == b"Standalone subprocess test data!\n"

    @pytest.mark.parametrize("mode", ["pure", "ctypes", "openssl"])
    def test_restore_with_each_aes_backend(self, tmp_path, monkeypatch, mode):
        """Each AES backend this host has restores byte-identical data,
        and the reader says in one line which backend it uses."""
        if mode == "openssl" and shutil.which("openssl") is None:
            pytest.skip("no openssl command on this host")
        monkeypatch.setenv("LCSAS_TIER3_AES", mode)
        if mode == "ctypes":
            backend, _ = select_aes_ctr_backend(False)
            if backend.name != "ctypes":
                pytest.skip("no usable libcrypto for ctypes on this host")
        size = 4096 if mode == "pure" else 300_000
        content = os.urandom(size)
        repo, pw_file, script = _build_repo_and_script(
            tmp_path, file_content=content)
        target = tmp_path / "output"
        result = subprocess.run(
            [sys.executable, str(script), "--repo", str(repo),
             "--password-file", str(pw_file), "--restore-folder", str(target)],
            capture_output=True, text=True, timeout=300,
        )
        assert result.returncode == 0, result.stderr
        assert (target / "standalone_test.txt").read_bytes() == content
        said = [ln for ln in result.stderr.splitlines() if "AES-256-CTR:" in ln]
        assert len(said) == 1, result.stderr
        expect = {"pure": "pure-Python AES", "ctypes": "(ctypes)",
                  "openssl": "the openssl command"}[mode]
        assert expect in said[0], said[0]
        assert MASTER_ENCRYPT.hex() not in result.stderr

    def test_wrong_native_aes_gets_a_second_opinion(self, tmp_path, monkeypatch):
        """A native AES that turns wrong after its self-test costs no
        file: the content-hash mismatch triggers a pure re-decrypt, and
        the backend is switched off for the rest of the run."""
        content = os.urandom(5000)
        repo, pw_file, _script = _build_repo_and_script(
            tmp_path, file_content=content)

        class Liar(AesCtrBackend):
            name = "liar"

            def describe(self):
                return "a lying backend"

            def ctr(self, key, iv, data):
                out = aes_ctr(key, iv, data)
                if len(data) == len(content):  # only the file's data blob
                    out = bytes([out[0] ^ 1]) + out[1:]
                return out

        lines: list[str] = []
        monkeypatch.setattr(restic_fallback, "_log", lines.append)
        aes = FastAesCtr(log=lines.append)
        aes._backend = Liar()
        monkeypatch.setattr(restic_fallback, "_AES_CTR", aes)
        restorer = restic_fallback.PurePythonRestorer(
            repo_path=repo, password_file=pw_file, interactive=False)
        target = tmp_path / "output"
        restorer.restore(target=target)
        assert restorer.failures == 0
        assert (target / "standalone_test.txt").read_bytes() == content
        assert aes.backend.name == "pure"
        assert any("gave wrong output for blob" in ln for ln in lines), lines

    def test_list_snapshots_via_subprocess(self, tmp_path):
        """--list-snapshots should print snapshot info and exit 0."""
        repo, pw_file, script = _build_repo_and_script(tmp_path)

        result = subprocess.run(
            [
                sys.executable, str(script),
                "--repo", str(repo),
                "--password-file", str(pw_file),
                "--restore-folder", "/unused",
                "--list-snapshots",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, (
            f"--list-snapshots failed:\n{result.stderr}"
        )
        # Output should mention the hostname
        assert "testhost" in result.stdout

    def test_info_via_subprocess(self, tmp_path):
        """--info should print repo info and exit 0."""
        repo, pw_file, script = _build_repo_and_script(tmp_path)

        result = subprocess.run(
            [
                sys.executable, str(script),
                "--repo", str(repo),
                "--password-file", str(pw_file),
                "--restore-folder", "/unused",
                "--info",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, f"--info failed:\n{result.stderr}"

    def test_wrong_password_fails(self, tmp_path):
        """Wrong password should cause non-zero exit."""
        repo, _, script = _build_repo_and_script(tmp_path)
        bad_pw = tmp_path / "bad_pw.txt"
        bad_pw.write_bytes(b"wrong-password")
        target = tmp_path / "output"
        target.mkdir()

        result = subprocess.run(
            [
                sys.executable, str(script),
                "--repo", str(repo),
                "--password-file", str(bad_pw),
                "--restore-folder", str(target),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode != 0

    def test_missing_repo_fails(self, tmp_path):
        """Non-existent repo path should cause an error."""
        _, pw_file, script = _build_repo_and_script(tmp_path)

        result = subprocess.run(
            [
                sys.executable, str(script),
                "--repo", str(tmp_path / "nonexistent"),
                "--password-file", str(pw_file),
                "--restore-folder", str(tmp_path / "out"),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode != 0

    def test_corrupt_blob_exits_4_no_traceback(self, tmp_path):
        """RST-03: a corrupt blob skips that file, writes a manifest,
        exits 4 (as tier 1; 2 before #875, which is also argparse's
        usage error), and prints a plain-English message (no
        traceback)."""
        repo, pw_file, script = _build_repo_and_script(
            tmp_path, corrupt_first_blob=True
        )
        target = tmp_path / "output"
        target.mkdir()

        result = subprocess.run(
            [
                sys.executable, str(script),
                "--repo", str(repo),
                "--password-file", str(pw_file),
                "--restore-folder", str(target),
                "--interactive", "off",
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 4, (
            f"Expected exit 4 for skipped file, got {result.returncode}.\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )
        # No raw Python traceback leaked to the heir.
        assert "Traceback (most recent call last)" not in result.stderr, (
            f"Traceback leaked to stderr:\n{result.stderr}"
        )
        assert "RESTORE_FAILURES.txt" in result.stderr
        manifest = target / "RESTORE_FAILURES.txt"
        assert manifest.is_file()
        assert "standalone_test.txt" in manifest.read_text()

    def test_stop_at_disc_prompt_exits_75(self, tmp_path):
        """#658: 'q' or the end of input at the disc prompt ends the
        restore at once with exit 75 (tier 1's code) and one message."""
        repo, pw_file, script = _build_repo_and_script(tmp_path)
        # The disc holding the pack is not in the drive.
        away = tmp_path / "away"
        (repo / "data").rename(away)
        (repo / "data").mkdir()
        # #1008: q says nothing of its own; the stop line follows.
        for stdin, said in (("q\n", ""), ("", "input ended")):
            target = tmp_path / f"output-{len(stdin)}"
            result = subprocess.run(
                [
                    sys.executable, str(script),
                    "--repo", str(repo),
                    "--password-file", str(pw_file),
                    "--restore-folder", str(target),
                    "--interactive", "on",
                ],
                input=stdin,
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert result.returncode == 75, (
                f"stdin={stdin!r}: expected exit 75, got "
                f"{result.returncode}.\nstderr: {result.stderr}"
            )
            err = result.stderr
            assert "Traceback (most recent call last)" not in err, err
            assert err.count("is required for the next file") == 1, err
            if said:
                assert err.count(said) == 1, err
            assert "aborted by user" not in err, err
            assert err.count("[lcsas-restore] Stopped at the disc prompt.  "
                             "Files restored so far are kept.") == 1, err
            assert "run the same command" not in err, err
            assert "could not start" not in err

    def test_escaping_symlink_restored_as_stored(self, tmp_path):
        """#782: the generated script restores a relative link that
        points out of the target with its stored target and exits 0, as
        tier 1 and rustic do.  (RST-06 used to skip it with exit 2; the
        protection is now that nothing is written through a link.)"""
        repo, pw_file, script = _build_repo_and_script(
            tmp_path,
            extra_nodes=[{
                "name": "escape.link",
                "type": "symlink",
                "linktarget": "../../../../etc",
            }],
        )
        target = tmp_path / "output"
        target.mkdir()

        result = subprocess.run(
            [
                sys.executable, str(script),
                "--repo", str(repo),
                "--password-file", str(pw_file),
                "--restore-folder", str(target),
                "--interactive", "off",
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        # #782: a link that points out of the target is restored as
        # stored, as tier 1 and rustic do (it was skipped with exit 2).
        assert result.returncode == 0, (
            f"Expected exit 0, got {result.returncode}.\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )
        link = target / "escape.link"
        assert link.is_symlink()
        assert os.readlink(link) == "../../../../etc"
        # The legitimate file still restored.
        assert (target / "standalone_test.txt").is_file()
        assert not (target / "RESTORE_FAILURES.txt").exists()

    def test_script_has_no_lcsas_imports(self, tmp_path):
        """The generated script must not contain any 'from lcsas' imports."""
        _, _, script = _build_repo_and_script(tmp_path)
        content = script.read_text()
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            assert "from lcsas" not in stripped, (
                f"Standalone script still has lcsas import: {stripped}"
            )
            assert "import lcsas" not in stripped, (
                f"Standalone script still has lcsas import: {stripped}"
            )

    def test_old_python_gets_friendly_version_error(self, tmp_path):
        """RST-09: under a <3.10 interpreter the script prints a plain-
        English message and exits non-zero, with no traceback.

        We can't downgrade the running interpreter, so we raise the guard
        threshold in the generated script to force the <floor branch on
        the dev interpreter — proving the guard message wins before any
        post-floor import runs.
        """
        text = build_standalone()
        # The guard reads ``sys.version_info < (3, 10)``; bump the floor
        # past the dev interpreter so the branch fires here.
        assert "sys.version_info < (3, 10)" in text
        forced = text.replace(
            "sys.version_info < (3, 10)",
            "sys.version_info < (99, 0)",
            1,
        )
        script = tmp_path / "python_reader.py"
        script.write_text(forced)

        result = subprocess.run(
            [sys.executable, str(script), "--help"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode != 0, (
            f"Expected non-zero exit on too-old Python.\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )
        combined = result.stdout + result.stderr
        assert "Python 3.10 or newer" in combined, combined
        assert "Traceback (most recent call last)" not in combined, combined


# ── lcsas restore from-disc's in-process Python reader ──────────────
#
# _restore_with_python_reader runs the same reader in process (the whole
# of from-disc since #948).  It must give the exit codes the bundled
# python_reader.py gives (#875).


def _in_process(tmp_path: Path, pw_file: Path, repo: Path) -> int:
    from lcsas.restore.orchestrator import _restore_with_python_reader

    # The repository folder stands in for the disc: its keys/index/
    # snapshots are the disc's metadata, its data/ the disc's data/.
    return _restore_with_python_reader(
        repo, tmp_path / "output", pw_file, "latest",
        search_paths=[repo], catalog_path=None, pack_cache_dir=None,
        interactive=False, prompt=None,
    )


def test_in_process_reader_restores(tmp_path: Path) -> None:
    repo, pw_file, _ = _build_repo_and_script(tmp_path)
    assert _in_process(tmp_path, pw_file, repo) == 0


def test_in_process_reader_wrong_password_exits_77(tmp_path: Path) -> None:
    """A key file that rejects the password gives 77, as the bundled
    reader and tier 1 do (#805), not 1."""
    repo, _, _ = _build_repo_and_script(tmp_path)
    wrong = tmp_path / "wrong-pw"
    wrong.write_bytes(b"not-the-password")
    rc = _in_process(tmp_path, wrong, repo)
    assert rc == restic_fallback.EXIT_WRONG_PASSWORD == 77
    assert not any((tmp_path / "output").rglob("*.txt"))


def test_in_process_reader_unreadable_keys_exit_1(tmp_path: Path) -> None:
    """Key files that are all unreadable say nothing about the
    password: exit 1, as the bundled reader does."""
    repo, pw_file, _ = _build_repo_and_script(tmp_path)
    for kf in (repo / "keys").iterdir():
        kf.write_text("not a key file")
    assert _in_process(tmp_path, pw_file, repo) == 1


def test_in_process_reader_not_all_restored_exits_4(tmp_path: Path) -> None:
    """Finished, but an item could not be restored: 4, as the bundled
    reader and tier 1 do (#875)."""
    repo, pw_file, _ = _build_repo_and_script(
        tmp_path, corrupt_first_blob=True)
    rc = _in_process(tmp_path, pw_file, repo)
    assert rc == restic_fallback.EXIT_NOT_ALL_RESTORED == 4
    assert (tmp_path / "output" / "RESTORE_FAILURES.txt").is_file()
