"""#1221, #1222: an ordinary mistake gets a sentence, not "Unexpected
error", and is refused before anything is written."""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path

import pytest

import lcsas.exceptions as exc
from lcsas.burn.operator import ConsoleOperatorPrompt, NullOperatorPrompt
from lcsas.burn.orchestrator import BurnOrchestrator
from lcsas.cli.main import _worded_errors, main
from lcsas.config.settings import load_config, validate_config
from lcsas.db.connection import get_connection
from lcsas.db.locations import create_location, ensure_location
from lcsas.db.schema import create_all


def _config(tmp_path: Path, defaults: str = "", tail: str = "",
            catalog: str = "") -> Path:
    for name in ("mirror", "staging"):
        (tmp_path / name).mkdir(exist_ok=True)
    cfg = tmp_path / "lcsas.toml"
    cfg.write_text(f"""
[paths]
mirror_base = "{tmp_path / 'mirror'}"
staging = "{tmp_path / 'staging'}"
catalog = "{catalog or tmp_path / 'catalog.db'}"

[defaults]
{defaults}
{tail}
""")
    return cfg


def _refusal(capsys: pytest.CaptureFixture[str]) -> str:
    """What the command said on stderr, on one line."""
    return " ".join(capsys.readouterr().err.split())


# -- main(): what an error is called ------------------------------------------

@pytest.mark.parametrize(("error", "said"), [
    (sqlite3.OperationalError("disk I/O error"),
     "The catalog could not be read or written: disk I/O error."),
    (subprocess.CalledProcessError(5, ["/usr/bin/xorriso", "-as"]),
     "xorriso failed (exit code 5). Its messages are above."),
    (exc.ToolError("dvdisaster timed out."), "dvdisaster timed out."),
], ids=["catalog", "program", "tool"])
def test_an_expected_failure_is_worded(
        tmp_path, monkeypatch, capsys, error, said) -> None:
    def _fail(_args: object) -> int:
        raise error
    monkeypatch.setattr("lcsas.cli.main.dispatch", _fail)
    assert main(["--config", str(_config(tmp_path)), "status"]) == 1
    err = _refusal(capsys)
    assert said in err
    assert "Unexpected error" not in err


def test_every_refusal_class_is_worded() -> None:
    """A class of LCSAS that is raised to stop a command is an LcsasError
    or one of the few that main() lists.  The rest are caught where they
    are raised, or are a signal inside one module."""
    import importlib
    import pkgutil

    import lcsas

    internal = {"IntegrityError", "KeyFileCorruptError", "NameDecodeError",
                "NoKeyUnlockedError", "PackCorruptionError",
                "ReadBackError", "RestoreAbortedError", "SnapshotChoiceError",
                "SnapshotNotFoundError", "ZstdError"}
    left = set()
    for mod in pkgutil.walk_packages(lcsas.__path__, "lcsas."):
        if mod.name.endswith("__main__"):
            continue
        for name, cls in vars(importlib.import_module(mod.name)).items():
            if (isinstance(cls, type) and issubclass(cls, Exception)
                    and cls.__module__ == mod.name
                    and not name.startswith("_")
                    and not issubclass(cls, (exc.LcsasError,
                                             *_worded_errors()))):
                left.add(name)
    assert left <= internal, sorted(left - internal)


def test_a_folder_as_the_catalog(tmp_path, capsys) -> None:
    folder = tmp_path / "db"
    folder.mkdir()
    cfg = _config(tmp_path, catalog=str(folder))
    assert main(["--config", str(cfg), "status"]) == 1
    assert f"{folder} is a folder" in _refusal(capsys)
    assert main(["--config", str(cfg), "config", "check"]) == 1
    assert "[paths] catalog must name the catalog file" in _refusal(capsys)


def test_an_unreadable_catalog_is_not_a_missing_one(
        tmp_path, monkeypatch, capsys) -> None:
    from lcsas.exceptions import CatalogUnreadableError

    (tmp_path / "pw").write_text("synthetic\n")
    cfg = _config(tmp_path, tail='[repos.a]\nmirror_path = "mirror"\n'
                                 f'password_file = "{tmp_path / "pw"}"')
    assert main(["--config", str(cfg), "init"]) == 0

    def _unreadable(*_a: object, **_k: object) -> None:
        raise CatalogUnreadableError("the catalog cannot be read: disk I/O")
    monkeypatch.setattr("lcsas.cli.commands.key._open_catalog", _unreadable)
    capsys.readouterr()
    assert main(["--config", str(cfg), "password", "split", "--repo", "a",
                 "--allow-unchecked-password", "-k", "2", "-n", "3",
                 "--output", str(tmp_path / "cards")]) == 1
    err = _refusal(capsys)
    assert "the catalog cannot be read: disk I/O" in err
    assert "No catalog at" not in err
    assert not (tmp_path / "cards").exists()


