"""Hardening (#1231): restore.sh runs tiers 2 and 2b on LCSAS discs.

rustic and restic read a backup set from ONE folder whose data/ holds
every pack (rustic panics, exit 134, on one that is missing), and they
cannot ask for a disc.  Since rc16 each data disc carries
metadata/<id>/LCSAS_PACKS.txt (FORMAT.txt, "PACK LIST"), and restore.sh
puts the set together from the discs before tier 2 (t2_assemble):

- the list is used only when its first line is exactly
  "# lcsas-pack-list 1 complete=yes" and it names a pack; otherwise
  tiers 2 and 2b are skipped with the reason, and tier 3 restores;
- every pack in reach at once: data/ is a link (one, or one a pack);
- otherwise the free space is checked, the packs on the discs in a
  drive are copied into the pack cache through a .part file with their
  SHA-256 checked, and the other discs are asked for with tier 1's box:
  ENTER looks again, s skips tiers 2 and 2b (tier 3 goes on), q stops
  with exit 75 and the copies stay for the next run;
- as at tier 1, a damaged copy holds the pack back on that disc (by its
  label), so the box leaves that disc out for it and another disc may
  give it; a pack damaged on every disc that holds it skips tiers 2 and
  2b; one that cannot be read is tried again at the next ENTER;
- with no tier 1, a failed tier 2 falls through to 2b and 2b to tier 3
  without LCSAS_TIER_FALLBACK; rustic and restic run with --no-cache.

Most cases use stub programs (no rustic needed) on packs whose names are
their SHA-256, so every branch counts for ``make shell-coverage``: the
stub rustic-static checks that every listed pack is in the folder it is
given, byte for byte.  The cases marked ``requires_rustic`` (and the
restic ones) restore a real rustic set split over two discs and compare
the files restored with the source.  The disc swap at the prompt runs
under a pseudoterminal (tests/e2e/restore_sh_driver.py), which adds no
shell-coverage trace.
"""

from __future__ import annotations

import hashlib
import os
import random
import shutil
import subprocess
import textwrap
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.e2e.restore_sh_driver import _box_labels

REPO_ROOT = Path(__file__).resolve().parents[2]
RESTORE_SH = REPO_ROOT / "recovery" / "scripts" / "restore.sh"
HOST_TARGET = "x86_64-unknown-linux-musl"
LABELS = ("LCSAS_CD700_2026_0001", "LCSAS_CD700_2026_0002")
MARK_YES = "# lcsas-pack-list 1 complete=yes"
MARK_NO = "# lcsas-pack-list 1 complete=no"
PASSWORD = "test-password"

#: Tier 1's disc box (disc_locator.c print_prompt), word for word: the
#: restore drivers read tier 2's prompt by these lines.
BOX_LINES = (
    "| A disc is required for the next file.                    |",
    "| It is on any disc labelled:                              |",
    "| Currently searching:                                     |",
    "| Insert the right disc and press ENTER to retry.          |",
    "| Type 'q' then ENTER to stop for now.                     |",
)

requires_restic = pytest.mark.skipif(
    shutil.which("restic") is None, reason="stock restic not on PATH")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _exe(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + textwrap.dedent(body))
    path.chmod(0o755)
    return path


# A stand-in for rustic (KIND=rustic) or restic (KIND=restic).  Listing
# the snapshots (the password check) needs no pack.  The restore checks
# --no-cache, then that each pack named in $STUB_PACKS is in the
# repository's data/<xx>/ with the bytes its name says, and writes
# RESTORED_BY_<KIND> into the target; $STUB_EXIT makes it fail instead.
_STUB = """\
case "$1" in --help|-V|--version|version) exit 0 ;; esac
repo=""; prev=""; target=""; nocache=0
for a in "$@"; do
    case "$prev" in
        --repository|-r) repo="$a" ;;
        --target) target="$a" ;;
    esac
    [ "$a" = --no-cache ] && nocache=1
    prev="$a"
done
[ -n "$target" ] || target="$prev"
printf '%s\\n' "$*" >> "$STUB_LOG"
[ "$nocache" = 1 ] || {{ echo "STUB {kind}: no --no-cache" >&2; exit 9; }}
case " $* " in *" snapshots "*) exit 0 ;; esac
if [ -n "${{STUB_EXIT:-}}" ]; then echo "STUB {kind} FAILS" >&2; exit "$STUB_EXIT"; fi
while read -r id; do
    f="$repo/data/$(printf '%.2s' "$id")/$id"
    got="$(sha256sum "$f" 2>/dev/null | cut -d' ' -f1)"
    if [ "$got" != "$id" ]; then echo "STUB {kind}: pack $id missing" >&2; exit 134; fi
done < "$STUB_PACKS"
mkdir -p "$target" && echo {kind} > "$target/RESTORED_BY_{kind}"
echo "STUB {kind} RESTORED"
"""


@dataclass
class Fixture:
    tmp: Path
    recovery: Path
    mounts: Path
    shelf: Path
    stubs: Path
    target: Path
    tools: Path
    cache: Path
    #: {sha256: (bytes, label)} of every pack of the set.
    packs: dict[str, tuple[bytes, str]]


def _list_text(packs: dict[str, tuple[bytes, str]], mark: str = MARK_YES,
               extra: dict[str, str] | None = None) -> str:
    lines = [mark, "# test list"]
    rows = {sha: f"{sha}|{len(data)}|{label}" for sha, (data, label) in packs.items()}
    rows.update(extra or {})
    lines += [rows[k] for k in sorted(rows)]
    return "\n".join(lines) + "\n"


def _fixture(tmp_path: Path, *, mounted: tuple[int, ...] = (1, 2),
             mark: str | None = MARK_YES, tier2: bool = True,
             bundled_restic: bool = False, python: bool = True,
             extra: dict[str, str] | None = None) -> Fixture:
    """Two data discs (LABELS) that hold the packs of the set alpha
    between them; those in ``mounted`` are in a drive (mounts/discN),
    the others on the shelf.  ``mark``: the first line of each disc's
    pack list (None: no list, a disc written before rc16).  ``extra``:
    more list rows by sha (a pack no disc holds)."""
    recovery = tmp_path / "recovery"
    (recovery / "bin" / HOST_TARGET).mkdir(parents=True)
    meta = recovery / "metadata" / "alpha"
    for sub in ("keys", "index", "snapshots"):
        (meta / sub).mkdir(parents=True)
        (meta / sub / ("0" * 64)).write_bytes(sub.encode())
    (meta / "config").write_bytes(b"config")
    packs: dict[str, tuple[bytes, str]] = {}
    for i in range(6):
        data = bytes((i * 31 + j * 7) % 256 for j in range(3000 + i))
        packs[_sha(data)] = (data, LABELS[i % 2])
    mounts, shelf = tmp_path / "mounts", tmp_path / "shelf"
    mounts.mkdir()
    shelf.mkdir()
    for n, label in enumerate(LABELS, 1):
        disc = (mounts if n in mounted else shelf) / f"disc{n}"
        shutil.copytree(meta, disc / "metadata" / "alpha")
        (disc / "VOLUME_INFO.txt").write_text(f"  Label:  {label}\n")
        for sha, (data, lab) in packs.items():
            if lab == label:
                (disc / "data" / sha[:2]).mkdir(parents=True, exist_ok=True)
                (disc / "data" / sha[:2] / sha).write_bytes(data)
        if mark is not None:
            (disc / "metadata" / "alpha" / "LCSAS_PACKS.txt").write_text(
                _list_text(packs, mark, extra))
    bin_dir = recovery / "bin" / HOST_TARGET
    if tier2:
        _exe(bin_dir / "rustic-static", _STUB.format(kind="rustic"))
    if bundled_restic:
        _exe(bin_dir / "restic", _STUB.format(kind="restic"))
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    if python:
        (tmp_path / "python_reader.py").write_text("# stub\n")
        _exe(stubs / "python3", """\
            case "$1" in -c) exit 0 ;; esac
            echo TIER3_RAN
            exit 0
        """)
    (tmp_path / "home").mkdir()
    (tmp_path / "packs.txt").write_text("".join(f"{s}\n" for s in sorted(packs)))
    return Fixture(tmp=tmp_path, recovery=recovery, mounts=mounts, shelf=shelf,
                   stubs=stubs, target=tmp_path / "restored",
                   tools=tmp_path / "tools", cache=tmp_path / "cache", packs=packs)


