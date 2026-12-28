"""#677: ``lcsas consolidate --execute`` stages the sources' packs.

These tests drive the real ``BurnOrchestrator.stage`` through the CLI;
only xorriso's ISO writer is replaced (TEST_TINY media carries no ECC, so
dvdisaster is never called).  Pack files on the mirror hash to their
names, because staging checks every pack's content (BURN-02).
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.locations import create_location
from lcsas.db.packs import register_pack
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all
from lcsas.db.volume_copies import add_volume_copy
from lcsas.db.volume_packs import bulk_link_packs
from lcsas.db.volumes import create_volume, get_volume_by_label
from tests.unit.unverified_stage import ALLOW
from tests.unit.volume_status import force_status


def _fake_create_iso(self, source_dir, output_iso, volume_label, **kwargs):
    Path(output_iso).write_bytes(b"\x00" * 1024)
    return Path(output_iso)


@pytest.fixture
def archive(tmp_path):
    """Two VERIFIED volumes (2 packs each, one disc each at Home) and a
    config whose mirror holds every pack.  Returns (config path, db)."""
    mirror = tmp_path / "mirror" / "test"
    (mirror / "data").mkdir(parents=True)
    for sub in ("index", "snapshots", "keys"):
        (mirror / sub).mkdir()
        # Named by a 64-character hex id, as rustic names them (#1200).
        (mirror / sub / ("de" * 32)).write_text('{"test": true}')
    (mirror / "config").write_text('{"version": 2}')
    staging = tmp_path / "staging"
    staging.mkdir()
    db = tmp_path / "catalog.db"

    conn = get_connection(db)
    create_all(conn)
    register_repo(conn, "test", "Test", str(mirror))
    create_location(conn, "Home")
    create_location(conn, "Vault")
    for v in range(2):
        vol = create_volume(
            conn, label=f"OLD_{v}", uuid=f"uuid-old-{v}",
            media_type="TEST_TINY", capacity_bytes=2_097_152,
            status="VERIFIED",
        )
        pack_ids = []
        for p in range(2):
            content = f"volume {v} pack {p} ".encode() * 50
            sha = hashlib.sha256(content).hexdigest()
            (mirror / "data" / sha).write_bytes(content)
            pack_ids.append(register_pack(
                conn, sha256=sha, size_bytes=len(content), repo_id="test",
            ).pack_id)
        bulk_link_packs(conn, vol.volume_id, pack_ids)
        add_volume_copy(conn, vol.volume_id, "Home", commit=False)
    conn.commit()
    conn.close()

    cfg = tmp_path / "lcsas.toml"
    cfg.write_text(
        "[paths]\n"
        f'mirror_base = "{mirror.parent}"\n'
        f'staging = "{staging}"\n'
        f'catalog = "{db}"\n'
        "\n"
        "[survivability]\npassword_hints = 'Test hint: sealed envelope'\n[defaults]\n"
        'media_type = "TEST_TINY"\n'
        'label_prefix = "NEW"\n'
        'location = "Home"\n'
        "metadata_reserve_mb = 1\n"
        "\n"
        "[repos.test]\n"
        f'mirror_path = "{mirror}"\n'
    )
    return str(cfg), db


def _consolidate(cfg: str, *extra: str, answer: str = "yes") -> tuple[int, MagicMock]:
    prompt = MagicMock(return_value=answer)
    with (
        patch("builtins.input", prompt),
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.create_iso",
              _fake_create_iso),
    ):
        rc = main(["--config", cfg, "consolidate", "OLD_0", "OLD_1",
                   "--media-type", "TEST_TINY", "--execute", ALLOW, *extra])
    return rc, prompt


def _source_packs(conn) -> set[str]:
    return {
        row[0] for row in conn.execute(
            "SELECT p.sha256 FROM packs p "
            "JOIN volume_packs vp ON vp.pack_id = p.pack_id "
            "JOIN volumes v ON v.volume_id = vp.volume_id "
            "WHERE v.label IN ('OLD_0', 'OLD_1')"
        )
    }


def test_execute_stages_one_volume_with_the_sources_packs(archive, caplog):
    cfg, db = archive
    rc, _prompt = _consolidate(cfg, "--location", "Vault")
    assert rc == 0, caplog.text

    conn = get_connection(db)
    try:
        new = conn.execute(
            "SELECT volume_id, label, status, location FROM volumes "
            "WHERE label NOT IN ('OLD_0', 'OLD_1')"
        ).fetchall()
        assert len(new) == 1
        assert new[0]["status"] == "STAGING"
        # The new burn session records where its discs are meant to go.
        assert new[0]["location"] == "Vault"
        staged = {
            row[0] for row in conn.execute(
                "SELECT p.sha256 FROM packs p "
                "JOIN volume_packs vp ON vp.pack_id = p.pack_id "
                "WHERE vp.volume_id = ?", (new[0]["volume_id"],),
            )
        }
        assert staged == _source_packs(conn)
        assert len(staged) == 4
        assert conn.execute(
            "SELECT COUNT(*) FROM session_volumes WHERE volume_id = ?",
            (new[0]["volume_id"],),
        ).fetchone()[0] == 1
        for label in ("OLD_0", "OLD_1"):
            assert get_volume_by_label(conn, label).status == "CONSOLIDATING"
    finally:
        conn.close()
    assert "No packs need staging" not in caplog.text


def test_default_location_is_the_configured_one(archive, caplog):
    cfg, db = archive
    rc, _prompt = _consolidate(cfg)
    assert rc == 0, caplog.text
    conn = get_connection(db)
    try:
        (location,) = conn.execute(
            "SELECT location FROM volumes WHERE label LIKE 'NEW%'"
        ).fetchone()
    finally:
        conn.close()
    assert location == "Home"


@pytest.mark.parametrize("status", ["BURNED", "CONSOLIDATING", "DEPRECATED"])
def test_a_source_that_is_not_verified_is_refused_before_the_prompt(
    archive, caplog, status,
):
    cfg, db = archive
    conn = get_connection(db)
    force_status(conn, get_volume_by_label(conn, "OLD_1").volume_id, status)
    conn.commit()
    conn.close()

    rc, prompt = _consolidate(cfg)
    assert rc == 1
    prompt.assert_not_called()
    assert f"Volume OLD_1 is {status}" in caplog.text
    assert "Invalid status transition" not in caplog.text

    conn = get_connection(db)
    try:
        assert get_volume_by_label(conn, "OLD_0").status == "VERIFIED"
        assert conn.execute("SELECT COUNT(*) FROM volumes").fetchone()[0] == 2
    finally:
        conn.close()


def test_unknown_location_is_refused_before_the_prompt(archive, caplog):
    cfg, _db = archive
    rc, prompt = _consolidate(cfg, "--location", "Valut")
    assert rc == 1
    prompt.assert_not_called()
    assert "--location: location 'Valut' is not registered" in caplog.text


def test_session_abort_returns_the_sources_to_verified(archive, caplog,
                                                       monkeypatch):
    cfg, db = archive
    rc, _prompt = _consolidate(cfg)
    assert rc == 0, caplog.text

    caplog.clear()
    # 'latest' asks first (#1096): answer it.
    monkeypatch.setattr("builtins.input", lambda _p="": "yes")
    assert main(["--config", cfg, "session", "abort", "latest"]) == 0, caplog.text
    assert "OLD_0, OLD_1" in caplog.text

    conn = get_connection(db)
    try:
        for label in ("OLD_0", "OLD_1"):
            assert get_volume_by_label(conn, label).status == "VERIFIED"
        assert conn.execute(
            "SELECT COUNT(*) FROM volumes WHERE label LIKE 'NEW%'"
        ).fetchone()[0] == 0
    finally:
        conn.close()

    # A second consolidation can then run again.
    rc, _prompt = _consolidate(cfg)
    assert rc == 0, caplog.text


def test_session_abort_says_the_sources_return_to_verified(
    archive, caplog, monkeypatch,
):
    """#1208 review: the question and the dry run both name the volumes a
    consolidation's abort returns to VERIFIED; the dry run changes
    nothing and asks nothing."""
    cfg, db = archive
    rc, _prompt = _consolidate(cfg)
    assert rc == 0, caplog.text
    before = _statuses(db)

    def no_terminal(_p: str = "") -> str:
        raise EOFError

    caplog.clear()
    monkeypatch.setattr("builtins.input", no_terminal)
    assert main(["--config", cfg, "session", "abort", "latest"]) == 1
    assert ("The volumes it was consolidating go back to VERIFIED: "
            "OLD_0, OLD_1.") in caplog.text

    def never_asked(_p: str = "") -> str:
        raise AssertionError("must not ask")

    caplog.clear()
    monkeypatch.setattr("builtins.input", never_asked)
    assert main(["--config", cfg, "session", "abort", "latest",
                 "--dry-run"]) == 0, caplog.text
    assert ("[DRY RUN] Would return 2 consolidation source volume(s) to "
            "VERIFIED: OLD_0, OLD_1") in caplog.text
    assert "[DRY RUN] Would delete volume" in caplog.text
    assert _statuses(db) == before


def test_aborting_another_session_leaves_the_sources_alone(archive, caplog):
    """Only the consolidation's own session releases its sources."""
    cfg, db = archive
    rc, _prompt = _consolidate(cfg)
    assert rc == 0, caplog.text
    conn = get_connection(db)
    (consolidation_session,) = conn.execute(
        "SELECT session_id FROM burn_sessions"
    ).fetchone()
    conn.close()

    from lcsas.consolidate.merger import release_consolidation_sources

    conn = get_connection(db)
    try:
        assert release_consolidation_sources(conn, "some-other-session") == []
        assert get_volume_by_label(conn, "OLD_0").status == "CONSOLIDATING"
        assert release_consolidation_sources(
            conn, consolidation_session,
        ) == ["OLD_0", "OLD_1"]
    finally:
        conn.close()