@pytest.mark.parametrize(("code", "error", "image"), [
    (2, exc.EccImageError, True), (3, exc.ToolError, False),
    (-9, exc.ToolError, False)])
def test_only_a_missing_ecc_header_blames_the_image(
        code, error, image) -> None:
    from lcsas.ecc.dvdisaster import LcsasEccRunner

    with pytest.raises(error) as said:
        LcsasEccRunner._raise_for_ecc_error(
            "verify", Path("V1.iso"),
            subprocess.CompletedProcess(["lcsas-ecc"], code, "", ""))
    assert isinstance(said.value, exc.EccImageError) is image


# -- the config ---------------------------------------------------------------

@pytest.mark.parametrize(("defaults", "tail", "said"), [
    ("metadata_reserve_mb = inf", "", "metadata_reserve_mb must be a number"),
    ("", '[repos.a]\nmirror_path = ""', "is empty"),
    ("", '[repos.a]\nmirror_path = "~/mirror"', "'~' is not expanded"),
    ("", '[repos.""]\nmirror_path = "mirror"', r'\[repos\.""\] has no name'),
    ("", '[repos.a]\nmirror_path = "mirror"\n'
         '[collections." "]\nlocation = "Away"\nrepos = ["a"]',
     r'\[collections\." "\] has no name'),
])
def test_a_config_value_that_cannot_work(
        tmp_path, defaults, tail, said) -> None:
    with pytest.raises(ValueError, match=said):
        load_config(_config(tmp_path, defaults, tail))


def test_a_section_that_is_no_table(tmp_path, capsys) -> None:
    cfg = tmp_path / "lcsas.toml"
    cfg.write_text('defaults = "BD25"\n')
    assert main(["--config", str(cfg), "status"]) == 1
    err = _refusal(capsys)
    assert "[defaults] must be a table" in err
    assert "Unexpected error" not in err


def test_config_check_tries_each_collection_s_disc_type(tmp_path) -> None:
    """The prefix fits BD25 and not MDISC100, which only the collection
    uses: the config was called valid and the stage failed."""
    prefix = "P" * 17  # fits _BD25_2026_0001, not _MD100_2026_0001
    cfg = _config(tmp_path, f'label_prefix = "{prefix}"\nmedia_type = "BD25"',
                  '[repos.a]\nmirror_path = "mirror"\n'
                  '[collections.away]\nlocation = "Away"\nrepos = ["a"]\n'
                  'media_type = "MDISC100"')
    errors = [e for e in validate_config(load_config(cfg))
              if "label_prefix" in e]
    assert len(errors) == 1
    assert errors[0].startswith("[collections.away] MDISC100: label_prefix")


@pytest.mark.parametrize(("text", "placeholder"), [
    ("EDIT ME", True), ("Edit me: who?", True), ("Credit me", False),
    ("edit media here", False)])
def test_placeholder_is_the_words(text, placeholder) -> None:
    from lcsas.config.owner_text import _is_placeholder

    assert _is_placeholder(text) is placeholder


# -- names --------------------------------------------------------------------

def test_a_location_differing_only_in_case_is_refused() -> None:
    conn = get_connection(":memory:")
    create_all(conn)
    ensure_location(conn, "Offsite_Safe")
    for add in (create_location, ensure_location):
        with pytest.raises(exc.InputError, match="'Offsite_Safe' is already"):
            add(conn, "offsite_safe")
    assert ensure_location(conn, "Offsite_Safe").name == "Offsite_Safe"


def test_one_wrong_repo_name_stops_the_command() -> None:
    from lcsas.cli.common import _resolve_repo_names_to_ids
    from lcsas.db.repos import register_repo

    conn = get_connection(":memory:")
    create_all(conn)
    register_repo(conn, "id-fam", "fam", "/m/fam", "k")
    assert _resolve_repo_names_to_ids(conn, ["fam", "fam"]) == ["id-fam"]
    with pytest.raises(exc.InputError, match="cannot be used: fma"):
        _resolve_repo_names_to_ids(conn, ["fam", "fma"])