def _env(fx: Fixture, **extra: str) -> dict[str, str]:
    env = {
        # /usr/local/bin (a host restic or rustic) is left out: either
        # would be tier 2b.
        "PATH": f"{fx.stubs}:/usr/bin:/bin",
        "HOME": str(fx.tmp / "home"),
        "TMPDIR": str(fx.tmp),
        "LCSAS_PLATFORM": HOST_TARGET,
        "LCSAS_MOUNT_DIRS": str(fx.mounts),
        "LCSAS_NO_RELOCATE": "1",
        "LCSAS_TOOLS_DIR": str(fx.tools),
        "LCSAS_PACK_CACHE_DIR": str(fx.cache),
        "LCSAS_BACKUP_SET": "alpha",
        "LCSAS_PASSWORD": PASSWORD,
        "LCSAS_INTERACTIVE": "off",
        "LCSAS_NEWEST_DISC_PROMPT": "0",
        "LCSAS_ANOTHER_SET": "0",
        "LCSAS_ALLOW_TMPFS_RESTORE_FOLDER": "1",
        "STUB_LOG": str(fx.tmp / "stub.log"),
        "STUB_PACKS": str(fx.tmp / "packs.txt"),
    }
    env.update(extra)
    return {k: v for k, v in env.items() if v != "<unset>"}


def _run(fx: Fixture, stdin: str = "", **extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(RESTORE_SH), "--restore-folder", str(fx.target), str(fx.recovery)],
        input=stdin, capture_output=True, text=True, env=_env(fx, **extra), timeout=60,
    )


def _repo(fx: Fixture) -> Path:
    return fx.tools / "tier2-repo" / "alpha"


def _cached(root: Path) -> set[str]:
    return {p.name for p in root.glob("data/*/*")} if root.is_dir() else set()


def _box(text: str) -> None:
    for line in BOX_LINES:
        assert line in text, f"{line!r} not in the prompt:\n{text}"


# ── Every pack in reach: links, nothing copied ─────────────────────


def test_one_place_holds_every_pack_one_link(tmp_path: Path) -> None:
    """Every pack on the one disc in the drive: data/ is one link to the
    disc's data/, nothing is copied, tier 2 restores."""
    fx = _fixture(tmp_path, mounted=(1,))
    for sha, (data, _label) in list(fx.packs.items()):
        d = fx.mounts / "disc1" / "data" / sha[:2]
        d.mkdir(parents=True, exist_ok=True)
        (d / sha).write_bytes(data)
    res = _run(fx, LCSAS_PACK_CACHE_DIR="")
    assert res.returncode == 0, res.stderr
    assert "STUB rustic RESTORED" in res.stdout, res.stdout + res.stderr
    assert (fx.target / "RESTORED_BY_rustic").is_file()
    assert "[tier 2] the backup set is put together in" in res.stderr
    assert "copying them off the discs" not in res.stderr
    assert "[tier 1]" not in res.stderr


def test_two_discs_in_two_drives_a_link_for_each_pack(tmp_path: Path) -> None:
    fx = _fixture(tmp_path)
    res = _run(fx)
    assert res.returncode == 0, res.stderr
    assert "STUB rustic RESTORED" in res.stdout
    assert "TIER3_RAN" not in res.stdout
    assert not _cached(fx.cache), "packs were copied though both discs were in"
    log = (tmp_path / "stub.log").read_text()
    assert (f"--repository {fx.tools}/tier2-repo/alpha --password-file" in log
            and " --no-cache restore latest " in log), log


def test_the_folder_is_rebuilt_and_its_metadata_copied(tmp_path: Path) -> None:
    """tier2-repo/<id>/ holds copies of the list's folder (not links, so
    a disc taken out does not break them), and data/ links to the packs."""
    fx = _fixture(tmp_path)
    keep = _exe(fx.recovery / "bin" / HOST_TARGET / "rustic-static",
                _STUB.format(kind="rustic").replace(
                    "echo \"STUB rustic RESTORED\"",
                    'cp -RP "$repo" "$STUB_COPY"; echo "STUB rustic RESTORED"'))
    assert keep.is_file()
    res = _run(fx, STUB_COPY=str(tmp_path / "seen"))
    assert res.returncode == 0, res.stderr
    seen = tmp_path / "seen"
    for name in ("config", "keys", "index", "snapshots"):
        assert (seen / name).exists() and not (seen / name).is_symlink(), name
    links = [p for p in (seen / "data").rglob("*") if p.is_symlink()]
    assert {p.name for p in links} == set(fx.packs)


# ── Copies, the prompt and its answers ─────────────────────────────


def test_no_one_to_answer_skips_and_copies_nothing(tmp_path: Path) -> None:
    fx = _fixture(tmp_path, mounted=(1,))
    res = _run(fx)
    assert res.returncode == 0, res.stderr
    assert "TIER3_RAN" in res.stdout
    assert "STUB rustic RESTORED" not in res.stdout
    assert ("[tier 2] skipped: 3 pack(s) of the backup set are on discs not in a drive"
            in res.stderr), res.stderr
    assert LABELS[1] in res.stderr and "Trying the next tool." in res.stderr
    assert not _cached(fx.cache)


def test_s_skips_to_tier_3_and_the_box_is_tier_1s(tmp_path: Path) -> None:
    """At s tiers 2 and 2b are skipped and tier 3 restores.  The packs
    on the disc in the drive were copied (SHA-256 checked) first.  The
    box is tier 1's, and the lines above it say that a disc that was
    never made can be skipped."""
    fx = _fixture(tmp_path, mounted=(1,))
    res = _run(fx, stdin="s\n", LCSAS_INTERACTIVE="on")
    assert res.returncode == 0, res.stderr
    assert "TIER3_RAN" in res.stdout and "STUB rustic RESTORED" not in res.stdout
    _box(res.stderr)
    assert f"|   {LABELS[1]}" in res.stderr
    assert LABELS[0] not in res.stderr.split("It is on any disc labelled:")[1].split(
        "Currently searching:")[0]
    assert "or that was never made (a burn" in res.stderr
    assert "goes on with the Python reader (tier 3)" in res.stderr
    assert "[tier 2] skipped at your request" in res.stderr
    on_disc1 = {s for s, (_d, lab) in fx.packs.items() if lab == LABELS[0]}
    assert _cached(fx.cache) == on_disc1
    assert not list(fx.cache.rglob("*.part"))


def test_enter_looks_again_then_s(tmp_path: Path) -> None:
    fx = _fixture(tmp_path, mounted=(1,))
    res = _run(fx, stdin="\ns\n", LCSAS_INTERACTIVE="on")
    assert res.returncode == 0, res.stderr
    assert res.stderr.count("Insert the right disc and press ENTER to retry.") == 2
    assert "TIER3_RAN" in res.stdout


