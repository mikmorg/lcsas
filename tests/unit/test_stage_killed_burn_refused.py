"""#862: the burn refuses a session whose stage was killed.

A stage that stops part-way re-finalises the volumes it keeps (#813), but
a hard kill (SIGKILL, power loss) runs no clean-up.  Killed while it
hard-linked the packs of volume k+1, the stage leaves volumes 1..k with
snapshot files whose packs are on no disc.  Their ISOs are finished (the
#665 check passes), so the burn now also refuses a session folder with
no session.json: the stage writes it last.

#1318: a copy of such an ISO, burned on another computer, reached the
catalog through its receipt and was recorded as good.  ``catalog
import-receipts`` refuses it, and ``burn-iso`` refuses a data ISO with no
``.iso.staged`` file beside it: the stage writes those just before
session.json, so a killed stage has none.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

import pytest

from lcsas.burn.next_step import plan_burn
from lcsas.burn.orchestrator import (
    SESSION_MANIFEST,
    unfinished_stage_refusal,
    unfinished_stage_refusal_for_iso,
)
from lcsas.db.sessions import get_session_volumes
from lcsas.db.volumes import list_volumes
from lcsas.exceptions import BurnError
from tests.unit.test_stage_partial_snapshots import (
    ALL,
    FIRST,
    OLD,
    _disc_snapshots,
    _env,
)


class _Killed(BaseException):
    """Stands for SIGKILL: no handler of the stage runs."""


def _killed_stage(tmp_path, monkeypatch):
    """A three-volume stage killed while it hard-links volume 2's pack."""
    orch, conn, _x = _env(tmp_path, monkeypatch)
    # A hard kill runs no clean-up (#813's handler).
    monkeypatch.setattr(orch, "_after_failed_stage", lambda *a, **k: None)
    import lcsas.staging.builder as builder_mod

    real = builder_mod.hardlink_or_copy
    calls = {"n": 0}

    def _link(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise _Killed
        real(src, dst)

    monkeypatch.setattr(builder_mod, "hardlink_or_copy", _link)
    with pytest.raises(_Killed):
        orch.stage()
    monkeypatch.setattr(builder_mod, "hardlink_or_copy", real)
    [session_id] = [r[0] for r in conn.execute(
        "SELECT session_id FROM burn_sessions")]
    return orch, conn, session_id


def test_burn_refuses_a_session_whose_stage_was_killed(tmp_path, monkeypatch):
    orch, conn, session_id = _killed_stage(tmp_path, monkeypatch)
    [kept] = list_volumes(conn)
    [sv] = get_session_volumes(conn, session_id)
    # Volume 1 is finished: the #665 check does not refuse it ...
    assert sv.iso_sha256
    assert Path(sv.iso_path).is_file()
    # ... but it carries ALL, which needs volumes never staged.
    session_dir = Path(sv.iso_path).parent
    assert _disc_snapshots(session_dir / kept.label) == {OLD, FIRST, ALL}
    assert not (session_dir / SESSION_MANIFEST).exists()

    with pytest.raises(BurnError) as exc:
        orch.burn_session(session_id, location="Home_Shelf",
                          device="/dev/null", skip_burn=True)
    msg = str(exc.value)
    assert "did not finish" in msg
    assert SESSION_MANIFEST in msg
    assert f"lcsas session abort {session_id}" in msg
    # #1208: one way to abort, the one that asks.
    assert "stage --clean" not in msg
    assert "Nothing was burned" in msg
    assert [v.status for v in list_volumes(conn)] == ["STAGING"]
    assert conn.execute(
        "SELECT COUNT(*) FROM volume_copies").fetchone()[0] == 0

    # The command the message names ('session abort') removes the session.
    orch.abort_session(session_id)
    assert list_volumes(conn) == []
    assert not session_dir.exists()


def test_burn_iso_refuses_an_iso_in_a_killed_stage_folder(
    tmp_path, monkeypatch, caplog,
):
    from lcsas.cli.commands.burn import cmd_burn_iso

    _orch, conn, session_id = _killed_stage(tmp_path, monkeypatch)
    [sv] = get_session_volumes(conn, session_id)
    iso = Path(sv.iso_path)
    refusal = unfinished_stage_refusal_for_iso(iso)
    assert refusal is not None
    assert "lcsas session abort <session-id>" in refusal
    assert "'lcsas session list' shows its id" in refusal

    burned = []
    monkeypatch.setattr(
        "lcsas.iso.xorriso.SubprocessXorrisoRunner.burn_iso",
        lambda self, *a, **k: burned.append(a),
    )
    args = argparse.Namespace(
        iso_path=iso, emit_receipt=None, verify_only=False, location=None,
        verify=False, device="/dev/null", label=None, session=None,
        config=None,
    )
    assert cmd_burn_iso(args) == 1
    assert burned == []
    assert "did not finish" in caplog.text

    # A copy of the ISO on its own (the portable workflow) is not refused.
    alone = tmp_path / "elsewhere" / iso.name
    alone.parent.mkdir()
    alone.write_bytes(iso.read_bytes())
    assert unfinished_stage_refusal_for_iso(alone) is None


def _receipt(tmp_path: Path, label: str, location: str, sv,
             session_id: str | None) -> Path:
    """The receipt ``burn-iso --emit-receipt`` writes for a good burn of
    the volume's ISO on another computer."""
    path = tmp_path / f"{label}_{location}.json"
    path.write_text(json.dumps({
        "volume_label": label,
        "session_id": session_id or "",
        "location": location,
        "device": "/dev/sr0",
        "burn_date": "2026-12-20T10:00:00.000000+00:00",
        "iso_sha256": sv.iso_sha256,
        "iso_size_bytes": sv.iso_size_bytes,
        "verify_passed": True,
        "device_sha256": sv.iso_sha256,
        "verify_only": False,
    }))
    return path


@pytest.mark.parametrize("names_session", [True, False])
def test_import_refuses_a_disc_burned_from_a_killed_stage(
    tmp_path, monkeypatch, caplog, names_session,
):
    """#1318: volume 1 of the killed stage has its ISO and its hash, so
    the receipt of a copy burned elsewhere matched and the disc became
    VERIFIED, though it lists backups whose packs were planned for
    volumes never made."""
    from lcsas.burn.receipt_import import (
        Imported,
        ImportOptions,
        ReceiptImport,
        killed_stage_of,
    )
    from lcsas.db.locations import ensure_location

    _orch, conn, session_id = _killed_stage(tmp_path, monkeypatch)
    [kept] = list_volumes(conn)
    [sv] = get_session_volumes(conn, session_id)
    ensure_location(conn, kept.location)
    assert killed_stage_of(conn, kept.volume_id, None) == session_id
    receipt = _receipt(tmp_path, kept.label, kept.location, sv,
                       session_id if names_session else None)

    with caplog.at_level(logging.INFO, logger="lcsas"):
        assert ReceiptImport(conn).import_file(receipt) is Imported.REFUSED
    text = " ".join(caplog.text.split())
    assert (
        f"the stage of burn session {session_id} did not finish (its "
        f"staging folder has no {SESSION_MANIFEST}: the stage was killed), "
        f"so the disc of '{kept.label}' may list backups whose packs are "
        "on no disc; skipping. Do not keep that disc with the others. "
        f"Remove the session with 'lcsas session abort {session_id}', then "
        "stage and burn again. If you have checked the disc and want it "
        "recorded anyway, import again with --allow-incomplete-staging."
    ) in text
    assert [v.status for v in list_volumes(conn)] == ["STAGING"]
    assert conn.execute(
        "SELECT COUNT(*) FROM volume_copies").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM volume_events "
        "WHERE event_type = 'BURN_RECEIPT_IMPORTED'").fetchone()[0] == 0

    # The owner who has checked the disc can still record it.
    allowed = ReceiptImport(conn, ImportOptions(allow_incomplete_staging=True))
    assert allowed.import_file(receipt) is Imported.DISC
    assert [v.status for v in list_volumes(conn)] == ["VERIFIED"]


