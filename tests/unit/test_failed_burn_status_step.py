"""#728: one failed direct burn gives one next step in ``lcsas status``.

The burn command itself says to burn the session again
(``lcsas burn --session S --location L``) while the session's ISO is
still in the staging area.  ``status`` used to print that as a PARTIAL
session warning AND a different step (``stage --for-location``) under
"needs re-burn".  Now the needs-re-burn line names the same command
while the ISO is kept, no other line is printed for a session
already covered, and once the ISO is gone the step is to stage again.
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from lcsas.burn.next_step import on_their_way_steps, stageable_pack_count
from lcsas.burn.operator import NullOperatorPrompt
from lcsas.burn.orchestrator import BurnOrchestrator, NothingToStageError
from lcsas.cli.main import main
from lcsas.config.media import MediaType
from lcsas.db.connection import get_connection, get_memory_connection
from lcsas.db.disc_failures import reburn_needs
from lcsas.db.locations import ensure_location
from lcsas.db.pack_copies import pack_copies
from lcsas.db.packs import register_pack
from lcsas.db.queries import (
    get_unarchived_or_missing_at_location,
    waiting_volumes_for_location,
)
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all
from lcsas.db.sessions import add_session_volume, create_session
from lcsas.db.volume_packs import bulk_link_packs, get_pack_ids_for_volume
from lcsas.db.volumes import create_volume, list_volumes
from lcsas.iso.xorriso import MediaStatus
from tests.unit.older_catalog import as_older
from tests.unit.test_session_pipeline import (
    _make_config,
    _seed_packs,
    _wire_drive_identity,
)

SESSION = "sess-728"
LABEL = "VOL_728"
LOCATION = "Bank_Box"
BURN_STEP = f"lcsas burn --session {SESSION} --location {LOCATION}"
RESTAGE_STEP = f"lcsas stage --for-location {LOCATION}"


@pytest.fixture
def staged(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Config + catalog with one staged volume whose ISO is on disk."""
    staging = tmp_path / "staging"
    staging.mkdir()
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    db = tmp_path / "catalog.db"
    cfg = tmp_path / "lcsas.toml"
    cfg.write_text(f"""
[paths]
mirror_base = "{mirror}"
staging = "{staging}"
catalog = "{db}"

[defaults]
media_type = "TEST_TINY"
metadata_reserve_mb = 0
""")
    iso = staging / f"{LABEL}.iso"
    iso.write_bytes(b"\0" * 2048)
    # A finished stage leaves its session.json; the burn refuses a
    # session folder without one (#862).
    (staging / "session.json").write_text("{}\n")
    conn = get_connection(db)
    try:
        create_all(conn)
        ensure_location(conn, LOCATION)
        vol = create_volume(conn, LABEL, "uuid-728", "TEST_TINY", 1000,
                            LOCATION, "STAGING")
        register_repo(conn, "fam", "fam", str(mirror))
        pack = register_pack(conn, "f" * 64, 100, "fam")
        bulk_link_packs(conn, vol.volume_id, [pack.pack_id])
        create_session(conn, "TEST_TINY", str(staging), session_id=SESSION)
        add_session_volume(
            conn, SESSION, vol.volume_id, str(iso),
            iso_sha256=hashlib.sha256(iso.read_bytes()).hexdigest(),
            iso_size_bytes=2048,
        )
        conn.commit()
    finally:
        conn.close()
    return cfg, db, iso


def _burn_fails_verify(cfg: Path, tmp_path: Path, monkeypatch, capsys) -> str:
    """Run `lcsas burn` with a drive whose read-back check fails."""
    import lcsas.iso.xorriso as xorriso_mod

    fake = MagicMock()
    fake.media_status = MagicMock(return_value=MediaStatus.BLANK)
    fake.verify_disc = MagicMock(return_value=False)
    monkeypatch.setattr(xorriso_mod, "SubprocessXorrisoRunner",
                        lambda *a, **k: fake)
    device = tmp_path / "sr0"
    device.write_bytes(b"")
    rc = main(["--config", str(cfg), "burn", "--session", SESSION,
               "--location", LOCATION, "--device", str(device),
               "--no-prompt"])
    assert rc == 1
    assert fake.burn_iso.called
    out = capsys.readouterr()
    return out.out + out.err


def _status(cfg: Path, capsys) -> str:
    assert main(["--config", str(cfg), "status"]) == 0
    out = capsys.readouterr()
    return out.out + out.err


def test_failed_direct_burn_gives_one_step(staged, tmp_path, monkeypatch, capsys):
    cfg, _db, _iso = staged
    burn_out = _burn_fails_verify(cfg, tmp_path, monkeypatch, capsys)
    assert "VERIFY FAILED" in burn_out
    assert BURN_STEP in burn_out

    out = _status(cfg, capsys)
    assert f"{LABEL} needs re-burn at {LOCATION}" in out
    # The same step as the burn command, once, and no other step.
    assert out.count(BURN_STEP) == 1
    assert "PARTIAL" not in out
    assert "stage --for-location" not in out
    assert "waiting to be burned" not in out


def test_step_is_restage_once_the_iso_is_gone(staged, tmp_path, monkeypatch,
                                              capsys):
    cfg, _db, iso = staged
    _burn_fails_verify(cfg, tmp_path, monkeypatch, capsys)
    iso.unlink()

    out = _status(cfg, capsys)
    assert f"{LABEL} needs re-burn at {LOCATION}" in out
    # One step: not also a ghost (reconcile) or a PARTIAL session line.
    assert out.count(RESTAGE_STEP) == 1
    assert "lcsas burn --session" not in out
    assert "catalog reconcile" not in out
    assert "PARTIAL" not in out