def _clean(cfg: str, *extra: str) -> int:
    return main(["--config", cfg, "stage", "--clean", "--session", "latest",
                 *extra])


def _statuses(db) -> dict[str, str]:
    conn = get_connection(db)
    try:
        return {
            str(r[0]): str(r[1]) for r in conn.execute(
                "SELECT label, status FROM volumes ORDER BY label")
        }
    finally:
        conn.close()


def test_stage_clean_force_is_refused_and_changes_nothing(archive, caplog):
    """#1208: 'stage --clean --force' aborted the session without the
    question 'session abort' asks.  It is refused (exit 2); 'session
    abort' returns the sources to VERIFIED (#817, tested above)."""
    cfg, db = archive
    rc, _prompt = _consolidate(cfg)
    assert rc == 0, caplog.text

    assert _clean(cfg, "--force") == 2
    statuses = _statuses(db)
    assert statuses["OLD_0"] == statuses["OLD_1"] == "CONSOLIDATING"
    assert len(statuses) == 3


def test_refused_stage_clean_leaves_the_sources_consolidating(archive, caplog):
    """The never-burned session is refused: nothing changes."""
    cfg, db = archive
    rc, _prompt = _consolidate(cfg)
    assert rc == 0, caplog.text

    assert _clean(cfg) == 1
    statuses = _statuses(db)
    assert statuses["OLD_0"] == statuses["OLD_1"] == "CONSOLIDATING"
    assert len(statuses) == 3


