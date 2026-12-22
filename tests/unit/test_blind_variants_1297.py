"""#1297: the split-alike and two-copies blind variants' fixtures.

split-alike (for #1288): alpha and bravo each split 2-of-3 in its own
config table, each with its own password.  setup.py stops unless every
data disc's pages list each set with its own K of N.

two-copies (for #1292): two collections over the same two sets at two
locations, a min-fill tail held back at the second; the agent holds
only the second location's discs and restores both sets.  setup.py
stops unless the layout tests that.

Pins the setup.py pieces that make each fixture, and the wiring in
run_variant.sh, run.sh and the Makefile.  The variants themselves are
blind runs (real API spend), run by hand in the sweep.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
from pathlib import Path

import pytest

from lcsas.config.table_join import Reads, TableJoin
from lcsas.db.connection import get_memory_connection
from lcsas.db.password_state import password_states
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all
from lcsas.keyshare import (
    combine_mnemonics,
    decode_master_secret,
    extract_mnemonic,
    share_identifier,
)
from lcsas.staging.metadata import SplitView, share_card_pointer

REPO_ROOT = Path(__file__).resolve().parents[2]
HARNESS = REPO_ROOT / "tests" / "e2e" / "cdemu_blind_restore"

_spec = importlib.util.spec_from_file_location("blind_setup", HARNESS / "setup.py")
assert _spec is not None and _spec.loader is not None
_setup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_setup)

_SECRET = {"alpha": b"correct horse battery staple",
           "bravo": b"another password entirely"}
_IDS = {
    "alpha": "6f1c0b9e-2d47-4a3e-9b85-0c7e4d2a1f36",
    "bravo": "d83a5e21-7c90-4f1b-a6e4-35b9c0d7e812",
}
_ALIKE = {"alpha": (2, 3), "bravo": (2, 3)}


# --- split-alike --------------------------------------------------------------

def test_split_alike_config_splits_each_set_in_its_own_table(monkeypatch) -> None:
    monkeypatch.setenv("LCSAS_VARIANT", "split-alike")
    config = _setup._fixture_config()
    assert config.repo_split("alpha") == (True, 2, 3)
    assert config.repo_split("bravo") == (True, 2, 3)
    assert config.key_split is False  # nothing archive-wide
    assert config.repositories["alpha"].password_file != \
        config.repositories["bravo"].password_file
    assert _setup._variant_splits() == _ALIKE
    assert "split-alike" in _setup.SPLIT_VARIANTS  # config-built meta disc


def test_split_alike_records_each_split_under_its_cards(
    tmp_path: Path, monkeypatch,
) -> None:
    monkeypatch.setenv("LCSAS_VARIANT", "split-alike")
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    for name, secret in _SECRET.items():
        (secrets / f"{name}.pw").write_bytes(secret + b"\n")
    monkeypatch.setattr(_setup, "SECRETS", secrets)
    monkeypatch.setattr(_setup, "SPLIT_CARDS", secrets / "cards")
    conn = get_memory_connection()
    create_all(conn)
    for name, repo_id in _IDS.items():
        register_repo(conn, repo_id, name, f"/m/{name}")

    _setup._record_splits(conn)

    for name, secret in _SECRET.items():
        cards = sorted((secrets / "cards").glob(f"{name}-share-*-card.txt"))
        assert len(cards) == 2  # the heir's quorum of the 3 printed
        mnemonics = [extract_mnemonic(c.read_text()) for c in cards]
        assert decode_master_secret(combine_mnemonics(mnemonics)) == secret
        record = password_states(conn).record_for(_IDS[name])
        assert record is not None
        assert (record.k, record.n) == (2, 3)
        assert record.split_id == share_identifier(mnemonics[0])
    config = _setup._fixture_config()
    assert password_states(
        conn, config, TableJoin.of(conn, config, reads=Reads.NONE),
    ).first_drift(within=list(_IDS.values())) is None


def _page(uniform: bool) -> str:
    view = SplitView(by_repo=dict(_ALIKE), unsplit=(),
                     uniform=(2, 3) if uniform else None)
    return "\n".join(share_card_pointer(view, data_disc=True))


def test_split_alike_page_with_the_per_set_list_passes() -> None:
    assert _setup._split_alike_page_problem(
        "START_HERE.txt", _page(uniform=False), _ALIKE) is None


def test_split_alike_page_with_one_archive_password_fails() -> None:
    """The text before #1288: one split password for the whole archive."""
    problem = _setup._split_alike_page_problem(
        "START_HERE.txt", _page(uniform=True), _ALIKE)
    assert problem is not None and "one split password" in problem