def test_the_end_of_the_input_is_s(tmp_path: Path) -> None:
    fx = _fixture(tmp_path, mounted=(1,))
    res = _run(fx, stdin="", LCSAS_INTERACTIVE="on")
    assert res.returncode == 0, res.stderr
    assert "TIER3_RAN" in res.stdout


def test_a_disc_that_was_never_made_is_skipped(tmp_path: Path) -> None:
    """An aborted session's list names a label no disc has: the box
    names it, and s goes on with tier 3."""
    ghost = "LCSAS_CD700_2026_0003"
    missing = _sha(b"never burned")
    fx = _fixture(tmp_path, extra={missing: f"{missing}|12|{ghost}"})
    res = _run(fx, stdin="s\n", LCSAS_INTERACTIVE="on")
    assert res.returncode == 0, res.stderr
    assert f"|   {ghost}" in res.stderr
    assert "TIER3_RAN" in res.stdout and "STUB rustic RESTORED" not in res.stdout


def test_q_stops_with_75_and_the_next_run_uses_the_copies(tmp_path: Path) -> None:
    """q: exit 75, the session log says stopped, the copies stay.  The
    resumed run (resume.sh), with only the other disc in, needs no
    prompt: the copies and the disc in the drive hold every pack."""
    fx = _fixture(tmp_path, mounted=(1,), python=False)
    res = _run(fx, stdin="q\n", LCSAS_INTERACTIVE="on")
    assert res.returncode == 75, res.stderr
    assert "[tier 2] stopped at the disc prompt at your request." in res.stderr
    log = (tmp_path / "home" / ".lcsas-restore-log").read_text().splitlines()
    assert "  tier=2  " in log[-1] and log[-1].endswith("result=stopped"), log
    on_disc1 = {s for s, (_d, lab) in fx.packs.items() if lab == LABELS[0]}
    assert _cached(fx.cache) == on_disc1
    assert "STUB rustic RESTORED" not in res.stdout

    os.rename(fx.mounts / "disc1", fx.shelf / "disc1")
    os.rename(fx.shelf / "disc2", fx.mounts / "disc2")
    # Carried on with the resume.sh the stop wrote, as an heir would.
    again = subprocess.run(["sh", str(fx.tools / "resume.sh")], input="",
                           capture_output=True, text=True, timeout=60,
                           env=_env(fx, LCSAS_INTERACTIVE="on"))
    assert again.returncode == 0, again.stderr
    assert "STUB rustic RESTORED" in again.stdout
    assert "Insert the right disc" not in again.stderr
    # The tools folder is removed after the restore; the pack cache it
    # linked to is not (rm_tree does not follow the links).
    assert _cached(fx.cache) == on_disc1


def test_every_pack_in_the_cache_one_link_the_cache_survives(tmp_path: Path) -> None:
    """Every pack already in the pack cache (a named folder, outside the
    tools folder): data/ is one link into it, and removing the tools
    folder after the restore leaves the cache whole and writable as it
    was.  (Disc 1 is in a drive: the pack list is on it.)"""
    fx = _fixture(tmp_path, mounted=(1,))
    for sha, (data, _label) in fx.packs.items():
        d = fx.cache / "data" / sha[:2]
        d.mkdir(parents=True, exist_ok=True)
        (d / sha).write_bytes(data)
        (d / sha).chmod(0o444)
    keep = _exe(fx.recovery / "bin" / HOST_TARGET / "rustic-static",
                _STUB.format(kind="rustic").replace(
                    "echo \"STUB rustic RESTORED\"",
                    'cp -RP "$repo" "$STUB_COPY"; echo "STUB rustic RESTORED"'))
    assert keep.is_file()
    res = _run(fx, STUB_COPY=str(tmp_path / "seen"))
    assert res.returncode == 0, res.stderr
    assert "STUB rustic RESTORED" in res.stdout
    data = tmp_path / "seen" / "data"
    assert data.is_symlink() and os.readlink(data) == str(fx.cache / "data")
    assert not fx.tools.exists() or not (fx.tools / "tier2-repo").exists()
    assert _cached(fx.cache) == set(fx.packs)
    assert all((p.stat().st_mode & 0o777) == 0o444 for p in fx.cache.glob("data/*/*"))


def _damage(path: Path) -> None:
    data = bytearray(path.read_bytes())
    data[10] ^= 0xFF
    path.write_bytes(bytes(data))


def test_a_damaged_copy_is_deleted_not_used(tmp_path: Path) -> None:
    """The copy of a pack off the only disc that holds it is damaged:
    it is deleted, and since no other disc holds the pack, tiers 2 and
    2b are skipped (no prompt: no disc could give it) and tier 3
    restores."""
    fx = _fixture(tmp_path, mounted=(1,))
    bad = next(s for s, (_d, lab) in sorted(fx.packs.items()) if lab == LABELS[0])
    _damage(fx.mounts / "disc1" / "data" / bad[:2] / bad)
    res = _run(fx, stdin="s\n", LCSAS_INTERACTIVE="on")
    assert res.returncode == 0, res.stderr
    assert f"a pack copied from the disc {LABELS[0]} is damaged" in res.stderr
    assert bad not in _cached(fx.cache)
    assert not list(fx.cache.rglob("*.part"))
    assert ("[tier 2] skipped: 1 pack(s) of the backup set are damaged on every disc"
            in res.stderr), res.stderr
    assert f"that holds them ({LABELS[0]})" in res.stderr
    assert "It is on any disc labelled:" not in res.stderr
    assert "TIER3_RAN" in res.stdout and "STUB rustic RESTORED" not in res.stdout


def test_a_damaged_copy_another_disc_still_holds_it(tmp_path: Path) -> None:
    """A pack on both discs, its copy on the disc in the drive damaged:
    that disc is not asked for it again (tier 1's rule, by label), the
    box names only the other disc, and nothing damaged is kept."""
    fx = _fixture(tmp_path, mounted=(2,))
    both = next(s for s, (_d, lab) in sorted(fx.packs.items()) if lab == LABELS[0])
    data, _label = fx.packs[both]
    fx.packs[both] = (data, f"{LABELS[0]} {LABELS[1]}")
    on_disc2 = fx.mounts / "disc2" / "data" / both[:2] / both
    on_disc2.parent.mkdir(parents=True, exist_ok=True)
    on_disc2.write_bytes(data)
    _damage(on_disc2)
    for disc in (fx.shelf / "disc1", fx.mounts / "disc2"):
        (disc / "metadata" / "alpha" / "LCSAS_PACKS.txt").write_text(_list_text(fx.packs))
    res = _run(fx, stdin="s\n", LCSAS_INTERACTIVE="on")
    assert res.returncode == 0, res.stderr
    assert f"a pack copied from the disc {LABELS[1]} is damaged" in res.stderr
    assert "damaged on every disc" not in res.stderr
    box = res.stderr.split("It is on any disc labelled:")[1].split("Currently searching:")[0]
    assert f"|   {LABELS[0]}" in box and LABELS[1] not in box, box
    assert both not in _cached(fx.cache)
    on_disc2_ok = {s for s, (_d, lab) in fx.packs.items() if lab == LABELS[1]}
    assert _cached(fx.cache) == on_disc2_ok


