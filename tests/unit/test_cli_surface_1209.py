"""The command line has no undeclared aliases and no flag that lies.

#1209: argparse took any unique prefix of a flag, so every flag had
undeclared aliases: ``verify --media BD25`` recorded the media batch
"BD25", ``disc deprecate ... --y`` deprecated without asking, and
``scan --yes`` was ``--yes-prune``.  ``allow_abbrev`` is now off on
every parser (ADR 0005: a name has no alias).

#1210: ``burn --media``, ``burn --repo`` and ``restore from-disc
--skip-verify`` were accepted and did nothing.  #1208: ``stage --clean
--force`` aborted a session without the question ``session abort``
asks (#1096).  Those flags are gone: each fails with exit 2 (usage) and
one line saying what to do instead, scoped to its command, since
``--repo`` and ``--skip-verify`` are real flags elsewhere.

#1222: ``--force`` meant five things and said none of them.  It has a
name for each now (tests/unit/test_renamed_names.py has the refusals).
"""

from __future__ import annotations

import argparse

import pytest

from lcsas.cli.main import main
from lcsas.cli.parser import build_parser, renamed_message


def _parsers(
    parser: argparse.ArgumentParser, path: tuple[str, ...] = (),
) -> list[tuple[tuple[str, ...], argparse.ArgumentParser]]:
    found = [(path, parser)]
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                found.extend(_parsers(sub, (*path, name)))
    return found


def test_no_parser_takes_an_abbreviated_flag() -> None:
    parsers = _parsers(build_parser())
    assert len(parsers) > 40
    assert [" ".join(path) for path, p in parsers if p.allow_abbrev] == []


@pytest.mark.parametrize(
    "argv",
    [
        # From the issue.
        ["disc", "deprecate", "V1", "Home", "--y"],
        ["--cat", "c.db", "status"],
        ["verify", "V1", "--mark-verified", "--media", "BD25"],
        ["status", "--media", "LOT-A"],
        ["consolidate", "--media", "BD25"],
        ["catalog", "reconcile", "--f"],
        ["stage", "--cl"],
        # Found by listing every flag that is a prefix of another.
        ["scan", "--yes"],  # was --yes-prune
        ["burn", "--all"],  # was --allow-other-location
        ["burn", "--media", "BD25"],  # was --media-batch, once removed
    ],
)
def test_an_abbreviated_flag_exits_2(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(argv)
    assert exc.value.code == 2


def test_the_full_names_still_parse() -> None:
    p = build_parser()
    assert p.parse_args(["disc", "deprecate", "V1", "Home", "--yes"]).yes
    assert str(p.parse_args(["--catalog", "c.db", "status"]).db) == "c.db"
    a = p.parse_args(["verify", "V1", "--mark-verified",
                      "--media-batch", "LOT-A"])
    assert a.media_batch == "LOT-A"
    assert p.parse_args(["scan", "--yes-prune"]).yes_prune
    assert p.parse_args(["stage", "--media-type", "BD25"]).media == "BD25"
    # A value glued with '=' is not an abbreviation.
    assert p.parse_args(["stage", "--media-type=BD25"]).media == "BD25"


_BURN_MEDIA = ("lcsas: lcsas burn --media was removed: a burn session keeps "
               "the media type it was staged with; choose it with lcsas "
               "stage --media-type, or with the media_type or media_types of "
               "lcsas stage --collection")
_BURN_REPO = ("lcsas: lcsas burn --repo was removed: a burn session burns "
              "every volume it was staged with; choose the repositories "
              "with lcsas stage --repo")
_SKIP_VERIFY = ("lcsas: lcsas restore from-disc --skip-verify was removed: "
                "the Python reader checks every blob it reads; there is no "
                "check to skip")
_STAGE_FORCE = ("lcsas: lcsas stage --force was removed: to abort a session "
                "(delete its volumes not yet burned), use lcsas session "
                "abort ID (lcsas session list shows the IDs); add --dry-run "
                "to see what it would do first")

_NO_ZSTD = ("lcsas: lcsas meta build --allow-no-zstd was removed: the META "
            "disc no longer carries the zstandard package, so nothing about "
            "it can be missing; leave the option out")


@pytest.mark.parametrize(
    ("argv", "line"),
    [
        (["burn", "--media", "BD25"], _BURN_MEDIA),
        (["burn", "--media=BD25", "--dry-run"], _BURN_MEDIA),
        (["--catalog", "c.db", "burn", "--session", "S", "--media", "BD25"],
         _BURN_MEDIA),
        (["burn", "--repo", "family"], _BURN_REPO),
        (["--config", "x.toml", "burn", "--repo", "a", "b", "--dry-run"],
         _BURN_REPO),
        (["restore", "from-disc", "/disc", "/out", "--password-file", "p",
          "--skip-verify"], _SKIP_VERIFY),
        (["stage", "--clean", "--force"], _STAGE_FORCE),
        (["stage", "--clean", "--session", "S", "--force"], _STAGE_FORCE),
        (["stage", "--force"], _STAGE_FORCE),
        (["meta", "build", "--output", "/x", "--allow-no-zstd"], _NO_ZSTD),
    ],
)
def test_a_removed_flag_exits_2_saying_what_to_do(
    argv: list[str], line: str, capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(argv) == 2
    assert capsys.readouterr().err.strip() == line


@pytest.mark.parametrize(
    "argv",
    [
        # The same flag names, on the commands that have them.
        ["stage", "--media-type", "BD25", "--repo", "family"],
        ["staging", "clean", "--yes"],
        ["catalog", "backup", "out.db", "--overwrite"],
        ["repo", "add", "family", "/m", "--allow-no-repository"],
        ["repo", "remove", "family", "--with-packs", "--yes"],
        ["restore", "exec", "snap", "/out", "--repo", "r",
         "--password-file", "p", "--skip-verify"],
        ["burn-iso", "x.iso", "--location", "Home"],
        ["burn", "--session", "S", "--media-batch", "LOT-A"],
        # A value, not the command.
        ["--catalog", "burn", "status"],
    ],
)
def test_the_scoped_refusals_leave_other_commands_alone(
    argv: list[str],
) -> None:
    assert renamed_message(argv) is None
