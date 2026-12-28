"""#1318 item 12: ``docker/lcsas-stage-all`` stages the collections in
the order the owner set once.

Labels are numbered in stage order and an heir starts with the highest
number, so the collection whose location takes everything is staged
last.  Typed by hand each month the order goes wrong once; the script
takes it from ``LCSAS_STAGE_ORDER``, goes on past a collection with
nothing new, and stops before the later collections when a stage fails.

``lcsas`` is a stub that records its arguments.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "docker" / "lcsas-stage-all"

_NONE = "No packs need staging"
_STUB = f"""#!/bin/sh
echo "$@" >> "$STUB_LOG"
none() {{ echo "{_NONE}$1"; exit 1; }}
nothing() {{ echo "{_NONE}$1"; exit 0; }}
case "$3" in
  empty) nothing "." ;;
  other) none " for a reason this script does not know." ;;
  waits) none " for X now, but X is not up to date: 2 pack(s)" ;;
  unburned) none ": every unarchived pack is on a volume waiting to be burned (V)." ;;
  killed) none ": every unarchived pack is on a volume of a burn session whose "\
"stage did not finish (V)." ;;
  retired) nothing " for X: the only packs it lacks are those of retired repository 'old'." ;;
  bad) echo "Refusing to stage: the mirror cannot be read" >&2; exit 3 ;;
  tail) echo "Nothing staged: the only volume would hold 12% of a disc. Its packs wait."; exit 0 ;;
  last) echo "Session: S-last"; echo "Not staging the last volume: it would hold 12%."; exit 0 ;;
  round) echo "Staging 2 of the 5 planned volumes (--max-volumes 2)."; exit 0 ;;
  *) echo "Session: S-$3"; exit 0 ;;
esac
"""


def _run(tmp_path: Path, order: str | None, *args: str,
         ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """The script's result and the ``lcsas`` commands it ran."""
    bin_dir, log = tmp_path / "bin", tmp_path / "lcsas.log"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "lcsas").write_text(_STUB)
    (bin_dir / "lcsas").chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
           "STUB_LOG": str(log)}
    env.pop("LCSAS_CMD", None)
    env.pop("LCSAS_STAGE_ORDER", None)
    if order is not None:
        env["LCSAS_STAGE_ORDER"] = order
    result = subprocess.run(
        ["bash", str(SCRIPT), *args],
        env=env, capture_output=True, text=True, timeout=60, check=False)
    return result, log.read_text().splitlines() if log.exists() else []


def test_the_collections_are_staged_in_the_order_set(tmp_path: Path) -> None:
    result, ran = _run(tmp_path, "offsite  bank home")
    assert result.returncode == 0, result.stderr
    assert ran == ["stage --collection offsite", "stage --collection bank",
                   "stage --collection home"]
    assert result.stdout.rstrip().endswith(
        "lcsas-stage-all, in the order of LCSAS_STAGE_ORDER:\n"
        "  offsite: done\n  bank: done\n  home: done")


def test_the_arguments_go_to_every_stage(tmp_path: Path) -> None:
    result, ran = _run(tmp_path, "offsite home", "--dry-run", "--partial")
    assert result.returncode == 0, result.stderr
    assert ran == ["stage --collection offsite --dry-run --partial",
                   "stage --collection home --dry-run --partial"]


@pytest.mark.parametrize("nothing", ["empty", "retired"])
def test_a_collection_with_nothing_new_does_not_stop_the_others(
    tmp_path: Path, nothing: str,
) -> None:
    """'lcsas stage' says "No packs need staging" and exits 0 (#1221):
    every month for a collection whose location is up to date."""
    result, ran = _run(tmp_path, f"{nothing} home")
    assert result.returncode == 0, result.stderr
    assert ran == [f"stage --collection {nothing}", "stage --collection home"]
    assert "No packs need staging" in result.stdout
    assert result.stdout.rstrip().endswith(
        f"  {nothing}: nothing to stage\n  home: done")
    assert "NOT up to date" not in result.stdout


_WAIT = ("NOT up to date, nothing staged: volumes staged earlier wait for "
         "their discs (see its messages above)")
_KILLED = ("NOT up to date, nothing staged: a stage that did not finish "
           "holds its packs (see its messages above)")
_CLOSING = ("Not every location is up to date: see the lines marked NOT up "
            "to date, and what those stages say above.")


@pytest.mark.parametrize("nothing,said", [
    ("waits", _WAIT), ("unburned", _WAIT), ("killed", _KILLED),
    ("other", "NOT up to date, nothing staged (see its messages above)")])
def test_a_location_that_is_not_up_to_date_is_not_called_nothing_to_stage(
    tmp_path: Path, nothing: str, said: str,
) -> None:
    """Review V7c: the stage staged nothing because volumes staged
    earlier wait for their discs (or a killed stage holds the packs).
    The run goes on, but the summary does not say "nothing to stage" as
    for a location that has everything."""
    result, ran = _run(tmp_path, f"{nothing} home")
    assert result.returncode == 0, result.stderr
    assert ran == [f"stage --collection {nothing}", "stage --collection home"]
    assert result.stdout.rstrip().endswith(
        f"  {nothing}: {said}\n  home: done\n{_CLOSING}")
    assert "nothing to stage" not in result.stdout


