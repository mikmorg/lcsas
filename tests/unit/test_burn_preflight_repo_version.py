"""FMT-03: burn-time gate against rustic writer / pinned-reader format drift.

These tests build **synthetic restic repositories** with the same
authenticated-encryption scheme real rustic uses (reusing the crypto helpers
proven by ``test_restic_fallback``), then drive the format preflight both
directly and through ``BurnOrchestrator.stage`` to prove:

  - a v3-config mirror is refused BEFORE any ISO is mastered;
  - an unknown compression-framing byte in a sampled file is refused;
  - healthy v1 and v2 mirrors pass (the decode proof reaches the blob check);
  - a repo with no password_file is refused unless the override is set.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from lcsas.burn.format_preflight import (
    SUPPORTED_REPO_VERSIONS,
    FormatDriftError,
    check_repo_recoverable,
)
from lcsas.burn.orchestrator import BurnOrchestrator
from lcsas.config.media import MediaType
from lcsas.config.settings import LCSASConfig, RepositoryConfig
from lcsas.db.connection import get_memory_connection
from lcsas.db.packs import register_pack
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all
from lcsas.restore.restic_fallback import PARSE_ERRORS

# Reuse the audited crypto helpers from the fallback test module.
from tests.unit.test_restic_fallback import (
    MASTER_ENCRYPT,
    MASTER_MAC_K,
    MASTER_MAC_R,
    PASSWORD,
    MasterKey,
    _encrypt_with_master,
    _make_key_file,
)
from tests.unit.tier3_repo_builder import build_repo, damage, write_doc


def _build_repo(
    repo_dir: Path,
    *,
    version: int = 2,
    bad_compression: bool = False,
) -> tuple[str, bytes]:
    """Build a minimal but real restic repo and return (pack_sha256, content).

    The pack file is named by the SHA-256 of its (encrypted) bytes — exactly
    as rustic stores it — so the catalog pack hash registered against this
    repo also satisfies the staging hash check.

    Args:
        version: value written into the (encrypted) ``config`` file.
        bad_compression: if True, prefix the index plaintext with an unknown
            compression-type byte (0x03) so the decode proof must fail.
    """
    repo_dir.mkdir(parents=True, exist_ok=True)

    mk = MasterKey(encrypt=MASTER_ENCRYPT, mac_k=MASTER_MAC_K, mac_r=MASTER_MAC_R)
    _make_key_file(mk, PASSWORD, repo_dir)

    # One data blob.
    blob_content = b"FMT-03 decode-proof blob\n"
    blob_id = hashlib.sha256(blob_content).hexdigest()
    encrypted_blob = _encrypt_with_master(blob_content)

    pack_data = bytes(encrypted_blob)
    pack_id = hashlib.sha256(pack_data).hexdigest()
    data_dir = repo_dir / "data" / pack_id[:2]
    data_dir.mkdir(parents=True)
    (data_dir / pack_id).write_bytes(pack_data)

    # Index mapping the blob → its pack location.
    index_doc = json.dumps({
        "packs": [{
            "id": pack_id,
            "blobs": [{
                "id": blob_id,
                "type": "data",
                "offset": 0,
                "length": len(encrypted_blob),
            }],
        }],
    }).encode()
    index_dir = repo_dir / "index"
    index_dir.mkdir()
    index_plain = (b"\x03" + index_doc) if bad_compression else index_doc
    index_id = hashlib.sha256(index_plain).hexdigest()
    (index_dir / index_id).write_bytes(_encrypt_with_master(index_plain))

    # snapshots dir (PurePythonRestorer tolerates it being empty).
    (repo_dir / "snapshots").mkdir()

    # Encrypted config carrying the format version.
    config_doc = json.dumps({
        "version": version,
        "id": "fmt03-test-repo-id-0123456789abcdef",
        "chunker_polynomial": "3DA3358B4DC173",
    }).encode()
    (repo_dir / "config").write_bytes(_encrypt_with_master(config_doc))

    return pack_id, pack_data


def _password_file(tmp_path: Path) -> Path:
    pw = tmp_path / "repo.key"
    pw.write_bytes(PASSWORD)
    return pw


# ── Direct check_repo_recoverable() tests ────────────────────────────


@pytest.mark.parametrize("version", [1, 2])
def test_supported_version_passes(tmp_path, version):
    """v1 and v2 mirrors decode-prove cleanly (config + index + blob)."""
    repo = tmp_path / "repo"
    _build_repo(repo, version=version)
    # Must not raise.
    assert check_repo_recoverable(repo, _password_file(tmp_path)) is None


def test_v3_config_refused(tmp_path):
    """A v3-config repo is refused with the supported-versions message."""
    repo = tmp_path / "repo"
    _build_repo(repo, version=3)
    with pytest.raises(FormatDriftError) as exc:
        check_repo_recoverable(repo, _password_file(tmp_path))
    msg = str(exc.value)
    assert "version 3" in msg
    assert "1-2" in msg


def test_unknown_compression_byte_refused(tmp_path):
    """An unknown compression-type byte in the index aborts the decode proof."""
    repo = tmp_path / "repo"
    _build_repo(repo, version=2, bad_compression=True)
    with pytest.raises(FormatDriftError) as exc:
        check_repo_recoverable(repo, _password_file(tmp_path))
    assert "cannot decode" in str(exc.value)


def test_missing_password_file_refused(tmp_path):
    """A configured-but-absent password_file fails loud, not with a stray IOError."""
    repo = tmp_path / "repo"
    _build_repo(repo, version=2)
    with pytest.raises(FormatDriftError):
        check_repo_recoverable(repo, tmp_path / "nope.key")


def test_wrong_password_refused(tmp_path):
    """A password that cannot unlock the master key is refused."""
    repo = tmp_path / "repo"
    _build_repo(repo, version=2)
    bad_pw = tmp_path / "bad.key"
    bad_pw.write_bytes(b"not-the-password")
    with pytest.raises(FormatDriftError) as exc:
        check_repo_recoverable(repo, bad_pw)
    assert "could not be unlocked" in str(exc.value)


def test_empty_repo_version_only(tmp_path):
    """An index-less repo passes on version alone (decode proof skipped)."""
    repo = tmp_path / "repo"
    _build_repo(repo, version=2)
    # Remove the index entirely → no decode proof possible, but version is OK.
    for f in (repo / "index").iterdir():
        f.unlink()
    (repo / "index").rmdir()
    assert check_repo_recoverable(repo, _password_file(tmp_path)) is None


# ── The refusal texts, verbatim (R3 slice 0, #1160) ──────────────────
#
# R3 slice 1 moves the reads these go through into the reader's
# Repository class; the texts must not change.

#: The IV is 16 bytes: offset 16 is the first byte of the ciphertext.
_IN_CIPHERTEXT = 16
_MAC_FAILED = "MAC verification failed — wrong key or corrupted data"


def test_missing_config_refused_verbatim(tmp_path):
    repo = tmp_path / "repo"
    _build_repo(repo)
    (repo / "config").unlink()
    with pytest.raises(FormatDriftError) as exc:
        check_repo_recoverable(repo, _password_file(tmp_path))
    assert str(exc.value) == (
        f"repository at {repo} has no 'config' file — cannot prove its "
        "format version. Refusing to burn.")


def test_undecodable_config_refused_verbatim(tmp_path):
    repo = tmp_path / "repo"
    _build_repo(repo)
    damage(repo / "config", _IN_CIPHERTEXT)
    with pytest.raises(FormatDriftError) as exc:
        check_repo_recoverable(repo, _password_file(tmp_path))
    assert str(exc.value) == (
        f"repository config at {repo / 'config'} could not be decoded: "
        f"{_MAC_FAILED}. Refusing to burn.")


@pytest.mark.parametrize(("plain", "parse_error"), [
    # A v2 config marked zstd whose frame is garbage: a zstd error.
    (b"\x02\x28\xb5\x2f\xfd" + b"\xff" * 16, True),
    # A config that is JSON but not an object.
    (json.dumps([2]).encode(), False),
], ids=["bad-zstd-frame", "json-list"])
def test_a_config_that_will_not_parse_is_refused_as_format_drift(
    tmp_path, plain, parse_error,
):
    """#1277: a MAC-valid config that will not parse is refused as the
    FormatDriftError it is, not raised as a raw parse error ("Unexpected
    error", #1009)."""
    repo = tmp_path / "repo"
    _build_repo(repo)
    (repo / "config").write_bytes(_encrypt_with_master(plain))
    with pytest.raises(FormatDriftError) as exc:
        check_repo_recoverable(repo, _password_file(tmp_path))
    assert str(exc.value).startswith(
        f"repository config at {repo / 'config'} could not be decoded: ")
    assert str(exc.value).endswith(". Refusing to burn.")
    cause = exc.value.__cause__
    if parse_error:
        assert isinstance(cause, PARSE_ERRORS), repr(cause)
    else:
        assert cause is None
        assert str(exc.value).endswith(
            "could not be decoded: it is not a JSON object. Refusing to burn.")


def test_damaged_index_file_refused_and_named(tmp_path):
    repo = tmp_path / "repo"
    _build_repo(repo)
    (index_file,) = (repo / "index").iterdir()
    damage(index_file, _IN_CIPHERTEXT)
    with pytest.raises(FormatDriftError) as exc:
        check_repo_recoverable(repo, _password_file(tmp_path))
    assert str(exc.value) == (
        f"repository at {repo} (version 2) has an index the pinned readers "
        f"cannot decode: index file {index_file.name} failed "
        f"authentication: {_MAC_FAILED}. This usually means an unknown "
        "compression or crypto framing — discs burned now would be "
        "unreadable by every bundled recovery tier. Refusing to burn. "
        "See docs/RESTIC_FORMAT_SPEC.md.")


def test_empty_index_passes_blob_proof_skipped(tmp_path, caplog):
    """An index with no blobs passes on version and index alone."""
    repo = tmp_path / "repo"
    _build_repo(repo)
    shutil.rmtree(repo / "index")
    write_doc(repo, "index", {"packs": []})
    with caplog.at_level(logging.INFO, logger="lcsas"):
        assert check_repo_recoverable(repo, _password_file(tmp_path)) is None
    assert caplog.messages == [
        f"repository at {repo} has no blobs yet — blob decode proof skipped "
        "(version 2 + index decoded cleanly)"]


def test_damaged_sample_blob_refused_verbatim(tmp_path):
    """Every pack damaged, so whichever blob is sampled fails its MAC."""
    layout: dict[str, list[str]] = {}
    repo = build_repo(tmp_path, {"a": b"alpha\n", "b": b"bravo\n"},
                      pack_per_blob=True, layout=layout)
    for pack_id in {p for ids in layout.values() for p in ids}:
        damage(repo / "data" / pack_id[:2] / pack_id, _IN_CIPHERTEXT)
    with pytest.raises(FormatDriftError) as exc:
        check_repo_recoverable(repo, _password_file(tmp_path))
    assert str(exc.value) == (
        f"repository at {repo} (version 2) has a blob the pinned readers "
        f"cannot decode: {_MAC_FAILED}. This usually means an unknown "
        "compression framing — discs burned now would be unreadable by "
        "every bundled recovery tier. Refusing to burn. See "
        "docs/RESTIC_FORMAT_SPEC.md.")


def test_a_pack_missing_from_the_mirror_is_not_sampled(tmp_path):
    """#947: a pack file the mirror lost is mirror damage, not a format
    the readers cannot decode.  Every pack but the root tree's is gone,
    so the proof passes only if it samples a blob whose pack is there."""
    layout: dict[str, list[str]] = {}
    repo = build_repo(tmp_path, {"a": b"alpha\n", "b": b"bravo\n"},
                      pack_per_blob=True, layout=layout)
    (root_pack,) = layout[""]
    for pack_id in {p for ids in layout.values() for p in ids} - {root_pack}:
        (repo / "data" / pack_id[:2] / pack_id).unlink()
    assert check_repo_recoverable(repo, _password_file(tmp_path)) is None


def test_the_newest_planned_pack_is_sampled(tmp_path):
    """#1226: the blob read was the first of the index, a pack burned long
    ago.  A repository whose new packs no reader can open passed, and
    they were burned."""
    layout: dict[str, list[str]] = {}
    repo = build_repo(tmp_path, {"a": b"alpha\n", "b": b"bravo\n"},
                      pack_per_blob=True, layout=layout)
    packs = sorted({p for ids in layout.values() for p in ids})
    assert len(packs) >= 3
    pw = _password_file(tmp_path)

    def written(pack_id: str, when: int) -> None:
        os.utime(repo / "data" / pack_id[:2] / pack_id, (when, when))

    for bad in packs:
        good = [p for p in packs if p != bad]
        path = repo / "data" / bad[:2] / bad
        whole = path.read_bytes()
        damage(path, _IN_CIPHERTEXT)
        for pack_id in good:
            written(pack_id, 1_000_000)
        # The newest file is read, wherever it is in the list.
        written(bad, 2_000_000)
        for planned in ([bad, *good], [*good, bad]):
            with pytest.raises(FormatDriftError,
                               match="a blob the pinned readers"):
                check_repo_recoverable(repo, pw, planned)
        # An older one is not: it does not say what is written now.
        written(bad, 500_000)
        for planned in ([bad, *good], [*good, bad]):
            assert check_repo_recoverable(repo, pw, planned) is None
        # Of files with the same time, the first in the list.
        written(bad, 1_000_000)
        with pytest.raises(FormatDriftError):
            check_repo_recoverable(repo, pw, [bad, *good])
        assert check_repo_recoverable(repo, pw, [*good, bad]) is None
        # One that is not in the index, or not in the mirror.
        assert check_repo_recoverable(repo, pw, ["0" * 64, *good]) is None
        path.unlink()
        assert check_repo_recoverable(repo, pw, [bad, *good]) is None
        path.write_bytes(whole)


def test_no_planned_pack_in_the_mirror_samples_any(tmp_path):
    """#1226: with nothing planned that can be read, any pack is read, as
    before; the lost packs have their own message."""
    layout: dict[str, list[str]] = {}
    repo = build_repo(tmp_path, {"a": b"alpha\n"},
                      pack_per_blob=True, layout=layout)
    for pack_id in {p for ids in layout.values() for p in ids}:
        damage(repo / "data" / pack_id[:2] / pack_id, _IN_CIPHERTEXT)
    with pytest.raises(FormatDriftError):
        check_repo_recoverable(repo, _password_file(tmp_path), ["0" * 64])


def test_a_mirror_with_none_of_its_pack_files_skips_the_blob_proof(
    tmp_path, caplog,
):
    """#1277: with not one pack file of the index in the mirror, the
    blob proof is skipped with a warning; it is mirror damage, which
    scan reports, not a format the readers cannot decode."""
    layout: dict[str, list[str]] = {}
    repo = build_repo(tmp_path, {"a": b"alpha\n", "b": b"bravo\n"},
                      pack_per_blob=True, layout=layout)
    for pack_id in {p for ids in layout.values() for p in ids}:
        (repo / "data" / pack_id[:2] / pack_id).unlink()
    with caplog.at_level(logging.INFO, logger="lcsas"):
        assert check_repo_recoverable(repo, _password_file(tmp_path)) is None
    assert caplog.messages == [
        f"repository at {repo} holds none of the pack files its index "
        "lists — blob decode proof skipped (version 2 + index decoded "
        "cleanly); 'lcsas scan' reports the missing packs"]


def test_a_damaged_sample_prints_no_restore_tool_line(tmp_path, capsys):
    """#1277: the disc search's "the copy at ... is damaged" line is
    silenced with the reader's log: the burn prints only its refusal."""
    layout: dict[str, list[str]] = {}
    repo = build_repo(tmp_path, {"a": b"alpha\n"},
                      pack_per_blob=True, layout=layout)
    for pack_id in {p for ids in layout.values() for p in ids}:
        damage(repo / "data" / pack_id[:2] / pack_id, _IN_CIPHERTEXT)
    with pytest.raises(FormatDriftError):
        check_repo_recoverable(repo, _password_file(tmp_path))
    assert capsys.readouterr().err == ""


def test_supported_versions_contract():
    """The frozen contract is exactly (1, 2)."""
    assert SUPPORTED_REPO_VERSIONS == (1, 2)


# ── Orchestrator-level tests (abort BEFORE ISO creation) ─────────────


def _orch_env(tmp_path, *, version, password_file, bad_compression=False,
              allow_override=False):
    """Wire a BurnOrchestrator over a real synthetic repo + one unarchived pack."""
    mirror = tmp_path / "mirror"
    staging = tmp_path / "staging"
    staging.mkdir(parents=True)
    repo_dir = mirror / "family"
    pack_id, pack_data = _build_repo(
        repo_dir, version=version, bad_compression=bad_compression,
    )

    db_path = tmp_path / "catalog.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Real on-disk DB so holographic injection (if reached) can copy it.
    from lcsas.db.connection import get_connection
    disk = get_connection(db_path)
    create_all(disk)
    disk.close()

    conn = get_memory_connection()
    create_all(conn)
    register_repo(conn, "family", "Family", str(repo_dir))
    # The catalog pack hash IS the pack-file name, so staging can find +
    # hash-verify it if the preflight passes.
    register_pack(conn, sha256=pack_id, size_bytes=len(pack_data),
                  repo_id="family")

    config = LCSASConfig(
        mirror_base_path=mirror,
        staging_path=staging,
        db_path=db_path,
        default_media_type=MediaType.TEST_TINY,
        metadata_reserve_bytes=1000,
        label_prefix="TEST",
        repositories={
            "family": RepositoryConfig(
                name="family", mirror_path=repo_dir,
                password_file=password_file,
            ),
        },
        allow_unverified_repo_format=allow_override,
    )

    xorriso = MagicMock()

    def _fake_create_iso(source_dir, output_iso, volume_label, **kwargs):
        Path(output_iso).write_bytes(b"\x00" * 1024)
        return Path(output_iso)

    xorriso.create_iso.side_effect = _fake_create_iso
    dvdisaster = MagicMock()
    orch = BurnOrchestrator(config, conn, xorriso, dvdisaster)
    return orch, xorriso


def test_stage_aborts_on_v3_before_iso(tmp_path):
    """`stage()` against a v3 mirror raises and never calls create_iso."""
    orch, xorriso = _orch_env(
        tmp_path, version=3, password_file=_password_file(tmp_path),
    )
    with pytest.raises(FormatDriftError):
        orch.stage()
    xorriso.create_iso.assert_not_called()


# ── #1220: what stage says of the passwords that open a set ──


def _add_key(tmp_path: Path, password: bytes, name: str) -> None:
    """Another key file in the mirror's keys/.  It holds a master key of
    its own, so one that PASSWORD opens must sort after the real one."""
    from tests.unit.test_cli_key import _make_key_file as make

    make(tmp_path / "mirror" / "family" / "keys", password, name)


def _said(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records
            if "key files" in r.getMessage()
            or "Weak password" in r.getMessage()]


def _stage_env(tmp_path: Path):
    orch, xorriso = _orch_env(
        tmp_path, version=2, password_file=_password_file(tmp_path))
    return orch, xorriso


def test_stage_is_silent_with_one_key_file(tmp_path, caplog):
    orch, xorriso = _stage_env(tmp_path)
    (tmp_path / "mirror" / "family" / "keys" / ".DS_Store").write_bytes(b"x")
    (tmp_path / "mirror" / "family" / "keys" / "Thumbs.db").write_bytes(b"x")
    with caplog.at_level(logging.WARNING):
        orch.stage()
    assert not [m for m in _said(caplog) if "key files" in m]
    xorriso.create_iso.assert_called()


def test_stage_names_a_key_file_of_another_password_and_goes_on(
    tmp_path, caplog,
):
    orch, xorriso = _stage_env(tmp_path)
    other, damaged = "0b" * 32, "0c" * 32
    _add_key(tmp_path, b"a password from long ago", other)
    (tmp_path / "mirror" / "family" / "keys" / damaged).write_text("{}")
    with caplog.at_level(logging.WARNING):
        orch.stage()
    (said,) = [m for m in _said(caplog) if "key files" in m]
    assert said.startswith("Repository 'Family' has 3 key files, and every "
                           "disc carries them all.")
    assert f"does not open 1 of them: {other}." in said
    assert "key remove ID" in said
    assert f"1 could not be read, so it is not known what opens them: {damaged}." in said
    xorriso.create_iso.assert_called()


def test_stage_counts_key_files_of_the_same_password(tmp_path, caplog):
    orch, _xorriso = _stage_env(tmp_path)
    _add_key(tmp_path, PASSWORD, "fe" * 32)
    with caplog.at_level(logging.WARNING):
        orch.stage()
    (said,) = [m for m in _said(caplog) if "key files" in m]
    assert said.startswith("Repository 'Family' has 2 key files")
    assert said.endswith("opens each of them.")
    assert "fe" * 32 not in said and "key remove" not in said


@pytest.mark.parametrize("password,warned", [
    (b"password12345678", 1),
    (b"anvil copper dune ember fjord grape hazel", 0)])
def test_a_weak_password_is_warned_of(
    tmp_path, caplog, password, warned,
):
    pw = tmp_path / "family.key"
    pw.write_bytes(password + b"\n")
    orch, _xorriso = _orch_env(tmp_path, version=2, password_file=pw)
    with caplog.at_level(logging.WARNING):
        orch._warn_of_passwords()
    said = [m for m in _said(caplog) if "Weak password" in m]
    assert len(said) == warned
    if warned:
        assert said[0].startswith("Repository 'Family': Weak password: ")
        assert password.decode() not in said[0]


def test_the_warnings_cover_a_repository_with_no_new_packs(tmp_path, caplog):
    """Its key files go on the disc too; a retired one's do not."""
    from tests.unit.test_cli_key import _make_key_file as make

    orch, _xorriso = _stage_env(tmp_path)
    other = "fe" * 32
    for name in ("Documents", "Old"):
        repo_dir = tmp_path / "mirror" / name.lower()
        _build_repo(repo_dir, version=2)
        make(repo_dir / "keys", b"a password from long ago", other)
        register_repo(orch._conn, name.lower(), name, str(repo_dir))
        orch._config.repositories[name.lower()] = RepositoryConfig(
            name=name.lower(), mirror_path=repo_dir,
            password_file=_password_file(tmp_path))
    orch._conn.execute(
        "UPDATE repositories SET status = 'retired' WHERE repo_id = 'old'")
    orch._conn.commit()
    with caplog.at_level(logging.WARNING):
        orch._warn_of_passwords()
    (said,) = [m for m in _said(caplog) if "key files" in m]
    assert said.startswith("Repository 'Documents' has 2 key files")
    assert f"does not open 1 of them: {other}." in said


def test_no_room_for_the_key_check_does_not_stop_a_stage(
    tmp_path, monkeypatch, caplog,
):
    """The temporary folder cannot be made: that says nothing of the key
    files, and the stage goes on."""
    from lcsas.burn import format_preflight

    def full(*_a, **_k):
        raise OSError(28, "No space left on device")

    orch, _xorriso = _stage_env(tmp_path)
    _add_key(tmp_path, b"a password from long ago", "0b" * 32)
    monkeypatch.setattr(
        format_preflight.tempfile, "TemporaryDirectory", full)
    with caplog.at_level(logging.WARNING):
        orch._warn_of_passwords()
    (said,) = [m for m in _said(caplog) if "key files" in m]
    assert "could not be checked: " in said
    assert "No space left on device" in said
    assert "could not be read" not in said and "key remove" not in said
    # password split's own look for the key file raises nothing either.
    assert format_preflight.unlocking_key_file(
        tmp_path / "mirror" / "family" / "keys", PASSWORD) is None


def test_a_mirror_that_moved_does_not_stop_the_warnings(tmp_path, caplog):
    orch, _xorriso = _stage_env(tmp_path)
    orch._config.repositories["family"] = RepositoryConfig(
        name="family", mirror_path=tmp_path / "gone",
        password_file=_password_file(tmp_path))
    with caplog.at_level(logging.WARNING):
        orch._warn_of_passwords()
    assert not [m for m in _said(caplog) if "key files" in m]


def test_stage_names_its_packs_last_registered_first(tmp_path, monkeypatch):
    """#1226: each repository's own planned packs, the last registered first:
    the order that decides between files with the same time."""
    orch, _xorriso = _orch_env(
        tmp_path, version=2, password_file=_password_file(tmp_path),
    )
    conn = orch._conn
    (sha,) = [r[0] for r in conn.execute("SELECT sha256 FROM packs")]
    first = register_pack(conn, sha256=sha, size_bytes=1, repo_id="family")
    register_repo(conn, "other", "Other", str(tmp_path / "other"))
    other = register_pack(conn, sha256="ee" * 32, size_bytes=9, repo_id="other")
    last = register_pack(conn, sha256="11" * 32, size_bytes=5, repo_id="family")
    seen: list[list[str]] = []
    monkeypatch.setattr(
        "lcsas.burn.format_preflight.check_repo_recoverable",
        lambda mirror, password_file, planned: seen.append(planned),
    )

    orch._format_preflight(["family"], [first, other, last])
    assert seen == [["11" * 32, sha]]


def test_stage_refuses_a_new_pack_the_readers_cannot_open(tmp_path):
    """#1226, from stage: one scan registered old and new packs, in the
    order of the mirror's folders, so the newest pack, which does not
    open, has the lowest pack_id."""
    orch, xorriso = _orch_env(
        tmp_path, version=2, password_file=_password_file(tmp_path),
    )
    conn = orch._conn
    layout: dict[str, list[str]] = {}
    shutil.rmtree(tmp_path / "mirror" / "family")
    repo = build_repo(tmp_path / "mirror", {"a": b"alpha\n", "b": b"bravo\n"},
                      name="family", pack_per_blob=True, layout=layout)
    packs = sorted({p for ids in layout.values() for p in ids})
    conn.execute("DELETE FROM packs")
    for pack_id in packs:
        register_pack(
            conn, sha256=pack_id, repo_id="family",
            size_bytes=(repo / "data" / pack_id[:2] / pack_id).stat().st_size)
    for pack_id in packs:
        os.utime(repo / "data" / pack_id[:2] / pack_id, (1_000_000, 1_000_000))
    newest = repo / "data" / packs[0][:2] / packs[0]
    damage(newest, _IN_CIPHERTEXT)
    os.utime(newest, (2_000_000, 2_000_000))
    with pytest.raises(FormatDriftError, match="a blob the pinned readers"):
        orch.stage()
    xorriso.create_iso.assert_not_called()


def test_stage_aborts_on_unknown_compression_before_iso(tmp_path):
    """An unknown compression byte aborts staging before any ISO is mastered."""
    orch, xorriso = _orch_env(
        tmp_path, version=2, password_file=_password_file(tmp_path),
        bad_compression=True,
    )
    with pytest.raises(FormatDriftError):
        orch.stage()
    xorriso.create_iso.assert_not_called()


def test_stage_passes_on_v2_reaches_iso(tmp_path):
    """A healthy v2 mirror passes the preflight and proceeds to ISO creation."""
    orch, xorriso = _orch_env(
        tmp_path, version=2, password_file=_password_file(tmp_path),
    )
    result = orch.stage()
    assert result.manifests
    xorriso.create_iso.assert_called()


def test_stage_aborts_when_no_password_file(tmp_path):
    """No password_file → refusal, no ISO, unless override is set."""
    orch, xorriso = _orch_env(
        tmp_path, version=2, password_file=None,
    )
    with pytest.raises(FormatDriftError) as exc:
        orch.stage()
    assert "no password_file" in str(exc.value)
    xorriso.create_iso.assert_not_called()


def test_stage_override_allows_no_password_file(tmp_path):
    """With allow_unverified_repo_format, a password-less repo still burns."""
    orch, xorriso = _orch_env(
        tmp_path, version=2, password_file=None, allow_override=True,
    )
    result = orch.stage()
    assert result.manifests
    xorriso.create_iso.assert_called()