def test_a_pack_that_cannot_be_read_is_asked_for_again(tmp_path: Path) -> None:
    """A pack on the disc in the drive that cannot be read (a bad
    sector): the copy fails, no .part is left, its disc is named in the
    box with the disc that is not in, and ENTER tries it again (a
    cleaned disc may read)."""
    if os.geteuid() == 0:
        pytest.skip("root reads a file of mode 000")
    fx = _fixture(tmp_path, mounted=(1,))
    bad = next(s for s, (_d, lab) in sorted(fx.packs.items()) if lab == LABELS[0])
    (fx.mounts / "disc1" / "data" / bad[:2] / bad).chmod(0)
    res = _run(fx, stdin="\ns\n", LCSAS_INTERACTIVE="on")
    assert res.returncode == 0, res.stderr
    msg = f"could not read a pack from the disc {LABELS[0]}; it is not used"
    assert res.stderr.count(msg) == 2, res.stderr
    assert bad not in _cached(fx.cache)
    assert not list(fx.cache.rglob("*.part"))
    box = res.stderr.split("It is on any disc labelled:")[1].split("Currently searching:")[0]
    assert LABELS[0] in box and LABELS[1] in box


def test_a_set_folder_missing_a_part_skips(tmp_path: Path) -> None:
    """The list's folder has no snapshots/: tiers 2 and 2b are skipped
    with what is missing, and tier 3 restores."""
    fx = _fixture(tmp_path)
    for n in (1, 2):
        shutil.rmtree(fx.mounts / f"disc{n}" / "metadata" / "alpha" / "snapshots")
    res = _run(fx)
    assert res.returncode == 0, res.stderr
    assert "[tier 2] skipped: could not copy snapshots of the backup set from" in res.stderr
    assert "TIER3_RAN" in res.stdout and "STUB rustic RESTORED" not in res.stdout


def test_a_long_path_in_the_box_keeps_its_end(tmp_path: Path) -> None:
    """A path longer than the box: "..." and its last characters, and
    the box stays one width."""
    fx = _fixture(tmp_path / ("a-long-folder-name-" * 4), mounted=(1,))
    res = _run(fx, stdin="s\n", LCSAS_INTERACTIVE="on")
    assert res.returncode == 0, res.stderr
    box = res.stderr.split("+---")[1].split("\n+---")[0].splitlines()[1:]
    assert any(row.startswith("|   ...") and row.endswith("/mounts |") for row in box), box
    assert {len(row) for row in box} == {60}, box


def test_a_link_to_nothing_is_not_a_pack(tmp_path: Path) -> None:
    """Links in the pack cache that point nowhere, named like the packs
    of the disc not in: they do not count, and that disc is asked for."""
    fx = _fixture(tmp_path, mounted=(1,))
    for sha, (_d, lab) in fx.packs.items():
        if lab == LABELS[1]:
            (fx.cache / "data" / sha[:2]).mkdir(parents=True, exist_ok=True)
            (fx.cache / "data" / sha[:2] / sha).symlink_to(tmp_path / "gone" / sha)
    res = _run(fx, stdin="s\n", LCSAS_INTERACTIVE="on")
    assert res.returncode == 0, res.stderr
    assert f"|   {LABELS[1]}" in res.stderr
    assert "TIER3_RAN" in res.stdout and "STUB rustic RESTORED" not in res.stdout


@pytest.mark.parametrize(("n_ghosts", "more"), [
    (10, "and 3 more discs"), (8, "and 1 more disc "),
])
def test_the_box_names_at_most_8_discs(tmp_path: Path, n_ghosts: int, more: str) -> None:
    """Packs on 11 (or 9) discs of one kind not in a drive: 8 labels,
    then how many more, as tier 1 names at most 8 discs; the box keeps
    its width."""
    ghosts = {}
    for n in range(3, 3 + n_ghosts):
        sha = _sha(f"ghost {n}".encode())
        ghosts[sha] = f"{sha}|12|LCSAS_CD700_2026_{n:04d}"
    fx = _fixture(tmp_path, mounted=(1,), extra=ghosts)
    res = _run(fx, stdin="s\n", LCSAS_INTERACTIVE="on")
    assert res.returncode == 0, res.stderr
    box = res.stderr.split("+---")[1].split("\n+---")[0].splitlines()[1:]
    names = [row for row in box if row.startswith("|   LCSAS_CD700_")]
    assert len(names) == 8, box
    assert f"|   {more}" in "\n".join(box), box
    assert {len(row) for row in box} == {60}, box


def _box_rows(stderr: str) -> list[str]:
    """The rows of the label list in the first box: after "It is on any
    disc labelled:", up to the blank row."""
    box = stderr.split("+---")[1].split("\n+---")[0].splitlines()[1:]
    i = next(n for n, row in enumerate(box) if "It is on any disc labelled:" in row)
    rows = []
    for row in box[i + 1:]:
        if not row[1:-1].strip():
            break
        rows.append(row[1:-1].strip())
    return rows


@pytest.mark.parametrize("prefix", ["LCSAS", "MY_ARCH"])
def test_no_media_type_hides_another(tmp_path: Path, prefix: str) -> None:
    """#1295: two collections, so each pack's list row names a disc of
    each: 10 BD25 discs (they sort first) and 2 MD100 discs, none in a
    drive.  Before, the first 8 labels were all BD25 and the MD100
    discs, maybe the only ones the heir holds, hid behind "and N more
    discs".  Now every kind is named: both MD100 labels, the BD25 ones
    up to the rest of the 8, then how many more BD25 discs, after every
    label (the restore drivers read the labels up to the first row that
    is not one).  Lines above the box say any one disc of a pack is
    enough for it.  A prefix with "_" in it (#1094) groups the same way."""
    bd = [f"{prefix}_BD25_2026_{n:04d}" for n in range(3, 13)]
    md = [f"{prefix}_MD100_2026_{n:04d}" for n in (1, 2)]
    ghosts = {}
    for i, label in enumerate(bd):
        sha = _sha(f"ghost {i}".encode())
        ghosts[sha] = f"{sha}|12|{label} {md[i % 2]}"
    fx = _fixture(tmp_path, extra=ghosts)
    res = _run(fx, stdin="s\n", LCSAS_INTERACTIVE="on")
    assert res.returncode == 0, res.stderr
    _box(res.stderr)
    rows = _box_rows(res.stderr)
    assert rows == [*bd[:6], *md, f"and 4 more discs labelled {prefix}_BD25_*"], rows
    box = res.stderr.split("+---")[1].split("\n+---")[0].splitlines()[1:]
    assert {len(row) for row in box} == {60}, box
    assert ("A pack may be on more than one disc: any one of them is enough\n"
            "         for that pack." in res.stderr), res.stderr
    start = res.stderr.index("It is on any disc labelled:")
    assert _box_labels(res.stderr[start:].encode()) == [*bd[:6], *md]


def test_many_kinds_each_named(tmp_path: Path) -> None:
    """More kinds than the 8 slots share out evenly: each kind still
    gets 2 labels, so none is hidden, and each kind with more has its
    own "and N more" row."""
    labels = [f"LCSAS_{m}_2026_{n:04d}" for m in ("BD25", "BD50", "CD700", "MD25", "MD50")
              for n in range(1, 4)]
    ghosts = {}
    for i, label in enumerate(labels):
        sha = _sha(f"kind {i}".encode())
        ghosts[sha] = f"{sha}|12|{label}"
    fx = _fixture(tmp_path, extra=ghosts)
    res = _run(fx, stdin="s\n", LCSAS_INTERACTIVE="on")
    assert res.returncode == 0, res.stderr
    rows = _box_rows(res.stderr)
    kinds = ("BD25", "BD50", "CD700", "MD25", "MD50")
    assert rows == [*(f"LCSAS_{m}_2026_{n:04d}" for m in kinds for n in (1, 2)),
                    *(f"and 1 more disc labelled LCSAS_{m}_*" for m in kinds)], rows


