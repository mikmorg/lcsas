"""#1333: the helpers of the packages lcsas-burner and lcsas, against a
stand-in server.

``lcsas-fetch``, ``lcsas-burn`` and ``lcsas-send-receipts`` run on the
computer with the disc writer, ``lcsas-receipts`` on the server.  Here the
server is a folder: ``ssh`` is a stub that drops the server's name and runs
the command locally, and the real rsync goes through it.  ``lcsas`` is a
stub too, which first parses its arguments with LCSAS's own parser, so a
renamed flag fails these tests.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PACKAGING = REPO / "packaging"
BURNER = PACKAGING / "lcsas-burner"
RECEIPTS = PACKAGING / "lcsas" / "lcsas-receipts"
COMMANDS = [BURNER / "lcsas-fetch", BURNER / "lcsas-burn",
            BURNER / "lcsas-send-receipts", RECEIPTS]

needs_rsync = pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync not installed")

_SSH = """#!/bin/sh
# ssh [-l USER] SERVER COMMAND...: run COMMAND here.
[ ! -e "$STAND_IN/down" ] || { echo "ssh: no route to host" >&2; exit 255; }
while [ "$1" != stand-in ]; do shift; done
shift
echo "$*" >> "$STAND_IN/ssh.log"
exec sh -c "$*"
"""

_LCSAS = f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
sys.path.insert(0, {str(REPO / "src")!r})
from lcsas.cli.parser import build_parser
args = build_parser().parse_args(sys.argv[1:])
base = Path(os.environ["STAND_IN"])
with open(base / "lcsas.log", "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
if args.command == "burn-iso":
    label = args.iso_path.stem
    good = not (base / "bad-disc").exists()
    out = Path(args.emit_receipt) / f"{{label}}_shelf.json"
    out.write_text(json.dumps({{"volume_label": label, "verify_passed": good}}))
    sys.exit(0 if good else 1)
sys.exit(1 if (base / "refuse").exists() else 0)
"""


class StandIn:
    """The two computers, each a folder."""

    def __init__(self, base: Path) -> None:
        self.base = base
        # A space in the name: it must reach the server as one word.
        self.staging = base / "server" / "staging area"
        self.incoming = base / "server" / "incoming"
        self.burn = base / "burn"
        self.conf = base / "burner.conf"
        bin_dir = base / "bin"
        for folder in (self.staging, self.incoming, bin_dir, base / "home"):
            folder.mkdir(parents=True)
        for name, text in (("ssh", _SSH), ("lcsas", _LCSAS)):
            (bin_dir / name).write_text(text)
            (bin_dir / name).chmod(0o755)
        for command in COMMANDS:  # as the packages do: links in one folder
            (bin_dir / command.name).symlink_to(command)
        self.conf.write_text(
            f'SERVER=stand-in\nSERVER_STAGING="{self.staging}"\n'
            f'SERVER_RECEIPTS="{self.incoming}"\nBURN_DIR="{self.burn}"\n')
        keep = {k: v for k, v in os.environ.items()
                if not k.startswith(("LCSAS_", "RSYNC_"))}
        self.env = {**keep, "PATH": f"{bin_dir}:{os.environ['PATH']}",
                    "HOME": str(base / "home"), "STAND_IN": str(base),
                    "LCSAS_BURNER_CONF": str(self.conf)}

    def stage(self, session: str, label: str, finished: bool = True) -> None:
        folder = self.staging / session
        folder.mkdir(exist_ok=True)
        (folder / f"{label}.iso").write_bytes(b"image of " + label.encode())
        if finished:
            (folder / f"{label}.iso.staged").write_text(
                json.dumps({"media_type": "BD25", "location": "Home_Shelf"}))

    def run(self, command: str, *args: str, typed: str = "",
            ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(self.base / "bin" / command), *args], env=self.env, input=typed,
            capture_output=True, text=True, timeout=60, check=False)

    def ran(self) -> list[list[str]]:
        """The lcsas commands that ran, on either computer."""
        log = self.base / "lcsas.log"
        return [json.loads(ln) for ln in log.read_text().splitlines()] if log.exists() else []

    def here(self) -> set[str]:
        return {str(p.relative_to(self.burn)) for p in self.burn.rglob("*") if p.is_file()}


@pytest.fixture
def pair(tmp_path: Path) -> StandIn:
    return StandIn(tmp_path)


# --------------------------------------------------------------------- #
# Help and settings
# --------------------------------------------------------------------- #


