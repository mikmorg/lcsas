"""The names retired by #934 fail with "was renamed", and the new names work.

ADR 0005: no aliases.  An old command, flag or config key exits 2 (usage)
or is an error naming the new one; it never runs.  The table of names is
``tests/contract/renames.py``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.cli.parser import build_parser, renamed_message
from lcsas.config.settings import _xdg_db_path, load_config
from tests.contract.renames import RENAMES, renamed

# ── the owner's command line ────────────────────────────────────────


@pytest.mark.parametrize(
    ("argv", "old", "new"),
    [
        (["key", "split", "--repo", "r"], "lcsas key", "lcsas password"),
        (["key", "card", "--repo", "r"], "lcsas key", "lcsas password"),
        (["--config", "x.toml", "key", "verify"], "lcsas key", "lcsas password"),
        (["restore", "standalone", "d", "out", "--password-file", "p"],
         "lcsas restore standalone", "lcsas restore from-disc"),
        (["--db", "x.db", "status"], "--db", "--catalog"),
        (["--db=x.db", "status"], "--db", "--catalog"),
        (["init", "--db-path", "x.db"], "--db-path", "--catalog"),
        (["stage", "--allow-escrow-drift"], "--allow-escrow-drift",
         "--allow-split-drift"),
        (["consolidate", "V1", "--target-media", "BD25"], "--target-media",
         "--media-type"),
        # #1009
        (["copy", "destroy", "V1", "Home", "--lost"], "lcsas copy", "lcsas disc"),
        (["copy", "reinstate", "V1", "Home"], "lcsas copy", "lcsas disc"),
        (["--catalog", "c.db", "copy", "deprecate", "V1", "Home"],
         "lcsas copy", "lcsas disc"),
        (["copy"], "lcsas copy", "lcsas disc"),
        (["status", "--stale-copies"], "--stale-copies", "--stale-discs"),
        (["init", "--catalog-path", "x.db"], "--catalog-path", "--catalog"),
        (["init", "--catalog-path=x.db"], "--catalog-path", "--catalog"),
        (["password", "split", "--repo", "r", "--out", "d"], "--out", "--output"),
        (["password", "combine", "--out", "pw"], "--out", "--output"),
        (["password", "card", "--repo", "r", "--out=c.txt"], "--out", "--output"),
        (["estate", "card", "--out", "e.txt"], "--out", "--output"),
        # #1222: --force said nothing of what it forced.
        (["repo", "add", "--force", "fam", "/m"], "lcsas repo add --force",
         "--allow-no-repository"),
        (["repo", "remove", "fam", "--force", "--yes"],
         "lcsas repo remove --force", "--with-packs"),
        (["--config", "x.toml", "staging", "clean", "--force"],
         "lcsas staging clean --force", "--yes"),
        (["catalog", "backup", "b.db", "--force"],
         "lcsas catalog backup --force", "--overwrite"),
        (["password", "split", "--repo", "r", "--no-verify-repo"],
         "--no-verify-repo", "--allow-unchecked-password"),
        (["password", "card", "--repo", "r", "--no-verify-repo"],
         "--no-verify-repo", "--allow-unchecked-password"),
        (["stage", "--media", "BD25"], "lcsas stage --media", "--media-type"),
        (["--config", "x.toml", "stage", "--dry-run", "--media=BD25"],
         "lcsas stage --media", "--media-type"),
        (["stage", "--allow-low-redundancy"], "--allow-low-redundancy",
         "--allow-low-ecc"),
    ],
)
def test_old_name_exits_2_naming_the_new(argv, old, new, capsys):
    assert main(argv) == 2
    err = capsys.readouterr().err
    assert err.strip() == f"lcsas: {old} was renamed: use {new}"


def test_no_refusal_points_at_a_retired_name():
    """A "renamed: use NEW" line never names another retired name (#1009
    renamed --catalog-path, which #934's --db-path pointed at)."""
    from lcsas.cli.parser import _RENAMED_COMMAND_FLAGS, _RENAMED_FLAGS

    retired = {r.old for r in RENAMES}
    assert not [r for r in RENAMES if r.new in retired]
    assert not [new for new in _RENAMED_FLAGS.values() if new in retired]
    for command, flags in _RENAMED_COMMAND_FLAGS.items():
        for old, new in flags.items():
            assert new not in flags and new not in retired
            assert renamed(f"lcsas {' '.join(command)} {old}").new == new


def test_the_renames_match_the_contract_table():
    for old, new in [
        ("lcsas key", "lcsas password"),
        ("lcsas restore standalone", "lcsas restore from-disc"),
        ("--db", "--catalog"),
        ("--db-path", "--catalog"),
        ("--allow-escrow-drift", "--allow-split-drift"),
        ("--target-media", "--media-type"),
        ("lcsas copy", "lcsas disc"),
        ("--stale-copies", "--stale-discs"),
        ("--catalog-path", "--catalog"),
        ("--out", "--output"),
        ("--no-verify-repo", "--allow-unchecked-password"),
        ("--allow-low-redundancy", "--allow-low-ecc"),
    ]:
        assert renamed(old).new == new


@pytest.mark.parametrize(
    "argv",
    [
        ["password", "split", "--repo", "r", "--key", "x"],  # not renamed here
        ["catalog", "rebuild", "--output", "key"],
        ["restore", "from-disc", "d", "out", "--password-file", "p"],
        ["--catalog", "restore", "status"],  # a value, not a command
    ],
)
def test_new_and_unrelated_names_pass_the_check(argv):
    assert renamed_message(argv) is None


# ── the new names parse ─────────────────────────────────────────────


def test_new_flags_and_commands_parse():
    p = build_parser()
    assert p.parse_args(["--catalog", "c.db", "status"]).db == Path("c.db")
    assert p.parse_args(["init", "--catalog", "c.db"]).db_path == Path("c.db")
    assert p.parse_args(["--catalog", "c.db", "init"]).db == Path("c.db")
    assert p.parse_args(["status", "--stale-discs"]).stale_copies is True
    d = p.parse_args(["disc", "destroy", "V1", "Home", "--lost"])
    assert (d.command, d.disc_command, d.lost) == ("disc", "destroy", True)
    for cmd in (["password", "split", "--repo", "r"],
                ["password", "combine"],
                ["password", "card", "--repo", "r"]):
        assert p.parse_args([*cmd, "--output", "o"]).out == Path("o")
        assert p.parse_args([*cmd, "-o", "o"]).out == Path("o")
    assert p.parse_args(["estate", "card", "-o", "e"]).output == Path("e")
    assert p.parse_args(["catalog", "rebuild", "d", "-o", "c"]).output == Path("c")
    s = p.parse_args(["stage", "--media-type", "BD25", "--allow-low-ecc"])
    assert (s.media, s.allow_low_redundancy) == ("BD25", True)
    r = p.parse_args(["repo", "remove", "fam", "--with-packs", "--yes"])
    assert (r.with_packs, r.yes) == (True, True)
    assert p.parse_args(["repo", "add", "f", "/m", "--allow-no-repository"]
                        ).allow_no_repository is True
    assert p.parse_args(["staging", "clean", "--yes"]).yes is True
    assert p.parse_args(["catalog", "backup", "b", "--overwrite"]).overwrite is True
    assert p.parse_args(["password", "card", "--repo", "r",
                         "--allow-unchecked-password"]).allow_unchecked_password is True
    assert p.parse_args(["stage", "--allow-split-drift"]).allow_escrow_drift is True
    assert p.parse_args(["consolidate", "V1", "--media-type", "BD25"]).target_media == "BD25"
    a = p.parse_args(["restore", "exec", "snap", "/out", "--repo", "r",
                      "--password-file", "pw"])
    assert a.restore_folder == Path("/out")
    b = p.parse_args(["restore", "from-disc", "/disc", "/out", "--password-file", "pw"])
    assert b.restore_command == "from-disc"
    assert b.restore_folder == Path("/out")
    c = p.parse_args(["password", "split", "--repo", "r"])
    assert c.command == "password"


def test_from_disc_keeps_its_own_catalog_option_apart_from_the_top_one():
    a = build_parser().parse_args(
        ["--catalog", "top.db", "restore", "from-disc", "/d", "/o",
         "--password-file", "p", "--catalog", "disc.db"])
    assert a.db == Path("top.db")
    assert a.catalog == Path("disc.db")


# ── the config file ─────────────────────────────────────────────────


def _toml(tmp_path: Path, text: str) -> Path:
    cfg = tmp_path / "lcsas.toml"
    cfg.write_text(text)
    return cfg


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('[paths]\ndatabase = "x.db"\n', "[paths] database was renamed: use catalog"),
        ("[defaults]\nkey_split = true\n", "[defaults] key_split was renamed: use split"),
        ("[defaults]\nkey_threshold = 2\n",
         "[defaults] key_threshold was renamed: use split_threshold"),
        ("[defaults]\nkey_shares = 3\n",
         "[defaults] key_shares was renamed: use split_shares"),
        ('[survivability]\nkey_storage_hints = "safe"\n',
         "[survivability] key_storage_hints was renamed: use password_hints"),
        ('[repos.a]\nmirror_path = "m"\nkey_split = true\n',
         "[repos.a] key_split was renamed: use split"),
        ('[repos.a]\nmirror_path = "m"\nkey_threshold = 2\n',
         "[repos.a] key_threshold was renamed: use split_threshold"),
        ('[repos.a]\nmirror_path = "m"\nkey_shares = 3\n',
         "[repos.a] key_shares was renamed: use split_shares"),
    ],
)
def test_old_config_key_is_an_error_naming_the_new_key(tmp_path, text, message):
    with pytest.raises(ValueError, match=r"was renamed") as exc:
        load_config(_toml(tmp_path, text))
    assert message in str(exc.value)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('[repos.a]\nmirror_path = "m"\nencryption_key_id = "k1"\n',
         "[repos.a] encryption_key_id was removed: delete the line"),
        ("[defaults]\nallow_unverified_repo_format = false\n",
         "[defaults] allow_unverified_repo_format was removed: delete the "
         "line. To stage a repository without the check, give that one "
         "'lcsas stage' or 'lcsas consolidate --execute' "
         "--allow-unverified-repo-format"),
    ],
)
def test_removed_config_key_is_an_error_saying_what_to_do(tmp_path, text, message):
    with pytest.raises(ValueError, match=r"was removed") as exc:
        load_config(_toml(tmp_path, text))
    assert message in str(exc.value)


