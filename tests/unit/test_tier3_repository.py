"""The Python reader's ``Repository``: its index, blobs and documents.

R3 (#1160) put the reading of one repository in one class.  These are
the bugs it has to keep fixed, asserted through its interface
(``index()``, ``read_blob()``, ``read_doc()``):

    ==============================================  =====================
    Scenario                                        Bug
    ==============================================  =====================
    a blob round trip; the index entry              (basic)
    v2: the index says compressed                   RST-02
    the zstd magic in a blob stored as it is        RST-02
    v1: the index is silent, the blob compressed    RST-02
    a bad zstd frame is "pack damaged"              #374
    the four reasons a blob cannot be read          #909
    a damaged copy, then a good one                 #1072
    a native AES that lies (blob, document)         #793
    a damaged index file skipped, or raised         #1064
    an index file of the wrong shape                #1127
    superseded index files                          (restic format)
    no index folder; the index is read-only         (interface)
    ==============================================  =====================
"""

from __future__ import annotations

import hashlib
import os
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from lcsas.restore import restic_fallback as fb
from lcsas.restore._aes_fast import AesCtrBackend, FastAesCtr
from lcsas.restore._aes_pure import aes_ctr
from lcsas.restore._zstd_pure import ZstdError as PureZstdError
from lcsas.restore._zstd_pure import decompress as pure_decompress

from .test_restic_fallback import MASTER_ENCRYPT, MASTER_MAC_K, MASTER_MAC_R
from .tier3_repo_builder import Blob, build_repo, damage, write_doc

_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"

#: The IV is 16 bytes: offset 16 is the first byte of the ciphertext.
_IN_CIPHERTEXT = 16

_A, _B = b"alpha\n", b"bravo\n"


def _key() -> fb.MasterKey:
    return fb.MasterKey(encrypt=MASTER_ENCRYPT, mac_k=MASTER_MAC_K,
                        mac_r=MASTER_MAC_R)


def _repo(path: Path, **kw: object) -> fb.Repository:
    return fb.Repository(path, _key(), **kw)  # type: ignore[arg-type]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _pack(repo: Path, pack_id: str) -> Path:
    return repo / "data" / pack_id[:2] / pack_id


def _reason(exc: BaseException) -> str:
    """The reason RESTORE_FAILURES.txt lists the failure with (#909)."""
    return str(getattr(exc, fb._REASON_ATTR))


def _frame(data: bytes) -> bytes:
    """*data* as a zstd frame of one raw block (RFC 8878): a frame any
    decoder reads, made without a compressor."""
    assert len(data) < 256
    block = 1 | (len(data) << 3)  # last block, raw, its size
    return (_ZSTD_MAGIC + bytes([0x20, len(data)])  # single segment, size
            + block.to_bytes(3, "little") + data)


# ── A blob round trip; decompression (RST-02, #374) ─────────────────


def test_a_blob_round_trip(tmp_path: Path) -> None:
    layout: dict[str, list[str]] = {}
    path = build_repo(tmp_path, {"a.txt": _A}, layout=layout)
    repo = _repo(path)
    loc = repo.index()[_sha(_A)]
    assert (loc.pack_id, loc.blob_type, loc.uncompressed_length) == (
        layout["a.txt"][0], "data", None)
    assert repo.read_blob(_sha(_A)) == _A
    assert repo.index() is repo.index()  # loaded once


def test_nothing_is_read_or_made_until_asked(tmp_path: Path) -> None:
    """The constructor does no I/O: with the default search (no pack
    cache) not even a folder is made."""
    fb.Repository(tmp_path / "none", _key())
    assert not (tmp_path / "none").exists()


_PLAIN = b"a blob that is stored compressed\n" * 3


def test_v2_the_index_says_compressed(tmp_path: Path) -> None:
    blob = Blob(_frame(_PLAIN), blob_id=_sha(_PLAIN),
                uncompressed_length=len(_PLAIN))
    repo = _repo(build_repo(tmp_path, {"f": [blob]}))
    assert repo.index()[_sha(_PLAIN)].uncompressed_length == len(_PLAIN)
    assert repo.read_blob(_sha(_PLAIN)) == _PLAIN