@pytest.mark.parametrize("command", [c.name for c in COMMANDS])
def test_help_needs_no_settings_file(pair: StandIn, command: str) -> None:
    pair.conf.unlink()
    result = pair.run(command, "--help")
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith(command)
    # The comment block only, not the script below it.
    assert "shellcheck" not in result.stdout and "case " not in result.stdout


@pytest.mark.parametrize("command", ["lcsas-fetch", "lcsas-burn", "lcsas-send-receipts"])
def test_no_settings_file_is_named(pair: StandIn, command: str) -> None:
    pair.conf.unlink()
    result = pair.run(command)
    assert result.returncode == 2
    assert str(pair.conf) in result.stderr


def test_the_example_is_refused_until_it_is_filled_in(pair: StandIn) -> None:
    example = (BURNER / "lcsas-burner.conf").read_text()
    for setting in ("SERVER", "SERVER_STAGING", "SERVER_RECEIPTS"):
        pair.conf.write_text(example)
        result = pair.run("lcsas-fetch")
        assert result.returncode == 2
        assert f"{setting} is not set in {pair.conf}" in result.stderr
        example = example.replace(f'{setting}="EDIT ME"', f"{setting}=x")
    assert "EDIT ME\"" not in example
    assert not (pair.base / "ssh.log").exists()


def test_the_helpers_hold_no_site_path_and_no_password() -> None:
    """No path of anybody's own computer, and nothing that reads a secret."""
    for path in [*COMMANDS, BURNER / "lcsas-burner-lib.sh", BURNER / "lcsas-burner.conf"]:
        text = path.read_text()
        for folder in ("/home/", "/srv/", "/mnt/", "/media/", "/scratch/"):
            assert folder not in text, f"{path.name}: {folder}"
        for line in text.splitlines():
            if "password" in line.lower():
                assert line.startswith("#"), f"{path.name}: {line}"


# --------------------------------------------------------------------- #
# Fetch
# --------------------------------------------------------------------- #


@needs_rsync
def test_fetch_copies_finished_iso_images_and_nothing_else(pair: StandIn) -> None:
    pair.stage("S1", "A_0001")
    pair.stage("S2", "A_0002", finished=False)
    (pair.staging / "S1" / "password.txt").write_text("not for the other computer")

    listed = pair.run("lcsas-fetch")
    assert listed.returncode == 0, listed.stderr
    assert "A_0001" in listed.stdout and "on the server" in listed.stdout
    assert pair.here() == set()

    result = pair.run("lcsas-fetch", "all")
    assert result.returncode == 1  # one was not copied
    assert "no A_0002.iso.staged" in result.stderr
    assert pair.here() == {"S1/A_0001.iso", "S1/A_0001.iso.staged"}
    assert "here, not burned" in pair.run("lcsas-fetch").stdout


@needs_rsync
def test_fetch_names_a_label_the_server_does_not_have(pair: StandIn) -> None:
    pair.stage("S1", "A_0001")
    result = pair.run("lcsas-fetch", "A_0009")
    assert result.returncode == 1
    assert "no ISO image named 'A_0009'" in result.stderr
    assert pair.here() == set()


def test_fetch_says_that_the_server_was_not_reached(pair: StandIn) -> None:
    (pair.base / "down").touch()
    result = pair.run("lcsas-fetch")
    assert result.returncode == 1
    assert "could not list" in result.stderr


# --------------------------------------------------------------------- #
# Burn, send, record, clean
# --------------------------------------------------------------------- #


@needs_rsync
def test_burn_records_the_discs_on_the_server(pair: StandIn) -> None:
    pair.stage("S1", "A_0001")
    pair.stage("S1", "A_0002")
    assert pair.run("lcsas-fetch", "all").returncode == 0

    result = pair.run("lcsas-burn", "--media-batch", "Lot 7", typed="\n\n")
    assert result.returncode == 0, result.stderr
    burns = [cmd for cmd in pair.ran() if cmd[0] == "burn-iso"]
    assert [Path(cmd[1]).name for cmd in burns] == ["A_0001.iso", "A_0002.iso"]
    assert all("--verify-only" not in cmd for cmd in burns)
    (imported,) = [cmd for cmd in pair.ran() if cmd[0] == "catalog"]
    assert imported[:4] == ["catalog", "import-receipts", "--media-batch", "Lot 7"]
    assert imported[4] == "--"
    names = {"A_0001_shelf.json", "A_0002_shelf.json"}
    assert {Path(p).name for p in imported[5:]} == names
    # The receipts, and nothing else, went to the server; they stay here too.
    sent = {str(p.relative_to(pair.incoming)) for p in pair.incoming.rglob("*") if p.is_file()}
    assert sent == {f"imported/{n}" for n in names}
    assert {n for n in pair.here() if n.startswith("receipts")} == {
        f"receipts-kept/{n}" for n in names}

    assert "no ISO image here waits" in pair.run("lcsas-burn").stdout
    cleaned = pair.run("lcsas-fetch", "clean", typed="y\nn\n")
    assert "1 ISO image(s) deleted" in cleaned.stdout, cleaned.stderr
    assert "S1/A_0001.iso" not in pair.here() and "S1/A_0002.iso" in pair.here()