def test_old_config_key_fails_a_command_with_the_message(tmp_path, capsys):
    cfg = _toml(tmp_path, '[paths]\ndatabase = "x.db"\n')
    assert main(["--config", str(cfg), "status"]) == 1
    assert "[paths] database was renamed: use catalog" in capsys.readouterr().err


def test_new_config_keys_load(tmp_path):
    cfg = load_config(_toml(
        tmp_path,
        '[paths]\ncatalog = "c.db"\n'
        "[defaults]\nsplit = true\nsplit_threshold = 3\nsplit_shares = 5\n"
        '[survivability]\npassword_hints = "the attorney"\n'
        '[repos.a]\nmirror_path = "m"\nsplit = true\nsplit_threshold = 2\n'
        "split_shares = 3\n",
    ))
    assert cfg.db_path == tmp_path / "c.db"
    assert (cfg.key_split, cfg.key_threshold, cfg.key_shares) == (True, 3, 5)
    assert cfg.key_storage_hints == "the attorney"
    assert cfg.repositories["a"].key_split is True


def test_default_master_catalog_is_catalog_db(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    assert _xdg_db_path() == str(tmp_path / "lcsas" / "catalog.db")
    monkeypatch.delenv("XDG_DATA_HOME")
    assert _xdg_db_path().endswith("/lcsas/catalog.db")


# ── the Python reader ───────────────────────────────────────────────


def test_python_reader_refuses_the_old_target_flag(reader, tmp_path):
    for flag in (["--target", "out"], ["--target=out"]):
        ran = reader("--repo", tmp_path, "--password-file", tmp_path / "pw",
                     *flag)
        assert ran.code == 2
        assert ran.out == ""
        assert ran.err == (
            "python_reader.py: --target was renamed: use --restore-folder\n"
        )
    assert "--restore-folder" in reader("--help").out


# ── the docs ────────────────────────────────────────────────────────


def test_the_docs_name_no_retired_lcsas_command():
    """No doc names a retired ``lcsas`` command, in prose or in code (#940:
    docs/README.md still said "the `lcsas key` commands").  A line that
    says the name was renamed is the exception."""
    root = Path(__file__).resolve().parents[2]
    docs = [root / "README.md", *sorted((root / "docs").rglob("*.md")),
            *sorted(p for p in (root / "recovery" / "docs").iterdir() if p.is_file())]
    assert len(docs) > 50, f"self-check: only {len(docs)} docs found"
    commands = [r.old for r in RENAMES if r.kind == "command"]
    assert "lcsas key" in commands
    patterns = [(old, re.compile(r"(?<![\w.-])" + re.escape(old) + r"(?![\w-])"))
                for old in commands]
    problems = []
    for doc in docs:
        text = doc.read_text(encoding="utf-8", errors="replace")
        for n, line in enumerate(text.splitlines(), 1):
            if re.search(r"\brenamed\b", line):
                continue
            problems.extend(f"{doc.relative_to(root)}:{n}: {old!r}"
                            for old, pat in patterns if pat.search(line))
    assert not problems, (
        "docs name a retired lcsas command (tests/contract/renames.py has its "
        "replacement):\n" + "\n".join(problems))
