"""Hardening test #3: restore.sh repo discovery on canonical layouts.

Before this commit the script only looked at `${RECOVERY}/repo/{keys,
index}` and `${RECOVERY}/{keys,index}` — neither of which the
production meta disc actually ships.  Modern meta discs ship per-tenant
repos under `${RECOVERY}/../metadata/<tenant>/{keys,index}` and rely on
the operator mounting a data disc at `/mnt` (Linux) or `/Volumes/*`
(macOS) when packs span multiple discs.

This test exercises every layout the script must support:

  • single-tenant at $RECOVERY/metadata/<one>/ → auto-pick.
  • multi-tenant at $RECOVERY/metadata/{alpha,bravo}/ + LCSAS_BACKUP_SET env
    → pick by name.
  • multi-tenant at $RECOVERY/metadata/{alpha,bravo}/ + no LCSAS_BACKUP_SET
    and stdin closed → exit 1, list both candidates in stderr.
  • legacy $RECOVERY/repo/{keys,index} → back-compat works.

Each case uses a stub `lcsas-restore` that prints its argv to stdout
and exits 0 — we read `--repo X` out of that to confirm the script
picked the right repo.

What this catches:
  - Future "simplification" of the discovery logic that breaks back-compat
    with /repo/ legacy layouts (the retired restore_legacy.sh's repos).
  - Forgetting to add a new search path when the production layout
    changes (e.g. /run/media/$USER/* on systemd-mount).
  - LCSAS_BACKUP_SET env getting renamed without updating discovery.
"""

from __future__ import annotations

import os
import subprocess
import textwrap
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
RESTORE_SH = REPO_ROOT / "recovery" / "scripts" / "restore.sh"

# Default rust-triple the C build chooses on Linux x86_64; matches
# what restore.sh picks there.  Tests run on the host arch so this is
# the only target we need a stub for.
HOST_TARGET = "x86_64-unknown-linux-musl"


def _make_repo_skeleton(root: Path, name: str) -> Path:
    """Make a minimal restic-format-shaped repo dir at root/<name>."""
    repo = root / name
    (repo / "keys").mkdir(parents=True)
    (repo / "index").mkdir()
    (repo / "data").mkdir()
    (repo / "snapshots").mkdir()
    (repo / "keys" / "stub_key").write_text("stub")
    # #1313: a copy on a labelled data disc that lists no backup is not
    # used (the script asks for another disc), so each copy lists one.
    (repo / "snapshots" / "stub_snapshot").write_text("stub")
    return repo


def _install_stub_binary(recovery: Path, target: str, name: str) -> Path:
    """Install a stub recovery binary at `recovery/bin/<target>/<name>`.

    The stub just prints its argv to stdout (one arg per line, prefixed
    `ARG: `) so tests can assert the script invoked it with the
    expected flags.  It exits 0.
    """
    bin_dir = recovery / "bin" / target
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub = bin_dir / name
    stub.write_text(textwrap.dedent("""\
        #!/bin/sh
        for a in "$@"; do printf 'ARG: %s\\n' "$a"; done
        exit 0
    """))
    stub.chmod(0o755)
    return stub


def _run_restore(recovery: Path, target_dir: Path, env: dict[str, str],
                 password: str = "stub", repo_input: str | None = None,
                 ) -> subprocess.CompletedProcess:
    """Run restore.sh with the explicit RECOVERY_ROOT TARGET_DIR form.

    Feeds repo selection (if any) first, then password.  Tests
    isolate the script from real mounted media by setting
    LCSAS_MOUNT_DIRS="" so /Volumes /media /mnt aren't scanned.
    """
    stdin = ""
    if repo_input is not None:
        stdin += repo_input + "\n"
    stdin += password + "\n"
    full_env = {**os.environ, "LCSAS_MOUNT_DIRS": "", **env}
    return subprocess.run(
        ["sh", str(RESTORE_SH), "--restore-folder", str(target_dir), str(recovery)],
        input=stdin, capture_output=True, text=True,
        env=full_env, timeout=15,
    )


def _stub_args(stdout: str) -> list[str]:
    """Extract the ARG: lines printed by the stub binary."""
    return [
        line.removeprefix("ARG: ")
        for line in stdout.splitlines()
        if line.startswith("ARG: ")
    ]


def _arg_value(args: list[str], flag: str) -> str | None:
    """Return the value of `--flag X` in the arg list, or None."""
    for i, a in enumerate(args):
        if a == flag and i + 1 < len(args):
            return args[i + 1]
    return None


