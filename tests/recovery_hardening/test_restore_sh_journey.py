"""Hardening (#605 #606 #607 #608 #609 #617): restore.sh's journey.

Drill #476 restored on a one-drive computer and met, in order:

* F5 (#605): the backup sets were read off the META disc, whose copy of
  the snapshots was older than the newest data disc's, and a set made
  after the META disc was not offered at all.  Discovery was first-wins
  by scan order.  Now restore.sh asks for the NEWEST data disc first (on
  a terminal), ranks every copy of a set by its disc's label (the year,
  then the number) and keeps the tools folder's copy fresh from the
  newest disc (C2).
* F4 (#606): the set list showed folder names, which are UUIDs on real
  discs (every fixture used id == name, so no gate saw one).  Now it
  shows the marker's name (metadata/<id>/LCSAS_BACKUP_SET.txt), with the split
  note; LCSAS_BACKUP_SET and the typed answer match the id or the name.  Names
  are untrusted text off a disc.
* F6 (#607): a split password had to be rebuilt by hand before the
  restore.  Now the script asks for exactly K share cards, checks each
  one alone with lcsas-shares, and combines them (C7).
* F7 (#608): an empty or wrong password ended the run.  Now it asks
  again; Q quits with 77.
* Another set: after a restore that succeeds it asks "Restore another
  backup set from these discs?" before the tools folder goes.

Every fixture uses UUID set ids and names that differ from them.  Most
runs go through ``subprocess.run`` (traced for the shell-coverage gate)
with LCSAS_INTERACTIVE=on standing in for a terminal; the runs where a
disc must appear between two answers use a Popen session, and the
terminal-only behaviour uses a pty.  Both mirror conftest's trace
rewrite.
"""

from __future__ import annotations

import contextlib
import os
import platform
import re
import shutil
import signal
import stat
import subprocess
import sys
import termios
import textwrap
import threading
import time
from pathlib import Path

import pytest

from .conftest import _scaled_timeout

REPO_ROOT = Path(__file__).resolve().parents[2]
RESTORE_SH = REPO_ROOT / "recovery" / "scripts" / "restore.sh"
RESTORE_AUTO_SH = REPO_ROOT / "recovery" / "scripts" / "restore_auto.sh"
HOST_TARGET = "x86_64-unknown-linux-musl"
KEYSHARE_REAL = REPO_ROOT / "recovery" / "bin" / "x86_64" / "lcsas-shares"

# Invented ids and names (the repository is public).  The ids sort so
# that DOCS is listed first; the names differ from the ids.
DOCS_ID = "1b4e28ba-2fa1-4d3b-a3f5-ef19b5a7633b"
PHOTOS_ID = "9f3b2c1d-7e4a-4b8c-a1d2-3e4f5a6b7c8d"
LATE_ID = "c0ffee00-1234-4abc-9def-0123456789ab"
DOCS = "documents"
PHOTOS = "family photos"
GOOD_PW = "not-a-real-password-2718"
#: What a run off the META disc says when it asks for no disc now.
MAY_EJECT = ("[lcsas-restore] when the restore asks for a data disc, you may take\n"
             "                the META disc out.\n")

needs_keyshare = pytest.mark.skipif(
    not (sys.platform.startswith("linux") and platform.machine() == "x86_64"
         and KEYSHARE_REAL.is_file()),
    reason="the committed lcsas-shares is an x86_64 Linux binary",
)

# The stub tier 1.  --help answers the pre-flight.  --list-snapshots is
# the password check: 0 for GOOD_PW, else 77, as tier 1 does.  A restore
# run logs its --repo, --restore-folder and password (and, on a line of its own,
# its pack cache, which it makes as tier 1 does) and exits 77 on a wrong
# password, else $STUB_RC (default 0) after writing restored.txt.
STUB = textwrap.dedent("""\
    #!/bin/sh
    [ "${1:-}" = "--help" ] && exit 0
    pw="" prev="" target="" repo="" list=0
    for a in "$@"; do
        case "$prev" in
            --password-file) pw="$(cat "$a")" ;;
            --restore-folder) target="$a" ;;
            --repo) repo="$a" ;;
        esac
        [ "$a" = "--list-snapshots" ] && list=1
        prev="$a"
    done
    if [ "$list" = 1 ]; then
        printf 'CHECK %s\\n' "$repo" >> "$STUB_LOG"
        [ "$pw" = "$GOOD_PW" ] && exit 0
        exit 77
    fi
    printf 'RUN repo=%s target=%s pw=%s\\n' "$repo" "$target" "$pw" >> "$STUB_LOG"
    printf 'CACHE %s\\n' "${LCSAS_PACK_CACHE_DIR-}" >> "$STUB_LOG"
    if [ -n "${LCSAS_PACK_CACHE_DIR:-}" ]; then mkdir -p "$LCSAS_PACK_CACHE_DIR"; fi
    [ "$pw" = "$GOOD_PW" ] || exit 77
    printf 'restored\\n' > "$target/restored.txt"
    exit "${STUB_RC:-0}"
""")


def _marker(set_id: str, name: str, split: str = "none", split_id: str = "") -> str:
    return (
        "# LCSAS backup set marker. Restore works without this file.\n"
        f"format=1\nid={set_id}\nname={name}\nname_cmd=x\n"
        f"split={split}\nsplit_id={split_id}\n"
    )


def _set(root: Path, set_id: str, name: str | None, *, tag: str = "meta",
         split: str = "none", split_id: str = "") -> Path:
    """metadata/<set_id>/ under *root*: keys/, index/ and snapshots/, each
    holding a file named after *tag*, and the marker unless *name* is None."""
    repo = root / "metadata" / set_id
    for sub in ("keys", "index", "snapshots"):
        (repo / sub).mkdir(parents=True, exist_ok=True)
        (repo / sub / f"{sub}-{tag}").write_text(tag)
    if name is not None:
        (repo / "LCSAS_BACKUP_SET.txt").write_text(_marker(set_id, name, split, split_id))
    return repo


def _meta(root: Path, *, keyshare: bool | str = False) -> Path:
    """A META disc: recovery/ with the stub tier 1 and the sentinel
    recovery/scripts/restore.sh (the disc is in the drive while it is
    there).  *keyshare*: True copies the real lcsas-shares; a string is
    a log file for a wrapper that records each file's mode first."""
    recovery = root / "recovery"
    bin_dir = recovery / "bin" / HOST_TARGET
    bin_dir.mkdir(parents=True)
    (bin_dir / "lcsas-restore").write_text(STUB)
    (bin_dir / "lcsas-restore").chmod(0o755)
    if keyshare:
        real = bin_dir / "lcsas-shares.real"
        shutil.copy2(KEYSHARE_REAL, real)
        real.chmod(0o755)
        log = keyshare if isinstance(keyshare, str) else "/dev/null"
        (bin_dir / "lcsas-shares").write_text(textwrap.dedent(f"""\
            #!/bin/sh
            for a in "$@"; do
                [ -f "$a" ] || continue
                printf '%s %s\\n' "$(stat -c %a "$a")" \\
                    "$(stat -c %a "$(dirname "$a")")" >> '{log}'
            done
            exec '{real}' "$@"
        """))
        (bin_dir / "lcsas-shares").chmod(0o755)
    (recovery / "scripts").mkdir()
    (recovery / "scripts" / "restore.sh").write_text("# the META disc is in\n")
    return recovery


def _data_disc(media: Path, dirname: str, label: str | None, *,
               json_label: bool = False, catalog_mtime: int | None = None) -> Path:
    """A data disc root under *media*, labelled in VOLUME_INFO.txt (or in
    volume_info.json), with an optional catalog.db of a given mtime."""
    root = media / dirname
    root.mkdir(parents=True, exist_ok=True)
    if label is not None and not json_label:
        (root / "VOLUME_INFO.txt").write_text(
            "ABOUT THIS DISC\n===============\n\n"
            f"  Label:         {label}\r\n  Prepared on:   2026-01-01\n"
        )
    if label is not None and json_label:
        (root / "volume_info.json").write_text(f'{{"type": "data", "label": "{label}"}}\n')
    if catalog_mtime is not None:
        (root / "catalog.db").write_text("not a real catalog")
        os.utime(root / "catalog.db", (catalog_mtime, catalog_mtime))
    return root


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    media = tmp_path / "media"
    media.mkdir(exist_ok=True)
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir(exist_ok=True)
    env = {
        **os.environ,
        "LCSAS_MOUNT_DIRS": str(media),
        "LCSAS_ALLOW_NO_PACK_SEARCH": "1",
        "LCSAS_SKIP_SPACE_CHECK": "1",
        "LCSAS_TOOLS_DIR": str(tmp_path / "tools"),
        "TMPDIR": str(tmpdir),
        "STUB_LOG": str(tmp_path / "stub.log"),
        "GOOD_PW": GOOD_PW,
        **extra,
    }
    for var in ("LCSAS_PASSWORD", "LCSAS_PASSWORD_FILE", "LCSAS_BACKUP_SET", "LCSAS_RELOCATED",
                "LCSAS_META_DISC", "LCSAS_NO_RELOCATE", "LCSAS_TIER_FALLBACK",
                "LCSAS_INTERACTIVE", "LCSAS_NEWEST_DISC_PROMPT",
                "LCSAS_ANOTHER_SET", "LCSAS_SHARES_DIR", "LCSAS_PACK_CACHE_DIR"):
        if var not in extra:
            env.pop(var, None)
    # The META fixtures here are copies that can be written to, run where
    # they are, and since #627 item 6 such a run asks for the newest data
    # disc as a relocated one does.  Only the tests of that step see it:
    # the relocated ones (LCSAS_RELOCATED) and those that name
    # LCSAS_NEWEST_DISC_PROMPT.
    if "LCSAS_RELOCATED" not in extra and "LCSAS_NEWEST_DISC_PROMPT" not in extra:
        env["LCSAS_NEWEST_DISC_PROMPT"] = "0"
    # The folder questions here are answered on a pipe: on a computer
    # whose /tmp is in RAM, the question about a folder in RAM (#1195)
    # would take the next line.  It has tests of its own
    # (test_restore_sh_tmpfs_target_warns.py).
    env.setdefault("LCSAS_ALLOW_TMPFS_RESTORE_FOLDER", "1")
    env.pop("LCSAS_FORBID_TMPFS_RESTORE_FOLDER", None)
    return env


def _run(recovery: Path, target: Path, env: dict[str, str], stdin: str = "",
         args: tuple[str, ...] = (),
         ) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(RESTORE_SH), "--restore-folder", str(target), *args,
         str(recovery)],
        input=stdin, capture_output=True, text=True, env=env, timeout=30,
    )


def _log(tmp_path: Path) -> list[str]:
    log = tmp_path / "stub.log"
    return log.read_text().splitlines() if log.exists() else []


def _runs(tmp_path: Path) -> list[str]:
    return [ln for ln in _log(tmp_path) if ln.startswith("RUN ")]


def _checks(tmp_path: Path) -> list[str]:
    return [ln for ln in _log(tmp_path) if ln.startswith("CHECK ")]


def _menu(stderr: str) -> list[str]:
    return [ln.strip() for ln in stderr.splitlines() if ln.startswith("  ") and ") " in ln[:8]]


def _traced(env: dict[str, str]) -> tuple[str, dict[str, str]]:
    """conftest's trace rewrite, for the Popen and pty runs."""
    env = dict(env)
    if os.environ.get("LCSAS_TRACE_VIA_BASH") and os.environ.get("LCSAS_SHELL_TRACE"):
        env["LCSAS_SHELL_TRACE"] = os.environ["LCSAS_SHELL_TRACE"]
        return "bash", env
    return "sh", env


class _Session:
    """restore.sh on a pipe, answered one prompt at a time."""

    def __init__(self, argv: list[str], env: dict[str, str]) -> None:
        interp, env = _traced(env)
        self.proc = subprocess.Popen(
            [interp, *argv], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, env=env,
        )
        self._buf = bytearray()
        self._mark = 0
        self._lock = threading.Lock()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for chunk in iter(lambda: self.proc.stdout.read1(4096), b""):  # type: ignore[union-attr]
            with self._lock:
                self._buf += chunk

    @property
    def text(self) -> str:
        with self._lock:
            return self._buf.decode(errors="replace")

    def expect(self, needle: str, timeout: float = 20) -> str:
        deadline = time.monotonic() + _scaled_timeout(timeout)
        while time.monotonic() < deadline:
            text = self.text
            i = text.find(needle, self._mark)
            if i >= 0:
                self._mark = i + len(needle)
                return text
            if self.proc.poll() is not None and not self._reader.is_alive():
                break
            time.sleep(0.05)
        raise AssertionError(f"never saw {needle!r}; output:\n{self.text}")

    def send(self, line: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(line.encode())
        self.proc.stdin.flush()

    def finish(self) -> int:
        assert self.proc.stdin is not None
        self.proc.stdin.close()
        rc = self.proc.wait(timeout=_scaled_timeout(30))
        self._reader.join(timeout=_scaled_timeout(10))
        return rc


def _shares(secret: bytes, k: int, n: int) -> tuple[list[str], str]:
    """SLIP-39 shares of *secret* (K of N) and their Split ID."""
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from lcsas.keyshare import share_identifier, split_secret
    from lcsas.keyshare.codec import encode_master_secret

    mnemonics = split_secret(encode_master_secret(secret), k, n)
    return mnemonics, f"{share_identifier(mnemonics[0]):05d}"


def _card(mnemonic: str) -> str:
    """A printed share card: prose around the words."""
    return f"SHARE CARD\nBackup set: invented\n\n{mnemonic}\n\nKeep this card safe.\n"


# ── F4: names, not ids (#606) ────────────────────────────────────────


def _two_sets(tmp_path: Path, **photos: str) -> Path:
    recovery = _meta(tmp_path / "meta")
    _set(tmp_path / "meta", DOCS_ID, DOCS)
    _set(tmp_path / "meta", PHOTOS_ID, PHOTOS, **photos)
    return recovery


def test_the_set_list_shows_names_and_the_split_not_ids(tmp_path: Path) -> None:
    """The menu shows each set's name, with the split note; the UUIDs
    (the folder names) are not what the reader picks from."""
    recovery = _two_sets(tmp_path, split="2-of-3", split_id="04321")
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW), stdin="1\n")
    assert res.returncode == 0, res.stderr
    assert _menu(res.stderr) == [
        f"1) {DOCS}",
        f"2) {PHOTOS} (password split: any 2 of 3 share cards)",
    ], res.stderr
    assert f"repo={tmp_path}/meta/metadata/{DOCS_ID} " in _runs(tmp_path)[0]
    assert f"[restore.sh] backup set: {DOCS}" in res.stderr


@pytest.mark.parametrize("answer", [PHOTOS, PHOTOS_ID, "2"])
def test_a_set_is_chosen_by_its_name_its_id_or_its_number(tmp_path: Path, answer: str) -> None:
    recovery = _two_sets(tmp_path)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW), stdin=f"{answer}\n")
    assert res.returncode == 0, res.stderr
    assert f"repo={tmp_path}/meta/metadata/{PHOTOS_ID} " in _runs(tmp_path)[0]


@pytest.mark.parametrize("value", [PHOTOS, PHOTOS_ID])
def test_lcsas_repo_matches_the_name_or_the_id(tmp_path: Path, value: str) -> None:
    """resume.sh and restore_auto.sh pass the id; a person passes the name."""
    recovery = _two_sets(tmp_path)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=value))
    assert res.returncode == 0, res.stderr
    assert "Several backup sets" not in res.stderr
    assert f"repo={tmp_path}/meta/metadata/{PHOTOS_ID} " in _runs(tmp_path)[0]


def test_a_hostile_name_is_printed_and_matched_never_run(tmp_path: Path) -> None:
    """A name is untrusted text off a disc: $( ), backticks, a glob and a
    leading dash are printed as they are and matched literally; control
    characters never reach the terminal."""
    pwned = tmp_path / "pwned"
    hostile = f"-n $(touch {pwned}1) `touch {pwned}2` *"
    recovery = _meta(tmp_path / "meta")
    _set(tmp_path / "meta", DOCS_ID, DOCS)
    _set(tmp_path / "meta", PHOTOS_ID, hostile + "\x1b[31m")
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW), stdin="1\n")
    assert res.returncode == 0, res.stderr
    # Listed by name: "-" sorts before "d".
    assert _menu(res.stderr) == [f"1) {hostile}[31m", f"2) {DOCS}"], res.stderr
    assert f"repo={tmp_path}/meta/metadata/{PHOTOS_ID} " in _runs(tmp_path)[0]
    assert "\x1b" not in res.stderr
    assert not list(tmp_path.glob("pwned*")), "a name was run as a command"

    # LCSAS_BACKUP_SET matches it literally; "*" matches no set.
    res = _run(recovery, tmp_path / "out2",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=hostile + "[31m"))
    assert res.returncode == 0, res.stderr
    assert f"repo={tmp_path}/meta/metadata/{PHOTOS_ID} " in _runs(tmp_path)[-1]
    res = _run(recovery, tmp_path / "out3",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET="*"))
    assert res.returncode == 1
    assert "not among the available backup sets" in res.stderr
    assert not list(tmp_path.glob("pwned*"))


