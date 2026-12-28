"""Owner decision Q6 (rc14): ``stage`` refuses an active repository's
unreadable mirror.

Every disc carries the repository metadata (index, snapshot and key
files) of every active repository, so an heir can start from any one
disc.  A mirror that was not mounted used to be skipped without a word
unless its repository had packs on the volume: that disc then said
nothing of the repository.  Now the stage stops before anything is
created, names the repository and the mirror, and says what to do.  A
retired repository is exempt.

The real stage is covered by
tests/integration/test_stage_unreadable_mirror.py (real rustic).
"""
from __future__ import annotations

import hashlib
import logging
import os
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

from lcsas.burn.orchestrator import (
    BurnOrchestrator,
    UnreadableMirrorError,
    _unreadable_mirror_message,
)
from lcsas.cli.main import main
from lcsas.config.settings import RepositoryConfig, load_config
from lcsas.db.connection import get_connection
from lcsas.db.packs import register_pack
from lcsas.db.repos import REPO_STATUS_RETIRED, register_repo, set_repo_status
from lcsas.db.schema import create_all
from lcsas.exceptions import StagingError
from lcsas.staging.builder import MirrorUnavailableError
from lcsas.staging.metadata import (
    KEYLESS_MIRROR,
    HolographicInjector,
    mirror_metadata_problem,
)
from tests.unit.unverified_stage import STAGE

# --- fixtures ---------------------------------------------------------------


def _mirror(root: Path, *, snapshot: bool = True) -> Path:
    """A rustic repository's metadata as ``rustic init`` leaves it, plus
    one snapshot file when *snapshot*."""
    for sub in ("index", "snapshots", "keys", "data"):
        (root / sub).mkdir(parents=True)
    (root / "keys" / ("ce" * 32)).write_text("{}")
    (root / "config").write_text("{}")
    if snapshot:
        (root / "snapshots" / ("5e" * 32)).write_text("{}")
    return root


def _pack(data_dir: Path, i: int, size: int = 64) -> str:
    content = (f"{i:08x}".encode() * size)[:size]
    sha = hashlib.sha256(content).hexdigest()
    (data_dir / sha[:2]).mkdir(parents=True, exist_ok=True)
    (data_dir / sha[:2] / sha).write_bytes(content)
    return sha


def _install(tmp_path: Path) -> tuple[Path, Path, dict[str, Path]]:
    """Two active repositories, fam and work; only fam has a pack to
    stage."""
    staging = tmp_path / "staging"
    staging.mkdir()
    mirrors = {name: _mirror(tmp_path / "mirror" / name)
               for name in ("fam", "work")}
    db = tmp_path / "catalog.db"
    cfg = tmp_path / "lcsas.toml"
    tables = "".join(
        f'\n[repos.{name}]\nmirror_path = "{path}"\n'
        for name, path in mirrors.items()
    )
    cfg.write_text(f"""
[paths]
mirror_base = "{tmp_path / 'mirror'}"
staging = "{staging}"
catalog = "{db}"

[survivability]
password_hints = "Test hint: sealed envelope"
[defaults]
media_type = "TEST_TINY"
metadata_reserve_mb = 0
label_prefix = "T"
{tables}""")
    conn = get_connection(db)
    create_all(conn)
    for name, path in mirrors.items():
        register_repo(conn, name, name, str(path))
    sha = _pack(mirrors["fam"] / "data", 1)
    register_pack(conn, sha256=sha, size_bytes=64, repo_id="fam")
    conn.commit()
    conn.close()
    return cfg, db, mirrors


def _fake_create_iso(self, source_dir, output_iso, volume_label, **_kw):
    Path(output_iso).write_bytes(b"\x00" * 2048)
    return Path(output_iso)


def _stage(cfg: Path, *args: str) -> int:
    with patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.create_iso",
               _fake_create_iso):
        return main(["--config", str(cfg), *STAGE, *args])


def _counts(db: Path) -> tuple[int, int, int]:
    conn = get_connection(db)
    try:
        return tuple(  # type: ignore[return-value]
            conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in ("volumes", "burn_sessions", "packs"))
    finally:
        conn.close()


def _staged_metadata(cfg: Path) -> set[str]:
    """The repo_ids under metadata/ of the one staged volume."""
    staging = load_config(cfg).staging_path
    (meta,) = staging.glob("*/*/metadata")
    return {p.name for p in meta.iterdir() if p.is_dir()}


# --- what "cannot be read" means --------------------------------------------


def test_a_repository_that_was_never_backed_up_is_readable(
    tmp_path: Path,
) -> None:
    # rustic init leaves config, keys/<id> and empty index/ + snapshots/.
    assert mirror_metadata_problem(
        _mirror(tmp_path / "m", snapshot=False)) is None