def test_no_tier_3_the_box_says_the_restore_stops(tmp_path: Path) -> None:
    """With no tier 3 here, the box does not promise the Python reader,
    and after s the error says rustic is here but was skipped, not that
    rustic-static is missing."""
    fx = _fixture(tmp_path, mounted=(1,), python=False)
    res = _run(fx, stdin="s\n", LCSAS_INTERACTIVE="on", LCSAS_ALLOW_PYTHON_TIER="0")
    assert res.returncode == 1, res.stderr
    assert "| stops: no other restore program here can read this set.  |" in res.stderr
    assert "Python reader (tier 3), which asks for" not in res.stderr
    assert "Rustic or restic is here, but tiers 2 and 2b were skipped" in res.stderr
    assert "LCSAS_ALLOW_PYTHON_TIER=0." in res.stderr
    assert "needs ONE of" not in res.stderr
    assert "STUB rustic RESTORED" not in res.stdout


def test_the_copies_and_the_restore_on_one_disk_warns(tmp_path: Path) -> None:
    """The pack cache and the restore folder on one filesystem, with room
    for the copies but not for the restored files as well: a warning,
    and the copies are made."""
    fx = _fixture(tmp_path, mounted=(1,))
    real_df = shutil.which("df") or "/bin/df"
    # 36 KB free: the copies (every pack not in the cache, 6 of about
    # 4 KB: 24 KB) fit; with the restored files (at least the set's
    # 24 KB) they do not.
    _exe(fx.stubs / "df", f"""\
        for a in "$@"; do
            case "$a" in {tmp_path}*)
                echo 'Filesystem 1024-blocks Used Available Capacity Mounted on'
                echo 'small 1000 964 36 97% {tmp_path}'
                exit 0 ;;
            esac
        done
        exec {real_df} "$@"
    """)
    res = _run(fx, stdin="s\n", LCSAS_INTERACTIVE="on")
    assert res.returncode == 0, res.stderr
    assert "[tier 2] warning: the copies leave about" in res.stderr, res.stderr
    assert "the disk the restore folder is on too" in res.stderr
    on_disc1 = {s for s, (_d, lab) in fx.packs.items() if lab == LABELS[0]}
    assert _cached(fx.cache) == on_disc1


@pytest.mark.parametrize("break_it", ["plan", "folder"])
def test_after_a_stop_a_broken_tier2_folder_skips(tmp_path: Path, break_it: str) -> None:
    """A q leaves <tools>/tier2-repo.  The next run cannot write the plan
    there (.plan is a folder), or cannot make the folder (tier2-repo is
    a file): tiers 2 and 2b are skipped with the reason, tier 3
    restores."""
    fx = _fixture(tmp_path, mounted=(1,))
    res = _run(fx, stdin="q\n", LCSAS_INTERACTIVE="on")
    assert res.returncode == 75, res.stderr
    t2 = fx.tools / "tier2-repo"
    if break_it == "plan":
        (t2 / ".plan").unlink(missing_ok=True)
        (t2 / ".plan").mkdir()
        want = "[tier 2] skipped: could not read the pack list"
    else:
        shutil.rmtree(t2)
        t2.write_text("not a folder\n")
        want = "[tier 2] skipped: there is no folder to put the backup set together in"
    res = _run(fx)
    assert res.returncode == 0, res.stderr
    assert want in res.stderr, res.stderr
    assert "TIER3_RAN" in res.stdout and "STUB rustic RESTORED" not in res.stdout


def test_cache_off_copies_go_to_the_tools_folder(tmp_path: Path) -> None:
    fx = _fixture(tmp_path, mounted=(1,))
    # q: the tools folder stays, with the copies in it.
    res = _run(fx, stdin="q\n", LCSAS_INTERACTIVE="on", LCSAS_PACK_CACHE_DIR="")
    assert res.returncode == 75, res.stderr
    assert f"into {fx.tools}/tier2-repo/packs" in res.stderr
    on_disc1 = {s for s, (_d, lab) in fx.packs.items() if lab == LABELS[0]}
    assert _cached(fx.tools / "tier2-repo" / "packs") == on_disc1


def test_no_sha256_tool_copies_unchecked_outside_the_cache(tmp_path: Path) -> None:
    """With no sha256sum, shasum or sha256, the copies are not checked,
    so they never go into the pack cache tiers 1 and 3 trust."""
    fx = _fixture(tmp_path, mounted=(1,))
    farm = tmp_path / "farm"
    farm.mkdir()
    for d in ("/usr/bin", "/bin"):
        for f in Path(d).iterdir():
            if f.name in ("sha256sum", "shasum", "sha256") or (farm / f.name).exists():
                continue
            (farm / f.name).symlink_to(f)
    res = _run(fx, stdin="q\n", LCSAS_INTERACTIVE="on", PATH=f"{fx.stubs}:{farm}")
    assert res.returncode == 75, res.stderr
    assert "no sha256sum, shasum or sha256 here" in res.stderr
    assert not _cached(fx.cache)
    on_disc1 = {s for s, (_d, lab) in fx.packs.items() if lab == LABELS[0]}
    assert _cached(fx.tools / "tier2-repo" / "packs") == on_disc1


def test_not_enough_room_skips_before_copying(tmp_path: Path) -> None:
    fx = _fixture(tmp_path, mounted=(1,))
    fx.cache.mkdir()
    real_df = shutil.which("df") or "/bin/df"
    _exe(fx.stubs / "df", f"""\
        for a in "$@"; do
            case "$a" in {fx.cache}*)
                echo 'Filesystem 1024-blocks Used Available Capacity Mounted on'
                echo 'small 100 99 1 99% {fx.cache}'
                exit 0 ;;
            esac
        done
        exec {real_df} "$@"
    """)
    res = _run(fx, LCSAS_INTERACTIVE="on")
    assert res.returncode == 0, res.stderr
    assert "[tier 2] skipped: tiers 2 and 2b need about" in res.stderr
    assert f"free at {fx.cache}" in res.stderr
    assert "TIER3_RAN" in res.stdout
    assert not _cached(fx.cache)
    # LCSAS_SKIP_SPACE_CHECK=1: no check; the prompt (s) follows.
    res = _run(fx, stdin="s\n", LCSAS_INTERACTIVE="on", LCSAS_SKIP_SPACE_CHECK="1")
    assert "need about" not in res.stderr
    _box(res.stderr)


# ── No list it may use: skipped, with the reason ───────────────────


@pytest.mark.parametrize(("mark", "why"), [
    (None, "the data discs were written before rc16 and carry no pack list"),
    (MARK_NO, "its pack list is not complete"),
    ("# lcsas-pack-list 2 complete=yes", "its pack list is not in a format this script knows"),
    ("placeholder", "its pack list is not in a format this script knows"),
])
def test_no_usable_list_skips_tiers_2_and_2b(tmp_path: Path, mark: str | None,
                                             why: str) -> None:
    fx = _fixture(tmp_path, mark=mark)
    res = _run(fx)
    assert res.returncode == 0, res.stderr
    assert "[tier 2] skipped: tiers 2 and 2b cannot read this backup set:" in res.stderr
    assert why in res.stderr, res.stderr
    assert "TIER3_RAN" in res.stdout and "STUB rustic" not in res.stdout