def test_no_marker_or_a_marker_for_another_folder_shows_the_id(tmp_path: Path) -> None:
    recovery = _meta(tmp_path / "meta")
    _set(tmp_path / "meta", DOCS_ID, None)
    photos = _set(tmp_path / "meta", PHOTOS_ID, None)
    (photos / "LCSAS_BACKUP_SET.txt").write_text(_marker(DOCS_ID, "copied from elsewhere"))
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW), stdin="1\n")
    assert res.returncode == 0, res.stderr
    assert _menu(res.stderr) == [f"1) {DOCS_ID}", f"2) {PHOTOS_ID}"]
    assert "backup set:" not in res.stderr


def test_a_name_two_sets_share_is_refused(tmp_path: Path) -> None:
    recovery = _meta(tmp_path / "meta")
    _set(tmp_path / "meta", DOCS_ID, PHOTOS)
    _set(tmp_path / "meta", PHOTOS_ID, PHOTOS)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW), stdin=f"{PHOTOS}\n")
    assert res.returncode == 1
    assert f"More than one backup set is called {PHOTOS}" in res.stderr
    assert not _runs(tmp_path)


def test_the_name_comes_from_another_copy_when_a_disc_has_no_marker(tmp_path: Path) -> None:
    """A data disc made before the marker existed: the set is read from
    it, but its name comes from the META disc's copy."""
    recovery = _two_sets(tmp_path, split="2-of-3")
    disc = _data_disc(tmp_path / "media", "DISC", "LCSAS_TEST_TINY_2026_0001")
    _set(disc, DOCS_ID, None, tag="disc")
    _set(disc, PHOTOS_ID, None, tag="disc")
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW), stdin="2\n")
    assert res.returncode == 0, res.stderr
    assert _menu(res.stderr) == [
        f"1) {DOCS}", f"2) {PHOTOS} (password split: any 2 of 3 share cards)",
    ], res.stderr
    assert f"repo={disc}/metadata/{PHOTOS_ID} " in _runs(tmp_path)[0]


def test_a_wrong_answer_is_asked_again_and_q_quits(tmp_path: Path) -> None:
    recovery = _two_sets(tmp_path)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_INTERACTIVE="on"),
               stdin="holidays\nq\n")
    assert res.returncode == 65, res.stderr
    assert "no backup set named holidays" in res.stderr
    assert "Type its number, its name or its id" in res.stderr
    assert res.stderr.count("Choose a backup set") == 2
    # No answer at all: the input ended, as good as Q (C5: 65).
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW), stdin="")
    assert res.returncode == 65
    assert "no backup set chosen" in res.stderr


# ── F5: the newest data disc's copy (#605, C2) ───────────────────────


@pytest.mark.parametrize(("older", "newer"), [
    ("LCSAS_TEST_TINY_2026_0001", "LCSAS_TEST_TINY_2026_0002"),
    ("LCSAS_CD700_2025_0009", "LCSAS_CD700_2026_0001"),
])
def test_the_newest_label_wins_not_the_scan_order(tmp_path: Path, older: str, newer: str) -> None:
    """The copy on the disc with the newest label is used, whatever the
    order the discs are found in (the older disc sorts first here), and
    whatever the catalogs' mtimes say; the META copy is the fallback."""
    recovery = _two_sets(tmp_path)
    old = _data_disc(tmp_path / "media", "AAA", older, catalog_mtime=2_000_000_000)
    new = _data_disc(tmp_path / "media", "ZZZ", newer, catalog_mtime=1_000_000_000)
    for disc, tag in ((old, "old"), (new, "new")):
        _set(disc, DOCS_ID, DOCS, tag=tag)
        _set(disc, PHOTOS_ID, PHOTOS, tag=tag)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS))
    assert res.returncode == 0, res.stderr
    assert f"repo={new}/metadata/{DOCS_ID} " in _runs(tmp_path)[0], res.stderr


def test_label_from_volume_info_json_and_unlabelled_discs_rank_lower(tmp_path: Path) -> None:
    recovery = _two_sets(tmp_path)
    plain = _data_disc(tmp_path / "media", "AAA", None, catalog_mtime=2_000_000_000)
    labelled = _data_disc(tmp_path / "media", "BBB", "LCSAS_TEST_TINY_2026_0001",
                          json_label=True)
    _set(plain, DOCS_ID, DOCS, tag="plain")
    _set(labelled, DOCS_ID, DOCS, tag="labelled")
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS))
    assert res.returncode == 0, res.stderr
    assert f"repo={labelled}/metadata/{DOCS_ID} " in _runs(tmp_path)[0]


def test_sets_only_on_the_meta_disc_or_only_on_a_data_disc_are_offered(tmp_path: Path) -> None:
    """A set made after the META disc is on the data discs only; a set on
    the META disc only keeps its META copy (the fallback)."""
    recovery = _meta(tmp_path / "meta")
    _set(tmp_path / "meta", DOCS_ID, DOCS)
    # The disc shares a set with the META disc: one that shares none is
    # another archive's, and is refused (#952).
    _set(tmp_path / "meta", PHOTOS_ID, PHOTOS)
    disc = _data_disc(tmp_path / "media", "DISC", "LCSAS_TEST_TINY_2026_0003")
    _set(disc, LATE_ID, "added later", tag="disc")
    _set(disc, PHOTOS_ID, PHOTOS, tag="disc")
    # A META disc found under the mount dirs (not the one we run from)
    # ranks below every data disc.
    other_meta = tmp_path / "media" / "OLDMETA"
    _set(other_meta, LATE_ID, "added later", tag="oldmeta")
    (other_meta / "volume_info.json").write_text('{"type": "meta"}\n')
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW), stdin="1\n")
    assert res.returncode == 0, res.stderr
    # Best copy first: the data disc's sets, then the META-only ones.
    assert _menu(res.stderr) == ["1) added later", f"2) {DOCS}", f"3) {PHOTOS}"], res.stderr
    assert f"repo={disc}/metadata/{LATE_ID} " in _runs(tmp_path)[0]
    # Another set: another folder (the first one's marker names that set).
    res = _run(recovery, tmp_path / "out2",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW), stdin="2\n")
    assert res.returncode == 0, res.stderr
    assert f"repo={tmp_path}/meta/metadata/{DOCS_ID} " in _runs(tmp_path)[-1]


def test_the_tools_copy_from_a_newer_disc_beats_an_older_disc(tmp_path: Path) -> None:
    """The next set (or a resumed run) with an older disc in the drive
    uses the tools folder's copy, refreshed from the newest disc."""
    recovery = _two_sets(tmp_path)
    tools = tmp_path / "tools"
    copy = _set(tools, DOCS_ID, DOCS, tag="tools")
    (tools / ".lcsas-tools").write_text("")
    (tools / "metadata" / ".from").mkdir()
    (tools / "metadata" / ".from" / DOCS_ID).write_text("LCSAS_TEST_TINY_2026_0002\n")
    old = _data_disc(tmp_path / "media", "OLD", "LCSAS_TEST_TINY_2026_0001")
    _set(old, DOCS_ID, DOCS, tag="old")
    _set(old, PHOTOS_ID, PHOTOS, tag="old")
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS, STUB_RC="1"))
    assert res.returncode == 1, res.stderr
    assert f"repo={copy} " in _runs(tmp_path)[0], res.stderr
    # ...and the older disc's copy never replaces it.
    assert (copy / "index" / "index-tools").is_file()
    assert not (copy / "index" / "index-old").exists()
    # Without the tag (a META copy), the older disc's copy is better.
    (tools / "metadata" / ".from" / DOCS_ID).unlink()
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS, STUB_RC="1"))
    assert f"repo={old}/metadata/{DOCS_ID} " in _runs(tmp_path)[-1], res.stderr


def _single_drive(tmp_path: Path) -> tuple[Path, Path]:
    """The META disc as relocated: LCSAS_RELOCATED names it, its sentinel
    says it is in the drive, and no data disc is mounted yet."""
    meta = tmp_path / "meta"
    recovery = _meta(meta)
    _set(meta, DOCS_ID, DOCS)
    _set(meta, PHOTOS_ID, PHOTOS)
    return meta, recovery


@pytest.mark.parametrize(("device", "eject"), [
    ("/dev/sr1", "or type  sudo eject /dev/sr1  in another terminal."),
    ("/dev/loop3", None),
    ("/dev/sda1", "To take the META disc out, use your file manager's Eject."),
])
def test_the_box_names_the_drive_the_meta_disc_is_in(
    tmp_path: Path, device: str, eject: str | None,
) -> None:
    """#1303: the box named /dev/sr0 always.  With the META disc mounted
    from an image file (a loop device), that command took the DATA disc
    out; with two drives it could too.  An image is in no drive: nothing
    says to take it out, in the box or after an ENTER with no disc in."""
    meta, recovery = _single_drive(tmp_path)
    table = tmp_path / "mounts"
    table.write_text("/dev/vda1 / ext4 rw 0 0\n"
                     f"{device} {os.path.realpath(meta)} iso9660 ro 0 0\n")
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_RELOCATED=str(meta),
                    LCSAS_PROC_MOUNTS=str(table), LCSAS_BACKUP_SET=DOCS_ID),
               stdin="\nq\n")
    assert res.returncode == 65, res.stderr
    assert "sudo eject /dev/sr0" not in res.stderr, res.stderr
    if eject is None:
        assert "Put your NEWEST data disc in the drive" in res.stderr, res.stderr
        assert "eject" not in res.stderr.lower(), res.stderr
        assert "META disc out" not in res.stderr, res.stderr
        assert "The META disc is still in the drive" not in res.stderr, res.stderr
        assert "No data disc found yet" in res.stderr, res.stderr
    else:
        assert "Take the META disc out and put in your NEWEST data disc" in res.stderr
        assert eject in res.stderr, res.stderr
        assert "The META disc is still in the drive" in res.stderr, res.stderr


@pytest.mark.parametrize(("device", "image"), [("/dev/sr0", "0"), ("/dev/loop3", "1")])
def test_tier1_is_told_when_the_meta_disc_is_an_image(
    tmp_path: Path, device: str, image: str,
) -> None:
    """#1303: tier 1's own disc box said to eject the META disc also when
    it is an image file.  LCSAS_META_IMAGE tells it (what the box then
    says: recovery/tests/test_multidisc.py).  An inherited value does not
    count."""
    meta, recovery = _single_drive(tmp_path)
    tier1 = recovery / "bin" / HOST_TARGET / "lcsas-restore"
    tier1.write_text(STUB.replace(
        "printf 'CACHE ", "printf 'IMAGE %s\\n' \"${LCSAS_META_IMAGE-}\" >> \"$STUB_LOG\"\n"
        "printf 'CACHE "))
    table = tmp_path / "mounts"
    table.write_text("/dev/vda1 / ext4 rw 0 0\n"
                     f"{device} {os.path.realpath(meta)} iso9660 ro 0 0\n")
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_RELOCATED=str(meta), LCSAS_PASSWORD=GOOD_PW,
                    LCSAS_PROC_MOUNTS=str(table), LCSAS_BACKUP_SET=DOCS_ID,
                    LCSAS_NEWEST_DISC_PROMPT="0", LCSAS_META_IMAGE="stale"))
    assert res.returncode == 0, res.stderr
    assert f"IMAGE {image}" in _log(tmp_path), _log(tmp_path)


@pytest.mark.parametrize("data_disc_in", [False, True])
def test_the_meta_disc_may_come_out_is_said_only_with_no_data_disc_in(
    tmp_path: Path, data_disc_in: bool,
) -> None:
    """#1303: "you may eject the META disc when the binary prompts for a
    data disc" showed with the data disc in the drive already."""
    meta, recovery = _single_drive(tmp_path)
    if data_disc_in:
        _put_in(tmp_path, _shelf_discs(tmp_path, "0002")["0002"])
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_RELOCATED=str(meta), LCSAS_PASSWORD=GOOD_PW,
                    LCSAS_BACKUP_SET=DOCS_ID, LCSAS_NEWEST_DISC_PROMPT="0"))
    assert res.returncode == 0, res.stderr
    assert (MAY_EJECT in res.stderr) is not data_disc_in, res.stderr


def test_the_newest_disc_step_waits_for_a_labelled_data_disc(tmp_path: Path) -> None:
    """C7: the box, then ENTER rescans: the META disc still in, nothing
    mounted, a disc with no label, and at last the newest data disc,
    whose full label is printed.  Its copy of every set it holds
    replaces the META disc's index/ and snapshots/ in the tools folder,
    keys/ are added, and a set it does not hold keeps the META copy."""
    meta, recovery = _single_drive(tmp_path)
    media = tmp_path / "media"
    env = _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_RELOCATED=str(meta),
               LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS, STUB_RC="1")
    s = _Session([str(RESTORE_SH), "--restore-folder", str(tmp_path / "out"), str(recovery)], env)
    s.expect("put in your NEWEST data disc")
    s.expect("ENTER, S or Q: ")
    # /mnt, not /media: mounting over /media hides /media/$USER/*, where a
    # live USB stick (the tools folder, the target) is mounted.
    assert "sudo mount /dev/sr0 /mnt" in s.text and "/dev/sr0 /media" not in s.text
    s.send("\n")
    s.expect("The META disc is still in the drive")
    (meta / "recovery" / "scripts" / "restore.sh").unlink()   # ejected
    s.expect("ENTER, S or Q: ")
    s.send("\n")
    s.expect("No data disc found yet")
    plain = media / "PLAIN"
    _set(plain, DOCS_ID, DOCS, tag="plain")
    s.expect("ENTER, S or Q: ")
    s.send("\n")
    s.expect("is not an LCSAS data disc")
    shutil.rmtree(plain)
    old = _data_disc(media, "LCSAS_TEST_TINY_2026", "LCSAS_TEST_TINY_2026_0001")
    _set(old, DOCS_ID, DOCS, tag="old")
    new = _data_disc(media, "LCSAS_TEST_TINY_20261", "LCSAS_TEST_TINY_2026_0002")
    _set(new, DOCS_ID, DOCS, tag="new")
    s.expect("ENTER, S or Q: ")
    s.send("\n")
    s.expect("Found the data disc labelled LCSAS_TEST_TINY_2026_0002")
    s.expect("copying the backup sets' metadata from the disc labelled")
    rc = s.finish()
    assert rc == 1, s.text
    assert f"repo={new}/metadata/{DOCS_ID} " in _runs(tmp_path)[0], s.text

    copied = tmp_path / "tools" / "metadata"
    assert sorted(p.name for p in (copied / DOCS_ID / "index").iterdir()) == ["index-new"]
    assert sorted(p.name for p in (copied / DOCS_ID / "snapshots").iterdir()) == ["snapshots-new"]
    # keys/ from both: here the tools folder had no copy yet (the run is
    # not really relocated), so the META disc's copy is the base.
    assert sorted(p.name for p in (copied / DOCS_ID / "keys").iterdir()) == [
        "keys-meta", "keys-new"]
    assert (copied / ".from" / DOCS_ID).read_text().strip() == "LCSAS_TEST_TINY_2026_0002"
    assert not (copied / PHOTOS_ID).exists(), "no data disc holds that set"
    assert "LCSAS_NEWEST_DISC_PROMPT=0" in (tmp_path / "tools" / "resume.sh").read_text()


def test_the_merge_unions_keys_and_keeps_meta_only_sets(tmp_path: Path) -> None:
    """Relocated, the tools folder is META_ROOT: it holds the META disc's
    copies, and the newest disc refreshes the sets it holds."""
    tools = tmp_path / "tools"
    recovery = _meta(tools)
    (tools / ".lcsas-tools").write_text("")
    _set(tools, DOCS_ID, DOCS, tag="meta")
    _set(tools, PHOTOS_ID, PHOTOS, tag="meta")
    new = _data_disc(tmp_path / "media", "NEW", "LCSAS_TEST_TINY_2026_0002")
    _set(new, DOCS_ID, DOCS, tag="new")
    (tools / "recovery" / "scripts" / "restore.sh").unlink()
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_RELOCATED=str(tmp_path / "gone-meta"),
                    LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=PHOTOS, STUB_RC="1"))
    assert res.returncode == 1, res.stderr
    docs = tools / "metadata" / DOCS_ID
    assert sorted(p.name for p in (docs / "keys").iterdir()) == ["keys-meta", "keys-new"]
    assert sorted(p.name for p in (docs / "index").iterdir()) == ["index-new"]
    photos = tools / "metadata" / PHOTOS_ID
    assert sorted(p.name for p in (photos / "index").iterdir()) == ["index-meta"]
    assert f"repo={photos} " in _runs(tmp_path)[0]
    # A second run with the same disc copies nothing again.
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_RELOCATED=str(tmp_path / "gone-meta"),
                    LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=PHOTOS, STUB_RC="1"))
    assert "copying the backup sets' metadata" not in res.stderr


