"""The remote copy card restores a backup set from an S3 bucket.

WHY THIS GATE EXISTS
--------------------
``docs/REMOTE_COPY_CARD.txt`` is what an heir types when discs are lost: no
LCSAS program is in that path, only the META disc's restic.  Nothing else
would notice if a new restic, or an edit of the card, broke it.  So this runs
the card's own lines for Linux against a stand-in for S3 that refuses every
write, as the card's read-only key does.

restic comes from ``LCSAS_RESTIC_BIN`` or PATH, as in
``test_stock_restic_compat.py``; CI installs the version the META disc has.
"""

from __future__ import annotations

import os
import random
import shutil
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.fixtures.fake_s3 import FakeS3, fake_s3
from tests.recovery_hardening._diff_helpers import diff_trees, find_restore_bin
from tests.remote_copy_card import card_commands

pytestmark = pytest.mark.integration

_RESTIC = os.environ.get("LCSAS_RESTIC_BIN") or shutil.which("restic")

requires_rustic = pytest.mark.skipif(
    shutil.which("rustic") is None, reason="rustic not installed"
)
requires_stock_restic = pytest.mark.skipif(
    _RESTIC is None,
    reason="stock restic not installed (set LCSAS_RESTIC_BIN or put it on PATH)",
)


def _packs(repo: Path) -> set[str]:
    return {p.name for p in (repo / "data").rglob("*") if p.is_file()}


@dataclass
class Remote:
    home: Path
    source: Path
    copy: Path
    s3: FakeS3
    #: The packs only the newest backup brought.
    newest: set[str]

    def type_card(self, *, last: str = "", no_lock: bool = True,
                  ) -> subprocess.CompletedProcess[str]:
        """Type the card's lines, with *last* put at the end."""
        words = {"s3.MY-REGION.amazonaws.com": self.s3.url,
                 "MY-BUCKET": "bucket", "MY-FOLDER": "sets/letters",
                 "MY-KEY-ID": "AKIAEXAMPLE", "MY-SECRET": "wJalr/K7+x"}
        script = "\n".join(c for c in card_commands("posix")
                           if not c.startswith("cd ")) + last
        for word, value in words.items():
            assert word in script
            script = script.replace(word, value)
        if not no_lock:
            script = script.replace(" --no-lock", "")
        return subprocess.run(
            ["sh", "-ec", script], cwd=self.home / "disc", text=True,
            capture_output=True, timeout=120, check=False,
            env={"PATH": os.environ["PATH"], "HOME": str(self.home),
                 "RESTIC_PASSWORD_FILE": str(self.home / "pw")})

    def packs_read(self) -> set[str]:
        return {k.rsplit("/", 1)[1] for k in self.s3.reads if "/data/" in k}

    def same(self, restored: Path) -> None:
        got = restored / self.source.relative_to("/")
        assert diff_trees(self.source, got) == []


@pytest.fixture
def remote(tmp_path: Path) -> Iterator[Remote]:
    home = tmp_path / "home"
    source = tmp_path / "jane"
    copy = tmp_path / "s3" / "bucket" / "sets" / "letters"
    (home / "disc").mkdir(parents=True)
    (source / "sub").mkdir(parents=True)
    copy.parent.mkdir(parents=True)
    assert _RESTIC is not None
    (home / "disc" / "restic").symlink_to(_RESTIC)
    (home / "pw").write_text("seven words of a pass phrase here\n")

    def rustic(*args: str) -> None:
        subprocess.run(
            ["rustic", "-r", str(copy), "--password-file", str(home / "pw"),
             *args], capture_output=True, check=True, timeout=120)

    rng = random.Random(1)
    rustic("init")
    (source / "old.bin").write_bytes(rng.randbytes(600_000))
    (source / "sub" / "to you.txt").write_text("hello\n")
    rustic("backup", str(source))
    before = _packs(copy)
    (source / "new.bin").write_bytes(rng.randbytes(600_000))
    rustic("backup", str(source))
    with fake_s3(tmp_path / "s3") as s3:
        yield Remote(home, source, copy, s3, _packs(copy) - before)


@requires_rustic
@requires_stock_restic
def test_the_card_restores_the_newest_backup(remote: Remote) -> None:
    done = remote.type_card()
    assert done.returncode == 0, done.stderr
    assert "Summary: Restored" in done.stdout
    remote.same(remote.home / "restored")
    assert remote.s3.refused == []

    # It stopped?  Type it again: what is there is not downloaded again.
    (remote.home / "restored" / remote.source.relative_to("/")
     / "new.bin").unlink()
    remote.s3.reads.clear()
    again = remote.type_card()
    assert again.returncode == 0, again.stderr
    remote.same(remote.home / "restored")
    data = {p for p in remote.packs_read()
            if (remote.copy / "data" / p[:2] / p).stat().st_size > 500_000}
    assert len(data) == 1 and data <= remote.newest


@requires_rustic
@requires_stock_restic
@pytest.mark.skipif(find_restore_bin() is None, reason="lcsas-restore not built")
def test_after_a_restore_with_a_disc_missing(
    remote: Remote, tmp_path: Path,
) -> None:
    """The card, with the folder of the restore from the discs."""
    discs = tmp_path / "discs"
    shutil.copytree(remote.copy, discs)
    missing = max(remote.newest, key=lambda p: (
        discs / "data" / p[:2] / p).stat().st_size)
    (discs / "data" / missing[:2] / missing).unlink()
    folder = remote.home / "restored"
    first = subprocess.run(
        [str(find_restore_bin()), "--repo", str(discs),
         "--password-file", str(remote.home / "pw"),
         "--restore-folder", str(folder), "--interactive", "off"],
        capture_output=True, text=True, timeout=60, check=False)
    assert first.returncode == 4, first.stderr
    part = folder / remote.source.relative_to("/")
    assert (part / "old.bin").is_file() and not (part / "new.bin").is_file()

    done = remote.type_card()
    assert done.returncode == 0, done.stderr
    remote.same(folder)
    assert missing in remote.packs_read()


@requires_rustic
@requires_stock_restic
def test_what_the_guide_says_to_try(remote: Remote) -> None:
    """One folder only; and without --no-lock the key's limit shows."""
    wanted = remote.source / "sub"
    done = remote.type_card(last=f" --include {wanted}")
    assert done.returncode == 0, done.stderr
    got = remote.home / "restored" / remote.source.relative_to("/")
    assert [p.name for p in got.iterdir()] == ["sub"]
    assert diff_trees(wanted, got / "sub") == []

    refused = remote.type_card(no_lock=False)
    assert refused.returncode != 0
    assert "unable to create lock" in refused.stderr
    assert "Access Denied" in refused.stderr
    assert remote.s3.refused