def test_plain_clean_after_the_burn_keeps_the_sources_consolidating(
    archive, caplog,
):
    """The clean after the burn, before 'consolidate --deprecate', must not
    undo the consolidation."""
    cfg, db = archive
    rc, _prompt = _consolidate(cfg)
    assert rc == 0, caplog.text
    conn = get_connection(db)
    try:
        (vid,) = conn.execute(
            "SELECT volume_id FROM volumes WHERE label LIKE 'NEW%'"
        ).fetchone()
        force_status(conn, vid, "VERIFIED")
        add_volume_copy(conn, vid, "Home", commit=False)
        conn.commit()
    finally:
        conn.close()

    assert _clean(cfg) == 0, caplog.text
    statuses = _statuses(db)
    assert statuses["OLD_0"] == statuses["OLD_1"] == "CONSOLIDATING"


def test_split_drift_is_a_staging_failure_not_an_unexpected_error(
    archive, caplog,
):
    """#1157: drift in any active repository refuses the stage
    consolidate runs.  It is reported as a failed stage that changed
    nothing, with the drift text that says how to fix it, not as
    "Unexpected error" with a traceback hint."""
    cfg, db = archive
    text = Path(cfg).read_text().replace(
        "[defaults]\n",
        "[defaults]\nsplit = true\nsplit_threshold = 2\nsplit_shares = 3\n")
    Path(cfg).write_text(text)
    rc, _prompt = _consolidate(cfg)
    assert rc == 1
    assert "Staging failed: password split drift for repository" in caplog.text
    assert "The source volumes were not changed." in caplog.text
    assert "Unexpected error" not in caplog.text
    assert _statuses(db) == {"OLD_0": "VERIFIED", "OLD_1": "VERIFIED"}


# -- #1215: what is left of an undone consolidation, and a lost source --------

def _staged_consolidation(cfg: str, db, caplog) -> tuple[str, str]:
    """Consolidate OLD_0 and OLD_1 at Home; the session and new label."""
    rc, _prompt = _consolidate(cfg)
    assert rc == 0, caplog.text
    conn = get_connection(db)
    try:
        [(session_id, label)] = conn.execute(
            "SELECT sv.session_id, v.label FROM session_volumes sv "
            "JOIN volumes v USING (volume_id)").fetchall()
    finally:
        conn.close()
    caplog.clear()
    return session_id, label