def test_v1_the_index_is_silent_and_the_blob_compressed(
    tmp_path: Path,
) -> None:
    """The bytes start with the zstd magic and do not hash to the blob
    id: decompressed."""
    blob = Blob(_frame(_PLAIN), blob_id=_sha(_PLAIN))
    repo = _repo(build_repo(tmp_path, {"f": [blob]}))
    assert repo.read_blob(_sha(_PLAIN)) == _PLAIN


def test_the_zstd_magic_in_a_blob_stored_as_it_is(tmp_path: Path) -> None:
    """A zstd frame stored as it is (an archived .zst file), the index
    silent: the bytes hash to the blob id, so they are the blob."""
    frame = _frame(_PLAIN)
    repo = _repo(build_repo(tmp_path, {"f": frame}))
    assert repo.read_blob(_sha(frame)) == frame


def test_a_bad_zstd_frame_is_pack_damaged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#374, with the pure decoder (what a bare system has): a MAC-valid
    blob whose frame will not decode is an IntegrityError, never the
    decoder's own error."""
    monkeypatch.setattr(fb, "_decompress_zstd", pure_decompress)
    monkeypatch.setattr(fb, "_ZSTD_ERRORS", (PureZstdError,))
    blob_id = _sha(b"intended-original-content")
    layout: dict[str, list[str]] = {}
    path = build_repo(tmp_path, {"f": [Blob(
        _ZSTD_MAGIC + b"\xff" * 64, blob_id=blob_id,
        uncompressed_length=100)]}, layout=layout)
    with pytest.raises(fb.IntegrityError,
                       match="failed zstd decompression") as exc:
        _repo(path).read_blob(blob_id)
    assert isinstance(exc.value.__cause__, PureZstdError)
    assert _reason(exc.value) == f"pack damaged: {layout['f'][0]}"


def test_a_wrong_content_hash_is_pack_damaged(tmp_path: Path) -> None:
    layout: dict[str, list[str]] = {}
    path = build_repo(tmp_path, {"f": [Blob(b"wrong content",
                                            blob_id="d" * 64)]},
                      layout=layout)
    with pytest.raises(fb.IntegrityError,
                       match="Blob content hash mismatch") as exc:
        _repo(path).read_blob("d" * 64)
    assert _reason(exc.value) == f"pack damaged: {layout['f'][0]}"


# ── #909: the reason a blob cannot be read ──────────────────────────


def _one_pack_each(tmp_path: Path) -> tuple[Path, dict[str, list[str]]]:
    layout: dict[str, list[str]] = {}
    path = build_repo(tmp_path, {"a.txt": _A, "b.txt": _B},
                      pack_per_blob=True, layout=layout)
    return path, layout


def test_blob_not_in_index(tmp_path: Path) -> None:
    path, _layout = _one_pack_each(tmp_path)
    with pytest.raises(KeyError, match="Blob not found in index") as exc:
        _repo(path).read_blob("b" * 64)
    assert _reason(exc.value) == f"blob not in index: {'b' * 64}"


def test_pack_not_found(tmp_path: Path) -> None:
    path, layout = _one_pack_each(tmp_path)
    (a_pack,) = layout["a.txt"]
    _pack(path, a_pack).unlink()
    repo = _repo(path)
    with pytest.raises(FileNotFoundError) as exc:
        repo.read_blob(_sha(_A))
    assert _reason(exc.value) == f"pack not found: {a_pack}"
    assert repo.read_blob(_sha(_B)) == _B


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0,
                    reason="root reads a mode-000 file")
def test_pack_unreadable(tmp_path: Path) -> None:
    path, layout = _one_pack_each(tmp_path)
    (a_pack,) = layout["a.txt"]
    _pack(path, a_pack).chmod(0)
    with pytest.raises(OSError) as exc:
        _repo(path).read_blob(_sha(_A))
    assert _reason(exc.value) == f"pack unreadable: {a_pack}"


