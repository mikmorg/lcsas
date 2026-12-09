"""#1065: tier 3 runs on a Python without OpenSSL or sqlite3.

A Python built from source without the OpenSSL headers has no
``hashlib.scrypt`` (nor, from 3.12, ``hashlib.pbkdf2_hmac``); one built
without the SQLite headers has no ``sqlite3``.  Tier 3 is the last resort
for such a Python, so it works out the key with a pure-Python scrypt
(RFC 7914) and does without the disc catalog.
"""

from __future__ import annotations

import hashlib
import os
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from lcsas.restore import _disc_search
from lcsas.restore import restic_fallback as fb
from lcsas.restore.standalone_builder import build_standalone

from .tier3_repo_builder import PASSWORD, build_repo

# ── RFC 7914 test vectors ───────────────────────────────────────────

# Section 8: the Salsa20/8 core.
_SALSA_IN = bytes.fromhex(
    "7e879a214f3ec9867ca940e641718f26baee555b8c61c1b50df846116dcd3b1d"
    "ee24f319df9b3d8514121e4b5ac5aa3276021d2909c74829edebc68db8b8c25e")
_SALSA_OUT = bytes.fromhex(
    "a41f859c6608cc993b81cacb020cef05044b2181a2fd337dfd7b1c6396682f29"
    "b4393168e3c9e6bcfe6bc5b7a06d96bae424cc102c91745c24ad673dc7618f81")
# Section 11: PBKDF2-HMAC-SHA256, P="passwd", S="salt", c=1, dkLen=64.
_PBKDF2_OUT = bytes.fromhex(
    "55ac046e56e3089fec1691c22544b605f94185216dde0465e68b9d57c20dacbc"
    "49ca9cccf179b645991664b39d77ef317c71b845b1e30bd509112041d3a19783")
# Section 12: scrypt(P="", S="", N=16, r=1, p=1, dkLen=64).
_SCRYPT_16 = bytes.fromhex(
    "77d6576238657b203b19ca42c18a0497f16b4844e3074ae8dfdffa3fede21442"
    "fcd0069ded0948f8326a753a0fc81f17e8d3e0fb2e0d3628cf35e20c38d18906")


def test_salsa20_8_core_rfc7914_vector() -> None:
    words = list(struct.unpack("<16I", _SALSA_IN))
    out = fb._salsa20_8_xor(words, [0] * 16, 0)
    assert struct.pack("<16I", *out) == _SALSA_OUT
    # The XOR with the second block is part of the core call.
    other = list(range(16))
    mixed = [a ^ b for a, b in zip(words, other, strict=True)]
    assert fb._salsa20_8_xor(mixed, other, 0) == out


def test_pbkdf2_rfc7914_vector() -> None:
    assert fb._hmac_sha256_pbkdf2_1(b"passwd", b"salt", 64) == _PBKDF2_OUT


@pytest.mark.parametrize("password", [b"", b"pw", b"x" * 64, b"y" * 65,
                                      bytes(range(256))])
@pytest.mark.parametrize("dklen", [1, 32, 64, 1024])
def test_pbkdf2_matches_hashlib(password: bytes, dklen: int) -> None:
    if not hasattr(hashlib, "pbkdf2_hmac"):
        pytest.skip("this Python has no hashlib.pbkdf2_hmac")
    salt = b"NaCl" * 17
    assert fb._hmac_sha256_pbkdf2_1(password, salt, dklen) == \
        hashlib.pbkdf2_hmac("sha256", password, salt, 1, dklen)


def test_scrypt_rfc7914_vector() -> None:
    assert fb._scrypt_pure(b"", b"", 16, 1, 1, 64) == _SCRYPT_16