def test_a_list_with_no_pack_skips(tmp_path: Path) -> None:
    fx = _fixture(tmp_path)
    for n in (1, 2):
        (fx.mounts / f"disc{n}" / "metadata" / "alpha" / "LCSAS_PACKS.txt").write_text(
            MARK_YES + "\n# no pack of the set is on a disc\n")
    res = _run(fx)
    assert res.returncode == 0, res.stderr
    assert "its pack list names no pack of the backup set on a disc" in res.stderr
    assert "TIER3_RAN" in res.stdout


def test_a_bad_row_makes_the_list_unknown(tmp_path: Path) -> None:
    sha = _sha(b"x")
    fx = _fixture(tmp_path, extra={sha: f"{sha}|12|lower_case_label"})
    res = _run(fx)
    assert "its pack list is not in a format this script knows" in res.stderr
    assert "TIER3_RAN" in res.stdout


#: A snapshot the set's folder holds (the run names it) and the older
#: data disc with the pack list does not, and one only that disc holds.
SNAP_NEW = "b" * 64
SNAP_DISC_ONLY = "c" * 64


def _list_on_the_older_disc(fx: Fixture, *, disc1_snaps: tuple[str, ...]) -> None:
    """The newer data disc (disc2) carries no pack list and a snapshot
    SNAP_NEW the META copy has too, so the set's folder holds it however
    the run picks that folder; the older disc (disc1) keeps its complete
    list, with the snapshots in ``disc1_snaps`` added beside it."""
    for meta in (fx.recovery / "metadata" / "alpha",
                 fx.mounts / "disc2" / "metadata" / "alpha"):
        (meta / "snapshots" / SNAP_NEW).write_bytes(b"newer snapshot")
    (fx.mounts / "disc2" / "metadata" / "alpha" / "LCSAS_PACKS.txt").unlink()
    for snap in disc1_snaps:
        (fx.mounts / "disc1" / "metadata" / "alpha" / "snapshots" / snap).write_bytes(
            snap.encode())


def test_a_list_that_does_not_cover_the_set_s_snapshots_skips(tmp_path: Path) -> None:
    """The only pack list is on an older disc that lacks a snapshot of
    the set's folder: it cannot speak for that snapshot, so tiers 2 and
    2b are skipped with the reason (S2 of the PR 3 review), and tier 3
    restores."""
    fx = _fixture(tmp_path)
    _list_on_the_older_disc(fx, disc1_snaps=())
    res = _run(fx)
    assert res.returncode == 0, res.stderr
    assert "[tier 2] skipped: tiers 2 and 2b cannot read this backup set:" in res.stderr
    assert f"does not cover its snapshot {SNAP_NEW}" in res.stderr, res.stderr
    assert "TIER3_RAN" in res.stdout and "STUB rustic" not in res.stdout
    assert not _repo(fx).exists(), "tier2-repo was put together"


def test_a_list_that_covers_them_restores_the_set_s_snapshots(tmp_path: Path) -> None:
    """The older disc's list holds every snapshot of the set's folder
    (and one more): tier 2 restores, reading the list's index and the
    set's own snapshots, so it restores the snapshot the run named and
    never one only that disc holds."""
    fx = _fixture(tmp_path)
    _list_on_the_older_disc(fx, disc1_snaps=(SNAP_NEW, SNAP_DISC_ONLY))
    disc1_index = fx.mounts / "disc1" / "metadata" / "alpha" / "index"
    (disc1_index / ("d" * 64)).write_bytes(b"the list's index")
    _exe(fx.recovery / "bin" / HOST_TARGET / "rustic-static",
         _STUB.format(kind="rustic").replace(
             "echo \"STUB rustic RESTORED\"",
             'cp -RP "$repo" "$STUB_COPY"; echo "STUB rustic RESTORED"'))
    res = _run(fx, STUB_COPY=str(tmp_path / "seen"))
    assert res.returncode == 0, res.stderr
    assert "STUB rustic RESTORED" in res.stdout, res.stdout + res.stderr
    assert "[tier 2] the pack list is in" in res.stderr, res.stderr
    seen = tmp_path / "seen"
    assert {p.name for p in (seen / "snapshots").iterdir()} == {"0" * 64, SNAP_NEW}
    assert ({p.name for p in (seen / "index").iterdir()}
            == {p.name for p in disc1_index.iterdir()})


def test_a_later_disc_s_list_that_covers_them_is_used(tmp_path: Path) -> None:
    """The newest disc (a third one, no pack list) has the snapshot
    SNAP_NEW, so the set's folder has it; the next disc's list lacks it,
    and the oldest disc's list holds it: that list is used (the search
    goes on past a list that does not cover the set), and tier 2
    restores."""
    fx = _fixture(tmp_path)
    disc3 = fx.mounts / "disc3"
    shutil.copytree(fx.recovery / "metadata" / "alpha", disc3 / "metadata" / "alpha")
    (disc3 / "VOLUME_INFO.txt").write_text("  Label:  LCSAS_CD700_2026_0003\n")
    (disc3 / "data").mkdir()
    for meta in (fx.recovery / "metadata" / "alpha", disc3 / "metadata" / "alpha",
                 fx.mounts / "disc1" / "metadata" / "alpha"):
        (meta / "snapshots" / SNAP_NEW).write_bytes(b"newer snapshot")
    res = _run(fx)
    assert res.returncode == 0, res.stderr
    assert "STUB rustic RESTORED" in res.stdout, res.stdout + res.stderr
    assert f"[tier 2] the pack list is in {fx.mounts}/disc1/metadata/alpha" in res.stderr, (
        res.stderr)


def _newer_disc(fx: Fixture, n: int, *, mark: str | None, snap_new: bool) -> Path:
    """Data disc n (label ...000n, newer than disc1 and disc2), in a
    drive, holding no pack: the set's metadata, SNAP_NEW when
    ``snap_new``, and a pack list of every pack headed ``mark`` (None:
    no list)."""
    disc = fx.mounts / f"disc{n}"
    meta = disc / "metadata" / "alpha"
    shutil.copytree(fx.recovery / "metadata" / "alpha", meta)
    (disc / "VOLUME_INFO.txt").write_text(f"  Label:  LCSAS_CD700_2026_000{n}\n")
    (disc / "data").mkdir()
    (meta / "snapshots" / SNAP_NEW).unlink(missing_ok=True)
    if snap_new:
        (meta / "snapshots" / SNAP_NEW).write_bytes(b"newer snapshot")
    if mark is not None:
        (meta / "LCSAS_PACKS.txt").write_text(_list_text(fx.packs, mark))
    return disc


def test_past_a_list_that_does_not_cover_a_list_it_may_not_use_is_passed(
        tmp_path: Path) -> None:
    """Newest first: disc4 (no list) holds SNAP_NEW, as does the set's
    folder; disc3's complete list lacks it; disc2's list is not
    complete; disc1's complete list holds it.  disc2's list does not end
    the search after disc3's was passed over: disc1's is used."""
    fx = _fixture(tmp_path)
    (fx.recovery / "metadata" / "alpha" / "snapshots" / SNAP_NEW).write_bytes(
        b"newer snapshot")
    _newer_disc(fx, 4, mark=None, snap_new=True)
    _newer_disc(fx, 3, mark=MARK_YES, snap_new=False)
    (fx.mounts / "disc2" / "metadata" / "alpha" / "LCSAS_PACKS.txt").write_text(
        _list_text(fx.packs, MARK_NO))
    (fx.mounts / "disc1" / "metadata" / "alpha" / "snapshots" / SNAP_NEW).write_bytes(
        b"newer snapshot")
    res = _run(fx)
    assert res.returncode == 0, res.stderr
    assert "STUB rustic RESTORED" in res.stdout, res.stdout + res.stderr
    assert f"[tier 2] the pack list is in {fx.mounts}/disc1/metadata/alpha" in res.stderr, (
        res.stderr)