# ── Single-tenant ────────────────────────────────────────────────────


def test_single_tenant_metadata_dir_is_found(tmp_path: Path) -> None:
    recovery = tmp_path / "recovery"
    recovery.mkdir()
    _install_stub_binary(recovery, HOST_TARGET, "lcsas-restore")
    repo = _make_repo_skeleton(recovery / "metadata", "alpha")
    target = tmp_path / "restored"

    res = _run_restore(recovery, target, env={})
    assert res.returncode == 0, (
        f"restore.sh failed for single-tenant layout.\n"
        f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    )
    args = _stub_args(res.stdout)
    assert _arg_value(args, "--repo") == str(repo), (
        f"--repo passed to tier-1 was {_arg_value(args, '--repo')!r}, "
        f"expected {str(repo)!r}.  stub argv: {args}"
    )


# ── Multi-tenant ─────────────────────────────────────────────────────


def test_multi_tenant_env_var_selects(tmp_path: Path) -> None:
    recovery = tmp_path / "recovery"
    recovery.mkdir()
    _install_stub_binary(recovery, HOST_TARGET, "lcsas-restore")
    alpha = _make_repo_skeleton(recovery / "metadata", "alpha")
    _make_repo_skeleton(recovery / "metadata", "bravo")
    target = tmp_path / "restored"

    res = _run_restore(recovery, target, env={"LCSAS_BACKUP_SET": "alpha"})
    assert res.returncode == 0, res.stderr
    args = _stub_args(res.stdout)
    assert _arg_value(args, "--repo") == str(alpha), (
        f"LCSAS_BACKUP_SET=alpha should pick {alpha!r}; got "
        f"{_arg_value(args, '--repo')!r}."
    )


def test_multi_tenant_prompt_selects(tmp_path: Path) -> None:
    """When LCSAS_BACKUP_SET is unset, the script should prompt and accept
    the tenant name interactively (matching the human-in-chair UX)."""
    recovery = tmp_path / "recovery"
    recovery.mkdir()
    _install_stub_binary(recovery, HOST_TARGET, "lcsas-restore")
    _make_repo_skeleton(recovery / "metadata", "alpha")
    bravo = _make_repo_skeleton(recovery / "metadata", "bravo")
    target = tmp_path / "restored"

    res = _run_restore(recovery, target, env={}, repo_input="bravo")
    assert res.returncode == 0, res.stderr
    args = _stub_args(res.stdout)
    assert _arg_value(args, "--repo") == str(bravo), (
        f"Interactive choice 'bravo' should pick {bravo!r}; got "
        f"{_arg_value(args, '--repo')!r}."
    )


def test_multi_tenant_invalid_lcsas_repo_errors(tmp_path: Path) -> None:
    recovery = tmp_path / "recovery"
    recovery.mkdir()
    _install_stub_binary(recovery, HOST_TARGET, "lcsas-restore")
    _make_repo_skeleton(recovery / "metadata", "alpha")
    _make_repo_skeleton(recovery / "metadata", "bravo")
    target = tmp_path / "restored"

    res = _run_restore(recovery, target, env={"LCSAS_BACKUP_SET": "charlie"})
    assert res.returncode != 0
    # The error message should name what's available.
    assert "alpha" in res.stderr and "bravo" in res.stderr, (
        f"error message must list available tenants; got:\n{res.stderr}"
    )


# ── Legacy back-compat ───────────────────────────────────────────────


def test_legacy_repo_dir_still_works(tmp_path: Path) -> None:
    """${RECOVERY}/repo/{keys,index} is the legacy layout used by the
    retired restore_legacy.sh and the per-disc 'restic-style' assembly some
    operators do by hand.  Discovery must keep finding it."""
    recovery = tmp_path / "recovery"
    recovery.mkdir()
    _install_stub_binary(recovery, HOST_TARGET, "lcsas-restore")
    repo = _make_repo_skeleton(recovery, "repo")
    target = tmp_path / "restored"

    res = _run_restore(recovery, target, env={})
    assert res.returncode == 0, res.stderr
    args = _stub_args(res.stdout)
    assert _arg_value(args, "--repo") == str(repo), (
        f"legacy /repo/ layout was not picked; got "
        f"{_arg_value(args, '--repo')!r}"
    )