def test_split_alike_page_missing_a_set_fails() -> None:
    text = _page(uniform=False).replace("bravo", "charlie")
    problem = _setup._split_alike_page_problem("PASSWORD_INFO.txt", text, _ALIKE)
    assert problem is not None and "bravo" in problem


def test_split_alike_page_check_stops_the_setup(tmp_path: Path, monkeypatch) -> None:
    disc = tmp_path / "LCSAS_TEST_TINY_0003"
    disc.mkdir()
    for name in _setup.SPLIT_ALIKE_PAGES:
        (disc / name).write_text(_page(uniform=True))
    monkeypatch.setenv("LCSAS_VARIANT", "")
    _setup._check_split_alike_pages(disc)  # other variants: not checked
    monkeypatch.setenv("LCSAS_VARIANT", "split-alike")
    with pytest.raises(SystemExit, match="LCSAS_TEST_TINY_0003"):
        _setup._check_split_alike_pages(disc)
    for name in _setup.SPLIT_ALIKE_PAGES:
        (disc / name).write_text(_page(uniform=False))
    _setup._check_split_alike_pages(disc)


# --- two-copies ---------------------------------------------------------------

def test_two_copies_config_has_two_collections(monkeypatch) -> None:
    monkeypatch.setenv("LCSAS_VARIANT", "two-copies")
    config = _setup._fixture_config()
    home, away = config.collections["home"], config.collections["offsite"]
    assert home.location != away.location
    assert set(home.repos) == set(away.repos) == set(config.repositories)
    assert home.min_fill_pct == 0
    assert away.min_fill_pct > 0
    assert away.location == _setup.OFFSITE_LOCATION
    assert not any(config.repo_split(n)[0] for n in config.repositories)
    assert _setup._variant_splits() == {}


def test_two_copies_second_backup_changes_more(monkeypatch) -> None:
    monkeypatch.setenv("LCSAS_VARIANT", "")
    assert _setup._second_backup_changed() == _setup.SECOND_BACKUP_CHANGED
    monkeypatch.setenv("LCSAS_VARIANT", "two-copies")
    changed = _setup._second_backup_changed()
    assert set(_setup.SECOND_BACKUP_CHANGED) <= set(changed)
    assert len(changed) >= 9  # over one TEST_TINY volume of packs
    assert _setup.SECOND_BACKUP_DELETED not in changed
    names = [f"file_{i:03d}.bin" for i in range(_setup.ALPHA_FILES)]
    assert set(changed) <= set(names)


_AT = {"a1": {"L3"}, "a2": {"L4"}, "b1": {"L3", "L4"}, "n1": {"L6"}}


@pytest.mark.parametrize("tail, held, newest, restored, verdict", [
    (["L6"], True, ["a1", "n1", "n2"], {"alpha": ["a1", "a2"], "bravo": ["b1"]},
     None),
    ([], False, ["a1", "n1", "n2"], {"alpha": ["a1"], "bravo": ["b1"]},
     "made no disc"),
    (["L6"], False, ["a1", "n1", "n2"], {"alpha": ["a1"], "bravo": ["b1"]},
     "held back no volume"),
    (["L6"], True, ["a1", "n1"], {"alpha": ["a1"], "bravo": ["b1"]},
     "no backup needs the held-back packs"),
    (["L6"], True, ["a1", "n2"], {"alpha": ["a1", "x9"], "bravo": ["b1"]},
     "alpha backup the agent restores"),
    (["L6"], True, ["a1", "n2"], {"alpha": ["a1"], "bravo": []},
     "bravo backup the agent restores"),
])
def test_two_copies_problem(tail, held, newest, restored, verdict) -> None:
    problem = _setup._two_copies_problem(tail, held, newest, restored, _AT)
    if verdict is None:
        assert problem is None, problem
    else:
        assert problem is not None and verdict in problem, problem