@pytest.mark.parametrize(("answer", "rc", "said"), [
    ("s\n", 0, "Skipped: using the copies on the META disc."),
    ("S\n", 0, "Skipped: using the copies on the META disc."),
    ("q\n", 65, "Stopped at your request."),
    ("later\nQ\n", 65, "Press ENTER once the disc is in, or type S or Q."),
    ("", 65, "Stopped at your request."),
])
def test_the_newest_disc_step_skip_and_quit(
    tmp_path: Path, answer: str, rc: int, said: str,
) -> None:
    meta, recovery = _single_drive(tmp_path)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_RELOCATED=str(meta),
                    LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID),
               stdin=answer)
    assert res.returncode == rc, res.stderr
    assert said in res.stderr
    if rc == 0:
        assert f"repo={meta}/metadata/{DOCS_ID} " in _runs(tmp_path)[0]
    else:
        assert not _runs(tmp_path)


@pytest.mark.parametrize("case", ["pipe", "off", "prompt-off", "no-meta",
                                  "read-only-meta"])
def test_the_newest_disc_step_is_asked_only_when_it_can_be(tmp_path: Path, case: str) -> None:
    """Not for a pipe (the blind harness's restore_auto.sh, automation),
    not with LCSAS_INTERACTIVE=off or LCSAS_NEWEST_DISC_PROMPT=0, not
    without a META disc, and not run where it is from a META disc that
    cannot be written to (the disc itself, which cannot come out while
    the script runs from it).  With a data disc already mounted, the
    question about that disc is asked instead (rc14 Q10, below)."""
    meta, recovery = _single_drive(tmp_path)
    extra = {"LCSAS_INTERACTIVE": "on", "LCSAS_RELOCATED": str(meta)}
    if case == "pipe":
        del extra["LCSAS_INTERACTIVE"]
    elif case == "off":
        extra["LCSAS_INTERACTIVE"] = "off"
    elif case == "prompt-off":
        extra["LCSAS_NEWEST_DISC_PROMPT"] = "0"
    else:
        if case == "read-only-meta" and os.geteuid() == 0:
            pytest.skip("root writes to a 0555 folder")
        del extra["LCSAS_RELOCATED"]
        extra["LCSAS_NEWEST_DISC_PROMPT"] = "1"
        if case == "no-meta":
            # Not a META disc: no recovery/scripts/restore.sh at its root.
            (recovery / "scripts" / "restore.sh").unlink()
        else:
            meta.chmod(0o555)
    try:
        res = _run(recovery, tmp_path / "out",
                   _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID, **extra))
    finally:
        meta.chmod(0o755)
    assert res.returncode == 0, res.stderr
    assert "NEWEST data disc" not in res.stderr


# ── #1171: no restore program, no newest data disc question ─────────

_NO_BIN = "Exit code 64 = no_recovery_binary_available."


def _no_tier_path(tmp_path: Path, *stubs: str, no_tier: bool = True) -> str:
    """A PATH of the system's folders, after a folder that holds a stub
    of each of *stubs*.  With *no_tier*, the row needs no stock restic
    or rustic (tier 2b) of the host's on it, and skips on a host that
    has one there.  (Developers and CI install them in /usr/local/bin
    and ~/.local/bin.)"""
    system = "/usr/bin:/bin"
    for tool in ("restic", "rustic") if no_tier else ():
        if shutil.which(tool, path=system):
            pytest.skip(f"{tool} is in {system}: tier 2b is here on this host")
    folder = tmp_path / "on-path"
    folder.mkdir()
    for name in stubs:
        (folder / name).write_text("#!/bin/sh\nexit 0\n")
        (folder / name).chmod(0o755)
    return f"{folder}:{system}"


@pytest.mark.parametrize(("here", "asked"), [
    ("nothing", False),
    ("tier 1 not executable", False),
    ("a data disc with no label", False),
    ("rustic-static", True),
    ("restic on PATH", True),
    ("python_reader.py and python3", True),
])
def test_with_no_restore_program_the_newest_disc_is_not_asked_for(
    tmp_path: Path, here: str, asked: bool,
) -> None:
    """#1171: run off the META disc with no data disc in, and no restore
    program here that could read one, the newest data disc is not asked
    for: no disc swap can help.  The run stops at once with the no-
    recovery-binary exit 64 and its message, and does not say the META
    disc may come out; restore.bat does not ask either with neither
    lcsas-restore.exe nor rustic-static.exe (#631, #1274).  Tier 1 there
    but not executable is no program either (#496).  A
    data disc in with no label is not asked about (restore.bat does not
    ask then).  With any program that may read a data disc, the question
    stays: tier 2 (rustic-static: the newest disc brings the pack list
    it goes by), a stock restic on PATH (tier 2b), or python_reader.py
    with a python3 (tier 3).  Q (here the end of the input) stops it
    with 65."""
    meta, recovery = _single_drive(tmp_path)
    tier1 = recovery / "bin" / HOST_TARGET / "lcsas-restore"
    extra = {"LCSAS_ALLOW_PYTHON_TIER": "0"}
    stubs: list[str] = []
    if here == "tier 1 not executable":
        tier1.chmod(0o644)
    elif here == "rustic-static":
        tier1.rename(tier1.with_name("rustic-static"))
    else:
        tier1.unlink()
    if here == "a data disc with no label":
        _no_label_disc(tmp_path)
    elif here == "restic on PATH":
        stubs.append("restic")
    elif here == "python_reader.py and python3":
        # Neither is run: the run stops at the question.
        (meta / "python_reader.py").write_text("# python_reader.py\n")
        stubs.append("python3")
        extra["LCSAS_ALLOW_PYTHON_TIER"] = "1"
    path = _no_tier_path(tmp_path, *stubs, no_tier=not asked)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_RELOCATED=str(meta),
                    LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID, PATH=path,
                    **extra))
    if asked:
        assert res.returncode == 65, res.stderr
        assert "put in your NEWEST data disc" in res.stderr, res.stderr
        assert "Stopped at your request." in res.stderr
        return
    assert res.returncode == 64, res.stderr
    assert _NO_BIN in res.stderr, res.stderr
    assert "NEWEST data disc" not in res.stderr, res.stderr
    assert "ENTER, S or Q" not in res.stderr
    assert "highest-numbered data disc" not in res.stderr
    assert "has no label" not in res.stderr
    assert MAY_EJECT not in res.stderr
    assert not _runs(tmp_path)


@pytest.mark.parametrize(("here", "asked"), [
    ("rustic-static", False),
    ("restic on PATH", False),
    ("python_reader.py and python3", True),
    ("tier 1", True),
])
def test_list_snapshots_asks_for_the_newest_disc_only_with_a_lister(
    tmp_path: Path, here: str, asked: bool,
) -> None:
    """#1276: --list-snapshots lists only with tier 1 or tier 3 (the
    list step).  Run off the META disc with no data disc in and only
    tier 2 (rustic-static) or tier 2b (restic on PATH), the newest data
    disc is not asked for: no swap lets those list.  The run stops at
    once with the list step's words and exit ("No reader here can list
    them", 1; restore.bat's too), where it used to ask the heir to take
    the META disc out first, and not with the guard's advice to put in
    the newest data disc.  restore.bat does not ask either without
    lcsas-restore.exe (#1274).  With
    python_reader.py and a python3, or with tier 1, the question stays:
    Q (here the end of the input) stops it with 65."""
    meta, recovery = _single_drive(tmp_path)
    tier1 = recovery / "bin" / HOST_TARGET / "lcsas-restore"
    extra = {"LCSAS_ALLOW_PYTHON_TIER": "0"}
    stubs: list[str] = []
    if here == "rustic-static":
        tier1.rename(tier1.with_name("rustic-static"))
    elif here != "tier 1":
        tier1.unlink()
    if here == "restic on PATH":
        stubs.append("restic")
    elif here == "python_reader.py and python3":
        # Neither is run: the run stops at the question.
        (meta / "python_reader.py").write_text("# python_reader.py\n")
        stubs.append("python3")
        extra["LCSAS_ALLOW_PYTHON_TIER"] = "1"
    # A host's own restic or rustic (tier 2b) lists nothing either, so
    # no row skips for one.
    path = _no_tier_path(tmp_path, *stubs, no_tier=False)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_RELOCATED=str(meta),
                    LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID, PATH=path,
                    **extra),
               args=("--list-snapshots",))
    if asked:
        assert res.returncode == 65, res.stderr
        assert "put in your NEWEST data disc" in res.stderr, res.stderr
        assert "Stopped at your request." in res.stderr
        return
    assert res.returncode == 1, res.stderr
    assert "No reader here can list them" in res.stderr, res.stderr
    assert _NO_BIN not in res.stderr, res.stderr
    assert "newest data disc" not in res.stderr.lower(), res.stderr
    assert "ENTER, S or Q" not in res.stderr
    assert MAY_EJECT not in res.stderr
    assert not _runs(tmp_path)


# ── rc14 Q7a, Q10: a data disc already in ───────────────────────────

TINY = "LCSAS_TEST_TINY_2026_"


def _highest_question(label: str) -> str:
    """rc14 Q10, in the owner's words."""
    return (f"\nThe disc in the drive is {label}.\n"
            "Use the highest-numbered disc you have: it knows every backup set.\n"
            f"If {label} is the highest, press ENTER.\n"
            "Otherwise put in the higher one, then press ENTER. ")


def _shelf_discs(tmp_path: Path, *numbers: str) -> dict[str, Path]:
    """Data discs on a shelf (not in a drive), each holding the DOCS set
    tagged with its label."""
    discs = {}
    for n in numbers:
        root = _data_disc(tmp_path / "shelf", TINY + n, TINY + n)
        _set(root, DOCS_ID, DOCS, tag=TINY + n)
        discs[n] = root
    return discs


def _put_in(tmp_path: Path, disc: Path | None) -> None:
    """The one drive: whatever is in goes back to the shelf, then *disc*
    goes in (none: the drive stays empty)."""
    media = tmp_path / "media"
    media.mkdir(exist_ok=True)
    for d in media.iterdir():
        d.rename(tmp_path / "shelf" / d.name)
    if disc is not None:
        disc.rename(media / disc.name)


@pytest.mark.parametrize("relocated", [True, False])
def test_with_a_data_disc_in_its_label_is_shown_and_enter_keeps_it(
        tmp_path: Path, relocated: bool) -> None:
    """rc14 Q7a, Q10: a data disc in at the start may be an older one, so
    on a terminal the script names it and asks for the highest; ENTER
    keeps it.  Asked from the META disc itself too (read-only, not
    relocated): the data disc is in another drive, and can be changed."""
    meta, recovery = _single_drive(tmp_path)
    discs = _shelf_discs(tmp_path, "0002")
    _put_in(tmp_path, discs["0002"])
    extra = {"LCSAS_RELOCATED": str(meta)} if relocated else {
        "LCSAS_NEWEST_DISC_PROMPT": "1"}
    if not relocated:
        if os.geteuid() == 0:
            pytest.skip("root writes to a 0555 folder")
        meta.chmod(0o555)
    try:
        res = _run(recovery, tmp_path / "out",
                   _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_PASSWORD=GOOD_PW,
                        LCSAS_BACKUP_SET=DOCS_ID, **extra),
                   stdin="\n")
    finally:
        meta.chmod(0o755)
    assert res.returncode == 0, res.stderr
    assert _highest_question(TINY + "0002") in res.stderr, res.stderr
    assert res.stderr.count("The disc in the drive is") == 1, res.stderr
    assert "NEWEST data disc" not in res.stderr
    assert f"/{TINY}0002/metadata/{DOCS_ID} " in _runs(tmp_path)[0], res.stderr


@pytest.mark.parametrize("case", ["pipe", "off", "prompt-off"])
def test_the_data_disc_question_is_asked_only_when_it_can_be(
        tmp_path: Path, case: str) -> None:
    """Not for a pipe or with LCSAS_INTERACTIVE=off (nobody to answer),
    and not with LCSAS_NEWEST_DISC_PROMPT=0 (resume.sh, the next set's
    run): as before rc14, the disc in is used."""
    meta, recovery = _single_drive(tmp_path)
    _put_in(tmp_path, _shelf_discs(tmp_path, "0002")["0002"])
    extra = {"LCSAS_INTERACTIVE": "on", "LCSAS_RELOCATED": str(meta)}
    if case == "pipe":
        del extra["LCSAS_INTERACTIVE"]
    elif case == "off":
        extra["LCSAS_INTERACTIVE"] = "off"
    elif case == "prompt-off":
        extra["LCSAS_NEWEST_DISC_PROMPT"] = "0"
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID, **extra))
    assert res.returncode == 0, res.stderr
    assert "The disc in the drive is" not in res.stderr, res.stderr
    assert "NEWEST data disc" not in res.stderr, res.stderr


def _no_label_disc(tmp_path: Path) -> Path:
    """A data disc in, with the DOCS set and no label (#1229)."""
    plain = _data_disc(tmp_path / "media", "PLAIN", None)
    _set(plain, DOCS_ID, DOCS, tag="plain")
    return plain


_NO_LABEL = ("The disc at {} has no label in a VOLUME_INFO.txt, so\n"
             "it is not an LCSAS data disc.  Put in a data disc.\n")
_HIGHEST_NONE = "\nPut in the highest-numbered data disc you have, then press ENTER. "


def test_run_off_the_meta_disc_a_disc_with_no_label_gets_the_box(tmp_path: Path) -> None:
    """Owner 2026-12-14 (#1229): a data disc in with no label was taken
    for a data disc that is in, so nothing was asked.  Run off the META
    disc it is as none: the box that says to take the META disc out (its
    eject and mount steps, S), and the first ENTER says the disc in has
    no label.  Its copy is not used: S takes the META disc's, as
    restore.bat does."""
    meta, recovery = _single_drive(tmp_path)
    plain = _no_label_disc(tmp_path)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_RELOCATED=str(meta),
                    LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID),
               stdin="\ns\n")
    assert res.returncode == 0, res.stderr
    assert "put in your NEWEST data disc" in res.stderr, res.stderr
    assert _NO_LABEL.format(plain) in res.stderr, res.stderr
    assert "Skipped: using the copies on the META disc." in res.stderr
    assert "Put in the highest-numbered data disc you have" not in res.stderr
    assert "The disc in the drive is" not in res.stderr
    assert f"repo={plain}/" not in _runs(tmp_path)[0], res.stderr


def _run_on_the_meta_disc(tmp_path: Path, stdin: str) -> subprocess.CompletedProcess[str]:
    """restore.sh run where the META disc is (read-only, not relocated),
    a data disc with no label in another drive."""
    meta, recovery = _single_drive(tmp_path)
    if os.geteuid() == 0:
        pytest.skip("root writes to a 0555 folder")
    meta.chmod(0o555)
    try:
        return _run(recovery, tmp_path / "out",
                    _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_NEWEST_DISC_PROMPT="1",
                         LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID),
                    stdin=stdin)
    finally:
        meta.chmod(0o755)


def test_on_the_meta_disc_a_disc_with_no_label_asks_for_the_highest(tmp_path: Path) -> None:
    """Owner 2026-12-14 (#1229): run where the META disc is, a data disc
    in another drive with no label is said to have none, and the
    highest-numbered data disc is asked for, as restore.bat does.  The
    end of the input counts as ENTER; the third goes on with the copies
    on the META disc, as it says: the disc's copy ranks below them."""
    plain = _no_label_disc(tmp_path)
    res = _run_on_the_meta_disc(tmp_path, "")
    assert res.returncode == 0, res.stderr
    assert "\n" + _NO_LABEL.format(plain) + _HIGHEST_NONE in res.stderr, res.stderr
    assert res.stderr.count("Put in the highest-numbered data disc you have") == 3
    assert ("No data disc after three tries: the restore goes on with the\n"
            "copies on the META disc, and asks for the discs it needs.\n") in res.stderr
    assert "The disc in the drive is" not in res.stderr
    assert f"repo={plain}/" not in _runs(tmp_path)[0], res.stderr
    assert f"repo={tmp_path}/meta/metadata/{DOCS_ID} " in _runs(tmp_path)[0], res.stderr


