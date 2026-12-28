r"""restore.bat --snapshot ID, and LCSAS_BACKUP_SET with one set, under wine (#807, #802).

* ``restore.bat --snapshot ID`` restores that snapshot (tier 1 gets
  ``--snapshot ID``, not ``latest``); an ID with anything but 0-9 and
  a-f is refused with exit 2 before any question.
* LCSAS_BACKUP_SET naming no set stops with the list of sets, with ONE set
  too (restore.sh restored the lone set whatever the name, #802).

Coarse, like test_restore_bat_wine_smoke (whose prefix helpers this
uses); the truth source is windows-e2e on a real runner.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from tests.recovery_hardening._diff_helpers import non_marker_files
from tests.recovery_hardening.test_restore_bat_wine_smoke import (
    REPO_ROOT,
    RESTORE_EXE,
    TIMEOUT,
    _init_prefix,
    _make_meta_tree,
    _map_drive,
    _require_working_wineboot,  # noqa: F401  (autouse: skip a stuck wine)
    _stop_test_wineserver,  # noqa: F401  (autouse: remove each prefix)
    pytestmark,  # noqa: F401  (the wine/skip marks apply here too)
)


def _run(env: dict[str, str], args: list[str], stdin_data: str,
         **extra: str) -> subprocess.CompletedProcess[str]:
    run_env = {
        **env,
        "LCSAS_NO_RELOCATE": "1",
        "LCSAS_PLATFORM": "x86_64-pc-windows-gnu",
        "LCSAS_NEWEST_DISC_PROMPT": "0",
        **extra,
    }
    return subprocess.run(
        ["wine", "cmd", "/c", "E:\\recovery\\scripts\\restore.bat", *args],
        input=stdin_data, env=run_env, capture_output=True, text=True,
        timeout=TIMEOUT,
    )


def _built_meta(tmp_path: Path) -> tuple[dict[str, str], Path, str]:
    """E: = a meta tree whose set holds one snapshot of proof.txt
    (password "test"); returns the env, the tree and the snapshot id."""
    if not RESTORE_EXE.is_file():
        pytest.skip(f"{RESTORE_EXE} not present")
    sys.path.insert(0, str(REPO_ROOT / "recovery" / "tests"))
    import test_e2e  # sibling fixture builder

    repo = tmp_path / "repo-src"
    snap = test_e2e.build_repo(repo, "test", {"proof.txt": b"snapshot proof\n"})
    prefix = tmp_path / "wineprefix"
    env = _init_prefix(prefix)
    meta = tmp_path / "meta"
    _make_meta_tree(meta, repo_src=repo)
    _map_drive(prefix, "e", meta)
    return env, meta, snap


def test_snapshot_flag_restores_that_snapshot(tmp_path: Path) -> None:
    env, meta, snap = _built_meta(tmp_path)
    res = _run(env, ["--snapshot", snap[:8]], "E:\\restored\n", LCSAS_PASSWORD="test")
    out = res.stdout + res.stderr
    assert res.returncode == 0, f"rc={res.returncode}\n{out}"
    assert "proof.txt" in {p.name for p in non_marker_files(meta / "restored")}, out


def test_the_end_counts_the_restored_files_only(tmp_path: Path) -> None:
    """#1303: one file and one pipe, which Windows cannot make: the
    restore ends well with a RESTORE_FAILURES.txt, and the end said "2
    files": it counted that list."""
    from tests.unit.tier3_repo_builder import PASSWORD, RawNode, build_repo

    if not RESTORE_EXE.is_file():
        pytest.skip(f"{RESTORE_EXE} not present")
    repo = build_repo(tmp_path, {"proof.txt": b"count proof\n",
                                 "pipe": RawNode({"type": "fifo", "mode": 0o644})})
    prefix = tmp_path / "wineprefix"
    env = _init_prefix(prefix)
    meta = tmp_path / "meta"
    _make_meta_tree(meta, repo_src=repo)
    _map_drive(prefix, "e", meta)
    res = _run(env, [], "E:\\restored\n", LCSAS_PASSWORD=PASSWORD.decode())
    out = res.stdout + res.stderr
    assert res.returncode == 0, out
    assert (meta / "restored" / "RESTORE_FAILURES.txt").is_file(), out
    assert "Restore complete.  1 file restored to:" in out, out