@pytest.mark.parametrize("argv", [
    ["verify", "V", "--iso", "--mark-verified"],
    ["verify", "V", "--mark-failed", "--mark-verified"],
    ["status", "--json", "--redundancy"],
    ["status", "--stale-discs", "--redundancy"],
    ["consolidate", "V", "--execute", "--deprecate"],
    ["consolidate", "V", "--execute", "--dry-run"],
    ["consolidate", "V", "--deprecate", "-n"],
    ["catalog", "reconcile", "--fix", "--dry-run"]])
def test_two_modes_at_once_are_refused(argv, capsys) -> None:
    with pytest.raises(SystemExit) as stop:
        main(argv)
    assert stop.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err


@pytest.mark.parametrize(("argv", "said"), [
    (["verify"], "Volume label required"),
    (["verify", "V", "--all"], "Give a label or --all, not both."),
    (["consolidate"], "or --all"),
    (["stage", "--max-volumes", "0"], "--max-volumes must be 1 or more"),
    (["stage", "--min-fill", "101"], "--min-fill must be between 0 and 100"),
    (["session", "abort", "--yes", "latest"], "by its ID"),
    (["password", "card", "--code", "abcd"], "--check"),
    (["password", "split", "--repo", "a", "--share-file", "x"],
     "--record-existing"),
    (["status", "--media-batch", " "], "batch"),
])
def test_a_command_typed_wrong_exits_2(tmp_path, capsys, argv, said) -> None:
    """#1221: these exited 1, the code of a real problem, while argparse's
    own refusals exit 2: a script could not tell the two apart."""
    cfg = _config(tmp_path)
    conn = get_connection(tmp_path / "catalog.db")
    create_all(conn)
    conn.close()
    before = (tmp_path / "catalog.db").read_bytes()
    assert main(["--config", str(cfg), *argv]) == 2
    assert said in _refusal(capsys)
    assert (tmp_path / "catalog.db").read_bytes() == before


def test_a_card_is_never_written_over_another(tmp_path) -> None:
    from lcsas.cli.commands.key import _write_private_file

    card = tmp_path / "card.txt"
    _write_private_file(card, b"one")
    with pytest.raises(exc.InputError, match="never overwritten"):
        _write_private_file(card, b"two")
    assert card.read_bytes() == b"one"
    with pytest.raises(exc.InputError, match="is a folder"):
        _write_private_file(tmp_path, b"three")


# -- burning ------------------------------------------------------------------

class _Prompt:
    def __init__(self) -> None:
        self.asked: list[str] = []

    def checkpoint(self, message: str) -> None:
        self.asked.append(message)


def _blank_after(tries: int):
    left = [tries]

    def check(_self: object, _device: str, _label: str) -> None:
        if left[0]:
            left[0] -= 1
            raise exc.InputError("Disc in /dev/sr0 is not blank")
    return check


def test_a_disc_that_is_not_blank_is_asked_for_again(monkeypatch) -> None:
    orch = object.__new__(BurnOrchestrator)
    prompt = _Prompt()
    monkeypatch.setattr(BurnOrchestrator, "_assert_blank_media",
                        _blank_after(1))
    orch._ask_for_blank(prompt, "/dev/sr0", "V1", "Insert a BLANK disc")
    assert prompt.asked == ["Insert a BLANK disc",
                            "Disc in /dev/sr0 is not blank"]


def test_a_disc_that_is_never_blank_stops_the_burn(monkeypatch) -> None:
    orch = object.__new__(BurnOrchestrator)
    for prompt, most in ((_Prompt(), 3), (NullOperatorPrompt(), 1)):
        monkeypatch.setattr(BurnOrchestrator, "_assert_blank_media",
                            _blank_after(most))
        with pytest.raises(exc.InputError, match="not blank"):
            orch._ask_for_blank(prompt, "/dev/sr0", "V1", "Insert")


def test_no_terminal_names_the_flag(monkeypatch) -> None:
    def _eof(_q: str = "") -> str:
        raise EOFError
    monkeypatch.setattr("builtins.input", _eof)
    with pytest.raises(exc.BurnError, match="--no-prompt"):
        ConsoleOperatorPrompt().checkpoint("Insert")