@pytest.mark.parametrize(("where", "tier"), [
    ("relocated, a labelled data disc in a second drive", False),
    ("on the META disc, a data disc with no label in", False),
    ("relocated, a labelled data disc in a second drive", True),
    ("on the META disc, a data disc with no label in", True),
])
def test_with_no_restore_program_the_data_disc_in_is_not_asked_about(
    tmp_path: Path, where: str, tier: bool,
) -> None:
    """#1171 review: with a data disc in at the start, and no restore
    program here that could read one, the question whether it is the
    highest is not asked either, labelled or not, relocated or run from
    the META disc itself: the run stops at once with exit 64, and does
    not say the META disc may come out.  restore.bat's :newest_in does
    not ask it without lcsas-restore.exe (#631, #1274), for a labelled
    data disc in, or any data disc in when it runs from the META disc
    itself (the copy failed).  With tier 1 the question stays (the end
    of the input is ENTER, and the run goes on)."""
    meta, recovery = _single_drive(tmp_path)
    if not tier:
        (recovery / "bin" / HOST_TARGET / "lcsas-restore").unlink()
    relocated = where.startswith("relocated")
    if relocated:
        _put_in(tmp_path, _shelf_discs(tmp_path, "0002")["0002"])
        extra = {"LCSAS_RELOCATED": str(meta)}
    else:
        if os.geteuid() == 0:
            pytest.skip("root writes to a 0555 folder")
        _no_label_disc(tmp_path)
        extra = {"LCSAS_NEWEST_DISC_PROMPT": "1"}
        meta.chmod(0o555)
    try:
        res = _run(recovery, tmp_path / "out",
                   _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_PASSWORD=GOOD_PW,
                        LCSAS_BACKUP_SET=DOCS_ID, LCSAS_ALLOW_PYTHON_TIER="0",
                        PATH=_no_tier_path(tmp_path, no_tier=not tier), **extra))
    finally:
        meta.chmod(0o755)
    if tier:
        assert res.returncode == 0, res.stderr
        if relocated:
            assert _highest_question(TINY + "0002") in res.stderr, res.stderr
        else:
            assert _HIGHEST_NONE in res.stderr, res.stderr
        return
    assert res.returncode == 64, res.stderr
    assert _NO_BIN in res.stderr, res.stderr
    assert "The disc in the drive is" not in res.stderr, res.stderr
    assert "highest-numbered data disc" not in res.stderr, res.stderr
    assert "has no label" not in res.stderr
    assert "NEWEST data disc" not in res.stderr
    assert MAY_EJECT not in res.stderr
    assert not _runs(tmp_path)


def test_on_the_meta_disc_q_at_the_question_for_the_highest_quits(tmp_path: Path) -> None:
    """The same question: Q quits it (65), and nothing runs."""
    _no_label_disc(tmp_path)
    res = _run_on_the_meta_disc(tmp_path, "q\n")
    assert res.returncode == 65, res.stderr
    assert _HIGHEST_NONE in res.stderr
    assert "Stopped at your request." in res.stderr
    assert not _runs(tmp_path)


def test_a_disc_with_no_label_ranks_below_the_meta_copy(tmp_path: Path) -> None:
    """#1229 review: with nobody to answer, a data disc with no label in
    is not used: its copy ranks below the META disc's, as in
    restore.bat.  A labelled one still ranks above it."""
    meta, recovery = _single_drive(tmp_path)
    plain = _no_label_disc(tmp_path)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID,
                    STUB_RC="1"))
    assert f"repo={plain}/" not in _runs(tmp_path)[0], res.stderr
    assert f"repo={tmp_path}/meta/metadata/{DOCS_ID} " in _runs(tmp_path)[0], res.stderr


@pytest.mark.parametrize(("answer", "rc"), [("q\n", 65), ("Q\n", 65), ("", 0)])
def test_the_data_disc_question_q_quits_and_the_end_of_input_is_enter(
        tmp_path: Path, answer: str, rc: int) -> None:
    """Q stops (65), as at every question of the script.  The end of the
    input counts as ENTER, as at the older-disc question (#1029 item 7):
    the disc in is kept, and nothing waits."""
    meta, recovery = _single_drive(tmp_path)
    _put_in(tmp_path, _shelf_discs(tmp_path, "0002")["0002"])
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_RELOCATED=str(meta),
                    LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID),
               stdin=answer)
    assert res.returncode == rc, res.stderr
    assert _highest_question(TINY + "0002") in res.stderr, res.stderr
    if rc:
        assert "Stopped at your request." in res.stderr
        assert not _runs(tmp_path)
    else:
        assert res.stderr.count("The disc in the drive is") == 1, res.stderr
        assert _runs(tmp_path)


def _asking(tmp_path: Path, first: str) -> tuple[_Session, dict[str, Path]]:
    """restore.sh on a pipe with disc *first* in, at the question."""
    meta, recovery = _single_drive(tmp_path)
    discs = _shelf_discs(tmp_path, "0001", "0002", "0003")
    _put_in(tmp_path, discs[first])
    env = _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_RELOCATED=str(meta),
               LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID)
    s = _Session([str(RESTORE_SH), "--restore-folder", str(tmp_path / "out"),
                  str(recovery)], env)
    s.expect(_highest_question(TINY + first))
    return s, discs


def test_a_higher_disc_put_in_is_taken(tmp_path: Path) -> None:
    """"Otherwise put in the higher one, then press ENTER": it is taken,
    its label said, and no question follows."""
    s, discs = _asking(tmp_path, "0002")
    _put_in(tmp_path, discs["0003"])
    s.send("\n")
    s.expect(f"Found the data disc labelled {TINY}0003\n")
    assert s.finish() == 0, s.text
    assert s.text.count("The disc in the drive is") == 1, s.text
    assert f"/{TINY}0003/metadata/{DOCS_ID} " in _runs(tmp_path)[0], s.text


def test_a_lower_disc_put_in_is_said_and_asked_about(tmp_path: Path) -> None:
    """A lower-numbered disc put in is said once, and the question asked
    again about it: ENTER then keeps it (the person may have no higher
    one)."""
    s, discs = _asking(tmp_path, "0003")
    _put_in(tmp_path, discs["0002"])
    s.send("\n")
    s.expect(f"{TINY}0002 is lower-numbered than {TINY}0003.\n"
             + _highest_question(TINY + "0002"))
    s.send("\n")
    assert s.finish() == 0, s.text
    assert s.text.count("is lower-numbered than") == 1, s.text
    assert f"/{TINY}0002/metadata/{DOCS_ID} " in _runs(tmp_path)[0], s.text


def test_a_lower_disc_put_back_for_the_higher_one_is_taken(tmp_path: Path) -> None:
    """After a lower disc, the higher one put back is taken at once."""
    s, discs = _asking(tmp_path, "0003")
    _put_in(tmp_path, discs["0001"])
    s.send("\n")
    s.expect(_highest_question(TINY + "0001"))
    _put_in(tmp_path, discs["0003"])
    s.send("\n")
    s.expect(f"Found the data disc labelled {TINY}0003\n")
    assert s.finish() == 0, s.text
    assert f"/{TINY}0003/metadata/{DOCS_ID} " in _runs(tmp_path)[0], s.text


def test_the_third_enter_goes_on_with_the_disc_that_is_in(tmp_path: Path) -> None:
    """Lower discs swapped in at every ENTER: the third ENTER goes on
    with the disc that is in, and says so."""
    s, discs = _asking(tmp_path, "0003")
    _put_in(tmp_path, discs["0002"])
    s.send("\n")
    s.expect(_highest_question(TINY + "0002"))
    _put_in(tmp_path, discs["0001"])
    s.send("\n")
    s.expect(f"{TINY}0001 is lower-numbered than {TINY}0003.\n"
             + _highest_question(TINY + "0001"))
    _put_in(tmp_path, discs["0002"])
    s.send("\n")
    s.expect(f"Going on with the disc labelled {TINY}0002.\n")
    assert s.finish() == 0, s.text
    assert s.text.count("The disc in the drive is") == 3, s.text
    assert f"/{TINY}0002/metadata/{DOCS_ID} " in _runs(tmp_path)[0], s.text


def test_the_disc_taken_out_is_asked_for_and_the_third_enter_goes_on(
        tmp_path: Path) -> None:
    """The disc taken out and none put in: said, and asked for; the
    third ENTER goes on with the copies on the META disc.  (The META
    disc may be in another drive here: it is not said to take it out.)"""
    s, _discs = _asking(tmp_path, "0002")
    _put_in(tmp_path, None)
    s.send("\n")
    s.expect("No data disc found yet in ")
    s.expect("Put in the highest-numbered data disc you have, then press ENTER. ")
    s.send("\n")
    s.expect("Put in the highest-numbered data disc you have, then press ENTER. ")
    s.send("\n")
    s.expect("No data disc after three tries: the restore goes on with the\n"
             "copies on the META disc, and asks for the discs it needs.\n")
    assert s.finish() == 0, s.text
    assert "The META disc is still in the drive" not in s.text, s.text
    assert f"repo={tmp_path}/meta/metadata/{DOCS_ID} " in _runs(tmp_path)[0], s.text


def test_the_question_with_only_the_meta_disc_in_is_not_asked_again(
        tmp_path: Path) -> None:
    """With only the META disc in, the question is the one that asks to
    put the newest disc in (rc14: in words that match the one above);
    the disc found then is not asked about again."""
    meta, recovery = _single_drive(tmp_path)
    discs = _shelf_discs(tmp_path, "0002")
    env = _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_RELOCATED=str(meta),
               LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID)
    s = _Session([str(RESTORE_SH), "--restore-folder", str(tmp_path / "out"),
                  str(recovery)], env)
    s.expect("  Take the META disc out and put in your NEWEST data disc: the\n"
             "  highest-numbered one you have.  It knows every backup set.")
    s.expect("ENTER, S or Q: ")
    (meta / "recovery" / "scripts" / "restore.sh").unlink()   # ejected
    _put_in(tmp_path, discs["0002"])
    s.send("\n")
    s.expect(f"Found the data disc labelled {TINY}0002\n")
    assert s.finish() == 0, s.text
    assert "The disc in the drive is" not in s.text, s.text


def _disc_taken(label: str) -> str:
    """#1053: said under a disc put into an empty drive."""
    return (f"  A backup set added after {label} was made may be\n"
            "  missing: if you have a disc numbered higher than that one, quit\n"
            "  (Q then ENTER) and start again with that disc in, unless the estate\n"
            "  card or this restore told you to start with another location's disc.\n")


def test_a_disc_put_into_the_empty_drive_says_what_taking_it_means(
        tmp_path: Path) -> None:
    """#1053: with no data disc in, the disc put in is taken as the
    newest, without a word: an older one left a set added later out of
    the menu.  Neither the disc nor the script can know that a higher-
    numbered disc exists, so the script says what taking it means, and
    how to start again with a higher one."""
    meta, recovery = _single_drive(tmp_path)
    discs = _shelf_discs(tmp_path, "0002")
    env = _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_RELOCATED=str(meta),
               LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID)
    s = _Session([str(RESTORE_SH), "--restore-folder", str(tmp_path / "out"),
                  str(recovery)], env)
    s.expect("ENTER, S or Q: ")
    (meta / "recovery" / "scripts" / "restore.sh").unlink()   # ejected
    _put_in(tmp_path, discs["0002"])
    s.send("\n")
    s.expect(f"Found the data disc labelled {TINY}0002\n")
    s.expect(_disc_taken(TINY + "0002"))
    assert s.finish() == 0, s.text


def test_a_higher_disc_swapped_for_the_one_named_is_taken_without_it(
        tmp_path: Path) -> None:
    """#1053: a disc that was in was named in the question ("If ... is
    the highest"): the person chose; nothing more is said."""
    s, discs = _asking(tmp_path, "0002")
    _put_in(tmp_path, discs["0003"])
    s.send("\n")
    s.expect(f"Found the data disc labelled {TINY}0003\n")
    assert s.finish() == 0, s.text
    assert "was made may be" not in s.text, s.text


@pytest.mark.parametrize(("answer", "rc", "said"), [
    ("s\n", 0, "Skipped: using the copies on the META disc."),
    ("q\n", 65, "Stopped at your request."),
])
def test_the_newest_disc_step_from_a_meta_copy_run_in_place(
    tmp_path: Path, answer: str, rc: int, said: str,
) -> None:
    """#627 item 6: run where it is from a copy of the META disc that can
    be written to (a USB stick, LCSAS_NO_RELOCATE=1), restore.sh asks for
    the newest data disc as restore.bat does; up to rc9 it needed a
    relocation (META_DISC).  The META disc is not in a drive, so the box
    does not say to take it out."""
    meta, recovery = _single_drive(tmp_path)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_NEWEST_DISC_PROMPT="1",
                    LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID),
               stdin=answer)
    assert res.returncode == rc, res.stderr
    assert "Put your NEWEST data disc in the drive" in res.stderr
    assert "Take the META disc out" not in res.stderr
    assert "sudo eject" not in res.stderr
    assert said in res.stderr
    if rc == 0:
        assert f"repo={meta}/metadata/{DOCS_ID} " in _runs(tmp_path)[0]
    else:
        assert not _runs(tmp_path)


def test_on_a_mac_nothing_says_mount_dev_sr0(tmp_path: Path) -> None:
    """#1227: a Mac has no /dev/sr0 and opens a disc by itself, under
    /Volumes.  The box and "No data disc found yet" said to mount it."""
    recovery = _meta(tmp_path / "meta")
    _set(tmp_path / "meta", DOCS_ID, DOCS)
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "uname").write_text(
        '#!/bin/sh\ncase "${1:-}" in -m) echo x86_64 ;; *) echo Darwin ;; esac\n')
    (stubs / "uname").chmod(0o755)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_NEWEST_DISC_PROMPT="1",
                    LCSAS_PLATFORM=HOST_TARGET, PATH=f"{stubs}:{os.environ['PATH']}"),
               stdin="\nq\n")
    assert res.returncode == 65, res.stderr
    assert "No data disc found yet" in res.stderr, res.stderr
    assert res.stderr.count("(it is a folder under /Volumes).") == 2, res.stderr
    assert "/dev/sr0" not in res.stderr, res.stderr


def test_a_meta_copy_run_in_place_merges_the_newest_disc(tmp_path: Path) -> None:
    """#627 item 6, the other half: with the newest data disc in, a run
    where it is from a META copy brings the tools folder's copy of each
    set up to date from that disc (C2): index/ and snapshots/ from the
    disc, keys/ from both (a key only the META copy holds is kept), so a
    run carried on with that disc out of the drive sees the same snapshot."""
    meta, recovery = _single_drive(tmp_path)
    new = _data_disc(tmp_path / "media", "NEW", "LCSAS_TEST_TINY_2026_0002")
    _set(new, DOCS_ID, DOCS, tag="new")
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID, STUB_RC="1"))
    assert res.returncode == 1, res.stderr
    assert "copying the backup sets' metadata from the disc labelled" in res.stderr
    copied = tmp_path / "tools" / "metadata" / DOCS_ID
    assert sorted(p.name for p in (copied / "keys").iterdir()) == ["keys-meta", "keys-new"]
    assert sorted(p.name for p in (copied / "index").iterdir()) == ["index-new"]
    assert sorted(p.name for p in (copied / "snapshots").iterdir()) == ["snapshots-new"]
    assert f"repo={new}/metadata/{DOCS_ID} " in _runs(tmp_path)[0]
    # The META copy itself is never changed.
    assert sorted(p.name for p in (meta / "metadata" / DOCS_ID / "keys").iterdir()) == [
        "keys-meta"]


def test_a_read_only_meta_copy_run_in_place_merges_the_newest_disc(tmp_path: Path) -> None:
    """#1163: a META copy made with cp -R keeps the disc's read-only
    modes.  Run where it is (LCSAS_NO_RELOCATE=1), it is the base of the
    tools folder's copy of the set chosen, and its read-only key and
    marker files refused the data disc's files of the same name: the
    merge failed ("could not copy all"), so resume.sh was not tied to
    the copy.  The merge now makes its new copy writable first."""
    meta, recovery = _single_drive(tmp_path)
    new = _data_disc(tmp_path / "media", "NEW", "LCSAS_TEST_TINY_2026_0002")
    _set(new, DOCS_ID, DOCS, tag="new")
    for root in (meta, new):   # keys are named by their content: one on both
        (root / "metadata" / DOCS_ID / "keys" / "key-both").write_text("the same key")
    subprocess.run(["chmod", "-R", "a-w", str(meta), str(new)], check=True)
    try:
        res = _run(recovery, tmp_path / "out",
                   _env(tmp_path, LCSAS_NO_RELOCATE="1", LCSAS_PASSWORD=GOOD_PW,
                        LCSAS_BACKUP_SET=DOCS_ID, STUB_RC="1"))
    finally:
        subprocess.run(["chmod", "-R", "u+w", str(meta), str(new)], check=True)
    assert res.returncode == 1, res.stderr
    assert "could not copy all" not in res.stderr, res.stderr
    copied = tmp_path / "tools" / "metadata" / DOCS_ID
    assert sorted(p.name for p in (copied / "keys").iterdir()) == [
        "key-both", "keys-meta", "keys-new"]
    assert sorted(p.name for p in (copied / "index").iterdir()) == ["index-new"]
    assert (tmp_path / "tools" / "metadata" / ".from" / DOCS_ID).read_text().strip() \
        == "LCSAS_TEST_TINY_2026_0002"
    assert all(os.access(p, os.W_OK) for p in (copied, *copied.rglob("*")))
    assert "LCSAS_RESUME=1" in (tmp_path / "tools" / "resume.sh").read_text()