def test_pack_damaged(tmp_path: Path) -> None:
    path, layout = _one_pack_each(tmp_path)
    (a_pack,) = layout["a.txt"]
    damage(_pack(path, a_pack), _IN_CIPHERTEXT)
    with pytest.raises(fb.IntegrityError) as exc:
        _repo(path).read_blob(_sha(_A))
    assert _reason(exc.value) == f"pack damaged: {a_pack}"


# ── #1072: a damaged copy under one root, a good one under the next ──


def test_a_damaged_copy_then_a_good_one(tmp_path: Path) -> None:
    path, layout = _one_pack_each(tmp_path)
    first, second = tmp_path / "disc1", tmp_path / "disc2"
    shutil.copytree(path / "data", first / "data")
    shutil.move(str(path / "data"), str(second / "data"))
    (b_pack,) = layout["b.txt"]
    damage(_pack(first, b_pack), _IN_CIPHERTEXT)

    said: list[str] = []
    search = fb.DiscSearch([first, second], repo_data=path / "data",
                           log=lambda _msg: None, prompt_out=said.append)
    repo = _repo(path, search=search)
    assert repo.read_blob(_sha(_B)) == _B
    assert repo.read_blob(_sha(_A)) == _A
    assert said == [
        f"[lcsas-restore] the copy at {_pack(first, b_pack)} is damaged; "
        "looking for another copy.\n",
        f"[lcsas-restore] read from another copy at "
        f"{_pack(second, b_pack)}.\n",
    ]


# ── #793: a native AES that turns wrong after its self-test ──────────


class _Liar(AesCtrBackend):
    """Right AES, then one byte flipped when *wrong(plaintext)* is true."""

    name = "liar"
    min_bytes = 0

    def __init__(self, wrong: Callable[[bytes], bool]) -> None:
        self._wrong = wrong
        self.lies = 0

    def describe(self) -> str:
        return "a lying backend"

    def ctr(self, key: bytes, iv: bytes, data: bytes) -> bytes:
        out = aes_ctr(key, iv, data)
        if self._wrong(out):
            self.lies += 1
            out = bytes([out[0] ^ 0x5A]) + out[1:]
        return out


def _lie(
    monkeypatch: pytest.MonkeyPatch, wrong: Callable[[bytes], bool],
) -> tuple[FastAesCtr, _Liar, list[str]]:
    lines: list[str] = []
    monkeypatch.setattr(fb, "_log", lines.append)
    liar = _Liar(wrong)
    aes = FastAesCtr(log=lines.append)
    aes._backend = liar
    # monkeypatch puts the module's _AES_CTR back after the test.
    monkeypatch.setattr(fb, "_AES_CTR", aes)
    return aes, liar, lines


def test_a_lying_aes_on_a_blob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(build_repo(tmp_path, {"a.txt": _A}))
    repo.index()
    aes, liar, lines = _lie(monkeypatch, lambda out: out == _A)
    assert repo.read_blob(_sha(_A)) == _A
    assert liar.lies == 1
    assert aes.backend.name == "pure"
    assert any(f"gave wrong output for blob {_sha(_A)[:12]}" in ln
               for ln in lines), lines