def test_a_stored_partial_gives_the_waiting_line_alone(staged, capsys):
    """A session an older LCSAS stored as PARTIAL, with no failed disc (a
    burn stopped by an error): its volume waits to be burned, and
    nothing says that a burn failed (#1216)."""
    cfg, db, _iso = staged
    conn = get_connection(db)
    try:
        as_older(conn, 12)
        conn.execute("UPDATE burn_sessions SET status = 'PARTIAL'")
        conn.commit()
    finally:
        conn.close()

    out = _status(cfg, capsys)
    assert "PARTIAL" not in out
    assert "failed verification" not in out
    assert out.count(BURN_STEP) == 1


def test_scan_counts_the_packs_once_the_iso_is_gone(
    staged, tmp_path, monkeypatch, capsys,
):
    """#1216: while the ISO is kept, the packs of the failed disc are the
    re-burn's; once it is gone a stage takes them and ``scan`` says so."""
    cfg, db, iso = staged
    _burn_fails_verify(cfg, tmp_path, monkeypatch, capsys)
    conn = get_connection(db)
    try:
        assert get_unarchived_or_missing_at_location(conn, LOCATION) == []
        assert stageable_pack_count(conn) == 0
        iso.unlink()
        assert stageable_pack_count(conn) == 1
        # status names their step on the needs-re-burn line alone.
        assert stageable_pack_count(conn, failed_burns=False) == 0
        assert len(get_unarchived_or_missing_at_location(
            conn, LOCATION)) == 1
    finally:
        conn.close()


def _three_volumes(tmp_path: Path) -> tuple[BurnOrchestrator, sqlite3.Connection]:
    """Three packs, each too large to share a TEST_TINY disc with another
    (its metadata takes more than half of it), and a drive
    whose second read-back differs from the ISO."""
    config = _make_config(tmp_path, num_repos=1, media=MediaType.TEST_TINY)
    conn = get_memory_connection()
    create_all(conn)
    register_repo(conn, "family", "Family",
                  str(config.repositories["family"].mirror_path))
    _seed_packs(conn, config, num_packs=3, pack_size=700_000)
    xorriso = MagicMock()

    def create_iso(source_dir, output_iso, volume_label, **kwargs):
        Path(output_iso).write_bytes(b"\0" * 1024)
        return Path(output_iso)

    xorriso.create_iso.side_effect = create_iso
    _wire_drive_identity(xorriso)
    reads: list[str] = []

    def read_back(device: str, length: int) -> str:
        reads.append(device)
        return ("0" * 64 if len(reads) == 2
                else hashlib.sha256(b"\0" * length).hexdigest())

    return BurnOrchestrator(config, conn, xorriso, MagicMock(),
                            device_reader=read_back,
                            prompt=NullOperatorPrompt()), conn


@pytest.mark.parametrize("for_location", [None, "Home_Shelf"])
def test_disc_two_of_three_fails(tmp_path: Path,
                                 for_location: str | None) -> None:
    orch, conn = _three_volumes(tmp_path)
    try:
        first = orch.stage()
        receipts = orch.burn_session(first.session_id, "Home_Shelf")
        assert [r.verify_passed for r in receipts] == [True, False, True]
        bad = first.manifests[1]
        assert receipts[1].volume_id == bad.volume_id
        need = [(n.label, n.location) for n in reburn_needs(conn)]
        assert need == [(bad.volume_label, "Home_Shelf")]

        with pytest.raises(NothingToStageError) as exc:
            orch.stage(for_location=for_location)
        assert (f"lcsas burn --session {first.session_id} --location "
                f"Home_Shelf") in exc.value.recovery_hint
        # The other volumes have discs there: the abort is refused, so it
        # is not offered as the way out.
        assert "or, only if no" not in exc.value.recovery_hint
        assert len(list_volumes(conn)) == 3
        assert [(n.label, n.location) for n in reburn_needs(conn)] == need

        bad.iso_path.unlink()
        [new] = orch.stage(for_location=for_location).manifests
        assert (get_pack_ids_for_volume(conn, new.volume_id)
                == get_pack_ids_for_volume(conn, bad.volume_id))
        # That is the remedy: nothing more is needed of the failed one.
        assert reburn_needs(conn) == []
    finally:
        conn.close()


def test_a_failed_disc_waits_like_another_volume(staged, tmp_path, monkeypatch,
                                                 capsys) -> None:
    """What says a volume's packs are on their way says so of a failed
    disc whose ISO is kept too (#1216)."""
    cfg, db, iso = staged
    _burn_fails_verify(cfg, tmp_path, monkeypatch, capsys)
    conn = get_connection(db)
    try:
        assert waiting_volumes_for_location(conn, LOCATION) == [
            (LABEL, SESSION, 1)]
        [copies] = pack_copies(conn, LOCATION).values()
        assert (copies.discs, copies.waiting) == (0, 1)
        text = on_their_way_steps(conn, {SESSION: [LABEL]}, LOCATION)
        assert (f"The last disc of {LABEL} failed its check, and the ISO is "
                f"kept to burn it again. Burn it ({BURN_STEP});") in text
        assert (f"; or discard it (lcsas session abort {SESSION}) and "
                f"stage again.") in text
        iso.unlink()
        assert waiting_volumes_for_location(conn, LOCATION) == []
        [copies] = pack_copies(conn, LOCATION).values()
        assert copies.waiting == 0
    finally:
        conn.close()