@needs_rsync
def test_receipts_wait_while_the_server_is_away(pair: StandIn) -> None:
    pair.stage("S1", "A_0001")
    assert pair.run("lcsas-fetch", "all").returncode == 0
    (pair.base / "down").touch()
    result = pair.run("lcsas-burn", typed="\n")
    assert result.returncode == 3, result.stderr
    assert "receipts/A_0001_shelf.json" in pair.here()
    # Not recorded on the server: its ISO image must not be offered for deletion.
    (pair.base / "down").unlink()
    (pair.base / "refuse").touch()
    assert "0 ISO image(s) deleted" in pair.run("lcsas-fetch", "clean", typed="y\n").stdout
    refused = pair.run("lcsas-send-receipts")
    assert refused.returncode == 1
    assert "receipts/A_0001_shelf.json" in pair.here()
    (pair.base / "refuse").unlink()
    assert pair.run("lcsas-send-receipts").returncode == 0
    assert "receipts-kept/A_0001_shelf.json" in pair.here()


@needs_rsync
def test_a_failed_disc_stops_the_run_and_is_burned_again(pair: StandIn) -> None:
    pair.stage("S1", "A_0001")
    pair.stage("S1", "A_0002")
    assert pair.run("lcsas-fetch", "all").returncode == 0
    (pair.base / "bad-disc").touch()
    result = pair.run("lcsas-burn", typed="\n\n")
    assert result.returncode == 1
    assert "A_0001 did NOT end with a good disc" in result.stdout
    assert [Path(c[1]).name for c in pair.ran() if c[0] == "burn-iso"] == ["A_0001.iso"]
    (pair.base / "bad-disc").unlink()
    assert pair.run("lcsas-burn", "A_0001", typed="\n").returncode == 0


@needs_rsync
def test_check_burns_nothing(pair: StandIn) -> None:
    pair.stage("S1", "A_0001")
    assert pair.run("lcsas-fetch", "all").returncode == 0
    result = pair.run("lcsas-burn", "--check", "A_0001")
    assert result.returncode == 0, result.stderr
    (check,) = [cmd for cmd in pair.ran() if cmd[0] == "burn-iso"]
    assert "--verify-only" in check


@needs_rsync
def test_nothing_is_burned_when_nobody_answers(pair: StandIn) -> None:
    pair.stage("S1", "A_0001")
    assert pair.run("lcsas-fetch", "all").returncode == 0
    result = pair.run("lcsas-burn")
    assert result.returncode == 0, result.stderr
    assert "no disc was burned" in result.stdout
    assert pair.ran() == []


def test_an_unknown_option_burns_nothing(pair: StandIn) -> None:
    assert pair.run("lcsas-burn", "--chekc", "A_0001").returncode == 2
    assert pair.run("lcsas-burn", "A_0001", "--chekc").returncode == 2
    assert pair.run("lcsas-burn", "--media-batch", "--check", "A_0001").returncode == 2
    assert pair.run("lcsas-fetch", "--all").returncode == 2
    assert pair.run("lcsas-fetch", "all", "--dry-run").returncode == 2
    assert pair.run("lcsas-fetch", "clean", "A_0001").returncode == 2
    assert pair.ran() == []


@needs_rsync
def test_a_label_typed_as_the_batch_name_burns_nothing(pair: StandIn) -> None:
    pair.stage("S1", "A_0001")
    pair.stage("S1", "A_0002")
    assert pair.run("lcsas-fetch", "all").returncode == 0
    result = pair.run("lcsas-burn", "--media-batch", "A_0001", typed="\n\n")
    assert result.returncode == 2
    assert "needs a NAME" in result.stderr
    assert pair.ran() == []


