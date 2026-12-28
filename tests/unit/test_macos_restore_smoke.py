"""The parsing half of tests/e2e/macos_restore_smoke.py, against real prompt text.

macos-e2e.yml only runs on a PR that touches restore.sh, the meta builder or the
harness itself, and then on a macOS runner.  If the swap prompt printed by
recovery/src/lcsas-restore/disc_locator.c changed wording, the harness would
find out there, late.  These pin the strings it keys on, using a prompt box
captured from a macos-14 run, and the manifest comparison that decides pass/fail.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "tests" / "e2e" / "macos_restore_smoke.py"

_spec = importlib.util.spec_from_file_location("macos_restore_smoke", SCRIPT)
assert _spec is not None and _spec.loader is not None
smoke = importlib.util.module_from_spec(_spec)
sys.modules["macos_restore_smoke"] = smoke
_spec.loader.exec_module(smoke)

LABELS = [f"LCSAS_TEST_TINY_2026_000{n}" for n in range(1, 5)]

# Captured from a macos-14 run (paths shortened), with the wording updated to
# the current disc_locator.c strings.  Hint-less first prompt, then one that
# names the disc.
BOX_NO_HINT = """\
+----------------------------------------------------------+
| A disc is required for the next file.                    |
| (catalog has the pack, but lists no disc for it)         |
|                                                          |
| Currently searching:                                     |
|   /Volumes/LCSAS_TEST_TINY_2026_0001                     |
|   /Volumes                                               |
|                                                          |
| Single-drive restore: if your machine has only ONE       |
| optical drive, eject the META disc first, then           |
| insert the disc named above into the SAME drive.         |
|                                                          |
| Insert the right disc and press ENTER to retry.          |
| Type 'q' then ENTER to stop for now.                     |
| (A disc that mounts by itself is found without ENTER.)   |
+----------------------------------------------------------+
> """

BOX_HINT = BOX_NO_HINT.replace(
    "| (catalog has the pack, but lists no disc for it)         |\n",
    "| It is on any disc labelled:                              |\n"
    "|   LCSAS_TEST_TINY_2026_0003                              |\n",
)


def test_prompt_text_checks_accept_the_real_box() -> None:
    assert smoke.check_prompt_text(smoke.last_box("noise\n" + BOX_NO_HINT)) is None
    # The check is not vacuous: a box without the retry line is refused.
    with pytest.raises(smoke.CheckError, match="press ENTER to retry"):
        smoke.check_prompt_text(BOX_NO_HINT.replace("press ENTER to retry", "press a key"))


def test_prompt_text_checks_reject_a_reworded_box() -> None:
    reworded = BOX_NO_HINT.replace("press ENTER to retry", "hit return")
    with pytest.raises(smoke.CheckError):
        smoke.check_prompt_text(reworded)


def test_last_box_starts_at_the_first_line_and_ends_at_the_prompt() -> None:
    text = "before\n" + BOX_NO_HINT + "\n(still not found -- try again)\n"
    box = smoke.last_box(text)
    assert box.startswith("| A disc is required for the next file.")
    assert box.endswith("+\n> ")  # the closing rule and the "> " tier 1 waits behind


def test_labels_named_reads_only_the_lives_on_section() -> None:
    # The "Currently searching" list names attached volumes; those must not
    # be mistaken for the disc the "It is on any disc labelled:" section names.
    assert smoke.labels_named(BOX_NO_HINT, LABELS) == []
    assert smoke.labels_named(BOX_HINT, LABELS) == [LABELS[2]]


def test_right_label_is_the_hint() -> None:
    free = LABELS[1:]
    assert smoke.right_label([LABELS[2]], free) == LABELS[2]
    # No hint: not known (#1008: the box names no pack).
    assert smoke.right_label([], free) is None
    # A disc that is already attached is never "the right one" again.
    assert smoke.right_label([LABELS[0]], free) is None


def test_still_missing_names_the_disc_put_in() -> None:
    one = ("(still not found -- the disc in the drive is "
           f"{LABELS[1]}; check the disc label and try again)\n> ")
    two = ("noise\n(still not found -- the discs in the drives are "
           f"{LABELS[0]}, {LABELS[1]}; check the disc labels and try again)\n")
    assert smoke.still_missing_names(one, LABELS[1])
    assert smoke.still_missing_names(two, LABELS[1])
    assert not smoke.still_missing_names(one, LABELS[2])
    assert not smoke.still_missing_names(
        "(still not found -- check the disc label and try again)\n", LABELS[1])


def test_at_prompt_needs_a_prompt_printed_after_the_offset() -> None:
    assert smoke.at_prompt(BOX_NO_HINT, 0)
    assert not smoke.at_prompt(BOX_NO_HINT, len(BOX_NO_HINT))  # an answered prompt
    again = BOX_NO_HINT + "\n(still not found -- check the disc label and try again)\n> "
    assert smoke.at_prompt(again, len(BOX_NO_HINT))  # the one-line re-prompt
    assert not smoke.at_prompt(BOX_NO_HINT + "\nprogress: 15/61 blobs", 0)  # not waiting


def test_continuing_marker_matches_what_tier1_prints() -> None:
    assert smoke.CONTINUING_RE.search("[lcsas-restore] found the disc; continuing.")
    assert not smoke.CONTINUING_RE.search("found c3e2247d2646d9f7...; continuing.")


def test_compare_tree_reports_missing_mismatched_and_extra(tmp_path: Path) -> None:
    (tmp_path / "a.bin").write_bytes(b"alpha")
    (tmp_path / "b.bin").write_bytes(b"changed")
    (tmp_path / "extra.bin").write_bytes(b"?")
    manifest = {
        "a.bin": smoke.sha256(tmp_path / "a.bin"),
        "b.bin": "0" * 64,
        "gone.bin": "1" * 64,
    }
    assert smoke.compare_tree(tmp_path, manifest) == [
        "HASH MISMATCH: b.bin",
        "MISSING: gone.bin",
        "EXTRA: extra.bin",
    ]
    (tmp_path / "extra.bin").unlink()
    manifest["b.bin"] = smoke.sha256(tmp_path / "b.bin")
    del manifest["gone.bin"]
    assert smoke.compare_tree(tmp_path, manifest) == []


# --- fallback (#1223, tests-ci-2) ---------------------------------------

MAC = "aarch64-apple-darwin"
COPY = "/private/var/folders/x/lcsas-macos-e2e.a/meta-copy"
SAID = {
    "2": f"[tier 2] using vendored rustic-static ({MAC})\n",
    "2b": f"[tier 2b] using stock restic ({COPY}/recovery/bin/{MAC}/restic)\n",
    "3": f"[tier 3] falling back to Python ({COPY}/recovery/bin/{MAC}/python/"
         f"bin/python3 + {COPY}/python_reader.py)\n",
}


def _meta_copy(root: Path) -> Path:
    for triple in (MAC, "x86_64-apple-darwin"):
        bindir = root / "recovery" / "bin" / triple
        (bindir / "python" / "bin").mkdir(parents=True)
        for name in ("lcsas-restore", "lcsas-shares", "rustic-static", "restic",
                     "python/bin/python3"):
            (bindir / name).write_bytes(b"x")
    return root


@pytest.mark.parametrize("tier, left", [
    ("2", ["lcsas-shares", "restic", "rustic-static"]),
    ("2b", ["lcsas-shares", "restic"]),
    ("3", ["lcsas-shares"]),
])
def test_remove_earlier_tiers_leaves_the_tier_and_those_after(
    tmp_path: Path, tier: str, left: list[str],
) -> None:
    meta = _meta_copy(tmp_path)
    smoke.remove_earlier_tiers(meta, tier)
    for bindir in (meta / "recovery" / "bin").iterdir():
        assert sorted(p.name for p in bindir.iterdir() if p.is_file()) == left
        assert (bindir / "python" / "bin" / "python3").is_file()
    # A META disc without them (no recovery cache) proves nothing.
    with pytest.raises(smoke.CheckError, match="has no lcsas-restore"):
        smoke.remove_earlier_tiers(meta, tier)


@pytest.mark.parametrize("tier", ["2", "2b", "3"])
def test_fallback_check_wants_that_tier_alone_from_the_disc(tier: str) -> None:
    smoke.check_fallback_said("noise\n" + SAID[tier], tier, MAC)
    others = [text for t, text in SAID.items() if t != tier]
    for bad in ("", *others, SAID[tier] + others[0], SAID[tier] + others[1],
                smoke.TIER1_MARK + "\n" + SAID[tier],
                SAID[tier] + "[tier 2] exited 1, falling through to tier 3\n"):
        with pytest.raises(smoke.CheckError):
            smoke.check_fallback_said(bad, tier, MAC)


@pytest.mark.parametrize("tier, line", [
    ("2", "[tier 2] using vendored rustic-static (x86_64-apple-darwin)\n"),
    ("2b", "[tier 2b] using stock restic (/opt/homebrew/bin/restic)\n"),
    ("3", "[tier 3] falling back to Python (/usr/bin/python3 + /m/python_reader.py)\n"),
])
def test_fallback_check_refuses_the_computers_own_program(tier: str, line: str) -> None:
    with pytest.raises(smoke.CheckError, match="META disc's program"):
        smoke.check_fallback_said(line, tier, MAC)


def test_fallback_marks_are_what_restore_sh_prints() -> None:
    text = (REPO_ROOT / "recovery" / "scripts" / "restore.sh").read_text(encoding="utf-8")
    for printed in ("'[tier 2] using vendored rustic-static (%s)\\n'",
                    "'[tier 2b] using stock %s (%s)\\n'",
                    "'[tier 3] falling back to Python (%s + %s)\\n'",
                    "'[tier %s] exited %d, falling through to tier %s\\n'"):
        assert printed in text, printed


def test_workflow_restores_by_each_fallback_tier() -> None:
    """A Mac heir's tiers 2, 2b and 3 were never started on a Mac, and the
    fixture's META disc did not even carry them."""
    text = (REPO_ROOT / ".github" / "workflows" / "macos-e2e.yml").read_text(
        encoding="utf-8")
    for tier in smoke.FALLBACK_MARKS:
        assert f'fallback "$PWD/fixture" --tier {tier}\n' in text, tier
    fetch = text.index("fetch_upstream.sh --manifest")
    assert fetch < text.index("macos_restore_smoke.py fixture")
    assert '"LCSAS_RECOVERY_CACHE=$RUNNER_TEMP/recovery-binaries" >> "$GITHUB_ENV"' in text