@pytest.mark.parametrize(("breakage", "problem"), [
    ("gone", "the folder does not exist (is it mounted?)"),
    ("empty", "the folder is empty (is it mounted?)"),
    ("no-config", "it has no 'config' file, so it holds no rustic repository"),
    ("no-snapshots", "it has no 'snapshots' folder"),
    ("no-index", "it has no 'index' folder"),
    ("no-key", KEYLESS_MIRROR),
    # #1200: a password file is not a key: only rustic's files go on a
    # disc, so this mirror would make discs nothing can decrypt.
    ("stray-key-only", KEYLESS_MIRROR),
])
def test_each_way_a_mirror_cannot_be_read(
    tmp_path: Path, breakage: str, problem: str,
) -> None:
    mirror = _mirror(tmp_path / "m")
    if breakage == "gone":
        shutil.rmtree(mirror)
    elif breakage == "empty":
        shutil.rmtree(mirror)
        mirror.mkdir()  # an empty mount point
    elif breakage == "no-config":
        (mirror / "config").unlink()
    elif breakage == "no-snapshots":
        shutil.rmtree(mirror / "snapshots")
    elif breakage == "no-index":
        shutil.rmtree(mirror / "index")
    else:
        for key in (mirror / "keys").iterdir():
            key.unlink()
        if breakage == "stray-key-only":
            (mirror / "keys" / "family.txt").write_text("the password\n")
    assert mirror_metadata_problem(mirror) == problem


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any folder")
def test_a_mirror_without_read_permission(tmp_path: Path) -> None:
    mirror = _mirror(tmp_path / "m")
    mirror.chmod(0)
    try:
        assert mirror_metadata_problem(mirror) == (
            "the folder cannot be read (Permission denied)")
    finally:
        mirror.chmod(0o755)
    (mirror / "snapshots").chmod(0)
    try:
        assert mirror_metadata_problem(mirror) == (
            "its 'snapshots' folder cannot be read (Permission denied)")
    finally:
        (mirror / "snapshots").chmod(0o755)


# --- the message ------------------------------------------------------------


def test_the_error_is_a_staging_refusal() -> None:
    # main() reports a StagingError as one line and exit 1, never as
    # "Unexpected error".
    assert issubclass(UnreadableMirrorError, StagingError)


def test_the_message_names_the_repository_the_mirror_and_the_fixes() -> None:
    cfg = RepositoryConfig(name="work", mirror_path=Path("/mnt/nas/work"))
    msg = _unreadable_mirror_message(
        "Work", Path("/mnt/nas/work"),
        "the folder does not exist (is it mounted?)", cfg)
    assert msg == (
        "The mirror of repository 'Work' at /mnt/nas/work cannot be read: "
        "the folder does not exist (is it mounted?). Every disc carries "
        "the index, snapshot and key files of every active repository, so "
        "stage cannot make discs without them. Nothing was staged. To fix: "
        "mount it or fix its permissions, or, if it has moved, set "
        "mirror_path in [repos.work], then run 'lcsas stage' again. If "
        "'Work' will never be backed up again, run 'lcsas repo retire "
        "Work' instead: its discs are kept, and a stage no longer needs "
        "its mirror."
    )


def test_the_message_for_a_mirror_with_no_key_rustic_reads() -> None:
    """#1200: the folder is there, so the fix is its key files, not a
    mount."""
    cfg = RepositoryConfig(name="work", mirror_path=Path("/mnt/nas/work"))
    msg = _unreadable_mirror_message(
        "Work", Path("/mnt/nas/work"), KEYLESS_MIRROR, cfg)
    assert msg.startswith(
        "The mirror of repository 'Work' at /mnt/nas/work cannot be read: "
        "its 'keys' folder holds no key file rustic reads (a file named by "
        "a 64-character id), and without one no disc made from it could "
        "be decrypted. ")
    assert ("To fix: copy the repository's key files (named by a "
            "64-character id) into /mnt/nas/work/keys from a good copy of "
            "the repository, or, if this is not its mirror, set mirror_path "
            "in [repos.work], then run 'lcsas stage' again.") in msg


def test_the_message_for_a_repository_nothing_places() -> None:
    msg = _unreadable_mirror_message("work", None, "", None)
    assert msg.startswith(
        "Repository 'work' has no mirror: neither the config nor the "
        "catalog says where it is. ")
    assert ("To fix: add a [repos.<name>] table for 'work' with its "
            "mirror_path and password_file, then run 'lcsas stage' "
            "again.") in msg
    assert "lcsas repo retire work" in msg


# --- the stage --------------------------------------------------------------