def test_import_takes_the_receipt_once_the_stage_is_finished(
    tmp_path, monkeypatch,
):
    """The refusal reads the staging folder as 'burn' does: a finished
    stage (session.json is there) is imported as before."""
    from lcsas.burn.receipt_import import (
        Imported,
        ReceiptImport,
        killed_stage_of,
    )
    from lcsas.db.locations import ensure_location

    orch, conn, _x = _env(tmp_path, monkeypatch)
    result = orch.stage()
    first = result.manifests[0]
    [sv] = [v for v in get_session_volumes(conn, result.session_id)
            if v.volume_id == first.volume_id]
    [vol] = [v for v in list_volumes(conn) if v.volume_id == first.volume_id]
    ensure_location(conn, vol.location)
    assert killed_stage_of(conn, vol.volume_id, result.session_id) is None
    receipt = _receipt(tmp_path, vol.label, vol.location, sv,
                       result.session_id)
    assert ReceiptImport(conn).import_file(receipt) is Imported.DISC


def test_burn_iso_refuses_a_copy_of_a_killed_stage_s_iso(
    tmp_path, monkeypatch, caplog,
):
    """#1318: the copy on the writer computer.  A killed stage wrote no
    .iso.staged file (they are written with session.json), so the copy
    has none, and burn-iso refuses a data ISO without one."""
    from lcsas.burn.iso_sidecar import sidecar_path
    from lcsas.cli.main import main

    _orch, conn, session_id = _killed_stage(tmp_path, monkeypatch)
    [sv] = get_session_volumes(conn, session_id)
    iso = Path(sv.iso_path)
    assert not sidecar_path(iso).exists()
    alone = tmp_path / "writer" / iso.name
    alone.parent.mkdir()
    alone.write_bytes(iso.read_bytes())

    burned = []
    monkeypatch.setattr(
        "lcsas.iso.xorriso.SubprocessXorrisoRunner.burn_iso",
        lambda self, *a, **k: burned.append(a),
    )
    with caplog.at_level(logging.INFO, logger="lcsas"):
        assert main(["burn-iso", str(alone), "--no-verify", "--device",
                     "/dev/null", "--label", "VOL_OF_KILLED_STAGE"]) == 1
    assert burned == []
    text = " ".join(caplog.text.split())
    assert f"There is no {iso.name}.staged beside the ISO." in text
    assert "its stage may not have finished" in text
    assert "--allow-no-staged-file" in text