def _pty_run(argv: list[str], env: dict[str, str], steps: list[tuple[str, bytes]],
             ) -> tuple[int, str, int]:
    """Run on a pty that is the child's controlling terminal; for each
    (needle, data) wait for needle, then write data (b"\\x03" is
    Ctrl-C).  Returns (rc, output, the terminal's lflag at the end)."""
    import fcntl
    import pty
    import select

    interp, env = _traced(env)
    master, slave = pty.openpty()

    def _ctty() -> None:  # in the child, after setsid
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)

    proc = subprocess.Popen([interp, *argv], stdin=slave, stdout=slave, stderr=slave,
                            env=env, start_new_session=True, preexec_fn=_ctty)
    out = bytearray()
    deadline = time.monotonic() + _scaled_timeout(30)

    def pump() -> None:
        ready, _, _ = select.select([master], [], [], 0.1)
        if ready:
            with contextlib.suppress(OSError):
                out.extend(os.read(master, 4096))

    try:
        for needle, data in steps:
            while needle.encode() not in out:
                exited = proc.poll() is not None
                pump()
                if needle.encode() in out:
                    break
                assert not exited and time.monotonic() < deadline, (
                    f"never saw {needle!r}:\n{out.decode(errors='replace')}")
            os.write(master, data)
        while proc.poll() is None:
            assert time.monotonic() < deadline, out.decode(errors="replace")
            pump()
        pump()
        lflag = termios.tcgetattr(slave)[3]
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=_scaled_timeout(10))
        os.close(master)
        os.close(slave)
    return proc.returncode, out.decode(errors="replace"), lflag


def test_on_a_terminal_the_step_is_asked_and_the_password_is_hidden(tmp_path: Path) -> None:
    """A real terminal (LCSAS_INTERACTIVE unset = auto): the newest disc
    step is asked; Ctrl-C at the password prompt exits 130 with the
    terminal's echo back on; a typed password is not echoed and is
    checked before tier 1 runs."""
    meta, recovery = _single_drive(tmp_path)
    argv = [str(RESTORE_SH), "--restore-folder", str(tmp_path / "out"), str(recovery)]
    rc, out, lflag = _pty_run(
        argv, _env(tmp_path, LCSAS_RELOCATED=str(meta), LCSAS_BACKUP_SET=DOCS),
        [("ENTER, S or Q: ", b"s\n"), ("Password: ", b"\x03")],
    )
    assert rc == 130, out
    assert "put in your NEWEST data disc" in out
    assert lflag & termios.ECHO, "Ctrl-C at the password prompt left echo off"

    rc, out, lflag = _pty_run(
        argv, _env(tmp_path, LCSAS_RELOCATED=str(meta), LCSAS_BACKUP_SET=DOCS,
                   LCSAS_NEWEST_DISC_PROMPT="0", LCSAS_ANOTHER_SET="0"),
        [("Password: ", f"{GOOD_PW}\n".encode())],
    )
    assert rc == 0, out
    assert GOOD_PW not in out, "the password was echoed"
    assert lflag & termios.ECHO
    assert len(_checks(tmp_path)) == 1


# ── F7: the password (#608) ──────────────────────────────────────────


def test_an_empty_or_wrong_password_is_asked_again(tmp_path: Path) -> None:
    recovery = _two_sets(tmp_path)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=DOCS_ID,
                    LCSAS_ANOTHER_SET="0"),
               stdin=f"\nnot-it\n{GOOD_PW}\n")
    assert res.returncode == 0, res.stderr
    assert f"Type the password for {DOCS}" in res.stderr
    assert "No password typed." in res.stderr
    assert f"That password was not accepted for {DOCS}." in res.stderr
    # #1227: where the password is, at the prompt and after a wrong one.
    card = (f"It is written on the password card for {DOCS}.  PASSWORD_INFO.txt on a\n"
            "data disc says where that password is kept.\n")
    assert res.stderr.count(card) == 2, res.stderr
    assert len(_checks(tmp_path)) == 2
    assert _runs(tmp_path) == [
        f"RUN repo={tmp_path}/meta/metadata/{DOCS_ID} target={tmp_path}/out pw={GOOD_PW}",
    ]


@pytest.mark.parametrize("answer", ["q\n", "Q\n", "", "not-it\n"])
def test_q_or_the_end_of_input_at_the_password_exits_77(tmp_path: Path, answer: str) -> None:
    recovery = _two_sets(tmp_path)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=DOCS_ID),
               stdin=answer)
    assert res.returncode == 77, res.stderr
    assert "Stopped at your request.\n" in res.stderr
    assert not _runs(tmp_path)


def test_a_piped_password_is_not_checked_first_and_77_is_explained(tmp_path: Path) -> None:
    """Not on a terminal nothing can be asked again: no check run, and a
    wrong password reaches tier 1, which says so (the default path used
    to exit 77 with no word from the script)."""
    recovery = _two_sets(tmp_path)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_BACKUP_SET=DOCS_ID), stdin="not-it\n")
    assert res.returncode == 77, res.stderr
    assert not _checks(tmp_path)
    assert "[tier 1] wrong password" in res.stderr


def test_a_wrong_password_from_the_environment_is_asked_again_when_someone_is_there(
    tmp_path: Path,
) -> None:
    """#627 item 2 (and #608 C4 as amended): a wrong password from
    LCSAS_PASSWORD or LCSAS_PASSWORD_FILE is caught before tier 1 and asked for
    again when a person is there, as restore.bat does.  Up to rc9 this
    test pinned the opposite: restore.sh never asked, and stopped with
    77.  In a script (no terminal) it is not checked: tier 1 rejects it
    and the run ends with 77, the scripted contract (#384).  The reader's
    password file is never written to.  A right one is not asked again."""
    recovery = _two_sets(tmp_path)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=DOCS_ID,
                    LCSAS_PASSWORD="not-it", LCSAS_ANOTHER_SET="0"),
               stdin=f"{GOOD_PW}\n")
    assert res.returncode == 0, res.stderr
    assert f"The password from LCSAS_PASSWORD was not accepted for {DOCS}." in res.stderr
    assert "Password:" in res.stderr
    assert len(_checks(tmp_path)) == 2
    assert _runs(tmp_path)[-1].endswith(f"pw={GOOD_PW}")

    # The input ends at that question: 77, nothing restored.
    (tmp_path / "stub.log").unlink()
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=DOCS_ID,
                    LCSAS_PASSWORD="not-it"))
    assert res.returncode == 77, res.stderr
    assert not _runs(tmp_path)

    # Scripted: not checked, not asked; tier 1 says it and exits 77.
    (tmp_path / "stub.log").unlink()
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_BACKUP_SET=DOCS_ID, LCSAS_PASSWORD="not-it"),
               stdin=f"{GOOD_PW}\n")
    assert res.returncode == 77, res.stderr
    assert "Password:" not in res.stderr
    assert not _checks(tmp_path)

    # LCSAS_PASSWORD_FILE with a wrong password: asked again; the file is kept.
    (tmp_path / "stub.log").unlink()
    pwfile = tmp_path / "pw"
    pwfile.write_text("not-it\n")
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=DOCS_ID,
                    LCSAS_PASSWORD_FILE=str(pwfile), LCSAS_ANOTHER_SET="0"),
               stdin=f"{GOOD_PW}\n")
    assert res.returncode == 0, res.stderr
    assert f"The password from the password file {pwfile} was not accepted" in res.stderr
    assert _runs(tmp_path)[-1].endswith(f"pw={GOOD_PW}")
    assert pwfile.read_text() == "not-it\n", "the reader's password file was changed"
    assert list((tmp_path / "tmpdir").iterdir()) == [], "a password file was left"

    # The right one is not asked again.
    pwfile.write_text(GOOD_PW + "\n")
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=DOCS_ID,
                    LCSAS_PASSWORD_FILE=str(pwfile), LCSAS_ANOTHER_SET="0"))
    assert res.returncode == 0, res.stderr
    assert "Password:" not in res.stderr


# ── F6: share cards (#607) ───────────────────────────────────────────


def _split_sets(tmp_path: Path, split_id: str, *, keyshare: bool | str = True) -> Path:
    recovery = _meta(tmp_path / "meta", keyshare=keyshare)
    _set(tmp_path / "meta", DOCS_ID, DOCS)
    _set(tmp_path / "meta", PHOTOS_ID, PHOTOS, split="2-of-3", split_id=split_id)
    return recovery


@needs_keyshare
def test_typed_share_cards_rebuild_the_password(tmp_path: Path) -> None:
    """Exactly K cards: a line with no words and a mistyped card are
    asked again (the bad word named, not the temporary file), the same
    card twice is caught, and each card sits alone in a mode 600 file in
    a private folder that is gone afterwards."""
    cards, split_id = _shares(GOOD_PW.encode(), 2, 3)
    words = cards[0].split()
    words[3] = "zzzzq"
    mistyped = " ".join(words)
    ks_log = tmp_path / "ks.log"
    recovery = _split_sets(tmp_path, split_id, keyshare=str(ks_log))
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=PHOTOS,
                    LCSAS_ANOTHER_SET="0"),
               stdin=f"   \n{mistyped}\n{cards[0]}\n{cards[0].upper()}\n{cards[2]}\n")
    assert res.returncode == 0, res.stderr
    assert (f"The password for {PHOTOS} is split into 3 share cards;\n"
            f"you need any 2 of them (Split ID {split_id}).") in res.stderr
    assert "No words typed." in res.stderr
    # Pre-tag review D1-1: "the card you just typed", not "card 1"; rc13
    # final review: and not "share 1 (...)".
    assert "  The card you just typed: word 4 'zzzzq'" in res.stderr
    assert "share 1 (" not in res.stderr
    assert "share." not in res.stderr, "the temporary file was named"
    assert "That is a card you already typed." in res.stderr
    # #1029 item 2: after the mistyped card its own lines are the
    # question, not "Share cards typed so far: 0 ...".
    assert res.stderr.count("Share cards typed so far: 0 of the 2 needed.") == 2
    assert res.stderr.count("Share cards typed so far: 1 of the 2 needed.") == 2
    # #1008: each card taken is said.
    assert res.stderr.count("Card accepted.\n") == 2
    assert "typed so far: 2 of" not in res.stderr
    # #1002: no card is asked for by a number.
    assert "Share card 1 of" not in res.stderr
    assert ("Share cards typed so far: 0 of the 2 needed.\n"
            "Type the words of any share card you have not typed yet, on one line,\n"
            "then ENTER (or Q to quit).\n> ") in res.stderr
    assert _runs(tmp_path) == [
        f"RUN repo={tmp_path}/meta/metadata/{PHOTOS_ID} target={tmp_path}/out pw={GOOD_PW}",
    ]
    modes = set(ks_log.read_text().split("\n")) - {""}
    assert modes == {"600 700"}, modes
    assert list((tmp_path / "tmpdir").iterdir()) == [], "share files were left behind"


@needs_keyshare
def test_cards_from_two_splits_or_another_set_start_again(tmp_path: Path) -> None:
    """Another set's cards (one split of their own) combine, and the
    password is refused: start again.  A card of another split is named
    as it is typed (#966 item 7), and the person types another."""
    good, split_id = _shares(GOOD_PW.encode(), 2, 3)
    other, _ = _shares(GOOD_PW.encode(), 2, 3)
    wrong, _ = _shares(b"the-password-of-another-set", 2, 3)
    recovery = _split_sets(tmp_path, split_id)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=PHOTOS_ID,
                    LCSAS_ANOTHER_SET="0"),
               stdin=(f"{wrong[0]}\n{wrong[1]}\n"     # another set's password
                      f"{good[0]}\n{other[1]}\n"      # two splits
                      f"{good[2]}\n"))
    assert res.returncode == 0, res.stderr
    assert (f"The password rebuilt from these cards was not accepted for {PHOTOS}."
            in res.stderr)
    assert res.stderr.count("Start again with any card") == 1
    assert "This card is not from the same split as the first card you typed" in res.stderr
    assert "These cards could not be combined" not in res.stderr
    assert _runs(tmp_path)[-1].endswith(f"pw={GOOD_PW}")


def _four_letters(mnemonic: str) -> str:
    """The card as lcsas-shares also reads it: each word cut to its
    first four letters, in capitals."""
    return " ".join(w[:4].upper() for w in mnemonic.split())


@needs_keyshare
def test_a_card_typed_again_in_other_spelling_is_caught(tmp_path: Path) -> None:
    """#966 item 7: the same card typed twice, the second time in its
    words' first four letters (which lcsas-shares reads), passed the
    "already typed" check, and the two copies could not be combined."""
    good, split_id = _shares(GOOD_PW.encode(), 2, 3)
    recovery = _split_sets(tmp_path, split_id)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=PHOTOS_ID,
                    LCSAS_ANOTHER_SET="0"),
               stdin=f"{good[0]}\n{_four_letters(good[0])}\n{good[1]}\n")
    assert res.returncode == 0, res.stderr
    assert "That is a card you already typed." in res.stderr
    assert res.stderr.count("Share cards typed so far: 1 of the 2 needed.") == 2
    assert "Start again with any card" not in res.stderr
    assert _runs(tmp_path)[-1].endswith(f"pw={GOOD_PW}")


@needs_keyshare
def test_a_card_of_another_split_is_named_and_r_starts_again(tmp_path: Path) -> None:
    """#966 item 7: card 1 of another split, then the right cards.  Each
    right card is named as not from card 1's split, showing how each
    card begins; R starts again with card 1."""
    good, split_id = _shares(GOOD_PW.encode(), 2, 3)
    other, _ = _shares(b"another archive", 2, 3)
    recovery = _split_sets(tmp_path, split_id)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=PHOTOS_ID,
                    LCSAS_ANOTHER_SET="0"),
               stdin=f"{other[0]}\n{good[1]}\nR\n{good[0]}\n{good[1]}\n")
    assert res.returncode == 0, res.stderr
    begins = " ".join(other[0].split()[:2])
    assert ("This card is not from the same split as the first card you typed: "
            "the cards of one split all begin with the same two words.\n"
            f"The first card you typed begins '{begins}'") in res.stderr, res.stderr
    assert "R then ENTER to start again with any card" in res.stderr
    assert res.stderr.count("Share cards typed so far: 0 of the 2 needed.") == 2
    assert _runs(tmp_path)[-1].endswith(f"pw={GOOD_PW}")


@needs_keyshare
def test_cards_that_cannot_be_combined_are_named_as_cards(tmp_path: Path) -> None:
    """#966 item 7: lcsas-shares' lines named the temporary files
    ("share 1 (/tmp/.../share.LV0V9R): OK"); then "share 1 (card 1): OK",
    numbered by the order the cards were typed in (#1029 item 5).  Here
    two cards of a 3-of-3 split, typed where the set says 2: they cannot
    be combined, and no card is numbered: restore.bat's words."""
    three, split_id = _shares(GOOD_PW.encode(), 3, 3)
    recovery = _split_sets(tmp_path, split_id)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=PHOTOS_ID,
                    LCSAS_ANOTHER_SET="0"),
               stdin=f"{three[0]}\n{three[1]}\nQ\n")
    assert res.returncode == 77, res.stderr
    assert ("Those share cards do not fit together, so they do not rebuild the\n"
            "password.  Every card must have the same Split ID and belong to\n"
            f"{PHOTOS}, and no card may be typed twice.\n"
            "Start again with any card, or Q then ENTER to quit.\n") in res.stderr
    assert "share (" not in res.stderr and "share 1 (" not in res.stderr, res.stderr
    assert not re.search(r"\b[Cc]ard \d", res.stderr), res.stderr
    assert "lcsas-shares:" not in res.stderr, res.stderr
    assert "share." not in res.stderr, "a temporary file was named"


@needs_keyshare
def test_after_p_and_a_wrong_password_c_goes_back_to_the_cards(
        tmp_path: Path) -> None:
    """#966 item 7: after P and a wrong password there was no way back to
    the share cards.  C goes back to them."""
    good, split_id = _shares(GOOD_PW.encode(), 2, 3)
    recovery = _split_sets(tmp_path, split_id)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=PHOTOS_ID,
                    LCSAS_ANOTHER_SET="0"),
               stdin=f"P\nnot-it\nC\n{good[0]}\n{good[2]}\n")
    assert res.returncode == 0, res.stderr
    assert "C then ENTER to type the share cards instead" in res.stderr
    assert res.stderr.count("Share cards typed so far: 0 of the 2 needed.") == 2
    assert _runs(tmp_path)[-1].endswith(f"pw={GOOD_PW}")


@needs_keyshare
@pytest.mark.parametrize(("answer", "rc"), [
    ("P\n" + GOOD_PW + "\n", 0), ("p\n" + GOOD_PW + "\n", 0),
    ("Q\n", 77), ("", 77), ("CARD1\nQ\n", 77), ("CARD1\n", 77),
])
def test_p_types_the_password_and_q_quits(tmp_path: Path, answer: str, rc: int) -> None:
    """P types the password; Q, or the end of the input, at a card ends
    with 77 (#607).  CARD1: one good card is typed first, so a card file
    was written: no lcsas-shares.* folder (and no password file) is left
    in $TMPDIR."""
    cards, split_id = _shares(GOOD_PW.encode(), 2, 3)
    recovery = _split_sets(tmp_path, split_id)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=PHOTOS,
                    LCSAS_ANOTHER_SET="0"), stdin=answer.replace("CARD1", cards[0]))
    assert res.returncode == rc, res.stderr
    if rc == 0:
        assert "Password: " in res.stderr
        assert _runs(tmp_path)[0].endswith(f"pw={GOOD_PW}")
    else:
        assert not _runs(tmp_path)
        assert "Stopped at your request.\n" in res.stderr
    if answer.startswith("CARD1"):
        assert "Share cards typed so far: 1 of the 2 needed." in res.stderr, res.stderr
    left = sorted(p.name for p in (tmp_path / "tmpdir").iterdir())
    assert left == [], f"left in $TMPDIR: {left}"