@needs_rsync
def test_a_burned_label_is_copied_again_when_it_is_named(pair: StandIn) -> None:
    """One more disc, after ``clean`` deleted the first copy."""
    pair.stage("S1", "A_0001")
    assert pair.run("lcsas-fetch", "all").returncode == 0
    assert pair.run("lcsas-burn", typed="\n").returncode == 0
    here = pair.run("lcsas-fetch", "A_0001")
    assert here.returncode == 0 and "it is here already" in here.stdout
    assert "1 ISO image(s) deleted" in pair.run("lcsas-fetch", "clean", typed="y\n").stdout

    assert pair.run("lcsas-fetch", "all").returncode == 0
    assert "S1/A_0001.iso" not in pair.here()
    again = pair.run("lcsas-fetch", "A_0001")
    assert again.returncode == 0, again.stderr
    assert "already has a good disc" in again.stdout
    assert {"S1/A_0001.iso", "S1/A_0001.iso.staged"} <= pair.here()
    assert pair.run("lcsas-burn", "A_0001", typed="\n").returncode == 0
    assert len([cmd for cmd in pair.ran() if cmd[0] == "burn-iso"]) == 2


# --------------------------------------------------------------------- #
# The options of the two commands that record receipts
# --------------------------------------------------------------------- #


def _two_receipts(folder: Path) -> set[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    paths = {folder / "A_0001_shelf.json", folder / "A_0002_shelf.json"}
    for path in paths:
        path.write_text("{}")
    return paths


@pytest.mark.parametrize("options", [
    ("--media-batch",), ("--media-batch", ""), ("--media-batch", "--allow-unhashed"),
    ("stray",),
])
def test_a_forgotten_batch_name_swallows_no_receipt(
    pair: StandIn, options: tuple[str, ...],
) -> None:
    """The first receipt was taken as the NAME, and filed as recorded."""
    on_server = _two_receipts(pair.incoming)
    result = pair.run("lcsas-receipts", "--from", str(pair.incoming), *options)
    assert result.returncode == 2, result.stdout
    assert all(p.is_file() for p in on_server)

    for path in on_server:
        path.unlink()
    here = _two_receipts(pair.burn / "receipts")
    result = pair.run("lcsas-send-receipts", *options)
    assert result.returncode == 2, result.stdout
    assert all(p.is_file() for p in here)
    assert list(pair.incoming.iterdir()) == []
    assert not (pair.base / "ssh.log").exists()
    assert pair.ran() == []


def test_an_option_lcsas_refuses_leaves_the_receipts_waiting(pair: StandIn) -> None:
    """lcsas-receipts passes it on; the import refuses it."""
    waiting = _two_receipts(pair.incoming)
    result = pair.run("lcsas-receipts", "--from", str(pair.incoming), "--media-b")
    assert result.returncode == 1
    assert all(p.is_file() for p in waiting)
    assert pair.ran() == []


@pytest.mark.parametrize("option", ["--from", "--media-bacth", "--help-me"])
def test_send_receipts_refuses_an_unknown_option(pair: StandIn, option: str) -> None:
    here = _two_receipts(pair.burn / "receipts")
    result = pair.run("lcsas-send-receipts", option)
    assert result.returncode == 2
    assert f"unknown option '{option}'" in result.stderr
    assert all(p.is_file() for p in here)
    assert not (pair.base / "ssh.log").exists()


@needs_rsync
def test_an_allow_option_keeps_the_batch_name_of_the_burn(pair: StandIn) -> None:
    _two_receipts(pair.burn / "receipts")
    (pair.burn / "receipts" / "media-batch.txt").write_text("Lot 7\n")
    result = pair.run("lcsas-send-receipts", "--allow-unhashed")
    assert result.returncode == 0, result.stderr
    (imported,) = pair.ran()
    assert imported[2:6] == ["--allow-unhashed", "--media-batch", "Lot 7", "--"]
    assert len(imported) == 8


# --------------------------------------------------------------------- #
# lcsas-receipts, on the server
# --------------------------------------------------------------------- #


def test_lcsas_receipts_asks_for_its_folder(pair: StandIn) -> None:
    result = pair.run("lcsas-receipts")
    assert result.returncode == 2
    assert "--from FOLDER" in result.stderr
    assert pair.run("lcsas-receipts", "--from", str(pair.base / "none")).returncode == 1


def test_lcsas_receipts_keeps_refused_receipts_in_place(pair: StandIn) -> None:
    waiting = pair.incoming / "A_0001_shelf.json"
    waiting.write_text("{}")
    (pair.base / "refuse").touch()
    assert pair.run("lcsas-receipts", "--from", str(pair.incoming)).returncode == 1
    assert waiting.is_file()
    (pair.base / "refuse").unlink()
    assert pair.run("lcsas-receipts", "--from", str(pair.incoming)).returncode == 0
    assert not waiting.exists()
    assert (pair.incoming / "imported" / waiting.name).is_file()