@pytest.mark.parametrize("left,said", [
    ("tail", "NOT up to date, nothing staged: its only volume is below the "
             "minimum fill (to stage it now: lcsas stage --collection tail "
             "--partial)"),
    ("last", "NOT up to date: its last volume was left out, below the "
             "minimum fill (to stage it now: lcsas stage --collection last "
             "--partial)"),
    ("round", "NOT up to date: more volumes wait for the next round (burn "
              "these discs, then stage it again)"),
])
def test_a_stage_that_left_packs_out_is_not_called_done(
    tmp_path: Path, left: str, said: str,
) -> None:
    """The stage exits 0 and says it left its last volume out (the
    minimum fill) or staged only the first volumes of a round: the
    location's discs do not restore the newest backup, and the summary
    said "done"."""
    result, ran = _run(tmp_path, f"{left} home")
    assert result.returncode == 0, result.stderr
    assert ran == [f"stage --collection {left}", "stage --collection home"]
    assert result.stdout.rstrip().endswith(
        f"  {left}: {said}\n  home: done\n{_CLOSING}")
    assert f"  {left}: done" not in result.stdout


def test_with_every_stage_done_no_closing_line(tmp_path: Path) -> None:
    result, _ran = _run(tmp_path, "offsite home")
    assert "NOT up to date" not in result.stdout
    assert "Not every location" not in result.stdout


def test_a_stage_that_fails_stops_the_ones_after_it(tmp_path: Path) -> None:
    """Staged all the same, 'home' would get its numbers ahead of the
    collection that failed, which is then staged after it: last."""
    result, ran = _run(tmp_path, "offsite bad bank home")
    assert result.returncode == 3
    assert ran == ["stage --collection offsite", "stage --collection bad"]
    assert "Refusing to stage: the mirror cannot be read" in result.stdout
    assert "the stage of 'bad' failed (exit code 3)." in result.stderr
    assert "not staged after it: bank home." in result.stderr


def test_no_order_set_stages_nothing(tmp_path: Path) -> None:
    result, ran = _run(tmp_path, None)
    assert result.returncode == 2 and ran == []
    assert "LCSAS_STAGE_ORDER is not set." in result.stderr
    assert "takes everything LAST" in result.stderr


@pytest.mark.parametrize("arg", [
    "--collection", "--collection=home", "--for-location", "--repo",
    "--media=BD25", "--media-type", "--media-type=BD25", "--clean", "--session",
])
def test_an_argument_for_one_stage_is_refused(tmp_path: Path, arg: str) -> None:
    result, ran = _run(tmp_path, "offsite home", arg)
    assert result.returncode == 2 and ran == []
    assert f"{arg.split('=')[0]} is not for every collection" in result.stderr


def test_help_prints_the_header(tmp_path: Path) -> None:
    result, ran = _run(tmp_path, None, "--help")
    assert result.returncode == 0 and ran == []
    assert result.stdout.startswith("lcsas-stage-all")
    assert "LCSAS_STAGE_ORDER" in result.stdout
    assert "is NOT up to date" in result.stdout
    assert result.stdout.rstrip().endswith("the stage that failed.")


def test_every_nothing_to_stage_message_has_the_words_the_script_looks_for(
) -> None:
    """The script tells packs that wait on volumes staged earlier (go on)
    from a failure (stop) by these words: the exit code is 1 for both."""
    source = (REPO / "src" / "lcsas" / "burn" / "orchestrator.py").read_text()
    firsts = re.findall(
        r'raise NothingToStageError\(\s*f?"([^"]*)"', source)
    assert len(firsts) >= 5, firsts
    for first in firsts:
        assert first.startswith("No packs need staging"), first
    script = SCRIPT.read_text()
    assert 'grep -q "No packs need staging"' in script
    # The words that tell a location that is not up to date from one
    # that has everything are in the messages and in the script.
    messages = " ".join(re.findall(r'"([^"\n]*)"', source))
    for words in ("is not up to date", "waiting to be burned",
                  "whose stage did not finish"):
        assert words in " ".join(messages.split()), words
        assert f'*"{words}"*' in script, words
    # And of a stage that exits 0 with packs left out.
    for words in ("Nothing staged: the only volume would hold",
                  "Not staging the last volume",
                  "planned volumes (--max-volumes"):
        assert words in " ".join(messages.split()), words
        assert f'grep -q "{words}"' in script, words


def test_the_guides_install_and_name_it() -> None:
    install = (REPO / "docs" / "guides" / "docker-install.md").read_text()
    assert "install -m 0755 ./lcsas ./rustic-c ./lcsas-stage-all ~/bin/" in install
    assert "| `LCSAS_STAGE_ORDER` |" in install
    routine = (REPO / "docs" / "guides" / "two-media-routine.md").read_text()
    assert 'export LCSAS_STAGE_ORDER="offsite home"' in routine
    assert "lcsas-stage-all --dry-run\nlcsas-stage-all\n" in routine