# ── Empty case ───────────────────────────────────────────────────────


def test_no_repos_fails_with_actionable_error(tmp_path: Path) -> None:
    """Zero repos under the recovery tree → exit 1 with a hint about
    inserting a data disc."""
    recovery = tmp_path / "recovery"
    recovery.mkdir()
    _install_stub_binary(recovery, HOST_TARGET, "lcsas-restore")
    target = tmp_path / "restored"

    res = _run_restore(recovery, target, env={})
    assert res.returncode != 0
    # Message should be actionable — mention mount or insert.
    assert any(
        kw in res.stderr.lower()
        for kw in ("mount", "insert", "data disc")
    ), f"error message missing actionable hint; got:\n{res.stderr}"


def test_multi_tenant_repo_path_with_spaces_resolves(tmp_path: Path) -> None:
    """#364: a repo discovered under a mount path containing spaces (e.g.
    a disc auto-mounted at /media/user/DISC LABEL 1) must resolve without
    the candidate-list loop word-splitting the path into bogus tenants."""
    recovery = tmp_path / "DISC LABEL 1" / "recovery"
    recovery.mkdir(parents=True)
    _install_stub_binary(recovery, HOST_TARGET, "lcsas-restore")
    alpha = _make_repo_skeleton(recovery / "metadata", "alpha")
    _make_repo_skeleton(recovery / "metadata", "bravo")
    target = tmp_path / "restored"

    res = _run_restore(recovery, target, env={"LCSAS_BACKUP_SET": "alpha"})
    assert res.returncode == 0, res.stderr
    args = _stub_args(res.stdout)
    assert _arg_value(args, "--repo") == str(alpha), (
        f"a spaced repo path must resolve intact; got "
        f"{_arg_value(args, '--repo')!r} (word-split candidate list?)"
    )


def test_pack_search_value_with_spaces_survives(tmp_path: Path) -> None:
    """#364: a data disc mounted at a path containing spaces produces a
    --pack-search VALUE with spaces; it must reach the tier-1 binary as a
    single argument, not word-split into bogus fragments."""
    recovery = tmp_path / "recovery"
    recovery.mkdir()
    _install_stub_binary(recovery, HOST_TARGET, "lcsas-restore")
    _make_repo_skeleton(recovery / "metadata", "alpha")

    # A data disc auto-mounted under a spaced path (e.g. /media/user/...).
    mount_parent = tmp_path / "mnt"
    disc = mount_parent / "DISC LABEL 1"
    (disc / "data").mkdir(parents=True)
    target = tmp_path / "restored"

    res = _run_restore(recovery, target,
                       env={"LCSAS_MOUNT_DIRS": str(mount_parent)})
    assert res.returncode == 0, res.stderr
    args = _stub_args(res.stdout)
    assert _arg_value(args, "--pack-search") == str(disc), (
        f"spaced --pack-search value must survive intact; got "
        f"{_arg_value(args, '--pack-search')!r}; all args: {args}"
    )


def test_pack_search_finds_disc_mounted_at_mount_dir_itself(
    tmp_path: Path,
) -> None:
    """#412: the documented single-drive journey mounts the data disc AT
    the mount dir (e.g. `mount /dev/sr0 /media`), so data/ lives directly
    under the LCSAS_MOUNT_DIRS entry and no CHILD of it matches.  The
    discovery walk must consider the mount dir itself, or a catalog-less
    restore has no pack source at all — even packs on the inserted disc
    are invisible (the no-catalog blind variant failed exactly here)."""
    recovery = tmp_path / "recovery"
    recovery.mkdir()
    _install_stub_binary(recovery, HOST_TARGET, "lcsas-restore")
    _make_repo_skeleton(recovery / "metadata", "alpha")

    # The disc root IS the mount dir: data/ directly beneath it.
    mount_dir = tmp_path / "media"
    (mount_dir / "data").mkdir(parents=True)
    target = tmp_path / "restored"

    res = _run_restore(recovery, target,
                       env={"LCSAS_MOUNT_DIRS": str(mount_dir)})
    assert res.returncode == 0, res.stderr
    args = _stub_args(res.stdout)
    assert _arg_value(args, "--pack-search") == str(mount_dir), (
        f"a disc mounted AT the mount dir must be offered as --pack-search; "
        f"got {_arg_value(args, '--pack-search')!r}; all args: {args}"
    )


# ── Holographic copies across discs (#533) ───────────────────────────