@needs_keyshare
def test_lcsas_shares_dir_rebuilds_the_password_with_no_questions(tmp_path: Path) -> None:
    """Printed cards (prose around the words), more than K of them."""
    cards, split_id = _shares(GOOD_PW.encode(), 2, 3)
    shares = tmp_path / "cards"
    shares.mkdir()
    for i, card in enumerate(cards, 1):
        (shares / f"photos-share-{i}-card.txt").write_text(_card(card))
    recovery = _split_sets(tmp_path, split_id)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_BACKUP_SET=PHOTOS, LCSAS_SHARES_DIR=str(shares)))
    assert res.returncode == 0, res.stderr
    assert "Share cards typed so far" not in res.stderr and "Password:" not in res.stderr
    assert "from the 3 card files in" in res.stderr
    assert _runs(tmp_path)[0].endswith(f"pw={GOOD_PW}")


@needs_keyshare
@pytest.mark.parametrize("case", ["missing", "empty", "one-card"])
def test_lcsas_shares_dir_that_cannot_rebuild_exits_77(tmp_path: Path, case: str) -> None:
    cards, split_id = _shares(GOOD_PW.encode(), 2, 3)
    shares = tmp_path / "cards"
    if case != "missing":
        shares.mkdir()
    if case == "one-card":
        (shares / "card1.txt").write_text(_card(cards[0]))
    recovery = _split_sets(tmp_path, split_id)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_BACKUP_SET=PHOTOS, LCSAS_SHARES_DIR=str(shares)))
    assert res.returncode == 77, res.stderr
    assert not _runs(tmp_path)


@needs_keyshare
def test_lcsas_shares_dir_that_cannot_rebuild_asks_when_someone_is_there(
    tmp_path: Path,
) -> None:
    """#627 item 3: cards in LCSAS_SHARES_DIR that do not rebuild the
    password fall back to the questions when a person is there, as in
    restore.bat (in a script: 77, above).  Here one card of a 2-of-3
    split, then P and the password; then the same with the cards typed."""
    cards, split_id = _shares(GOOD_PW.encode(), 2, 3)
    shares = tmp_path / "cards"
    shares.mkdir()
    (shares / "card1.txt").write_text(_card(cards[0]))
    recovery = _split_sets(tmp_path, split_id)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=PHOTOS,
                    LCSAS_SHARES_DIR=str(shares), LCSAS_ANOTHER_SET="0"),
               stdin=f"P\n{GOOD_PW}\n")
    assert res.returncode == 0, res.stderr
    assert "Could not rebuild the password from the cards in" in res.stderr
    assert "Type the cards or the password instead." in res.stderr
    assert _runs(tmp_path)[-1].endswith(f"pw={GOOD_PW}")
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=PHOTOS,
                    LCSAS_SHARES_DIR=str(shares), LCSAS_ANOTHER_SET="0"),
               stdin=f"{cards[1]}\n{cards[2]}\n")
    assert res.returncode == 0, res.stderr
    assert _runs(tmp_path)[-1].endswith(f"pw={GOOD_PW}")
    assert sorted(p.name for p in shares.iterdir()) == ["card1.txt"]


@needs_keyshare
def test_no_private_folder_for_the_cards_asks_for_the_password(tmp_path: Path) -> None:
    """The cards are never written anywhere but a private temporary
    folder: when none can be made, the password is asked for instead."""
    _, split_id = _shares(GOOD_PW.encode(), 2, 3)
    recovery = _split_sets(tmp_path, split_id)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=PHOTOS,
                    LCSAS_ANOTHER_SET="0", TMPDIR=str(tmp_path / "no-such-dir")),
               stdin=f"{GOOD_PW}\n")
    assert res.returncode == 0, res.stderr
    assert "Cannot make a private temporary folder" in res.stderr
    assert "Share cards typed so far: 0 of the 2 needed." not in res.stderr
    assert _runs(tmp_path)[0].endswith(f"pw={GOOD_PW}")


def test_a_split_set_with_no_combiner_asks_for_the_password(tmp_path: Path) -> None:
    recovery = _split_sets(tmp_path, "01234", keyshare=False)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_BACKUP_SET=PHOTOS, LCSAS_ANOTHER_SET="0"),
               stdin=f"{GOOD_PW}\n")
    assert res.returncode == 0, res.stderr
    assert "the share\ncombiner (lcsas-shares) is missing here" in res.stderr
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_BACKUP_SET=PHOTOS, LCSAS_SHARES_DIR=str(tmp_path)))
    assert res.returncode == 77
    assert "there is no share combiner here" in res.stderr


# ── Another backup set ───────────────────────────────────────────────


def test_another_set_restores_the_next_set_then_removes_the_tools(tmp_path: Path) -> None:
    """Yes: the script starts again at the set list (the same tools
    folder, no META disc, the password asked again), then asks the
    folder (#984: after the set, as restore.bat does; "~/" is the
    home folder); no: the tools folder goes."""
    recovery = _two_sets(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    tools = tmp_path / "tools"
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", HOME=str(home)),
               stdin=f"1\n{GOOD_PW}\ny\n2\nsecond\n~/second\n{GOOD_PW}\nn\n")
    assert res.returncode == 0, res.stderr
    # Asked once: after the second set no set is left (#966).
    assert res.stderr.count("Restore another backup set from these discs? [y/N]") == 1
    assert "Type the full path of the folder" in res.stderr
    assert "starting again for the next backup set" in res.stderr
    assert _runs(tmp_path) == [
        f"RUN repo={tmp_path}/meta/metadata/{DOCS_ID} target={tmp_path}/out pw={GOOD_PW}",
        f"RUN repo={tmp_path}/meta/metadata/{PHOTOS_ID} target={home}/second pw={GOOD_PW}",
    ]
    assert not tools.exists(), "the tools folder must go after the last set"
    assert list((tmp_path / "tmpdir").iterdir()) == []
    # #1002 item 6: said once, at the very end, not after the first set.
    assert res.stderr.count("The restore is finished.") == 1
    assert res.stderr.endswith(_closing(tools)), res.stderr[-600:]


@pytest.mark.parametrize("folder", ["", "~"])
def test_another_set_enter_takes_a_new_folder_and_tilde_is_home(
    tmp_path: Path, folder: str,
) -> None:
    """ENTER is a NEW folder beside the first, named after the set
    (#1008: <target>-<name_cmd>, as restore.bat's <folder>-<set>; it was
    <target>-2): the next set restored on top of the first would mix
    them.  (This test used to pin ENTER = the same folder.)  The set
    menu marks the set restored already (#1008)."""
    recovery = _two_sets(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    res = _run(recovery, tmp_path / "out",
               # The home folder holds the session log by then.
               _env(tmp_path, LCSAS_INTERACTIVE="on", HOME=str(home),
                    LCSAS_FORCE_NONEMPTY_RESTORE_FOLDER="1"),
               stdin=f"1\n{GOOD_PW}\ny\n2\n{folder}\n{GOOD_PW}\nn\n")
    assert res.returncode == 0, res.stderr
    # The fixture's markers say name_cmd=x.
    assert f"(ENTER: {tmp_path}/out-x; Q then ENTER: no other set)" in res.stderr
    second = tmp_path / "out-x" if folder == "" else home
    assert _runs(tmp_path)[1] == (
        f"RUN repo={tmp_path}/meta/metadata/{PHOTOS_ID} target={second} pw={GOOD_PW}")
    first_menu, second_menu = res.stderr.split("Several backup sets on this archive:")[1:3]
    assert "(already restored)" not in first_menu
    assert f"  1) {DOCS} (already restored)\n" in second_menu, second_menu
    assert f"  2) {PHOTOS}\n" in second_menu, second_menu


def test_another_set_default_folder_keeps_the_first_folder_as_its_base(
    tmp_path: Path,
) -> None:
    """#1008: a third set's default is <first folder>-<set>, not
    <second folder>-<set>; a marker's name_cmd is text off a disc, so
    any character outside [A-Za-z0-9 ._+,-] becomes _; a set with no
    name_cmd gives its id."""
    recovery = _two_sets(tmp_path)
    meta = tmp_path / "meta"
    marker = meta / "metadata" / PHOTOS_ID / "LCSAS_BACKUP_SET.txt"
    marker.write_text(marker.read_text().replace("name_cmd=x", "name_cmd=a/b"))

    def next_run(restored: str, stdin: str) -> subprocess.CompletedProcess[str]:
        # As offer_another_set starts it: no --restore-folder.
        env = _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_ANOTHER_PASS="1",
                   LCSAS_NEXT_FOLDER=str(tmp_path / "first"),
                   LCSAS_SETS_RESTORED=restored, LCSAS_ANOTHER_SET="0")
        return subprocess.run(
            ["sh", str(RESTORE_SH), "--snapshot", "latest", "--", str(recovery)],
            input=stdin, capture_output=True, text=True, env=env, timeout=30)

    res = next_run(DOCS_ID, f"2\n\n{GOOD_PW}\n")
    assert res.returncode == 0, res.stderr
    assert f"(ENTER: {tmp_path}/first-a_b; Q then ENTER: no other set)" in res.stderr
    assert f"  1) {DOCS} (already restored)\n" in res.stderr, res.stderr
    (meta / "metadata" / DOCS_ID / "LCSAS_BACKUP_SET.txt").write_text(
        f"format=1\nid={DOCS_ID}\nname={DOCS}\n")
    res = next_run(PHOTOS_ID, "1\nq\n")
    assert f"(ENTER: {tmp_path}/first-{DOCS_ID}; Q then ENTER: no other set)" in res.stderr
    assert f"  2) {PHOTOS} (already restored)\n" in res.stderr, res.stderr


def test_q_at_the_next_sets_password_says_the_first_stays_restored(
    tmp_path: Path,
) -> None:
    """#1029 item 1: Q at the password of a second set says that nothing
    of THAT set was restored, and that the set before it stays restored."""
    recovery = _two_sets(tmp_path)
    tools = tmp_path / "tools"
    res = _run(recovery, tmp_path / "out", _env(tmp_path, LCSAS_INTERACTIVE="on"),
               stdin=f"1\n{GOOD_PW}\ny\n2\n\nq\n")
    assert res.returncode == 77, res.stderr
    assert ("Stopped at your request.\n\n"
            f"Stopped before the restore of {PHOTOS} began:\n"
            "none of its files were restored this time.\n"
            "The backup sets restored before it stay restored.\n"
            "The tools copied from the disc stay in\n"
            f"    {tools}\n") in res.stderr, res.stderr[-1200:]
    assert "restored so far" not in res.stderr


def test_a_wrong_password_found_by_the_restore_says_nothing_was_restored(
    tmp_path: Path,
) -> None:
    """#1029 item 1: with nobody to ask again (LCSAS_INTERACTIVE=off),
    tier 1 refuses the password (77).  It refuses it before it writes a
    file, so the stop text says so, not "The files restored so far stay
    in the target folder"."""
    recovery = _two_sets(tmp_path)
    tools = tmp_path / "tools"
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="off", LCSAS_BACKUP_SET=DOCS,
                    LCSAS_PASSWORD="wrong"))
    assert res.returncode == 77, res.stderr
    assert (f"\nThe password did not open {DOCS}:\n"
            "none of its files were restored this time.\n"
            "The tools copied from the disc stay in\n"
            f"    {tools}\n") in res.stderr, res.stderr[-1200:]
    assert "restored so far" not in res.stderr
    assert "restored before it" not in res.stderr


@pytest.mark.parametrize(("extra", "answer"), [
    ({"LCSAS_INTERACTIVE": "on"}, "n\n"),
    ({"LCSAS_INTERACTIVE": "on"}, "\n"),
    ({"LCSAS_INTERACTIVE": "on"}, ""),
    ({"LCSAS_INTERACTIVE": "on", "LCSAS_ANOTHER_SET": "0"}, "y\n"),
    ({}, "y\n"),
])
def test_another_set_no_or_not_asked(tmp_path: Path, extra: dict[str, str], answer: str) -> None:
    recovery = _two_sets(tmp_path)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS, **extra),
               stdin=answer)
    assert res.returncode == 0, res.stderr
    asked = "Restore another backup set" in res.stderr
    assert asked == (extra == {"LCSAS_INTERACTIVE": "on"}), res.stderr
    assert len(_runs(tmp_path)) == 1
    assert not (tmp_path / "tools").exists()


def test_another_set_is_not_asked_with_one_set(tmp_path: Path) -> None:
    recovery = _meta(tmp_path / "meta")
    _set(tmp_path / "meta", DOCS_ID, DOCS)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_INTERACTIVE="on"),
               stdin="y\n")
    assert res.returncode == 0, res.stderr
    assert "Restore another backup set" not in res.stderr


def test_restore_auto_turns_the_questions_off(tmp_path: Path) -> None:
    """restore_auto.sh restores every set itself: even with
    LCSAS_INTERACTIVE=on and a META disc named, its restore.sh runs get
    no newest-disc step and no "another set?" question."""
    meta = tmp_path / "meta"
    recovery = _meta(meta)
    (recovery / "scripts" / "restore.sh").write_text(RESTORE_SH.read_text())
    for set_id, name in ((DOCS_ID, DOCS), (PHOTOS_ID, PHOTOS)):
        _set(meta, set_id, name)
        (recovery / "repos" / set_id / "keys").mkdir(parents=True)  # its list
    pwfile = tmp_path / "pw"
    pwfile.write_text(GOOD_PW + "\n")
    env = _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_PASSWORD_FILE=str(pwfile),
               LCSAS_RELOCATED=str(meta))
    res = subprocess.run(
        ["sh", str(RESTORE_AUTO_SH), str(recovery), str(tmp_path / "out")],
        input="y\n", capture_output=True, text=True, env=env, timeout=60,
    )
    assert res.returncode == 0, res.stderr
    assert "Restore another backup set" not in res.stderr
    assert "NEWEST data disc" not in res.stderr
    assert sorted(_runs(tmp_path)) == [
        f"RUN repo={meta}/metadata/{DOCS_ID} target={tmp_path}/out/{DOCS_ID} pw={GOOD_PW}",
        f"RUN repo={meta}/metadata/{PHOTOS_ID} target={tmp_path}/out/{PHOTOS_ID} pw={GOOD_PW}",
    ]


def test_resume_sh_skips_the_step_and_names_the_set_by_id(tmp_path: Path) -> None:
    recovery = _two_sets(tmp_path)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=PHOTOS,
                    LCSAS_ANOTHER_SET="0", STUB_RC="1"))
    assert res.returncode == 1, res.stderr
    text = (tmp_path / "tools" / "resume.sh").read_text()
    assert f"LCSAS_BACKUP_SET='{PHOTOS_ID}'" in text
    assert "LCSAS_NEWEST_DISC_PROMPT=0; export LCSAS_NEWEST_DISC_PROMPT" in text
    assert "LCSAS_ANOTHER_SET='0'; export LCSAS_ANOTHER_SET" in text
    assert stat.S_IMODE((tmp_path / "tools" / "resume.sh").stat().st_mode) == 0o700


# ── The restore folder question (#926) ───────────────────────────────


def _run_asking(recovery: Path, env: dict[str, str], stdin: str = "",
                ) -> subprocess.CompletedProcess[str]:
    """restore.sh with no --restore-folder."""
    return subprocess.run(
        ["sh", str(RESTORE_SH), str(recovery)],
        input=stdin, capture_output=True, text=True, env=env, timeout=30,
    )


@pytest.mark.parametrize(("answer", "folder"), [
    ("", "restored"), ("~/elsewhere", "elsewhere"), ("~", ""),
    # #1227: a folder dragged into the terminal window comes in quotes,
    # or with backslashes, and with a space after it.
    ("  ~/elsewhere ", "elsewhere"),
    ("'{home}/My Files (2)' ", "My Files (2)"),
    (r"'{home}/Mum'\''s files' ", "Mum's files"),
    ('"{home}/My Files"', "My Files"),
    (r"{home}/My\ Files\ \(2\) ", "My Files (2)"),
])
def test_no_restore_folder_asks_after_the_set_enter_is_home_restored(
    tmp_path: Path, answer: str, folder: str,
) -> None:
    """With no --restore-folder and someone to answer, the folder is
    asked after the set is chosen and before the password, as
    restore.bat asks it; ENTER is ~/restored (no longer /tmp/restored,
    which is RAM on many live systems)."""
    recovery = _two_sets(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    res = _run_asking(recovery,
                      _env(tmp_path, LCSAS_INTERACTIVE="on", HOME=str(home)),
                      stdin=f"1\n{answer.replace('{home}', str(home))}\n{GOOD_PW}\nn\n")
    assert res.returncode == 0, res.stderr
    question = (f"Restore to which folder? (ENTER: {home}/restored; "
                "Q then ENTER: stop): ")
    err = res.stderr
    assert err.count(question) == 1, err
    assert err.index("Choose a backup set") < err.index(question)
    want = home / folder if folder else home
    assert _runs(tmp_path) == [
        f"RUN repo={tmp_path}/meta/metadata/{DOCS_ID} target={want} pw={GOOD_PW}",
    ]


def test_no_restore_folder_and_nobody_to_ask_is_home_restored(tmp_path: Path) -> None:
    """A run nobody answers (no terminal) is not asked: it restores into
    ~/restored, so scripted runs stay unattended."""
    recovery = _meta(tmp_path / "meta")
    _set(tmp_path / "meta", PHOTOS_ID, PHOTOS)
    home = tmp_path / "home"
    home.mkdir()
    res = _run_asking(recovery, _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, HOME=str(home)))
    assert res.returncode == 0, res.stderr
    assert "Restore to which folder?" not in res.stderr
    assert f"restore folder: {home}/restored" in res.stderr
    assert _runs(tmp_path) == [
        f"RUN repo={tmp_path}/meta/metadata/{PHOTOS_ID} target={home}/restored pw={GOOD_PW}",
    ]