@pytest.mark.parametrize("args", [(), ("--repo", "fam"), ("--dry-run",)])
def test_stage_refuses_an_unmounted_mirror_with_no_packs_to_stage(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, args: tuple[str, ...],
) -> None:
    """work has nothing new; its NAS is not mounted (an empty mount
    point).  fam's disc would say nothing of work: refused, whatever
    --repo selects, dry run too."""
    cfg, db, mirrors = _install(tmp_path)
    shutil.rmtree(mirrors["work"])
    mirrors["work"].mkdir()
    # A pack fam's backup wrote after the scan: the refusal comes before
    # stage registers it.
    _pack(mirrors["fam"] / "data", 2)
    before = _counts(db)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="lcsas"):
        assert _stage(cfg, *args) == 1
    assert (f"The mirror of repository 'work' at {mirrors['work']} cannot "
            f"be read: the folder is empty (is it mounted?).") in caplog.text
    assert "Nothing was staged." in caplog.text
    assert "lcsas repo retire work" in caplog.text
    assert "Unexpected error" not in caplog.text
    assert _counts(db) == before, "a refused stage changed the catalog"
    assert not any(load_config(cfg).staging_path.iterdir())


def _drop_table(cfg: Path, name: str, mirror: Path) -> None:
    table = f'\n[repos.{name}]\nmirror_path = "{mirror}"\n'
    text = cfg.read_text()
    assert table in text
    cfg.write_text(text.replace(table, ""))


def test_a_repository_with_no_table_and_its_mirror_gone(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """With a [repos.work] table the config check already refuses a
    mirror_path that does not exist; without one, the catalog's path is
    all there is, and nothing checked it."""
    cfg, db, mirrors = _install(tmp_path)
    _drop_table(cfg, "work", mirrors["work"])
    shutil.rmtree(mirrors["work"])
    before = _counts(db)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="lcsas"):
        assert _stage(cfg) == 1
    assert (f"The mirror of repository 'work' at {mirrors['work']} cannot "
            f"be read: the folder does not exist (is it mounted?).") in caplog.text
    assert ("if it has moved, add a [repos.<name>] table for 'work' with "
            "its mirror_path and password_file") in caplog.text
    assert _counts(db) == before


def test_the_api_refuses_too(tmp_path: Path) -> None:
    """``consolidate --execute`` calls stage() directly."""
    cfg, db, mirrors = _install(tmp_path)
    shutil.rmtree(mirrors["work"])
    conn = get_connection(db)
    try:
        orch = BurnOrchestrator(load_config(cfg), conn, None, None)
        with pytest.raises(UnreadableMirrorError, match="repository 'work'"):
            orch.stage()
        sha = conn.execute("SELECT sha256 FROM packs").fetchone()[0]
        with pytest.raises(UnreadableMirrorError, match="repository 'work'"):
            orch.stage(pack_sha256s=[sha])
    finally:
        conn.close()


def test_a_retired_repository_is_exempt(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """Retired, its mirror deleted and (as 'repo retire' says) its table
    removed."""
    cfg, db, mirrors = _install(tmp_path)
    _drop_table(cfg, "work", mirrors["work"])
    shutil.rmtree(mirrors["work"])
    conn = get_connection(db)
    set_repo_status(conn, "work", REPO_STATUS_RETIRED)
    conn.commit()
    conn.close()
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="lcsas"):
        assert _stage(cfg) == 0, caplog.text
    assert "cannot be read" not in caplog.text
    assert _staged_metadata(cfg) == {"fam"}


def test_every_active_repository_is_on_the_disc(tmp_path: Path) -> None:
    """The success path: work has no packs on fam's disc, and the disc
    still carries work's metadata."""
    cfg, _db, _mirrors = _install(tmp_path)
    assert _stage(cfg) == 0
    assert _staged_metadata(cfg) == {"fam", "work"}
    staging = load_config(cfg).staging_path
    (work,) = staging.glob("*/*/metadata/work")
    assert {p.name for p in work.iterdir()} >= {
        "config", "keys", "index", "snapshots"}


# --- the injector, per volume -----------------------------------------------


def test_the_injector_refuses_a_required_repository_it_cannot_read(
    tmp_path: Path,
) -> None:
    fam = _mirror(tmp_path / "fam")
    work = tmp_path / "work"  # not there
    root = tmp_path / "stage"
    root.mkdir()
    with pytest.raises(MirrorUnavailableError) as exc:
        HolographicInjector(root).inject_metadata(
            {"fam": fam, "work": work}, required_repos={"fam", "work"})
    assert "Mirror for repository 'work' is unavailable" in str(exc.value)
    assert "the folder does not exist" in str(exc.value)
    assert not (root / "metadata").exists(), "copied before refusing"


def test_the_injector_refuses_a_required_repository_with_no_mirror(
    tmp_path: Path,
) -> None:
    root = tmp_path / "stage"
    root.mkdir()
    with pytest.raises(MirrorUnavailableError, match="places its mirror"):
        HolographicInjector(root).inject_metadata(
            {"fam": _mirror(tmp_path / "fam")},
            required_repos={"fam", "work"})


def test_the_injector_skips_a_repository_it_does_not_need(
    tmp_path: Path,
) -> None:
    root = tmp_path / "stage"
    root.mkdir()
    HolographicInjector(root).inject_metadata(
        {"fam": _mirror(tmp_path / "fam"), "old": tmp_path / "gone"},
        required_repos={"fam"})
    assert {p.name for p in (root / "metadata").iterdir()} == {"fam"}