def test_a_finished_stage_leaves_the_file_burn_iso_asks_for(
    tmp_path, monkeypatch,
):
    from lcsas.burn.iso_sidecar import read_sidecar

    orch, _conn, _x = _env(tmp_path, monkeypatch)
    result = orch.stage()
    for m in result.manifests:
        assert m.iso_path is not None
        staged = read_sidecar(m.iso_path)
        assert staged is not None
        assert staged.session_id == result.session_id


def test_a_finished_stage_and_a_cleaned_partial_stage_have_the_marker(
    tmp_path, monkeypatch,
):
    orch, _conn, _x = _env(tmp_path / "full", monkeypatch)
    result = orch.stage()
    assert (result.staging_dir / SESSION_MANIFEST).is_file()
    assert unfinished_stage_refusal(result.staging_dir,
                                    result.session_id) is None
    for m in result.manifests:
        assert m.iso_path is not None
        assert unfinished_stage_refusal_for_iso(m.iso_path) is None
    assert not list(result.staging_dir.glob("*.tmp"))

    # A stage that stopped and ran its clean-up (#813) is burnable.
    orch, conn, _x = _env(tmp_path / "partial", monkeypatch, fail_on=2)
    with pytest.raises(RuntimeError, match="xorriso failed"):
        orch.stage()
    [session_id] = [r[0] for r in conn.execute(
        "SELECT session_id FROM burn_sessions")]
    [sv] = get_session_volumes(conn, session_id)
    session_dir = Path(sv.iso_path).parent
    assert (session_dir / SESSION_MANIFEST).is_file()
    assert unfinished_stage_refusal(session_dir, session_id) is None
    assert plan_burn(conn, session_id).refusals == ()  # burnable


def test_no_staging_folder_is_left_to_the_iso_check(tmp_path):
    assert unfinished_stage_refusal(tmp_path / "gone", "s") is None