def test_snapshot_flag_of_no_snapshot_is_said_before_tier_1(tmp_path: Path) -> None:
    """An id the set has no snapshot for: up to rc11 tier 1 was asked for
    it and failed, and the way to carry on carried the same id.  Since
    #966 the list of snapshots says so first: exit 1, tier 1 not run,
    nothing restored."""
    env, meta, snap = _built_meta(tmp_path)
    assert not snap.startswith("0000aaaa")
    res = _run(env, ["--snapshot", "0000aaaa"], "E:\\restored\n", LCSAS_PASSWORD="test")
    out = res.stdout + res.stderr
    assert "No snapshot of" in out and "starts with 0000aaaa" in out, out
    assert "[tier 1] running" not in out, out
    assert res.returncode == 1, out
    assert "restored to" not in out, out
    restored = meta / "restored"
    assert not restored.exists() or not non_marker_files(restored), out


def test_the_start_of_two_ids_is_said_before_tier_1(tmp_path: Path) -> None:
    """#1219: as restore.sh.  It ended as a restore that stopped, and
    "Resume LCSAS restore.bat" carried the same id.  The start of one id
    restores that snapshot, though the text is elsewhere in the list
    too (in a date, or inside another id)."""
    from tests.unit.tier3_repo_builder import PASSWORD, build_repo

    if not RESTORE_EXE.is_file():
        pytest.skip(f"{RESTORE_EXE} not present")
    # 17 ids: two of them start with the same one of 16 letters.
    repo = build_repo(tmp_path, {"proof.txt": b"snapshot proof\n"}, snapshots=[
        {"time": f"2026-01-{d:02}T10:30:00.000000000Z", "paths": ["/home/test"],
         "hostname": "testhost"} for d in range(1, 18)])
    ids = sorted(p.name for p in (repo / "snapshots").iterdir())
    assert len(ids) == 17
    several = next(a[0] for a, b in zip(ids, ids[1:], strict=False) if a[0] == b[0])
    one = next(i[:n] for n in range(1, 9) for i in ids
               if sum(j.startswith(i[:n]) for j in ids) == 1
               and any(i[:n] in j[1:8] for j in ids))
    prefix = tmp_path / "wineprefix"
    env = _init_prefix(prefix)
    meta = tmp_path / "meta"
    _make_meta_tree(meta, repo_src=repo)
    _map_drive(prefix, "e", meta)

    res = _run(env, ["--snapshot", several], "E:\\restored\n",
               LCSAS_PASSWORD=PASSWORD.decode())
    out = res.stdout + res.stderr
    assert "More than one snapshot of" in out and f"starts with {several}." in out, out
    assert "[tier 1] running" not in out, out
    assert "To carry on" not in out, out
    assert res.returncode == 1, out

    res = _run(env, ["--snapshot", one], "E:\\restored2\n",
               LCSAS_PASSWORD=PASSWORD.decode())
    out = res.stdout + res.stderr
    assert res.returncode == 0, out
    assert "proof.txt" in {p.name for p in non_marker_files(meta / "restored2")}, out


@pytest.mark.parametrize("snap", ["a1b2&echo HACKED", "not-hex", ""])
def test_a_bad_snapshot_id_exits_2_before_any_question(tmp_path: Path, snap: str) -> None:
    prefix = tmp_path / "wineprefix"
    env = _init_prefix(prefix)
    meta = tmp_path / "meta"
    _make_meta_tree(meta)
    _map_drive(prefix, "e", meta)
    args = ["--snapshot", snap] if snap else ["--snapshot"]
    res = _run(env, args, "\n\n\n")
    out = res.stdout + res.stderr
    assert res.returncode == 2, f"rc={res.returncode}\n{out}"
    assert "--snapshot needs a snapshot id" in out, out
    assert "HACKED" not in out, out
    assert "Restore to which folder" not in out, out


def test_an_unknown_lcsas_repo_with_one_set_is_refused(tmp_path: Path) -> None:
    prefix = tmp_path / "wineprefix"
    env = _init_prefix(prefix)
    meta = tmp_path / "meta"
    _make_meta_tree(meta)
    _map_drive(prefix, "e", meta)
    res = _run(env, [], "\n\n\n", LCSAS_BACKUP_SET="no-such-set")
    out = res.stdout + res.stderr
    assert res.returncode == 1, f"rc={res.returncode}\n{out}"
    assert "is not among the backup sets" in out, out
    assert "[1] repo" in out, out
    assert "Restore to which folder" not in out, out