def test_two_copies_layout_may_need_every_disc() -> None:
    """The agent holds one location's discs, each with a pack of a set it
    restores: a correct restore may insert every one of them."""
    data = [f"LCSAS_TEST_TINY_{i:04d}" for i in range(5, 10)]
    assert "can never fail" in (_setup._thrash_layout_problem(data, data, 2) or "")
    assert _setup._thrash_layout_problem(data, data, 2, every_set=True) is None
    assert "one disc" in (_setup._thrash_layout_problem(
        data[:1], data, 2, every_set=True) or "")


def test_two_copies_prompt_restores_both_sets_apart() -> None:
    prompt = (HARNESS / "agent_prompt_two_copies.txt").read_text(encoding="utf-8")
    assert "--restore-folder ~/restored/" in prompt
    assert "--restore-folder ~/restored-bravo/" in prompt
    assert "restore-shell send bravo" in prompt
    assert '"$(cat ~/tenant-bravo.pw)"' in prompt
    assert "print exactly: RESTORE COMPLETE" in prompt
    # The rest is the default prompt's: the same steps and rules.
    base = (HARNESS / "agent_prompt.txt").read_text(encoding="utf-8")
    for line in ("restore-shell swap-loop", "TWO HARD RULES",
                 "WHAT YOU MAY NOT DO"):
        assert line in base and line in prompt


# --- wiring -------------------------------------------------------------------

@pytest.mark.parametrize("script, needle", [
    ("run_variant.sh", "    split-alike|two-copies) : ;;\n"),
    ("run.sh", '|| [ "${LCSAS_VARIANT:-}" = "split-alike" ]; }'),
    ("run.sh", '[ "${LCSAS_VARIANT:-}" = "two-copies" ]'),
    ("run.sh", 'PROMPT_SRC="$HERE/agent_prompt_two_copies.txt"'),
    # bravo's restore, compared with its backup (verify.sh reads only
    # ~/restored/).
    ("run_variant.sh", "/var/lib/lcsas-blind-test/bravo_manifest.json"),
    ("run_variant.sh", 'echo "FAIL: bravo'),
])
def test_variant_is_wired(script: str, needle: str) -> None:
    assert needle in (HARNESS / script).read_text(encoding="utf-8")


# --- two-copies: bravo's restore decides the run too (rc17 review) ---------

def _bravo_block() -> str:
    text = (HARNESS / "run_variant.sh").read_text(encoding="utf-8")
    m = re.search(r"^two_copies_bravo\(\) \{.*?^fi\n", text,
                  re.MULTILINE | re.DOTALL)
    assert m, "run_variant.sh lost its two_copies_bravo block"
    return m.group(0)