def test_when_no_list_covers_the_set_the_first_is_named(tmp_path: Path) -> None:
    """Newest first: disc4 (no list) holds SNAP_NEW, as does the set's
    folder; the lists of disc3, disc2 (not complete) and disc1 all lack
    it.  Tiers 2 and 2b are skipped, and the reason names disc3's list,
    the first that does not cover the set (not disc2's state)."""
    fx = _fixture(tmp_path)
    (fx.recovery / "metadata" / "alpha" / "snapshots" / SNAP_NEW).write_bytes(
        b"newer snapshot")
    _newer_disc(fx, 4, mark=None, snap_new=True)
    _newer_disc(fx, 3, mark=MARK_YES, snap_new=False)
    (fx.mounts / "disc2" / "metadata" / "alpha" / "LCSAS_PACKS.txt").write_text(
        _list_text(fx.packs, MARK_NO))
    res = _run(fx)
    assert res.returncode == 0, res.stderr
    assert "[tier 2] skipped: tiers 2 and 2b cannot read this backup set:" in res.stderr
    assert (f"the pack list in {fx.mounts}/disc3/metadata/alpha does not cover its "
            f"snapshot {SNAP_NEW}") in res.stderr, res.stderr
    assert "its pack list is not complete" not in res.stderr, res.stderr
    assert "TIER3_RAN" in res.stdout and "STUB rustic" not in res.stdout


def test_no_data_disc_in_a_drive(tmp_path: Path) -> None:
    fx = _fixture(tmp_path, mounted=())
    res = _run(fx, LCSAS_ALLOW_NO_PACK_SEARCH="1")
    assert "no data disc is in a drive (the pack list is on the data discs)" in res.stderr
    assert "TIER3_RAN" in res.stdout


def test_a_set_with_its_own_data_is_read_where_it_is(tmp_path: Path) -> None:
    fx = _fixture(tmp_path, mark=None)
    data = fx.recovery / "metadata" / "alpha" / "data"
    for sha, (blob, _label) in fx.packs.items():
        (data / sha[:2]).mkdir(parents=True, exist_ok=True)
        (data / sha[:2] / sha).write_bytes(blob)
    res = _run(fx, LCSAS_MOUNT_DIRS="", LCSAS_ALLOW_NO_PACK_SEARCH="1")
    assert res.returncode == 0, res.stderr
    assert "STUB rustic RESTORED" in res.stdout
    assert "put together" not in res.stderr and "[tier 2] skipped" not in res.stderr
    log = (tmp_path / "stub.log").read_text()
    assert "/metadata/alpha --password-file" in log and "tier2-repo" not in log, log


# ── The guard (exit 64) ────────────────────────────────────────────


def test_guard_counts_tier_2_only_when_it_can_read_the_set(tmp_path: Path) -> None:
    fx = _fixture(tmp_path, mark=None, python=False)
    res = _run(fx, LCSAS_ALLOW_PYTHON_TIER="0")
    assert res.returncode == 64, res.stderr
    assert "ERROR: no restore program here can read this backup set." in res.stderr
    assert "cannot read this backup set:" in res.stderr
    assert "the data discs were written before rc16" in res.stderr
    assert "Put in the newest data disc" in res.stderr
    assert "lacks all recovery binaries" not in res.stderr
    assert "Password:" not in res.stderr


def test_guard_names_a_restic_that_cannot_read_the_set(tmp_path: Path) -> None:
    """Restic only (no rustic-static), discs written before rc16, no
    tier 3: exit 64, and the tier-2b line says restic cannot read the
    set, with the reason."""
    fx = _fixture(tmp_path, mark=None, tier2=False, bundled_restic=True, python=False)
    res = _run(fx, LCSAS_ALLOW_PYTHON_TIER="0")
    assert res.returncode == 64, res.stderr
    assert "ERROR: no restore program here can read this backup set." in res.stderr
    assert "/restic cannot read this backup set:" in res.stderr
    assert "rustic-static -- not executable" in res.stderr
    assert "the data discs were written before rc16" in res.stderr


def test_a_tools_copy_from_an_older_disc_says_so(tmp_path: Path) -> None:
    """The tools copy of the set came from a data disc with no pack list
    (metadata/.from names it): with no disc in a drive now, the reason
    is that the discs were written before rc16, not that none is in."""
    fx = _fixture(tmp_path, mark=None)
    _exe(fx.stubs / "python3", """\
        case "$1" in -c) exit 0 ;; esac
        echo TIER3_FAILED
        exit 1
    """)
    res = _run(fx)
    assert res.returncode == 1, res.stderr
    assert (fx.tools / "metadata" / ".from" / "alpha").is_file(), res.stderr
    for n in (1, 2):
        os.rename(fx.mounts / f"disc{n}", fx.shelf / f"disc{n}")
    res = _run(fx, LCSAS_ALLOW_NO_PACK_SEARCH="1")
    assert "the data discs were written before rc16 and carry no pack list" in res.stderr
    assert "no data disc is in a drive" not in res.stderr


def test_guard_counts_a_restic_that_can_read_the_set(tmp_path: Path) -> None:
    fx = _fixture(tmp_path, tier2=False, bundled_restic=True, python=False)
    res = _run(fx, LCSAS_ALLOW_PYTHON_TIER="0")
    assert res.returncode == 0, res.stderr
    assert "STUB restic RESTORED" in res.stdout


# ── Falling through with no tier 1 ─────────────────────────────────


def test_no_tier_1_a_failed_tier_2_goes_on_to_2b(tmp_path: Path) -> None:
    """No LCSAS_TIER_FALLBACK: with no tier 1, tier 2 failing goes on to
    the bundled restic (tier 2b), on the same folder."""
    fx = _fixture(tmp_path, bundled_restic=True)
    _exe(fx.recovery / "bin" / HOST_TARGET / "rustic-static",
         _STUB.format(kind="rustic").replace('"${STUB_EXIT:-}"', '"3"').replace(
             '"$STUB_EXIT"', "3"))
    res = _run(fx)
    assert res.returncode == 0, res.stderr
    assert "[tier 2] exited 3, falling through to tier 2b" in res.stderr
    assert "STUB restic RESTORED" in res.stdout
    log = (tmp_path / "stub.log").read_text()
    assert f"-r {fx.tools}/tier2-repo/alpha --no-cache restore latest --target" in log, log


def test_no_tier_1_a_failed_tier_2b_goes_on_to_tier_3(tmp_path: Path) -> None:
    fx = _fixture(tmp_path, tier2=False, bundled_restic=True)
    res = _run(fx, STUB_EXIT="5")
    assert res.returncode == 0, res.stderr
    assert "[tier 2b] exited 5, falling through to tier 3" in res.stderr
    assert "TIER3_RAN" in res.stdout