def test_a_lying_aes_on_a_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The config too (the burn's format check reads it this way)."""
    repo = _repo(build_repo(tmp_path, {"a.txt": _A}))
    aes, liar, lines = _lie(
        monkeypatch, lambda out: b"chunker_polynomial" in out)
    assert repo.read_doc("config")["id"] == "tier3-test"
    assert liar.lies == 1
    assert aes.backend.name == "pure"
    assert any("gave wrong output for repo/config" in ln
               for ln in lines), lines


def test_read_doc_raises_what_it_cannot_read(tmp_path: Path) -> None:
    """Never skipped, whatever ``skip_damaged`` says."""
    path = build_repo(tmp_path, {"a.txt": _A})
    damage(path / "config", _IN_CIPHERTEXT)
    repo = _repo(path, skip_damaged=True)
    with pytest.raises(fb.IntegrityError, match="MAC verification failed"):
        repo.read_doc("config")
    with pytest.raises(FileNotFoundError):
        repo.read_doc("index/" + "0" * 64)
    (index_file,) = (path / "index").iterdir()
    assert "packs" in repo.read_doc(f"index/{index_file.name}")


# ── #1064, #1127: index files that cannot be read ───────────────────


def _damaged_index(tmp_path: Path) -> tuple[Path, str, bytes]:
    """A repository with an index file per pack, a.txt's damaged; its
    name and its bytes before the damage."""
    layout: dict[str, list[str]] = {}
    path = build_repo(tmp_path, {"a.txt": _A, "b.txt": _B},
                      pack_per_blob=True, layout=layout, index_per_pack=True)
    (a_pack,) = layout["a.txt"]
    bad = layout[f"index-{a_pack}"][0]
    good = (path / "index" / bad).read_bytes()
    damage(path / "index" / bad, _IN_CIPHERTEXT)
    return path, bad, good


def test_a_damaged_index_file_is_skipped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    path, bad, _good = _damaged_index(tmp_path)
    repo = _repo(path, skip_damaged=True)
    index = repo.index()
    # b.txt's blob and the root tree's: a.txt's was only in the file.
    assert len(index) == 2 and _sha(_B) in index
    assert _sha(_A) not in index
    with pytest.raises(KeyError):
        repo.read_blob(_sha(_A))
    assert repo.read_blob(_sha(_B)) == _B
    err = capsys.readouterr().err
    assert (f"WARNING: index file {bad} failed authentication; skipping"
            in err)
    assert "1 index file(s) failed authentication and were skipped" in err


def test_a_damaged_index_file_is_raised(tmp_path: Path) -> None:
    """Not skipped (the default): raised, naming the file; the index is
    kept only once it has loaded whole."""
    path, bad, good = _damaged_index(tmp_path)
    repo = _repo(path)
    with pytest.raises(fb.IntegrityError,
                       match=f"index file {bad} failed authentication: "):
        repo.index()
    (path / "index" / bad).write_bytes(good)
    assert repo.read_blob(_sha(_A)) == _A


@pytest.mark.parametrize(("doc", "why"), [
    ({"packs": [{"id": 5, "blobs": []}]}, "pack id is not a string"),
    ({"packs": {"id": "x"}}, "not a list"),
    ({"packs": [{"id": "e" * 64, "blobs": [
        {"id": "f" * 64, "type": "data", "offset": -1, "length": 9}]}]},
     "bad offset or length: -1"),
    (["not", "an", "object"], "index is not a JSON object"),
])
def test_an_index_file_of_the_wrong_shape(
    tmp_path: Path, doc: object, why: str,
) -> None:
    """#1127: every field is checked as the file is read, so the file is
    "corrupt" (raised, or skipped as a whole), never a crash later."""
    path = build_repo(tmp_path, {"a.txt": _A})
    name = write_doc(path, "index", doc)
    with pytest.raises(fb.IntegrityError,
                       match=f"index file {name} is corrupt: {why}"):
        _repo(path).index()
    repo = _repo(path, skip_damaged=True)
    assert repo.read_blob(_sha(_A)) == _A
    assert "f" * 64 not in repo.index()


def test_superseded_index_files_are_left_out(tmp_path: Path) -> None:
    path = build_repo(tmp_path, {"a.txt": _A})
    (old,) = (p.name for p in (path / "index").iterdir())
    loc = {"id": _sha(_B), "type": "data", "offset": 0, "length": 40}
    write_doc(path, "index", {"supersedes": [old],
                              "packs": [{"id": "e" * 64, "blobs": [loc]}]})
    index = _repo(path).index()
    assert list(index) == [_sha(_B)]
    assert index[_sha(_B)].pack_id == "e" * 64


# ── The interface ───────────────────────────────────────────────────


def test_no_index_folder(tmp_path: Path) -> None:
    path = build_repo(tmp_path, {"a.txt": _A})
    shutil.rmtree(path / "index")
    with pytest.raises(FileNotFoundError,
                       match="Index directory not found: "):
        _repo(path).index()


def test_the_index_is_read_only(tmp_path: Path) -> None:
    repo = _repo(build_repo(tmp_path, {"a.txt": _A}))
    index = repo.index()
    with pytest.raises(TypeError):
        index["b" * 64] = index[_sha(_A)]  # type: ignore[index]
    assert "b" * 64 not in repo.index()
