"""#956: a repository password changed after it was split.

rustic's ``key add`` + ``key remove`` changes the password of a
repository; its master key stays.  New discs then carry only the new key
file, while their text still said the password "is SPLIT into N share
cards", and those cards rebuild the old password, which the newest disc
rejects.  Nothing warned.

Now ``password split`` records the key file the split password opens
(``repositories.encryption_key_id``), and ``stage`` refuses while a
recorded split's key file is no longer in the mirror, until the new
password is split or the record is cleared (owner decision: new discs do
not carry superseded key files).  With no split recorded, ``stage`` warns
once that the password changed since the repository was registered.

Real rustic, real xorriso, every owner command through ``main()``, and
the heir's side through the real ``restore.sh`` of a META disc.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from lcsas.utils.fs import is_dir_bounded
from tests.integration.scratch_install import ScratchInstall, tree_digest
from tests.unit.password_state_archive import looks_under

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_rustic,
    pytest.mark.requires_xorriso,
]

_REFUSAL = "was changed after it was split"
# #1003: said wherever a changed password is reported.
_KEEP_OLD = (
    "Discs burned before the change open only with the OLD password. Keep "
    "the old password card or share cards until a disc staged after the "
    "change is burned and a restore from that disc has passed with the new "
    "one."
)


def _install(root: Path, *, split: bool) -> ScratchInstall:
    """alpha backed up once and registered; split = true when *split*."""
    inst = ScratchInstall(root, repos=("alpha",))
    if split:
        text = inst.config.read_text()
        inst.config.write_text(text.replace(
            "[repos.alpha]\n",
            "[repos.alpha]\nsplit = true\nsplit_threshold = 2\n"
            "split_shares = 3\n",
        ))
    inst.backup("alpha", "f1.bin")
    inst.add_repos()
    assert inst.lcsas("scan") == 0
    return inst


def _key_files(inst: ScratchInstall) -> set[str]:
    return {p.name for p in (inst.mirror("alpha") / "keys").iterdir()}


def _change_password(inst: ScratchInstall, new: str) -> str:
    """The owner's password change: key add, then key remove the old key.
    Returns the new key file's name."""
    (old,) = _key_files(inst)
    new_file = inst.root / "tmp" / "new.key"
    new_file.write_text(new + "\n")
    inst.rustic("alpha", "key", "add", "--new-password-file", str(new_file))
    inst.key("alpha").write_text(new + "\n")
    inst.rustic("alpha", "key", "remove", old)
    (fresh,) = _key_files(inst)
    assert fresh != old
    return fresh


def _split(inst: ScratchInstall, out: Path, *extra: str) -> None:
    """A split of alpha; a second one replaces the recorded split, so it
    asks first (#1211) and is given ``--yes`` here."""
    assert inst.lcsas("password", "split", "--repo", "alpha", "-k", "2",
                      "-n", "3", "--output", str(out), *extra) == 0


def _stage_and_burn(inst: ScratchInstall) -> str:
    assert inst.lcsas("stage") == 0
    session = inst.sessions()[-1]
    inst.mark_burned(session)
    return session


def test_split_records_the_key_file_the_password_opens(tmp_path: Path) -> None:
    inst = _install(tmp_path / "x", split=True)
    (only,) = _key_files(inst)
    # As if `repo add` had recorded nothing (an empty keys/ at the time).
    conn = sqlite3.connect(inst.db)
    conn.execute("UPDATE repositories SET encryption_key_id = ''")
    conn.commit()
    conn.close()
    _split(inst, inst.root / "cards")
    (row,) = inst.query("SELECT encryption_key_id FROM repositories")
    assert row[0] == only