def test_the_folder_question_q_stops_and_a_relative_path_is_asked_again(
    tmp_path: Path,
) -> None:
    """A relative answer is asked again (the run later starts in another
    folder); Q stops with exit 65 before the password is asked."""
    recovery = _meta(tmp_path / "meta")
    _set(tmp_path / "meta", PHOTOS_ID, PHOTOS)
    home = tmp_path / "home"
    home.mkdir()
    res = _run_asking(recovery,
                      _env(tmp_path, LCSAS_INTERACTIVE="on", HOME=str(home)),
                      stdin="restored\nq\n")
    assert res.returncode == 65, res.stderr
    assert "Type the full path of the folder, starting with / or ~/." in res.stderr
    assert res.stderr.count("Restore to which folder?") == 2
    assert "Stopped at your request." in res.stderr
    assert "Password" not in res.stderr
    assert _runs(tmp_path) == []


def test_restore_folder_flag_skips_the_question(tmp_path: Path) -> None:
    recovery = _meta(tmp_path / "meta")
    _set(tmp_path / "meta", PHOTOS_ID, PHOTOS)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_PASSWORD=GOOD_PW))
    assert res.returncode == 0, res.stderr
    assert "Restore to which folder?" not in res.stderr
    assert _runs(tmp_path)[0].endswith(f"target={tmp_path}/out pw={GOOD_PW}")


# ── Review fixes: another set, the target marker, names, cards ───────


@pytest.mark.parametrize("answer", ["q\n", "Q\n", ""])
def test_another_set_q_or_no_input_at_the_folder_prompt_ends_the_run(
    tmp_path: Path, answer: str,
) -> None:
    """Q (or the end of the input) at the folder question means no other
    set: the run ends with 0 and the tools folder goes (C6).  Q used to
    be asked again as a folder name, forever."""
    recovery = _two_sets(tmp_path)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_PASSWORD=GOOD_PW,
                    LCSAS_BACKUP_SET=DOCS),
               stdin="y\n2\n" + answer)
    assert res.returncode == 0, res.stderr
    assert "No other backup set restored." in res.stderr
    assert "Type the full path" not in res.stderr
    assert len(_runs(tmp_path)) == 1
    assert not (tmp_path / "tools").exists()
    # #1002 item 6: the first set is restored, so the run ends as one
    # that restored its last set does.
    assert res.stderr.endswith(_closing(tmp_path / "tools")), res.stderr[-600:]


@pytest.mark.parametrize("answer", ["q\n", ""])
def test_quitting_the_next_set_does_not_offer_to_resume_the_first(
    tmp_path: Path, answer: str,
) -> None:
    """Q (or the end of the input) at the second round's set list: the
    first set is restored, so no "stopped before it finished" box, and
    the run has done all the reader chose: exit 0 and the tools folder
    goes (C5, C6), as restore.bat does and as Q at the folder question
    does.  (This test used to pin exit 65, which left the tools folder
    behind after a finished restore.)"""
    recovery = _two_sets(tmp_path)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on"),
               stdin=f"1\n{GOOD_PW}\ny\n{answer}")
    assert res.returncode == 0, res.stderr
    assert "starting again for the next backup set" in res.stderr
    assert "No other backup set restored." in res.stderr
    assert "stopped before it finished" not in res.stderr
    assert len(_runs(tmp_path)) == 1
    assert not (tmp_path / "tools").exists()
    assert res.stderr.count("The restore is finished.") == 1
    assert res.stderr.endswith(_closing(tmp_path / "tools")), res.stderr[-600:]


def test_q_at_the_first_set_list_still_stops_with_65(tmp_path: Path) -> None:
    """Before any set is restored, Q at the set list is a quit (C5: 65)."""
    recovery = _two_sets(tmp_path)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on"), stdin="q\n")
    assert res.returncode == 65, res.stderr
    assert "No other backup set restored." not in res.stderr
    assert not _runs(tmp_path)
    assert "The restore is finished." not in res.stderr


def test_ctrl_c_at_the_another_set_question_removes_the_tools(tmp_path: Path) -> None:
    """The set is restored; Ctrl-C at "another set?" leaves nothing to
    carry on: exit 130, no resume box, the tools folder goes."""
    recovery = _two_sets(tmp_path)
    s = _Session([str(RESTORE_SH), "--restore-folder", str(tmp_path / "out"), str(recovery)],
                 _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_PASSWORD=GOOD_PW,
                      LCSAS_BACKUP_SET=DOCS))
    s.expect("Restore another backup set from these discs? [y/N] ")
    s.proc.send_signal(signal.SIGINT)
    assert s.finish() == 130, s.text
    assert "stopped before it finished" not in s.text
    assert not (tmp_path / "tools").exists()


def test_ctrl_c_at_the_password_prompt_keeps_the_tools_and_says_how_to_resume(
    tmp_path: Path,
) -> None:
    """A signal at one of the script's own questions (not inside tier 1,
    whose exit code would hide the trap's): exit 130, resume.sh kept.  The
    old INT trap ran the exit handler and carried on (here: 77).  #1029
    item 1: no tier began, so the stop says that nothing was restored."""
    recovery = _two_sets(tmp_path)
    s = _Session([str(RESTORE_SH), "--restore-folder", str(tmp_path / "out"), str(recovery)],
                 _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=DOCS))
    s.expect("Password: ")
    s.proc.send_signal(signal.SIGINT)
    assert s.finish() == 130, s.text
    assert (f"Stopped before the restore of {DOCS} began:\n"
            "none of its files were restored this time.") in s.text, s.text
    assert "restored so far" not in s.text
    assert "[restore.sh] stopped with exit code 130" in s.text
    assert (tmp_path / "tools" / "resume.sh").is_file()
    assert not _runs(tmp_path)


def test_another_set_folder_inside_the_tools_folder_is_asked_again(tmp_path: Path) -> None:
    recovery = _two_sets(tmp_path)
    tools = tmp_path / "tools"
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on"),
               stdin=f"1\n{GOOD_PW}\ny\n2\n{tools}/photos\n{tmp_path}/photos\n{GOOD_PW}\nn\n")
    assert res.returncode == 0, res.stderr
    assert f"That folder is inside the tools folder {tools}" in res.stderr
    assert _runs(tmp_path)[1].endswith(f"target={tmp_path}/photos pw={GOOD_PW}")


def test_a_folder_holding_another_sets_restore_is_warned_about(tmp_path: Path) -> None:
    """The target's marker names the sets restored into it.  Another set
    into the same folder would keep (same size) or overwrite the first
    set's files with no word: it is warned about like a folder of other
    files (no terminal: refused with 65).  The same set again is silent."""
    recovery = _two_sets(tmp_path)
    out = tmp_path / "out"
    env = _env(tmp_path, LCSAS_PASSWORD=GOOD_PW)
    assert _run(recovery, out, {**env, "LCSAS_BACKUP_SET": DOCS}).returncode == 0
    assert (out / ".lcsas-restore-marker").read_text() == f"{DOCS_ID}\n"
    res = _run(recovery, out, {**env, "LCSAS_BACKUP_SET": PHOTOS})
    assert res.returncode == 65, res.stderr
    assert "already holds the restore of ANOTHER backup set" in res.stderr
    assert len(_runs(tmp_path)) == 1
    res = _run(recovery, out, {**env, "LCSAS_BACKUP_SET": DOCS})
    assert res.returncode == 0, res.stderr
    assert "WARNING" not in res.stderr
    res = _run(recovery, out, {
        **env, "LCSAS_BACKUP_SET": PHOTOS,
        "LCSAS_FORCE_NONEMPTY_RESTORE_FOLDER": "1",
    })
    assert res.returncode == 0, res.stderr
    assert (out / ".lcsas-restore-marker").read_text() == f"{DOCS_ID}\n{PHOTOS_ID}\n"
    # An empty marker (an older restore.sh, or restore.bat) names no set.
    (out / ".lcsas-restore-marker").write_text("")
    res = _run(recovery, out, {**env, "LCSAS_BACKUP_SET": PHOTOS})
    assert res.returncode == 0, res.stderr
    # A folder emptied but for the marker (`rm -rf restored/*` leaves the
    # dot-file, as the blind harness does between runs) has nothing to mix.
    (out / "restored.txt").unlink()
    (out / ".lcsas-restore-marker").write_text("5d2e7a10-3c4b-4f6e-8a9b-0c1d2e3f4a5b\n")
    res = _run(recovery, out, {**env, "LCSAS_BACKUP_SET": DOCS})
    assert res.returncode == 0, res.stderr
    assert "WARNING" not in res.stderr


def test_another_set_with_no_tools_folder_leaves_no_cache_behind(tmp_path: Path) -> None:
    """No usable tools folder: each run keeps its pack cache in its own
    temporary folder.  The next set's run used to inherit the first run's
    cache path, under a folder already removed, and leave it behind.
    (A folder that cannot be made: under a file.  Up to rc9 this used a
    folder holding other files, which is now refused, #627 item 4.)"""
    recovery = _two_sets(tmp_path)
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, so no folder can be made under it")
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on",
                    LCSAS_TOOLS_DIR=str(blocker / "tools")),
               stdin=f"1\n{GOOD_PW}\ny\n2\n{tmp_path}/second\n{GOOD_PW}\nn\n")
    assert res.returncode == 0, res.stderr
    caches = [ln[6:] for ln in _log(tmp_path) if ln.startswith("CACHE ")]
    assert len(caches) == 2 and caches[0] != caches[1], caches
    assert all(c.startswith(f"{tmp_path}/tmpdir/lcsas-restore-run.") for c in caches), caches
    assert list((tmp_path / "tmpdir").iterdir()) == []


def test_lcsas_repo_matches_the_cmd_safe_name(tmp_path: Path) -> None:
    """C4: LCSAS_BACKUP_SET matches the name, the name_cmd (the plain form
    restore.bat shows) or the id."""
    recovery = _meta(tmp_path / "meta")
    _set(tmp_path / "meta", DOCS_ID, DOCS)
    photos = _set(tmp_path / "meta", PHOTOS_ID, None)
    (photos / "LCSAS_BACKUP_SET.txt").write_text(
        f"format=1\nid={PHOTOS_ID}\nname=Fotos de família\nname_cmd=Fotos de fam_lia\n"
        "split=none\nsplit_id=\n", encoding="utf-8")
    for value in ("Fotos de família", "Fotos de fam_lia"):
        res = _run(recovery, tmp_path / "out",
                   _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=value))
        assert res.returncode == 0, res.stderr
        assert f"repo={tmp_path}/meta/metadata/{PHOTOS_ID} " in _runs(tmp_path)[-1]


def test_the_merge_never_replaces_a_copy_from_a_newer_disc(tmp_path: Path) -> None:
    """An older data disc is in: it refreshes the set whose tools copy is
    the META disc's, but the copy tagged from a newer disc stays."""
    tools = tmp_path / "tools"
    recovery = _meta(tools)
    (tools / ".lcsas-tools").write_text("")
    _set(tools, DOCS_ID, DOCS, tag="newer")
    (tools / "metadata" / ".from").mkdir()
    (tools / "metadata" / ".from" / DOCS_ID).write_text("LCSAS_TEST_TINY_2026_0002\n")
    _set(tools, PHOTOS_ID, PHOTOS, tag="meta")
    old = _data_disc(tmp_path / "media", "OLD", "LCSAS_TEST_TINY_2026_0001")
    _set(old, DOCS_ID, DOCS, tag="old")
    _set(old, PHOTOS_ID, PHOTOS, tag="old")
    (tools / "recovery" / "scripts" / "restore.sh").unlink()
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_RELOCATED=str(tmp_path / "gone-meta"),
                    LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=PHOTOS, STUB_RC="1"))
    assert res.returncode == 1, res.stderr
    md = tools / "metadata"
    assert sorted(p.name for p in (md / DOCS_ID / "index").iterdir()) == ["index-newer"]
    assert (md / ".from" / DOCS_ID).read_text().strip() == "LCSAS_TEST_TINY_2026_0002"
    assert sorted(p.name for p in (md / PHOTOS_ID / "index").iterdir()) == ["index-old"]


def test_a_merge_that_cannot_copy_every_file_keeps_the_old_copy(tmp_path: Path) -> None:
    """A file on the newest disc cannot be read: the tools copy of that
    set stays as it was (not half replaced) and is not tagged with the
    disc's label, so it is tried again; resume.sh is not tied to it."""
    tools = tmp_path / "tools"
    recovery = _meta(tools)
    (tools / ".lcsas-tools").write_text("")
    _set(tools, DOCS_ID, DOCS, tag="meta")
    new = _data_disc(tmp_path / "media", "NEW", "LCSAS_TEST_TINY_2026_0002")
    _set(new, DOCS_ID, DOCS, tag="new")
    bad = new / "metadata" / DOCS_ID / "index" / "index-unreadable"
    bad.write_text("x")
    bad.chmod(0)
    (tools / "recovery" / "scripts" / "restore.sh").unlink()
    try:
        res = _run(recovery, tmp_path / "out",
                   _env(tmp_path, LCSAS_RELOCATED=str(tmp_path / "gone-meta"),
                        LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS, STUB_RC="1"))
    finally:
        bad.chmod(0o644)
    assert res.returncode == 1, res.stderr
    assert f"could not copy all of the backup set {DOCS}" in res.stderr, res.stderr
    docs = tools / "metadata" / DOCS_ID
    assert sorted(p.name for p in (docs / "index").iterdir()) == ["index-meta"]
    assert not (tools / "metadata" / ".from" / DOCS_ID).exists()
    assert not [p for p in (tools / "metadata").iterdir() if p.name.startswith(f".{DOCS_ID}")]
    assert "LCSAS_RESUME" not in (tools / "resume.sh").read_text()


@needs_keyshare
def test_lcsas_shares_dir_leaves_out_a_card_with_a_mistake(tmp_path: Path) -> None:
    """All three cards of a 2-of-3 split, one mistyped: the other two
    rebuild the password, as the typed route would after asking again."""
    cards, split_id = _shares(GOOD_PW.encode(), 2, 3)
    words = cards[1].split()
    words[2] = "zzzzq"
    shares = tmp_path / "cards"
    shares.mkdir()
    (shares / "a.txt").write_text(_card(cards[0]))
    (shares / "b.txt").write_text(_card(" ".join(words)))
    (shares / "c.txt").write_text(_card(cards[2]))
    recovery = _split_sets(tmp_path, split_id)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_BACKUP_SET=PHOTOS, LCSAS_SHARES_DIR=str(shares)))
    assert res.returncode == 0, res.stderr
    assert f"leaving out {shares}/b.txt: it has a mistake" in res.stderr
    assert _runs(tmp_path)[0].endswith(f"pw={GOOD_PW}")


def _broken_keyshare(tmp_path: Path, body: str) -> Path:
    recovery = _split_sets(tmp_path, "01234", keyshare=False)
    ks = recovery / "bin" / HOST_TARGET / "lcsas-shares"
    ks.write_text(body)
    ks.chmod(0o755)
    return recovery


def test_a_zero_byte_share_combiner_is_not_used(tmp_path: Path) -> None:
    """A bit-rotted (empty) lcsas-shares runs as an empty script and
    exits 0: every card was "valid" and the rebuilt password empty.  It is
    checked like the tier binaries and left out."""
    recovery = _broken_keyshare(tmp_path, "")
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=PHOTOS,
                    LCSAS_ANOTHER_SET="0"), stdin=f"{GOOD_PW}\n")
    assert res.returncode == 0, res.stderr
    assert "combiner (lcsas-shares) is missing here" in res.stderr
    assert "Share cards typed so far" not in res.stderr