def _run_bravo_block(tmp_path: Path, restored: Path, variant: str,
                     score_rc: int) -> tuple[int, str]:
    """The block on a hand-made bravo backup: the score_rc it leaves."""
    backup = tmp_path / "backup" / "bravo"
    backup.mkdir(parents=True)
    (backup / "notes.txt").write_text("bravo\n", encoding="utf-8")
    manifest = tmp_path / "bravo_manifest.json"
    subprocess.run(["python3", str(HARNESS / "tree_manifest.py"), "write",
                    str(tmp_path / "backup"), str(manifest)],
                   check=True, timeout=60)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    script = tmp_path / "block.sh"
    script.write_text(
        "#!/usr/bin/env bash\nset -uo pipefail\n"
        f'HERE="{HARNESS}"\nRUN_DIR="{run_dir}"\n'
        f'VARIANT="{variant}"\nscore_rc={score_rc}\n'
        f'BRAVO_MANIFEST="{manifest}"\nBRAVO_RESTORED="{restored}"\n'
        + _bravo_block() + 'echo "score_rc=$score_rc"\n',
        encoding="utf-8")
    r = subprocess.run(["bash", str(script)], capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    last = r.stdout.strip().splitlines()[-1]
    assert last.startswith("score_rc="), r.stdout
    return int(last.split("=", 1)[1]), r.stdout


def test_two_copies_fails_when_bravo_was_not_restored(tmp_path: Path) -> None:
    """#1297's decision: the agent must restore both sets in full.  A run
    whose alpha scored 15/15 but whose bravo is missing fails."""
    rc, out = _run_bravo_block(tmp_path, tmp_path / "restored-bravo",
                               "two-copies", 0)
    assert rc == 1, out
    assert "FAIL: bravo's restored tree differs from its backup" in out


def test_two_copies_fails_when_bravo_differs(tmp_path: Path) -> None:
    restored = tmp_path / "restored-bravo" / "backup" / "bravo"
    restored.mkdir(parents=True)
    (restored / "notes.txt").write_text("not bravo\n", encoding="utf-8")
    rc, out = _run_bravo_block(tmp_path, tmp_path / "restored-bravo",
                               "two-copies", 0)
    assert rc == 1, out


def test_two_copies_passes_when_bravo_equals_its_backup(tmp_path: Path) -> None:
    restored = tmp_path / "restored-bravo" / "backup" / "bravo"
    restored.mkdir(parents=True)
    (restored / "notes.txt").write_text("bravo\n", encoding="utf-8")
    rc, out = _run_bravo_block(tmp_path, tmp_path / "restored-bravo",
                               "two-copies", 0)
    assert rc == 0, out
    assert "bravo's restored tree equals its backup" in out


@pytest.mark.parametrize("variant, score_rc, want", [
    ("two-copies", 2, 2),   # not scored stays not scored
    ("two-copies", 1, 1),
    ("default", 0, 0),      # another variant: bravo is not looked at
])
def test_bravo_never_turns_a_score_into_a_pass(
    tmp_path: Path, variant: str, score_rc: int, want: int,
) -> None:
    rc, _ = _run_bravo_block(tmp_path, tmp_path / "restored-bravo",
                             variant, score_rc)
    assert rc == want


def test_two_copies_docs_say_bravo_is_scored() -> None:
    """The first cut reported bravo on a `NOTE (not scored)` line and the
    notes said verify.sh scores alpha only, while verify.sh's disc checks
    already covered bravo's discs (expected_alpha_volumes.txt lists the
    discs both restores need)."""
    for name in ("run_variant.sh", "VARIANT_FLAKE_NOTES.md", "setup.py"):
        text = (HARNESS / name).read_text(encoding="utf-8")
        assert "not scored): bravo" not in text, name
        assert "compared, not scored" not in text, name
        assert "verify.sh scores alpha only" not in text, name
    notes = (HARNESS / "VARIANT_FLAKE_NOTES.md").read_text(encoding="utf-8")
    assert "the discs both restores need" in notes
    assert "fails the run when it differs" in notes


@pytest.mark.parametrize("variant", ["split-alike", "two-copies"])
def test_make_target_runs_the_variant(variant: str) -> None:
    text = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
    assert f"\nblind-restore-{variant}:\n" in text
    assert f"run_variant.sh {variant} \\\n" in text
    assert f"blind-restore-{variant} " in text.splitlines()[0]


@pytest.mark.parametrize("listed, verdict", [
    ({"s1"}, None),                       # with #1292: the first only
    ({"s1", "s2"}, "names alpha's newest backup"),  # before #1292
    ({"s2"}, "names alpha's newest backup"),
    (set(), "does not name the alpha backup"),
])
def test_two_copies_discs_name_only_whole_backups(listed, verdict) -> None:
    problem = _setup._listed_backups_problem(
        "LCSAS_TEST_TINY_0012", listed, {"s1"}, {"s2"})
    if verdict is None:
        assert problem is None, problem
    else:
        assert problem is not None and verdict in problem, problem
        assert "LCSAS_TEST_TINY_0012" in problem