def _strand(db, label: str) -> None:
    """Delete the consolidation's new volume as an LCSAS before
    v1.0.0-rc17 did: its sources stay CONSOLIDATING."""
    from lcsas.db.lifecycle import VolumeLifecycle

    conn = get_connection(db)
    try:
        VolumeLifecycle(conn).never_burned_deleted(
            get_volume_by_label(conn, label).volume_id)
        conn.commit()
    finally:
        conn.close()


def test_reconcile_names_and_releases_stranded_sources(archive, caplog):
    cfg, db = archive
    _session, label = _staged_consolidation(cfg, db, caplog)
    _strand(db, label)
    assert _statuses(db) == {"OLD_0": "CONSOLIDATING",
                             "OLD_1": "CONSOLIDATING"}

    assert main(["--config", cfg, "catalog", "reconcile"]) == 1
    assert "2 volume(s) are still CONSOLIDATING" in caplog.text
    assert "OLD_0, OLD_1" in caplog.text
    assert "'lcsas catalog reconcile --fix'" in caplog.text
    assert set(_statuses(db).values()) == {"CONSOLIDATING"}

    # Nothing is deleted, so nothing is asked.
    caplog.clear()
    with patch("builtins.input", side_effect=AssertionError("asked")):
        assert main(["--config", cfg, "catalog", "reconcile", "--fix"]) == 0
    assert ("Returned 2 consolidation source volume(s) to VERIFIED: "
            "OLD_0, OLD_1") in caplog.text
    assert set(_statuses(db).values()) == {"VERIFIED"}

    caplog.clear()
    assert main(["--config", cfg, "catalog", "reconcile"]) == 0
    assert "CONSOLIDATING" not in caplog.text


def test_reconcile_leaves_a_staged_consolidation_alone(archive, caplog):
    cfg, db = archive
    _staged_consolidation(cfg, db, caplog)
    assert main(["--config", cfg, "catalog", "reconcile", "--fix"]) == 0
    assert "still CONSOLIDATING" not in caplog.text
    assert _statuses(db)["OLD_0"] == "CONSOLIDATING"


def test_abort_does_not_say_the_sources_packs_are_unarchived(
    archive, caplog,
):
    """The packs of an aborted consolidation are still on its sources."""
    cfg, db = archive
    session_id, _label = _staged_consolidation(cfg, db, caplog)
    assert main(["--config", cfg, "session", "abort", session_id,
                 "--yes"]) == 0, caplog.text
    assert "0 pack(s)" in caplog.text
    assert "4 pack(s)" not in caplog.text


def test_losing_a_source_names_the_volume_that_waits(archive, caplog):
    """A stage leaves out packs a waiting volume holds, so the step is
    its burn, not another stage."""
    cfg, db = archive
    session_id, label = _staged_consolidation(cfg, db, caplog)
    assert main(["--config", cfg, "disc", "destroy", "--lost", "--yes",
                 "OLD_0", "Home"]) == 0
    text = caplog.text
    assert f"Home lacks 2 pack(s) that are on {label}, staged for Home" in text
    assert f"Burn session {session_id} ({label}): Burn it" in text
    assert "will burn them again" not in text
    assert "nothing needs burning" not in text
    assert "stage --for-location Home" not in text

    caplog.clear()
    assert main(["--config", cfg, "status"]) == 0
    [line] = [r.getMessage() for r in caplog.records
              if "recorded as lost" in r.getMessage()]
    assert "Home lacks 2 of their pack(s) that are staged for it" in line
    assert f"Burn session {session_id}" in line
    assert "stage --for-location Home" not in line


def test_losing_a_source_whose_packs_wait_for_another_place(archive, caplog):
    """Waiting for Vault, they do not come to Home: a stage for Home
    takes them again, a plain one leaves them out (#672)."""
    cfg, db = archive
    rc, _prompt = _consolidate(cfg, "--location", "Vault")
    assert rc == 0, caplog.text
    caplog.clear()
    assert main(["--config", cfg, "disc", "destroy", "--lost", "--yes",
                 "OLD_0", "Home"]) == 0
    assert "will burn them again" not in caplog.text
    assert "a plain 'lcsas stage' leaves them out" in caplog.text
    assert "stage --for-location Home" in caplog.text

    caplog.clear()
    assert main(["--config", cfg, "volume", "impact", "OLD_0"]) == 0
    assert "will burn them again" not in caplog.text
    assert "a plain 'lcsas stage' leaves them out" in caplog.text


