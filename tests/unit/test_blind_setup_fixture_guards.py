"""The blind fixture is checked before any agent runs (#829, #836, #828).

* #829: a failed fixture burn used to print "burned 0 data ISOs" and go on;
  setup now stops at the burn with its message, and a burn must make as
  many discs as the bin-packer planned.
* #836: verify.sh's thrash check allowed a fixed ``needed + 1`` distinct
  data discs.  On every rc9 layout it was either impossible to fail or
  failed a correct restore.  setup.py now computes the allowance from the
  layout it built, writes it to thrash_allowance.txt for verify.sh, and
  refuses a layout where it can never be exceeded, before the agent
  starts.  Since #1223 the allowance is the discs alpha needs and the
  newest (the agent puts that in first), and the other tenants' discs are
  burned first, so a sweep in label order goes over it.
* #828: split-key-docs is now set up as a split archive is (config split,
  recorded split, config-built meta disc), so its discs carry the
  PASSWORD_INFO.txt its prompt names.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

from lcsas.config.table_join import Reads, TableJoin
from lcsas.db.connection import get_connection
from lcsas.db.key_escrow import detect_escrow_drift, get_split_for_repo
from lcsas.db.packs import register_pack
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all
from lcsas.keyshare import (
    combine_mnemonics,
    decode_master_secret,
    extract_mnemonic,
    share_identifier,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
HARNESS = REPO_ROOT / "tests" / "e2e" / "cdemu_blind_restore"

_spec = importlib.util.spec_from_file_location("blind_setup", HARNESS / "setup.py")
assert _spec is not None and _spec.loader is not None
_setup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_setup)

_IDS = {
    "alpha": "6f1c0b9e-2d47-4a3e-9b85-0c7e4d2a1f36",
    "bravo": "d83a5e21-7c90-4f1b-a6e4-35b9c0d7e812",
}


def _labels(*numbers: int) -> list[str]:
    return [f"LCSAS_TEST_TINY_2026_{n:04d}" for n in numbers]


# --- #836: the thrash-check layout ---------------------------------------------


@pytest.mark.parametrize("alpha, total, tenants, named, verdict", [
    # The layout setup.py builds (#1223): the other tenants first.
    (tuple(range(3, 8)), 7, 2, True, None),
    (tuple(range(4, 10)), 9, 5, True, None),
    # Alpha on every disc but one, that one not the newest: a correct
    # restore inserts all of them.
    (tuple(range(1, 6)), 6, 2, True, "can never fail"),
    (tuple(range(1, 6)), 5, 2, True, "can never fail"),
    # Alpha on one disc: no disc swap to test.
    ((1,), 4, 2, True, "alpha fits on one disc"),
    # A single-tenant archive: every disc is alpha's; allowed.
    (tuple(range(1, 5)), 4, 1, True, None),
    # No catalog: the boxes name no disc, and the label-order sweep may
    # rightly insert every disc; allowed.
    (tuple(range(3, 8)), 7, 2, False, None),
])
def test_thrash_layout(alpha, total, tenants, named, verdict) -> None:
    problem = _setup._thrash_layout_problem(
        _labels(*alpha), _labels(*range(1, total + 1)), tenants,
        boxes_name_discs=named,
    )
    if verdict is None:
        assert problem is None, problem
    else:
        assert problem is not None and verdict in problem, problem


@pytest.mark.parametrize("alpha, total, named, allowed", [
    (tuple(range(3, 8)), 7, True, 5),     # the discs alpha needs
    ((1, 2, 3, 5), 9, True, 5),           # and the newest, put in first
    (tuple(range(1, 5)), 4, True, 4),     # single tenant: the newest is alpha's
    (tuple(range(3, 8)), 7, False, 7),    # no catalog: the in-order sweep
    ((1, 2, 3, 5), 9, False, 6),          # discs 1-5 plus the newest
])
def test_thrash_allowance(alpha, total, named, allowed) -> None:
    got = _setup._thrash_allowance(
        _labels(*alpha), _labels(*range(1, total + 1)), boxes_name_discs=named,
    )
    assert got == allowed


@pytest.mark.parametrize("variant, allowed, named", [
    ("", "5\n", "yes\n"), ("no-catalog", "7\n", "no\n"),
])
def test_check_thrash_layout_writes_the_allowance(
    monkeypatch, tmp_path, variant, allowed, named,
) -> None:
    monkeypatch.setenv("LCSAS_TENANT_COUNT", "2")
    monkeypatch.setenv("LCSAS_VARIANT", variant)
    monkeypatch.setattr(_setup, "FIXTURE", tmp_path)
    isos = [Path(f"/x/{label}.iso") for label in _labels(*range(1, 8))]
    _setup._check_thrash_layout(_labels(*range(3, 8)), isos)
    assert (tmp_path / "thrash_allowance.txt").read_text() == allowed
    assert (tmp_path / "boxes_name_discs.txt").read_text() == named


def test_verify_sh_reads_the_allowance_setup_writes() -> None:
    verify = (HARNESS / "verify.sh").read_text()
    assert "thrash_allowance.txt" in verify
    assert "NEEDED + 1" not in verify
    assert '"[[ $ACTUAL -le $ALLOWED ]]"' in verify
    assert "boxes_name_discs.txt" in verify


def test_the_newest_disc_counts_once_when_alpha_needs_it() -> None:
    assert _setup._thrash_allowance(_labels(3, 4, 5, 6), _labels(*range(1, 7))) == 4


def test_check_thrash_layout_stops_setup(monkeypatch) -> None:
    monkeypatch.setenv("LCSAS_TENANT_COUNT", "5")
    monkeypatch.setenv("LCSAS_VARIANT", "")
    isos = [Path(f"/x/{label}.iso") for label in _labels(*range(1, 11))]
    with pytest.raises(SystemExit, match="before any agent runs"):
        _setup._check_thrash_layout(_labels(*range(1, 10)), isos)


def test_the_other_tenants_are_burned_first() -> None:
    """The layout the check needs comes from the burn order (#1223): the
    other tenants' session, then alpha's, so the lowest labels are discs
    alpha never needs."""
    src = (HARNESS / "setup.py").read_text()
    body = src[src.index("def _burn_fixture"):src.index("def main")]
    rest = body.index('_run_burn_pipeline(conn, exclude="alpha")')
    alpha = body.index('_run_burn_pipeline(conn, repo="alpha")')
    checks = body.index("_check_thrash_layout(")
    assert rest < alpha < checks


def test_the_meta_disc_is_older_than_the_newest_data_disc() -> None:
    """The meta disc is built after alpha's first backup is burned and
    before its second backup (#1223 review): its latest backup of alpha
    is the older one, so a restore that does not read the newest data
    disc restores the older tree, and check 1 fails it."""
    src = (HARNESS / "setup.py").read_text()
    body = src[src.index("def _burn_fixture"):src.index("def main")]
    first = body.index('_run_burn_pipeline(conn, repo="alpha")')
    meta = body.index("_build_meta_iso()")
    second = body.index("_second_alpha_backup(conn)")
    second_burn = body.index('_run_burn_pipeline(conn, repo="alpha")', second)
    assert first < meta < second < second_burn


def test_other_tenants_fill_more_than_one_disc(monkeypatch) -> None:
    """Sizing only; the real disc count is checked by the setup itself.

    Since #811 the fixture sets no reserve: stage measures the disc
    metadata.  ``least`` is a lower bound of that measurement (the ISO's
    fixed part, the tier-3 reader and an empty catalog), so ``room`` is
    at least the pack space of a real disc.
    """
    import sqlite3

    from lcsas.config.media import MediaType
    from lcsas.db.schema import create_all
    from lcsas.restore.standalone_builder import build_standalone
    from lcsas.staging.metadata import (
        ISO_FIXED_BYTES,
        iso_file_bytes,
        live_catalog_bytes,
    )

    empty = sqlite3.connect(":memory:")
    create_all(empty)
    least = (ISO_FIXED_BYTES + iso_file_bytes(len(build_standalone().encode()))
             + iso_file_bytes(live_catalog_bytes(empty)))
    empty.close()
    monkeypatch.delenv("LCSAS_VARIANT", raising=False)
    for tenants in (2, 5):
        monkeypatch.setenv("LCSAS_TENANT_COUNT", str(tenants))
        reserve = max(_setup._fixture_config().metadata_reserve_bytes, least)
        room = MediaType.TEST_TINY.usable_bytes - reserve
        per_file = _setup._secondary_file_bytes(tenants)
        total = per_file * _setup.SECONDARY_FILES * (tenants - 1)
        assert total > room, (tenants, total, room)


# --- #829: a failed or short burn stops the setup -------------------------------


@pytest.fixture
def catalog(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("LCSAS_VARIANT", raising=False)
    monkeypatch.setenv("LCSAS_TENANT_COUNT", "2")
    for name in ("MIRROR", "STAGING", "SECRETS", "ISO_OUT"):
        path = tmp_path / name.lower()
        path.mkdir()
        monkeypatch.setattr(_setup, name, path)
    monkeypatch.setattr(_setup, "DB_PATH", tmp_path / "catalog.db")
    conn = get_connection(tmp_path / "catalog.db")
    create_all(conn)
    for name, repo_id in _IDS.items():
        register_repo(conn, repo_id, name, str(tmp_path / "mirror" / name))
    for i in range(8):
        register_pack(conn, f"{i:064x}", 300_000, _IDS["alpha"])
    for i in range(8, 10):
        register_pack(conn, f"{i:064x}", 300_000, _IDS["bravo"])
    conn.commit()
    yield conn
    conn.close()


def test_failed_burn_stops_setup_with_its_message(catalog, monkeypatch) -> None:
    def fail(*_a, **_k):
        raise ValueError(
            "ISO LCSAS_TEST_TINY_2026_0001.iso is 2,101,248 bytes, exceeds "
            "TEST_TINY capacity of 2,097,152 bytes"
        )

    monkeypatch.setattr(_setup, "burn_to_isos", fail)
    with pytest.raises(SystemExit) as info:
        _setup._run_burn_pipeline(catalog, repo="alpha")
    message = str(info.value)
    assert "exceeds TEST_TINY capacity" in message
    assert "alpha's packs" in message
    assert "before any agent runs" in message


def test_burn_must_make_the_planned_discs(catalog, monkeypatch) -> None:
    seen: dict[str, object] = {}

    def short(_orch, iso_out, *, media_type, pack_sha256s):
        seen["packs"] = list(pack_sha256s)
        iso = iso_out / "LCSAS_TEST_TINY_2026_0001.iso"
        iso.write_bytes(b"x")
        return [iso]

    monkeypatch.setattr(_setup, "burn_to_isos", short)
    with pytest.raises(SystemExit, match=r"made 1 data ISOs, but the "
                                         r"bin-packer planned [2-9]"):
        _setup._run_burn_pipeline(catalog, repo="alpha")
    # Only alpha's packs went into alpha's session.
    assert seen["packs"] == [f"{i:064x}" for i in range(8)]


def test_burned_fixture_check_refuses_leftover_packs(catalog) -> None:
    with pytest.raises(SystemExit, match="on no disc"):
        _setup._check_burned_fixture(catalog, [])


def test_burned_fixture_check_refuses_no_isos(tmp_path: Path) -> None:
    conn = get_connection(tmp_path / "empty.db")
    create_all(conn)
    try:
        with pytest.raises(SystemExit, match="do not match"):
            _setup._check_burned_fixture(conn, [])
    finally:
        conn.close()


def test_failed_burn_is_never_swallowed() -> None:
    src = (HARNESS / "setup.py").read_text()
    body = src[src.index("def _run_burn_pipeline"):src.index("def _check_burned_fixture")]
    assert "return []\n" not in body.split("burn_to_isos(", 1)[1], (
        "a burn failure must stop the setup, not return no ISOs"
    )
    assert re.search(r"except Exception as exc:\s+raise SystemExit", body)


# --- #828: split-key-docs is a real split archive --------------------------------

_SECRET = {"alpha": b"correct horse battery staple",
           "bravo": b"another long and random password"}


def test_split_key_docs_config_splits_every_tenant(monkeypatch) -> None:
    monkeypatch.setenv("LCSAS_VARIANT", "split-key-docs")
    monkeypatch.setenv("LCSAS_TENANT_COUNT", "2")
    config = _setup._fixture_config()
    assert config.key_split is True
    for name in ("alpha", "bravo"):
        assert config.repo_split(name) == (True, 2, 5)


def test_split_key_docs_records_the_cards_it_hands_out(
    catalog, tmp_path: Path, monkeypatch,
) -> None:
    monkeypatch.setenv("LCSAS_VARIANT", "split-key-docs")
    for name, secret in _SECRET.items():
        (_setup.SECRETS / f"{name}.pw").write_bytes(secret + b"\n")
    monkeypatch.setattr(_setup, "SPLIT_CARDS", tmp_path / "cards")

    _setup._record_splits(catalog)

    for name, secret in _SECRET.items():
        cards = sorted((tmp_path / "cards").glob(f"{name}-share-*-card.txt"))
        assert len(cards) == 2  # the quorum of the 5 printed
        mnemonics = [extract_mnemonic(c.read_text()) for c in cards]
        assert decode_master_secret(combine_mnemonics(mnemonics)) == secret
        record = get_split_for_repo(catalog, _IDS[name])
        assert record is not None
        assert (record.threshold, record.shares) == (2, 5)
        assert record.slip39_id == share_identifier(mnemonics[0])

    config = _setup._fixture_config()
    assert detect_escrow_drift(
        catalog, list(_IDS.values()), config_split=config.key_split,
        config_threshold=config.key_threshold,
        config_shares=config.key_shares, split_for=config.repo_split,
        config_names=TableJoin.of(
            catalog, config, reads=Reads.NONE).config_names(),
    ) is None


def test_split_variants_build_the_meta_disc_from_the_config() -> None:
    src = (HARNESS / "setup.py").read_text()
    body = src[src.index("def _build_meta_iso"):src.index("def _apply_variant_mutations")]
    assert 'in SPLIT_VARIANTS' in body
    assert "config=_fixture_config() if split else None" in body
    assert 'PASSWORD_INFO.txt' in body
    assert set(_setup.SPLIT_VARIANTS) == {"mixed-split", "split-key-docs"}


def test_split_key_docs_prompt_names_password_info() -> None:
    """The prompt sends the agent to PASSWORD_INFO.txt, which the split
    variants' config-built meta disc now carries."""
    prompt = (HARNESS / "agent_prompt_split_docs.txt").read_text()
    assert "PASSWORD_INFO" in prompt


# --- #1223 (g-blind-harness-5): the META disc's manifests check -----------------


def _sha(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def _manifested(folder: Path, files: dict[str, bytes]) -> Path:
    """*folder* holding *files*, and a MANIFEST.sha256 that lists them."""
    rows = []
    for rel, data in sorted(files.items()):
        (folder / rel).parent.mkdir(parents=True, exist_ok=True)
        (folder / rel).write_bytes(data)
        rows.append(f"{_sha(data)}  ./{rel}\n")
    (folder / "MANIFEST.sha256").write_text("".join(rows))
    return folder


def test_manifest_problems_is_sha256sum_c(tmp_path: Path) -> None:
    folder = _manifested(tmp_path, {"restore.sh": b"a", "tools/x": b"b"})
    assert _setup._manifest_problems(folder) == []
    (folder / "tools" / "x").write_bytes(b"changed")
    (folder / "restore.sh").unlink()
    assert _setup._manifest_problems(folder) == [
        "./restore.sh: FAILED open or read", "./tools/x: FAILED",
    ]
    assert _setup._manifest_problems(tmp_path / "none") == [
        f"{tmp_path / 'none' / 'MANIFEST.sha256'} is missing",
    ]


def test_drop_manifest_rows_drops_only_the_named(tmp_path: Path) -> None:
    folder = _manifested(tmp_path, {
        "scripts/restore.bat": b"bat", "scripts/restore.sh": b"sh",
        "bin/x86_64/lcsas-restore": b"elf",
    })
    (folder / "scripts" / "restore.bat").unlink()
    (folder / "bin" / "x86_64" / "lcsas-restore").unlink()
    _setup._drop_manifest_rows(folder / "MANIFEST.sha256", {
        "./scripts/restore.bat", "./bin/x86_64/lcsas-restore",
    })
    assert _setup._manifest_problems(folder) == []
    assert (folder / "MANIFEST.sha256").read_text() == (
        f"{_sha(b'sh')}  ./scripts/restore.sh\n"
    )


def test_tier_variants_say_which_binaries_they_removed(
    monkeypatch, tmp_path: Path,
) -> None:
    arch = tmp_path / "recovery" / "bin" / "x86_64-unknown-linux-musl"
    arch.mkdir(parents=True)
    for name in ("lcsas-restore", "rustic-static", "restic", "python3"):
        (arch / name).write_bytes(b"x")
    monkeypatch.setenv("LCSAS_VARIANT", "tier1-tier2-missing")
    removed = _setup._apply_variant_mutations(tmp_path)
    where = "recovery/bin/x86_64-unknown-linux-musl"
    assert sorted(removed) == [
        f"{where}/lcsas-restore", f"{where}/restic", f"{where}/rustic-static",
    ]
    assert (arch / "python3").is_file()
    monkeypatch.setenv("LCSAS_VARIANT", "")
    assert _setup._apply_variant_mutations(tmp_path) == []


def test_meta_build_rewrites_both_manifests_after_every_removal() -> None:
    """restore.bat went from the top only and its root manifest row
    stayed, so `sha256sum -c MANIFEST.sha256` (RESTORE.txt) failed on the
    fixture's META disc.  Now both copies go, and the manifests are put
    right after the variant's removals too, then checked."""
    src = (HARNESS / "setup.py").read_text()
    body = src[src.index("def _build_meta_iso"):src.index("def _apply_variant_mutations")]
    for rel in ('"recovery/scripts/restore_auto.sh"',
                '"recovery/scripts/restore.bat"', '"restore.bat"'):
        assert rel in body
    mutate = body.index("_apply_variant_mutations(META_STAGE)")
    drop = body.index("_drop_manifest_rows(")
    root = body.index("write_text(root_manifest(META_STAGE))")
    check = body.index("_manifest_problems(folder)")
    master = body.index("master_iso(")
    assert mutate < drop < root < check < master


# --- #1223 g-blind-harness-6: the disc checks no agent can change ----------
# verify.sh checked the META disc's contents and the newest data disc's
# BURN-08 notice on every run, after the agent had run and been paid
# for.  setup.py checks them now, before any agent runs.


def test_meta_stage_problem(tmp_path: Path) -> None:
    (tmp_path / "metadata").mkdir()
    assert _setup._meta_stage_problem(tmp_path) is None
    (tmp_path / "catalog.db").write_bytes(b"")
    assert "catalog.db" in _setup._meta_stage_problem(tmp_path)
    (tmp_path / "catalog.db").unlink()
    (tmp_path / "metadata").rmdir()
    assert "metadata/" in _setup._meta_stage_problem(tmp_path)


def test_start_here_problem() -> None:
    good = ("This disc's catalog was written BEFORE this disc was burned.\n"
            "For later copies, use the catalog on any NEWER disc.\n")
    assert _setup._start_here_problem(good) is None
    assert "BURN-08" in _setup._start_here_problem("")
    half = "This disc's catalog was written BEFORE this disc was burned.\n"
    assert "NEWER disc" in _setup._start_here_problem(half)


def test_meta_build_checks_the_stage_before_mastering() -> None:
    src = (HARNESS / "setup.py").read_text()
    body = src[src.index("def _build_meta_iso"):src.index("def _meta_stage_problem")]
    assert body.index("_meta_stage_problem(META_STAGE)") < body.index("master_iso(")


def test_newest_disc_is_checked_after_the_last_burn() -> None:
    src = (HARNESS / "setup.py").read_text()
    body = src[src.index("def _burn_fixture"):src.index("def main")]
    last_burn = body.rindex("_run_burn_pipeline(")
    assert last_burn < body.index("_check_newest_disc_discloses_staleness(iso_files)")


def test_verify_sh_reads_no_iso() -> None:
    """The three checks left verify.sh; it mounts nothing."""
    verify = (HARNESS / "verify.sh").read_text()
    assert "sudo mount" not in verify and "ro,loop" not in verify
    for gone in ("meta disc has no catalog.db", "meta disc has metadata/",
                 "discloses catalog staleness"):
        assert gone not in verify


def test_thrash_allowance_counts_every_disc_tier_2_fetches() -> None:
    """Tiers 2 and 2b gather every pack on the set's pack list (#1231),
    the older backup's too: a correct tier1-missing run inserts every
    disc holding an alpha pack, not only the ones the newest needs."""
    data = _labels(*range(1, 9))
    needed, every = _labels(4, 5, 7, 8), _labels(4, 5, 6, 7, 8)
    assert _setup._thrash_allowance(needed, data) == 4
    assert _setup._thrash_allowance(needed, data, fetched=every) == 5
    assert _setup._thrash_allowance(
        needed, data, boxes_name_discs=False, fetched=every) == 8
    # The other tenants' discs (1-3) still lie outside it.
    assert _setup._thrash_layout_problem(needed, data, 2, fetched=every) is None


def test_burn_fixture_passes_every_alpha_disc_to_the_thrash_check() -> None:
    src = (HARNESS / "setup.py").read_text()
    body = src[src.index("def _burn_fixture"):src.index("def main")]
    assert "every_alpha = _alpha_volume_labels()" in body
    assert "_check_thrash_layout(alpha_labels, iso_files, every_alpha)" in body