@pytest.mark.parametrize(("n", "r", "p"), [
    (16, 1, 1), (64, 2, 2), (32, 8, 3), (256, 8, 1), (1024, 8, 1),
])
def test_scrypt_matches_hashlib(n: int, r: int, p: int) -> None:
    """The repository's own parameters (r=8, p=1) on a small N, and
    others, against OpenSSL's scrypt."""
    if not hasattr(hashlib, "scrypt"):
        pytest.skip("this Python has no hashlib.scrypt")
    password, salt = b"correct horse battery staple", os.urandom(64)
    assert fb._scrypt_pure(password, salt, n, r, p, 64) == hashlib.scrypt(
        password, salt=salt, n=n, r=r, p=p, dklen=64,
        maxmem=fb._scrypt_maxmem(n, r, p))


# ── The reader without hashlib.scrypt ───────────────────────────────


def test_key_unlocks_without_hashlib_scrypt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = build_repo(tmp_path, {"a.txt": b"alpha\n"})
    monkeypatch.delattr(hashlib, "scrypt", raising=False)
    monkeypatch.setattr(fb, "_said_scrypt_pure", False)
    restorer = fb.PurePythonRestorer(repo, password=PASSWORD,
                                     interactive=False)
    restorer.restore(tmp_path / "out")
    assert (tmp_path / "out" / "a.txt").read_bytes() == b"alpha\n"
    # A wrong password is still refused.
    with pytest.raises(fb.NoKeyUnlockedError):
        fb.try_keys(repo / "keys", b"wrong")
    err = capsys.readouterr().err
    # Said once, before the first slow key.
    assert err.count(fb._SCRYPT_PURE_NOTE) == 1
    assert err.index(fb._SCRYPT_PURE_NOTE) < err.index("Master key decrypted")


# ── The disc search without sqlite3 ─────────────────────────────────


def test_no_sqlite_names_no_disc_and_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without sqlite3 the catalog is not called damaged: the reader
    says once that it cannot read one, and the prompt names no disc."""
    monkeypatch.setattr(_disc_search, "sqlite3", None)
    catalog = tmp_path / "catalog.db"
    catalog.write_bytes(b"SQLite format 3\0")
    said: list[str] = []
    search = _disc_search.DiscSearch(
        [tmp_path], catalog_path=catalog, interactive=False,
        repo_data=tmp_path / "data", log=said.append)
    assert search._query_catalog(catalog, "ab" * 32) is None
    assert search._query_catalog(catalog, "cd" * 32) is None
    assert said == [_disc_search.NO_SQLITE_NOTE]


# ── The generated reader on such a Python ───────────────────────────

_BLOCKED = (
    "import runpy, sys\n"
    "sys.modules['_hashlib'] = None\n"
    "sys.modules['_sqlite3'] = None\n"
    "import hashlib\n"
    "assert not hasattr(hashlib, 'scrypt')\n"
    "script = sys.argv[1]\n"
    "sys.argv = sys.argv[1:]\n"
    "runpy.run_path(script, run_name='__main__')\n"
)


def _run_blocked(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("LCSAS_")}
    return subprocess.run(
        [sys.executable, "-I", "-c", _BLOCKED, str(script), *args],
        capture_output=True, text=True, timeout=300, env=env, check=False)


def test_generated_reader_runs_without_hashlib_and_sqlite3(
    tmp_path: Path,
) -> None:
    script = tmp_path / "python_reader.py"
    script.write_text(build_standalone())
    res = _run_blocked(script, "--help")
    assert res.returncode == 0, res.stderr
    assert "--restore-folder" in res.stdout

    repo = build_repo(tmp_path, {"a.txt": b"alpha\n", "d": {"b": b"bravo\n"}})
    pw = tmp_path / "pw"
    pw.write_bytes(PASSWORD + b"\n")
    out = tmp_path / "out"
    res = _run_blocked(script, "--repo", str(repo), "--password-file", str(pw),
                       "--restore-folder", str(out), "--interactive", "off")
    assert res.returncode == 0, res.stderr
    assert fb._SCRYPT_PURE_NOTE in res.stderr
    assert (out / "a.txt").read_bytes() == b"alpha\n"
    assert (out / "d" / "b").read_bytes() == b"bravo\n"