def _vault_disc_too(db, label: str) -> None:
    conn = get_connection(db)
    try:
        add_volume_copy(conn, get_volume_by_label(conn, label).volume_id,
                        "Vault")
    finally:
        conn.close()


def test_losing_one_of_two_discs_names_the_volume_that_waits(archive, caplog):
    """The source stays in service at Vault; what Home lacks waits."""
    cfg, db = archive
    _vault_disc_too(db, "OLD_0")
    session_id, label = _staged_consolidation(cfg, db, caplog)
    assert main(["--config", cfg, "disc", "destroy", "--lost", "--yes",
                 "OLD_0", "Home"]) == 0
    assert f"Home lacks 2 pack(s) that are on {label}" in caplog.text
    assert f"Burn session {session_id}" in caplog.text
    assert "stage --for-location Home" not in caplog.text


def test_a_lost_source_whose_packs_another_place_holds(archive, caplog):
    """Its packs are on a volume at Vault as well: not on "no disc", but
    Home still needs the volume that waits."""
    cfg, db = archive
    conn = get_connection(db)
    try:
        twin = create_volume(
            conn, label="TWIN", uuid="uuid-twin", media_type="TEST_TINY",
            capacity_bytes=2_097_152, status="VERIFIED")
        old = get_volume_by_label(conn, "OLD_0").volume_id
        bulk_link_packs(conn, twin.volume_id, [
            int(r[0]) for r in conn.execute(
                "SELECT pack_id FROM volume_packs WHERE volume_id = ?",
                (old,)).fetchall()])
        add_volume_copy(conn, twin.volume_id, "Vault")
    finally:
        conn.close()
    session_id, label = _staged_consolidation(cfg, db, caplog)
    assert main(["--config", cfg, "disc", "destroy", "--lost", "--yes",
                 "OLD_0", "Home"]) == 0
    assert "nothing needs burning again" not in caplog.text
    assert "now on no disc in service" not in caplog.text
    assert f"Home lacks 2 pack(s) that are on {label}" in caplog.text
    assert f"Burn session {session_id}" in caplog.text


@pytest.mark.parametrize("how", [["destroy", "--lost"], ["deprecate"]])
def test_the_question_names_the_volume_that_waits(archive, caplog, how):
    cfg, db = archive
    _session, label = _staged_consolidation(cfg, db, caplog)
    with patch("builtins.input", return_value="no"):
        assert main(["--config", cfg, "disc", *how, "OLD_0", "Home"]) == 0
    assert (f"puts its packs on a new volume, except 2 that {label}, not "
            f"burned yet, holds already.") in caplog.text


def test_status_names_no_step_for_the_stage_running_now(archive, caplog):
    """#968: its volumes are being made; "abort it" would throw them away."""
    from lcsas.cli.commands.status import _lost_discs

    cfg, db = archive
    session_id, _label = _staged_consolidation(cfg, db, caplog)
    assert main(["--config", cfg, "disc", "destroy", "--lost", "--yes",
                 "OLD_0", "Home"]) == 0
    conn = get_connection(db)
    try:
        packs, step = _lost_discs(
            conn, {"session_id": session_id}).waiting["Home"]
        assert packs == 2
        assert "the stage running now" in step
        assert "abort" not in step
        assert "abort" in _lost_discs(conn, None).waiting["Home"][1]
    finally:
        conn.close()


def test_a_canceled_reconcile_releases_nothing(archive, caplog):
    """Stranded sources and a ghost: a cancel really changes nothing."""
    cfg, db = archive
    _session, label = _staged_consolidation(cfg, db, caplog)
    _strand(db, label)
    conn = get_connection(db)
    try:
        create_volume(conn, label="GHOST", uuid="uuid-ghost",
                      media_type="TEST_TINY", capacity_bytes=2_097_152,
                      status="STAGING")
        conn.execute("UPDATE volumes SET created_at = '2026-01-01 00:00:00' "
                     "WHERE label = 'GHOST'")
        conn.commit()
    finally:
        conn.close()
    fix = ["--config", cfg, "catalog", "reconcile", "--fix"]
    with patch("builtins.input", return_value="no"):
        assert main(fix) == 0
    assert "no changes made" in caplog.text
    assert "Returned" not in caplog.text
    assert _statuses(db) == {"GHOST": "STAGING", "OLD_0": "CONSOLIDATING",
                             "OLD_1": "CONSOLIDATING"}

    assert main([*fix, "--yes"]) == 0
    assert "Returned 2 consolidation source volume(s)" in caplog.text
    assert _statuses(db) == {"OLD_0": "VERIFIED", "OLD_1": "VERIFIED"}