def _label(disc: Path, label: str) -> None:
    """Give a data disc its label, as VOLUME_INFO.txt says it: a data
    disc with no label ranks below the META disc's copy (#1229 review)."""
    (disc / "VOLUME_INFO.txt").write_text(
        f"ABOUT THIS DISC\n\n  Label:         {label}\n")


def _mount_data_discs(mount_parent: Path, tenants_per_disc: list[list[str]]) -> list[Path]:
    """Data discs under *mount_parent*, each carrying metadata/<tenant>/
    for the given tenants (as every LCSAS data disc does).  The first
    has the highest label, so its copy is the one used."""
    discs = []
    n = len(tenants_per_disc)
    for i, tenants in enumerate(tenants_per_disc, start=1):
        disc = mount_parent / f"LCSAS_TEST_TINY_2026_000{i}"
        (disc / "data").mkdir(parents=True)
        _label(disc, f"LCSAS_TEST_TINY_2026_000{n + 1 - i}")
        for tenant in tenants:
            _make_repo_skeleton(disc / "metadata", tenant)
        discs.append(disc)
    return discs


def test_one_tenant_on_several_mounted_discs_needs_no_picker(tmp_path: Path) -> None:
    """#533: every data disc carries metadata/<tenant>/, and candidates
    were de-duplicated by path, so four mounted discs listed a
    single-tenant archive four times ("Multiple repositories: 1) win
    2) win ...") and a run with no terminal exited 1 at that picker."""
    recovery = tmp_path / "recovery"
    recovery.mkdir()
    _install_stub_binary(recovery, HOST_TARGET, "lcsas-restore")
    _make_repo_skeleton(recovery / "metadata", "win")
    mount_parent = tmp_path / "media"
    discs = _mount_data_discs(mount_parent, [["win"]] * 4)
    target = tmp_path / "restored"

    # Only the password on stdin: a picker would eat it as its answer.
    res = _run_restore(recovery, target,
                       env={"LCSAS_MOUNT_DIRS": str(mount_parent)})
    assert res.returncode == 0, res.stderr
    assert "Several backup sets" not in res.stderr, res.stderr
    # A mounted data disc's copy is used, not the meta disc's own (#605):
    # the meta copy is only the fallback for a set no mounted data disc
    # carries.  (This used to assert the meta copy won.)
    assert _arg_value(_stub_args(res.stdout), "--repo") == str(
        discs[0] / "metadata" / "win"
    )


# ── The meta disc's own metadata/ (#616) ─────────────────────────────

# Invented ids.  A set's folder is named by its id, never by its name.
SET_ID = "5d0c7e9a-3b1f-4c62-9e8d-a4f17b2c6e01"
OTHER_ID = "c81e4f2d-9a07-4b5e-8d3c-61f0e2a9b7d4"


def _meta_disc(root: Path, ids: list[str]) -> Path:
    """A meta disc: restore.sh's sentinel under recovery/scripts/, the
    stub tier 1, and metadata/<id>/ at the disc ROOT (as the builder
    writes it), not under recovery/."""
    recovery = root / "recovery"
    (recovery / "scripts").mkdir(parents=True)
    (recovery / "scripts" / "restore.sh").write_text("# sentinel\n")
    _install_stub_binary(recovery, HOST_TARGET, "lcsas-restore")
    for set_id in ids:
        repo = _make_repo_skeleton(root / "metadata", set_id)
        (repo / "data").rmdir()  # the meta disc carries no packs
    return recovery


def test_meta_metadata_is_found_outside_the_mount_dirs(tmp_path: Path) -> None:
    """A meta disc mounted outside /Volumes, /media, /mnt (say /cdrom),
    with no data disc mounted, used to give "no restic repository found":
    its metadata/ is at the disc root and only the mount-dir walk looked
    there."""
    cdrom = tmp_path / "cdrom"
    recovery = _meta_disc(cdrom, [SET_ID])
    res = _run_restore(recovery, tmp_path / "restored", env={
        "LCSAS_MOUNT_DIRS": "",
        "LCSAS_ALLOW_NO_PACK_SEARCH": "1",
    })
    assert res.returncode == 0, res.stderr
    assert _arg_value(_stub_args(res.stdout), "--repo") == str(
        cdrom / "metadata" / SET_ID
    )