def test_stage_refuses_until_the_new_password_is_split(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    inst = _install(tmp_path / "x", split=True)
    _split(inst, inst.root / "cards1")
    _stage_and_burn(inst)

    new_key = _change_password(inst, "scratch-password-alpha-changed")
    inst.backup("alpha", "f2.bin")
    assert inst.lcsas("scan") == 0

    for argv in (("stage", "--dry-run"), ("stage",),
                 ("stage", "--allow-split-drift")):
        before = inst.snapshot()
        caplog.clear()
        with caplog.at_level(logging.INFO):
            assert inst.lcsas(*argv) == 1, argv
        assert _REFUSAL in caplog.text, argv
        assert "lcsas password split --repo alpha" in caplog.text
        assert "lcsas password unsplit --repo alpha" in caplog.text
        assert "Unexpected error" not in caplog.text
        assert "--allow-split-drift to override" not in caplog.text
        assert inst.snapshot() == before, "a refused stage changed something"

    # The new password split: staged, and the new cards open the new disc.
    cards = inst.root / "cards2"
    _split(inst, cards, "--yes")
    (row,) = inst.query("SELECT encryption_key_id FROM repositories")
    assert row[0] == new_key
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("stage") == 0
    assert _REFUSAL not in caplog.text
    rebuilt = inst.root / "rebuilt.key"
    assert inst.lcsas(
        "password", "combine",
        "--share-file", str(cards / "alpha-share-1-card.txt"),
        "--share-file", str(cards / "alpha-share-3-card.txt"),
        "--output", str(rebuilt),
    ) == 0
    out = inst.root / "restored"
    run = inst.heir_restore("alpha", out, password_file=rebuilt)
    assert run.returncode == 0, run.stdout + run.stderr
    restored = tree_digest(out)
    expected = tree_digest(inst.data("alpha"))
    assert {k.rsplit("/", 1)[-1]: v for k, v in restored.items()
            if k.endswith(".bin")} == expected, (restored, expected)


def test_unsplit_clears_the_refusal(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    inst = _install(tmp_path / "x", split=True)
    _split(inst, inst.root / "cards1")
    _stage_and_burn(inst)
    _change_password(inst, "scratch-password-alpha-changed")
    inst.backup("alpha", "f2.bin")
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("stage") == 1

    assert inst.lcsas("password", "unsplit", "--repo", "alpha", "--yes") == 0
    inst.config.write_text(inst.config.read_text().replace(
        "split = true\n", "split = false\n"))
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("stage") == 0
    assert _REFUSAL not in caplog.text


def test_no_split_warns_once_and_goes_on(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    inst = _install(tmp_path / "x", split=False)
    _stage_and_burn(inst)
    new_key = _change_password(inst, "scratch-password-alpha-changed")
    inst.backup("alpha", "f2.bin")
    assert inst.lcsas("scan") == 0

    warning = "password of 'alpha' changed since"
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("stage", "--dry-run") == 0
    assert warning in caplog.text
    (row,) = inst.query("SELECT encryption_key_id FROM repositories")
    assert row[0] != new_key, "a dry run wrote to the catalog"

    caplog.clear()
    with caplog.at_level(logging.INFO):
        _stage_and_burn(inst)
    assert warning in caplog.text
    (row,) = inst.query("SELECT encryption_key_id FROM repositories")
    assert row[0] == new_key

    inst.backup("alpha", "f3.bin")
    assert inst.lcsas("scan") == 0
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("stage") == 0
    assert warning not in caplog.text


def test_verify_says_the_password_does_not_open_the_repository(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    inst = _install(tmp_path / "x", split=False)
    wrong = inst.root / "wrong.key"
    wrong.write_text("not-the-password\n")
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("password", "verify", "--repo", "alpha",
                          "--password-file", str(wrong)) == 1
    assert "does NOT unlock repository 'alpha'" in caplog.text
    assert "about to split" not in caplog.text
    assert "--no-verify-repo" not in caplog.text


def test_record_existing_clears_a_refusal_from_an_older_record(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """A split recorded by an earlier build kept the key file of `repo add`.
    When the password had been changed before that split, stage takes the
    split for one made before the change; recording the split again from
    K of its cards, which open the current key file, clears that."""
    inst = _install(tmp_path / "x", split=True)
    (old_key,) = _key_files(inst)
    _change_password(inst, "scratch-password-alpha-changed")
    cards = inst.root / "cards"
    _split(inst, cards)
    # As an earlier build left it: the key file of `repo add`.
    conn = sqlite3.connect(inst.db)
    conn.execute("UPDATE repositories SET encryption_key_id = ?", (old_key,))
    conn.commit()
    conn.close()
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("stage", "--dry-run") == 1
    assert _REFUSAL in caplog.text

    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas(
            "password", "split", "--repo", "alpha", "--record-existing",
            "--share-file", str(cards / "alpha-share-1-card.txt"),
            "--share-file", str(cards / "alpha-share-2-card.txt"),
        ) == 0
    assert _KEEP_OLD in caplog.text  # #1003
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("stage") == 0
    assert _REFUSAL not in caplog.text


# -- #1003: the discs burned before the change still need the old password --

def test_stage_warning_says_old_discs_need_the_old_password(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    inst = _install(tmp_path / "x", split=False)
    _stage_and_burn(inst)
    (old_disc,) = inst.labels()
    old_pw = inst.root / "old.key"
    old_pw.write_text(inst.key("alpha").read_text())
    _change_password(inst, "scratch-password-alpha-changed")
    inst.backup("alpha", "f2.bin")
    assert inst.lcsas("scan") == 0

    for argv in (("stage", "--dry-run"), ("stage",)):
        caplog.clear()
        with caplog.at_level(logging.INFO):
            assert inst.lcsas(*argv) == 0, argv
        assert _KEEP_OLD in caplog.text, argv
    inst.mark_burned(inst.sessions()[-1])

    # What the sentence says, with the owner's own restore command: the
    # old disc opens only with the old password; the disc staged after
    # the change opens with the new one, and then reads the old disc too.
    trees = inst.disc_trees()
    new_disc = inst.labels()[-1]

    def from_disc(label: str, password: Path, *more: str) -> int:
        out = inst.root / f"out-{label[-4:]}-{password.stem}"
        return inst.lcsas("restore", "from-disc", str(trees[label]), str(out),
                          "--password-file", str(password), *more)

    assert from_disc(old_disc, inst.key("alpha")) == 77
    assert from_disc(old_disc, old_pw) == 0
    assert from_disc(new_disc, old_pw) == 77
    assert from_disc(new_disc, inst.key("alpha"), "--volume-dir",
                     str(trees[old_disc].parent)) == 0
    restored = tree_digest(inst.root / f"out-{new_disc[-4:]}-alpha")
    assert {k.rsplit("/", 1)[-1]: v for k, v in restored.items()
            if k.endswith(".bin")} == tree_digest(inst.data("alpha"))


def test_refusal_and_new_split_say_keep_the_old_cards(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    inst = _install(tmp_path / "x", split=True)
    with caplog.at_level(logging.INFO):
        _split(inst, inst.root / "cards1")
    assert _KEEP_OLD not in caplog.text, "no password change yet"
    _stage_and_burn(inst)
    _change_password(inst, "scratch-password-alpha-changed")
    inst.backup("alpha", "f2.bin")
    assert inst.lcsas("scan") == 0

    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("stage") == 1
    assert _REFUSAL in caplog.text
    assert _KEEP_OLD in caplog.text

    caplog.clear()
    with caplog.at_level(logging.INFO):
        _split(inst, inst.root / "cards2", "--yes")
    assert _KEEP_OLD in caplog.text


def test_verify_ok_line_says_it_checked_the_mirror(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    inst = _install(tmp_path / "x", split=True)
    cards = inst.root / "cards"
    _split(inst, cards)
    checked = (
        "(1 key file(s) checked against the mirror; a disc burned before a "
        "password change opens only with the password of its day)."
    )
    for argv in (
        ("--password-file", str(inst.key("alpha"))),
        ("--share-file", str(cards / "alpha-share-1-card.txt"),
         "--share-file", str(cards / "alpha-share-2-card.txt")),
    ):
        capsys.readouterr()
        assert inst.lcsas("password", "verify", "--repo", "alpha", *argv) == 0
        out = capsys.readouterr().out
        assert out.startswith("OK: "), out
        assert checked in out, out


def test_verify_of_the_old_password_says_it_still_opens_old_discs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    inst = _install(tmp_path / "x", split=True)
    cards = inst.root / "cards"
    _split(inst, cards)
    old_pw = inst.root / "old.key"
    old_pw.write_text(inst.key("alpha").read_text())
    _change_password(inst, "scratch-password-alpha-changed")
    for argv in (
        ("--password-file", str(old_pw)),
        ("--share-file", str(cards / "alpha-share-1-card.txt"),
         "--share-file", str(cards / "alpha-share-2-card.txt")),
    ):
        caplog.clear()
        with caplog.at_level(logging.INFO):
            assert inst.lcsas("password", "verify", "--repo", "alpha",
                              *argv) == 1
        assert "this is the old one" in caplog.text
        assert _KEEP_OLD in caplog.text, argv


def _status(inst: ScratchInstall, caplog: pytest.LogCaptureFixture,
            capsys: pytest.CaptureFixture[str]) -> tuple[str, list[object]]:
    """``status`` as text, and the ``password_changed`` of ``--json``."""
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("status") == 0
    text = caplog.text
    capsys.readouterr()
    assert inst.lcsas("status", "--json") == 0
    return text, json.loads(capsys.readouterr().out)["password_changed"]


def test_status_and_a_stage_with_nothing_to_stage_warn(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Not split.  The months with nothing new to stage are the ones in
    which nothing spoke: `status`, and `stage` each time it is run."""
    inst = _install(tmp_path / "x", split=False)
    _stage_and_burn(inst)
    changed = "password of 'alpha' changed since its key file was recorded"
    text, doc = _status(inst, caplog, capsys)
    assert changed not in text
    assert doc == []
    (old_key,) = _key_files(inst)
    _change_password(inst, "scratch-password-alpha-changed")
    assert inst.lcsas("scan") == 0

    for _ in range(2):
        text, doc = _status(inst, caplog, capsys)
        assert changed in text
        assert "no volume has been staged since" in text
        assert _KEEP_OLD in text
        assert doc == [{"repository": "alpha", "split_on": None}]
        # Nothing to stage: the warning all the same, the exit code as
        # before, and nothing recorded, so it is said again next time.
        caplog.clear()
        with caplog.at_level(logging.INFO):
            assert inst.lcsas("stage") == 1
        assert "password of 'alpha' changed since" in caplog.text
        assert _KEEP_OLD in caplog.text
        assert "No packs need staging." in caplog.text
        (row,) = inst.query("SELECT encryption_key_id FROM repositories")
        assert row[0] == old_key

    # A last volume held back for its minimum fill: the same.
    inst.backup("alpha", "f2.bin")
    assert inst.lcsas("scan") == 0
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("stage", "--min-fill", "90") == 0
    assert "Nothing staged" in caplog.text
    assert _KEEP_OLD in caplog.text
    (row,) = inst.query("SELECT encryption_key_id FROM repositories")
    assert row[0] == old_key

    # The mirror out of reach: status says nothing of it, and still runs.
    keys = inst.mirror("alpha") / "keys"
    keys.rename(keys.with_name("keys.away"))
    text, doc = _status(inst, caplog, capsys)
    assert changed not in text
    assert doc == []
    keys.with_name("keys.away").rename(keys)

    # A volume staged after the change and burned: status has no more to
    # say of it.
    assert inst.lcsas("stage", "--partial") == 0
    inst.mark_burned(inst.sessions()[-1])
    text, doc = _status(inst, caplog, capsys)
    assert changed not in text
    assert doc == []


def test_status_and_a_stage_with_nothing_to_stage_say_split_again(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    inst = _install(tmp_path / "x", split=True)
    _split(inst, inst.root / "cards1")
    _stage_and_burn(inst)
    (row,) = inst.query("SELECT split_at FROM key_escrow")
    _change_password(inst, "scratch-password-alpha-changed")
    assert inst.lcsas("scan") == 0

    text, doc = _status(inst, caplog, capsys)
    assert _REFUSAL in text
    assert "lcsas password split --repo alpha" in text
    assert _KEEP_OLD in text
    assert doc == [{"repository": "alpha", "split_on": row[0][:10]}]

    # Nothing to stage: refused all the same, with the same text.
    before = inst.snapshot()
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("stage") == 1
    assert _REFUSAL in caplog.text
    assert _KEEP_OLD in caplog.text
    assert inst.snapshot() == before


def _failing_xorriso(root: Path) -> Path:
    """A folder with an ``xorriso`` that answers the version probe with the
    real one and fails every mastering run, as a full or broken staging
    disk would."""
    real = shutil.which("xorriso")
    assert real is not None
    fakebin = root / "fakebin"
    fakebin.mkdir()
    tool = fakebin / "xorriso"
    tool.write_text(
        "#!/bin/sh\n"
        f'case "$*" in *version*) exec "{real}" "$@" ;; esac\n'
        'echo "mastering failed (test)" >&2\n'
        "exit 1\n"
    )
    tool.chmod(0o755)
    return fakebin


def test_a_stage_that_stages_nothing_keeps_the_change_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-tag D4-1: a stage that passed its checks and then failed before
    any volume was made recorded the new key file, so `status` went quiet
    although no disc staged after the change existed."""
    inst = _install(tmp_path / "x", split=False)
    _stage_and_burn(inst)
    (old_key,) = _key_files(inst)
    new_key = _change_password(inst, "scratch-password-alpha-changed")
    inst.backup("alpha", "f2.bin")
    assert inst.lcsas("scan") == 0
    changed = "password of 'alpha' changed since its key file was recorded"

    path = os.environ["PATH"]
    monkeypatch.setenv("PATH", f"{_failing_xorriso(inst.root)}:{path}")
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("stage", "--partial") == 1
    assert "no volume was staged" in caplog.text
    monkeypatch.setenv("PATH", path)

    (row,) = inst.query("SELECT encryption_key_id FROM repositories")
    assert row[0] == old_key
    text, doc = _status(inst, caplog, capsys)
    assert changed in text
    assert doc == [{"repository": "alpha", "split_on": None}]

    # The next stage that stages a volume says it and records it.
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("stage", "--partial") == 0
    assert "password of 'alpha' changed since" in caplog.text
    (row,) = inst.query("SELECT encryption_key_id FROM repositories")
    assert row[0] == new_key
    text, doc = _status(inst, caplog, capsys)
    assert changed not in text
    assert doc == []


def test_status_reads_no_retired_mirror(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Pre-tag D4-2: a retired repository is backed up no more, so `status`
    says nothing of its password and does not look at its mirror (an old
    NAS mount that may no longer answer): not itself, and not from the
    forked child in which the bounded probe of a mirror stats."""
    inst = _install(tmp_path / "x", split=False)
    _stage_and_burn(inst)
    _change_password(inst, "scratch-password-alpha-changed")
    _text, doc = _status(inst, caplog, capsys)
    assert doc == [{"repository": "alpha", "split_on": None}]

    assert inst.lcsas("repo", "retire", "alpha") == 0
    mirror = inst.mirror("alpha")
    with looks_under(mirror, tmp_path / "looked") as looked:
        text, doc = _status(inst, caplog, capsys)
        assert looked() == []
        # The control: when the bounded probe does look at the mirror,
        # from its child, that is seen.
        assert is_dir_bounded(mirror / "keys") is True
        assert str(mirror / "keys") in looked()
    assert "password of 'alpha' changed" not in text
    assert doc == []


def test_status_does_not_hang_on_a_mirror_that_does_not_answer(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-tag D4-2 (#427): a stale NFS/CIFS mount blocks a stat() for the
    mount's timeout.  Here every stat() under the mirror blocks for 20 s;
    `status` (text, then --json) still finishes in seconds and says
    nothing of that mirror."""
    import lcsas.cli.commands.status as status_mod

    inst = _install(tmp_path / "x", split=False)
    _stage_and_burn(inst)
    _change_password(inst, "scratch-password-alpha-changed")
    mirror = str(inst.mirror("alpha"))
    real_stat = os.stat

    def hung_stat(path: Any, *a: Any, **k: Any) -> os.stat_result:
        if os.fspath(path).startswith(mirror):
            time.sleep(20)
        return real_stat(path, *a, **k)

    monkeypatch.setattr(os, "stat", hung_stat)
    monkeypatch.setattr(status_mod, "MIRROR_PROBE_TIMEOUT_S", 1.0,
                        raising=False)
    start = time.monotonic()
    _text, doc = _status(inst, caplog, capsys)
    took = time.monotonic() - start
    monkeypatch.undo()
    assert took < 15, f"status waited {took:.0f} s on the mirror"
    assert doc == []