def test_with_tier_1_here_the_old_rule_holds(tmp_path: Path) -> None:
    """Tier 1 ran and failed: without LCSAS_TIER_FALLBACK=1 no other
    tier runs, as before."""
    fx = _fixture(tmp_path)
    _exe(fx.recovery / "bin" / HOST_TARGET / "lcsas-restore", """\
        case "$1" in --help) exit 0 ;; esac
        for a in "$@"; do case "$a" in --list-*) exit 0 ;; esac; done
        echo TIER1_FAILED >&2
        exit 17
    """)
    res = _run(fx)
    assert res.returncode == 17, res.stderr
    assert "STUB rustic" not in res.stdout and "TIER3_RAN" not in res.stdout
    res = _run(fx, LCSAS_TIER_FALLBACK="1", LCSAS_TOOLS_DIR=str(tmp_path / "t2"))
    assert res.returncode == 0, res.stderr
    assert "[tier 1] exited 17, falling through to tier 2" in res.stderr
    assert "STUB rustic RESTORED" in res.stdout


# ── A real rustic set over two discs ───────────────────────────────


def _real_fixture(tmp_path: Path, mounted: tuple[int, ...] = (1, 2), *,
                  big: bool = False) -> tuple[Fixture, Path]:
    """The set alpha backed up by the real rustic, its packs split over
    two discs, each with the set's metadata, a label and the pack list;
    the host's rustic as rustic-static.  *big*: also big.bin, 3 MB that
    does not compress, in 12 chunks: most of the one data pack.  Returns
    the fixture and the folder backed up."""
    src = tmp_path / "src"
    src.mkdir()
    for i in range(4):
        (src / f"file{i}.bin").write_bytes(bytes((i * 37 + j * 13) % 256 for j in range(40000)))
    chunks: list[list[str]] = []
    if big:
        (src / "big.bin").write_bytes(random.Random(1321).randbytes(12 * 256 * 1024))
        chunks = [["config", "--set-chunker", "fixed_size", "--set-chunk-size", "256KiB"]]
    pw = tmp_path / "pw"
    pw.write_text(PASSWORD + "\n")
    repo = tmp_path / "rustic_repo"
    for argv in (["init"], *chunks, ["backup", str(src)]):
        subprocess.run(["rustic", "-r", str(repo), *argv, "--password-file", str(pw)],
                       capture_output=True, check=True, timeout=120)
    # No tier 3: a tier 2 that fails cannot be covered for by it.
    fx = _fixture(tmp_path / "x", mark=None, tier2=False, mounted=mounted, python=False)
    meta = fx.recovery / "metadata" / "alpha"
    shutil.rmtree(meta)
    meta.mkdir()
    shutil.copy2(repo / "config", meta / "config")
    for sub in ("keys", "index", "snapshots"):
        shutil.copytree(repo / sub, meta / sub)
    packs = sorted(p for p in (repo / "data").rglob("*") if p.is_file())
    assert len(packs) >= 2, "rustic made one pack; the set must span two discs"
    rows = {p.name: f"{p.name}|{p.stat().st_size}|{LABELS[i % 2]}"
            for i, p in enumerate(packs)}
    for n in (1, 2):
        disc = (fx.mounts if n in mounted else fx.shelf) / f"disc{n}"
        shutil.rmtree(disc / "data")
        shutil.rmtree(disc / "metadata" / "alpha")
        shutil.copytree(meta, disc / "metadata" / "alpha")
        (disc / "metadata" / "alpha" / "LCSAS_PACKS.txt").write_text(
            "\n".join([MARK_YES, *(rows[k] for k in sorted(rows))]) + "\n")
    for i, p in enumerate(packs):
        n = i % 2 + 1
        disc = (fx.mounts if n in mounted else fx.shelf) / f"disc{n}"
        (disc / "data" / p.parent.name).mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, disc / "data" / p.parent.name / p.name)
    rustic = shutil.which("rustic")
    assert rustic
    shutil.copy2(rustic, fx.recovery / "bin" / HOST_TARGET / "rustic-static")
    return fx, src


def _same_files(src: Path, target: Path) -> None:
    got = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
           for p in target.rglob("*.bin")}
    want = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in src.iterdir()}
    assert got == want


@pytest.mark.requires_rustic
def test_real_rustic_two_discs_byte_identical(tmp_path: Path) -> None:
    fx, src = _real_fixture(tmp_path)
    res = _run(fx)
    assert res.returncode == 0, res.stderr
    assert "[tier 2] using vendored rustic-static" in res.stderr
    _same_files(src, fx.target)
    assert not fx.tools.exists(), "the tools folder stays after a restore that worked"


@pytest.mark.requires_rustic
def test_real_rustic_wrong_password_exits_77(tmp_path: Path) -> None:
    fx, _src = _real_fixture(tmp_path)
    res = _run(fx, LCSAS_PASSWORD="not-the-password")
    assert res.returncode == 77, res.stderr
    assert "[tier 2] wrong password" in res.stderr
    assert "TIER3_RAN" not in res.stdout


@pytest.mark.requires_rustic
def test_real_rustic_one_disc_at_a_time_through_the_prompt(tmp_path: Path) -> None:
    """One drive: the second disc goes in at the prompt (a pty, as an
    heir's terminal), and restore_sh_driver's scanner reads the prompt
    as tier 1's: it names the disc, and ENTER after the swap goes on."""
    from tests.e2e.restore_sh_driver import ENTER, drive_restore

    fx, src = _real_fixture(tmp_path, mounted=(1,))
    asked: list[list[str]] = []

    def answer(prompt, _n: int) -> bytes | None:
        if prompt.kind != "disc":
            return None
        asked.append(prompt.labels)
        os.rename(fx.mounts / "disc1", fx.shelf / "disc1")
        os.rename(fx.shelf / "disc2", fx.mounts / "disc2")
        return ENTER

    env = _env(fx, LCSAS_INTERACTIVE="on", TERM="dumb")
    cmd = ["sh", str(RESTORE_SH), "--restore-folder", str(fx.target), str(fx.recovery)]
    rc, out = drive_restore(cmd, env, answer, timeout=120)
    assert rc == 0, out[-4000:]
    assert asked == [[LABELS[1]]], (asked, out[-4000:])
    _same_files(src, fx.target)


@pytest.mark.requires_rustic
@requires_restic
@pytest.mark.parametrize("mounted", [(1, 2), (1,)], ids=["both discs in", "one at a time"])
def test_real_restic_as_tier_2b(tmp_path: Path, mounted: tuple[int, ...]) -> None:
    """No tiers 1 and 2: the bundled restic restores, byte-identical.
    With one disc in, the other is asked for (s is not typed: the
    driver swaps it in at the prompt)."""
    from tests.e2e.restore_sh_driver import ENTER, drive_restore

    fx, src = _real_fixture(tmp_path, mounted=mounted)
    (fx.recovery / "bin" / HOST_TARGET / "rustic-static").unlink()
    restic = shutil.which("restic")
    assert restic
    shutil.copy2(restic, fx.recovery / "bin" / HOST_TARGET / "restic")
    if mounted == (1, 2):
        res = _run(fx)
        assert res.returncode == 0, res.stderr
        assert "[tier 2b] using stock restic" in res.stderr
        _same_files(src, fx.target)
        return

    def answer(prompt, _n: int) -> bytes | None:
        if prompt.kind == "disc":
            os.rename(fx.shelf / "disc2", fx.mounts / "disc2")
            return ENTER
        return None

    env = _env(fx, LCSAS_INTERACTIVE="on", TERM="dumb")
    cmd = ["sh", str(RESTORE_SH), "--restore-folder", str(fx.target), str(fx.recovery)]
    rc, out = drive_restore(cmd, env, answer, timeout=120)
    assert rc == 0, out[-4000:]
    assert "[tier 2b] using stock restic" in out
    _same_files(src, fx.target)