def test_relocated_run_finds_the_live_meta_disc_metadata(tmp_path: Path) -> None:
    """After relocation the run also looks at the meta disc itself
    ($LCSAS_RELOCATED/metadata), wherever it is mounted."""
    cdrom = tmp_path / "cdrom"
    _meta_disc(cdrom, [SET_ID])
    elsewhere = tmp_path / "copy" / "recovery"
    elsewhere.mkdir(parents=True)
    _install_stub_binary(elsewhere, HOST_TARGET, "lcsas-restore")
    res = _run_restore(elsewhere, tmp_path / "restored", env={
        "LCSAS_MOUNT_DIRS": "",
        "LCSAS_RELOCATED": str(cdrom),
    })
    assert res.returncode == 0, res.stderr
    assert _arg_value(_stub_args(res.stdout), "--repo") == str(
        cdrom / "metadata" / SET_ID
    )


def test_live_meta_disc_in_a_mount_dir_comes_after_the_data_discs(
    tmp_path: Path,
) -> None:
    """The live meta disc under a mount dir is not taken for a data disc:
    its copy comes last, and a set only it carries is still offered."""
    media = tmp_path / "media"
    meta = media / "LCSAS_META"
    _meta_disc(meta, [SET_ID, OTHER_ID])
    disc = media / "LCSAS_TEST_TINY_2026_0001"
    (disc / "data").mkdir(parents=True)
    _label(disc, "LCSAS_TEST_TINY_2026_0001")
    _make_repo_skeleton(disc / "metadata", SET_ID)
    copy = tmp_path / "copy" / "recovery"
    copy.mkdir(parents=True)
    _install_stub_binary(copy, HOST_TARGET, "lcsas-restore")

    res = _run_restore(copy, tmp_path / "restored", env={
        "LCSAS_MOUNT_DIRS": str(media),
        "LCSAS_RELOCATED": str(meta),
        "LCSAS_BACKUP_SET": SET_ID,
    })
    assert res.returncode == 0, res.stderr
    assert _arg_value(_stub_args(res.stdout), "--repo") == str(
        disc / "metadata" / SET_ID
    )

    res = _run_restore(copy, tmp_path / "restored2", env={
        "LCSAS_MOUNT_DIRS": str(media),
        "LCSAS_RELOCATED": str(meta),
        "LCSAS_BACKUP_SET": OTHER_ID,
    })
    assert res.returncode == 0, res.stderr
    assert _arg_value(_stub_args(res.stdout), "--repo") == str(
        meta / "metadata" / OTHER_ID
    )


def test_one_tenant_on_data_discs_only_needs_no_picker(tmp_path: Path) -> None:
    """#533 without a meta-disc copy: the first mounted disc's copy wins."""
    recovery = tmp_path / "recovery"
    recovery.mkdir()
    _install_stub_binary(recovery, HOST_TARGET, "lcsas-restore")
    mount_parent = tmp_path / "media"
    discs = _mount_data_discs(mount_parent, [["win"]] * 3)
    target = tmp_path / "restored"

    res = _run_restore(recovery, target,
                       env={"LCSAS_MOUNT_DIRS": str(mount_parent)})
    assert res.returncode == 0, res.stderr
    assert "Several backup sets" not in res.stderr, res.stderr
    assert _arg_value(_stub_args(res.stdout), "--repo") == str(
        discs[0] / "metadata" / "win"
    )


def test_picker_lists_each_tenant_once_across_discs(tmp_path: Path) -> None:
    """#533: two real tenants on three discs are offered once each, in
    discovery order, and a number picks the tenant it is printed next to."""
    recovery = tmp_path / "recovery"
    recovery.mkdir()
    _install_stub_binary(recovery, HOST_TARGET, "lcsas-restore")
    mount_parent = tmp_path / "media"
    discs = _mount_data_discs(
        mount_parent, [["alpha", "bravo"], ["alpha", "bravo"], ["alpha", "bravo"]],
    )
    target = tmp_path / "restored"

    res = _run_restore(recovery, target, repo_input="2",
                       env={"LCSAS_MOUNT_DIRS": str(mount_parent)})
    assert res.returncode == 0, res.stderr
    menu = [ln.strip() for ln in res.stderr.splitlines() if ln.strip()[:3] in ("1) ", "2) ", "3) ")]
    assert menu == ["1) alpha", "2) bravo"], res.stderr
    assert _arg_value(_stub_args(res.stdout), "--repo") == str(
        discs[0] / "metadata" / "bravo"
    )