@pytest.mark.parametrize("rc", [2, 139])
def test_a_share_combiner_that_does_not_work_asks_for_the_password(
    tmp_path: Path, rc: int,
) -> None:
    """An exit lcsas-shares never gives for a card (2: usage, a crash)
    is not the card's fault: no "that card has a mistake" loop, but the
    password prompt.  LCSAS_SHARES_DIR says so and exits 77."""
    recovery = _broken_keyshare(
        tmp_path, f'#!/bin/sh\n[ "${{1:-}}" = --help ] && exit 0\nexit {rc}\n')
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=PHOTOS,
                    LCSAS_ANOTHER_SET="0"),
               stdin=f"some card words\n{GOOD_PW}\n")
    assert res.returncode == 0, res.stderr
    assert f"this computer (exit {rc}); the cards are not to blame" in res.stderr
    assert "That card has a mistake" not in res.stderr
    assert "That share card was not typed right" not in res.stderr
    assert _runs(tmp_path)[0].endswith(f"pw={GOOD_PW}")
    cards = tmp_path / "cards"
    cards.mkdir()
    (cards / "one.txt").write_text("some card words\n")
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_BACKUP_SET=PHOTOS, LCSAS_SHARES_DIR=str(cards)))
    assert res.returncode == 77, res.stderr
    assert "the cards are not to blame" in res.stderr


# ── #952, #966: the heir's answers, through a pipe (traced) ─────────


def test_a_disc_of_another_archive_is_refused_at_the_newest_disc_step(
        tmp_path: Path) -> None:
    """#952: at the newest data disc question, a disc none of whose sets
    is this archive's is refused, and the question asked again."""
    meta, recovery = _single_drive(tmp_path)
    other = _data_disc(tmp_path / "media", "OTHER", "OTHER_TEST_TINY_2026_0009")
    _set(other, LATE_ID, "someone else's", tag="other")
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_NEWEST_DISC_PROMPT="1",
                    LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID),
               stdin="\ns\n")
    assert res.returncode == 0, res.stderr
    assert ("The disc labelled OTHER_TEST_TINY_2026_0009 belongs to a\n"
            "different LCSAS archive") in res.stderr
    assert "Skipped: using the copies on the META disc." in res.stderr
    assert f"repo={tmp_path}/meta/metadata/{DOCS_ID} " in _runs(tmp_path)[0]


@pytest.mark.parametrize(("answers", "picked"), [
    ("\n  2.  \n", PHOTOS_ID),       # an empty line asks again; "2." and spaces
    ("2)\n", PHOTOS_ID),
    ("FAMILY PHOTOS\n", PHOTOS_ID),  # any case
    ("fam\n", PHOTOS_ID),            # the unique start of a name
    ("Doc\n", DOCS_ID),
])
def test_the_set_menu_takes_a_loose_answer(tmp_path: Path, answers: str, picked: str) -> None:
    """#966 item 6: trimmed, any case, "1)" and "1.", the unique start
    of a name; an empty line asks again (it printed "no backup set
    named ;")."""
    recovery = _two_sets(tmp_path)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_INTERACTIVE="on",
                    LCSAS_ANOTHER_SET="0"),
               stdin=answers)
    assert res.returncode == 0, res.stderr
    assert "no backup set named" not in res.stderr
    assert f"repo={tmp_path}/meta/metadata/{picked} " in _runs(tmp_path)[0]


def test_the_set_menu_says_when_the_start_of_a_name_fits_two(tmp_path: Path) -> None:
    recovery = _meta(tmp_path / "meta")
    _set(tmp_path / "meta", DOCS_ID, "photos 2024")
    _set(tmp_path / "meta", PHOTOS_ID, "photos 2025")
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_INTERACTIVE="on",
                    LCSAS_ANOTHER_SET="0"),
               stdin="photos\nphotos 2025\n")
    assert res.returncode == 0, res.stderr
    assert "More than one backup set fits photos" in res.stderr
    assert f"repo={tmp_path}/meta/metadata/{PHOTOS_ID} " in _runs(tmp_path)[0]


def test_an_empty_answer_at_another_set_asks_again(tmp_path: Path) -> None:
    """#966 item 1: a stray ENTER does not end the run; n does, and the
    end says where the files went."""
    recovery = _two_sets(tmp_path)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on"),
               stdin=f"1\n{GOOD_PW}\n\nmaybe\nn\n")
    assert res.returncode == 0, res.stderr
    assert res.stderr.count("Restore another backup set from these discs? [y/N]") == 3
    assert res.stderr.count("Please type y or n, then ENTER.") == 2
    assert f"restored to:\n    {tmp_path}/out\n" in res.stderr


# ── #1002: the closing line, the stop text ───────────────────────────


def _closing(tools: Path) -> str:
    """The last lines of a run that ends after a complete restore."""
    return ("\nThe restore is finished.  You may take the disc out of the drive.\n"
            f"The tools folder ({tools}) was removed.\n")


def test_a_complete_restore_ends_with_a_closing_line(tmp_path: Path) -> None:
    """#1002 item 6: after the last set the script ended with no closing
    line.  It now says that the restore is finished, that the disc can
    come out, and whether the tools folder was removed."""
    recovery = _meta(tmp_path / "meta")
    _set(tmp_path / "meta", DOCS_ID, DOCS)
    tools = tmp_path / "tools"
    res = _run(recovery, tmp_path / "out", _env(tmp_path, LCSAS_PASSWORD=GOOD_PW))
    assert res.returncode == 0, res.stderr
    assert res.stderr.endswith(_closing(tools)), res.stderr[-600:]
    assert not tools.exists()
    # After the banner, not inside it.
    assert res.stderr.index("Restore complete.") < res.stderr.index("The restore is finished.")


def test_the_closing_line_says_when_the_tools_folder_is_kept(tmp_path: Path) -> None:
    """A tools folder that holds a file the script did not put there is
    kept (never a blanket delete): the closing line says so."""
    recovery = _meta(tmp_path / "meta")
    _set(tmp_path / "meta", DOCS_ID, DOCS)
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / ".lcsas-tools").write_text("")
    (tools / "notes.txt").write_text("mine\n")
    res = _run(recovery, tmp_path / "out", _env(tmp_path, LCSAS_PASSWORD=GOOD_PW))
    assert res.returncode == 0, res.stderr
    assert res.stderr.endswith(
        "\nThe restore is finished.  You may take the disc out of the drive.\n"
        f"The tools folder ({tools}) was kept: it holds other files.\n"), res.stderr[-600:]
    assert (tools / "notes.txt").read_text() == "mine\n"


@needs_keyshare
@pytest.mark.parametrize("split", [False, True])
def test_the_stop_text_says_what_is_asked_again_and_names_the_tools_folder(
        tmp_path: Path, split: bool) -> None:
    """#1002 item 4: the stop text said "It asks for the password again.
    Delete that folder when you are done."  A split set asks for the
    share cards, and "that folder" followed a sentence about the folder
    of restored files.  Q at the password (or at the first card)."""
    if split:
        _cards, split_id = _shares(GOOD_PW.encode(), 2, 3)
        recovery = _split_sets(tmp_path, split_id)
        chosen, asks = PHOTOS_ID, "share cards"
    else:
        recovery = _two_sets(tmp_path)
        chosen, asks = DOCS_ID, "password"
    tools = tmp_path / "tools"
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=chosen),
               stdin="q\n")
    assert res.returncode == 77, res.stderr
    assert ("To carry on later (the META disc is not needed), run:\n"
            f"    sh {tools}/resume.sh\n"
            f"It asks for the {asks} again.  When everything is restored you may\n"
            f"delete the tools folder {tools} (not your restored files).\n") in res.stderr
    assert "Delete that folder" not in res.stderr
    assert "The restore is finished." not in res.stderr
    assert (tools / "resume.sh").is_file()


# ── rc13 pre-tag review: the share card lines, the closing line, the
#    stop text ────────────────────────────────────────────────────────


@needs_keyshare
def test_a_mistyped_card_is_not_named_by_the_order_it_was_typed_in(
        tmp_path: Path) -> None:
    """Pre-tag review D1-1/D3-1: the card headed "Share : 3 of 3" typed
    first, then the card headed "Share : 1 of 3" with a word wrong.  The
    lines said "share 1 (card 2): ..." and "Type card 2 again", a number
    on no card the person holds (#1002 took the numbers out of the
    question for that reason).  They now say "the card you just typed"
    and "that card"."""
    cards, split_id = _shares(GOOD_PW.encode(), 2, 3)
    words = cards[0].split()
    words[3] = "zzzzq"
    mistyped = " ".join(words)
    recovery = _split_sets(tmp_path, split_id)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=PHOTOS,
                    LCSAS_ANOTHER_SET="0"),
               stdin=f"{cards[2]}\n{mistyped}\n{cards[0]}\n")
    assert res.returncode == 0, res.stderr
    # rc13 final review: no "share 1 (...)" number, and no "failed
    # individual validation" line between the word and what to do.
    # #1029 item 2: one instruction ("Type that card again." was
    # followed by "any share card you have not typed yet").
    assert ("  The card you just typed: word 4 'zzzzq' is not a share word\n"
            "That share card was not typed right: the line above says where.\n"
            "Check each word against the card and type it again, on one line,\n"
            "then ENTER (or Q to quit).\n> Card accepted.\n"
            in res.stderr), res.stderr
    assert "individual validation" not in res.stderr
    assert not re.search(r"\b[Cc]ard \d", res.stderr), res.stderr
    assert _runs(tmp_path)[-1].endswith(f"pw={GOOD_PW}")


@needs_keyshare
def test_a_card_a_word_short_or_long_names_its_word_count(tmp_path: Path) -> None:
    """#1008: a card typed a word short said "checksum FAILED".  A card
    of 28 words less one has 27, a length a share may have, so only the
    checksum catches it: lcsas-shares names the count, and once a card
    is taken the script names that card's.  A word typed twice gives 29,
    a length no share has.  The doubled card comes first, so no first
    card is named for it."""
    cards, split_id = _shares(GOOD_PW.encode(), 2, 3)
    assert len(cards[0].split()) == 28
    short = cards[0].split()
    del short[10]
    doubled = cards[1].split()
    doubled.insert(5, doubled[5])
    recovery = _split_sets(tmp_path, split_id)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=PHOTOS,
                    LCSAS_ANOTHER_SET="0"),
               stdin=f"{' '.join(doubled)}\n{cards[2]}\n{' '.join(short)}\n{cards[0]}\n")
    assert res.returncode == 0, res.stderr
    # rc14 Q2: "the line above" when one line says where, "the lines
    # above" when the first card's word count is said too.
    assert ("  The card you just typed: it has 29 words, and no share card has "
            "that many: a word is missing or typed twice\n"
            "That share card was not typed right: the line above says where.\n"
            ) in res.stderr, res.stderr
    assert ("  The card you just typed: it has 27 words, and a word is wrong or "
            "missing: compare the number of words with the card, then each word\n"
            "  The first card you typed has 28 words.\n"
            "That share card was not typed right: the lines above say where.\n"
            ) in res.stderr, res.stderr
    assert res.stderr.count("The first card you typed has") == 1, res.stderr
    assert "checksum" not in res.stderr.lower(), res.stderr
    assert _runs(tmp_path)[-1].endswith(f"pw={GOOD_PW}")


@needs_keyshare
def test_a_card_of_another_split_is_named_without_card_numbers(tmp_path: Path) -> None:
    """Pre-tag review D1-1: "Card 2 is not from the same split as card 1",
    "Card 1 begins ..." and "Type card 2 again ... start again with card
    1" numbered the cards by the order they were typed in.  The card
    headed "Share : 3 of 3" was "card 1"."""
    good, split_id = _shares(GOOD_PW.encode(), 2, 3)
    other, _ = _shares(b"another archive", 2, 3)
    recovery = _split_sets(tmp_path, split_id)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=PHOTOS_ID,
                    LCSAS_ANOTHER_SET="0"),
               stdin=f"{good[2]}\n{other[1]}\n{good[0]}\n")
    assert res.returncode == 0, res.stderr
    first = " ".join(good[2].split()[:2])
    this = " ".join(other[1].split()[:2])
    assert ("This card is not from the same split as the first card you typed: "
            "the cards of one split all begin with the same two words.\n"
            f"The first card you typed begins '{first}'; this card begins '{this}'.\n"
            "Type another card of that split, or R then ENTER to start again "
            "with any card.\n") in res.stderr, res.stderr
    assert not re.search(r"\b[Cc]ard \d", res.stderr), res.stderr
    assert _runs(tmp_path)[-1].endswith(f"pw={GOOD_PW}")


@needs_keyshare
def test_cards_that_do_not_combine_start_again_with_any_card(tmp_path: Path) -> None:
    """Pre-tag review D1-1: after cards that could not be combined, "Start
    again with card 1" named a card by the order it was typed in."""
    three, split_id = _shares(GOOD_PW.encode(), 3, 3)
    recovery = _split_sets(tmp_path, split_id)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=PHOTOS_ID,
                    LCSAS_ANOTHER_SET="0"),
               stdin=f"{three[2]}\n{three[0]}\nQ\n")
    assert res.returncode == 77, res.stderr
    assert "Start again with any card, or Q then ENTER to quit.\n" in res.stderr
    assert "Start again with card 1" not in res.stderr


def test_the_closing_line_names_an_empty_tools_folder_that_stays(tmp_path: Path) -> None:
    """Pre-tag review D3-2: a tools folder that is empty but cannot be
    removed (here, its parent is read-only) was said to hold other
    files."""
    recovery = _meta(tmp_path / "meta")
    _set(tmp_path / "meta", DOCS_ID, DOCS)
    parent = tmp_path / "ro"
    tools = parent / "tools"
    tools.mkdir(parents=True)
    parent.chmod(0o555)
    try:
        res = _run(recovery, tmp_path / "out",
                   _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_TOOLS_DIR=str(tools)))
        left = sorted(os.listdir(tools))
    finally:
        parent.chmod(0o755)
    assert res.returncode == 0, res.stderr
    assert left == [], left
    assert res.stderr.endswith(
        "\nThe restore is finished.  You may take the disc out of the drive.\n"
        f"The tools folder ({tools}) is empty but could not be removed; "
        "you may delete it.\n"), res.stderr[-600:]
    assert "holds other files" not in res.stderr


@needs_keyshare
def test_the_stop_text_names_what_the_resume_script_asks_for(tmp_path: Path) -> None:
    """Pre-tag review D3-3: a run that stopped before a set was chosen
    named the resume.sh left by an earlier run of a split set, and said
    "It asks for the password again": that script asks for the share
    cards.  The noun now comes from the resume.sh named."""
    _cards, split_id = _shares(GOOD_PW.encode(), 2, 3)
    recovery = _split_sets(tmp_path, split_id)
    tools = tmp_path / "tools"
    first = _run(recovery, tmp_path / "out",
                 _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=PHOTOS_ID),
                 stdin="q\n")
    assert first.returncode == 77, first.stderr
    assert "It asks for the share cards again." in first.stderr
    assert (tools / "resume.sh").is_file()
    # Stopped at the set list: no set is chosen in this run.
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on"), stdin="q\n")
    assert res.returncode == 65, res.stderr
    assert (f"    sh {tools}/resume.sh\n"
            "It asks for the share cards again.") in res.stderr, res.stderr[-800:]


def test_the_stop_text_of_a_split_set_with_no_combiner_says_password(
        tmp_path: Path) -> None:
    """Pre-tag review D3-3: a split set where no share combiner runs asks
    for the password (ask_typed), and the stop text says so, whatever
    resume.sh recorded."""
    _cards, split_id = _shares(GOOD_PW.encode(), 2, 3)
    recovery = _split_sets(tmp_path, split_id, keyshare=False)
    tools = tmp_path / "tools"
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=PHOTOS_ID),
               stdin="q\n")
    assert res.returncode == 77, res.stderr
    assert "combiner (lcsas-shares) is missing here" in res.stderr
    assert "# asks: share cards" in (tools / "resume.sh").read_text()
    assert (f"    sh {tools}/resume.sh\n"
            "It asks for the password again.") in res.stderr, res.stderr[-800:]


@needs_keyshare
def test_q_at_the_share_cards_says_nothing_was_restored(tmp_path: Path) -> None:
    """rc13 final heir review: Q at the share cards said "The files
    restored so far stay in the target folder" when nothing had been
    restored, beside exit code 77, the wrong-password code.  The code
    stays 77; the text says only what is true."""
    _cards, split_id = _shares(GOOD_PW.encode(), 2, 3)
    recovery = _split_sets(tmp_path, split_id)
    tools = tmp_path / "tools"
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_BACKUP_SET=PHOTOS_ID),
               stdin="q\n")
    assert res.returncode == 77, res.stderr
    assert "restored so far" not in res.stderr
    assert "target folder" not in res.stderr
    # #1029 item 1: in plain words, with no exit code (the line after
    # the paragraph gives it).
    assert ("Stopped at your request.\n\n"
            f"Stopped before the restore of {PHOTOS} began:\n"
            "none of its files were restored this time.\n"
            "The tools copied from the disc stay in\n"
            f"    {tools}\n"
            "To carry on later (the META disc is not needed), run:\n"
            f"    sh {tools}/resume.sh\n"
            "It asks for the share cards again.") in res.stderr, res.stderr[-900:]

