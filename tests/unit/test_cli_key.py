"""End-to-end CLI tests for `lcsas password split` / `lcsas password combine`.

Drives the real CLI entry point (``main([...])``).  Targets 100% line
coverage of ``cmd_key_split`` / ``cmd_key_combine`` and their helpers in
``lcsas.cli.main`` plus the config additions.

Also exercises the password<->master-secret codec directly so the
documented gate command (which runs only this file) covers every branch
of ``lcsas.keyshare.codec`` — the CLI combine path never reaches the
decode-error raises because corrupted/foreign shares fail earlier in
``recover_secret``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import textwrap
from pathlib import Path
from typing import Any

import pytest

from lcsas.cli.main import main
from lcsas.keyshare import (
    KeyShareError,
    decode_master_secret,
    encode_master_secret,
)
from lcsas.restore._aes_pure import aes_ctr, aes_encrypt_block, key_schedule
from lcsas.restore.restic_fallback import MasterKey, _poly1305_mac

# A password with an interior byte that is NOT a trailing newline, so the
# read-time .rstrip(b"\n") cannot accidentally mask a round-trip bug.
PASSWORD = b"correct horse\x00battery staple"


def _write_pw_file(path: Path, pw: bytes = PASSWORD, trailing_nl: bool = True) -> Path:
    path.write_bytes(pw + (b"\n" if trailing_nl else b""))
    return path


#: The default key file's name: a 64-character hex id, as rustic names its
#: key files (stage copies, and needs, only such files: #1200).
KEY0 = "e0" * 32


def _make_key_file(keys_dir: Path, password: bytes, name: str = KEY0) -> Path:
    """Write a restic-format key file under *keys_dir* unlockable by *password*.

    Uses scrypt with a small N for test speed (real restic uses 2^15).  The
    master key is random; only the password→key-file authentication matters
    for KEY-03's verification path.
    """
    keys_dir.mkdir(parents=True, exist_ok=True)
    n, r, p = 1024, 8, 1
    salt = os.urandom(64)
    derived = hashlib.scrypt(password, salt=salt, n=n, r=r, p=p, dklen=64)
    kek_encrypt, kek_mac_k, kek_mac_r = derived[:32], derived[32:48], derived[48:64]

    mk = MasterKey(encrypt=os.urandom(32), mac_k=os.urandom(16), mac_r=os.urandom(16))
    master_json = json.dumps({
        "encrypt": base64.b64encode(mk.encrypt).decode(),
        "mac": {
            "k": base64.b64encode(mk.mac_k).decode(),
            "r": base64.b64encode(mk.mac_r).decode(),
        },
    }).encode()
    # restic authenticated encryption: IV(16) || ciphertext || Poly1305 tag(16)
    iv = os.urandom(16)
    ciphertext = aes_ctr(kek_encrypt, iv, master_json)
    s = aes_encrypt_block(iv, key_schedule(kek_mac_k))
    tag = _poly1305_mac(kek_mac_r, s, ciphertext)
    encrypted_master = iv + ciphertext + tag
    key_doc = {
        "kdf": "scrypt", "N": n, "r": r, "p": p,
        "salt": base64.b64encode(salt).decode(),
        "data": base64.b64encode(encrypted_master).decode(),
    }
    key_file = keys_dir / name
    key_file.write_text(json.dumps(key_doc))
    return key_file


def _share_mnemonic_files(out_dir: Path, repo: str = "alpha") -> list[Path]:
    """Just the mnemonic files (exclude the -card.txt files)."""
    return sorted(
        p for p in out_dir.glob(f"{repo}-share-*.txt")
        if not p.name.endswith("-card.txt")
    )


def _share_card_files(out_dir: Path, repo: str = "alpha") -> list[Path]:
    """Just the printable -card.txt files (the heir-facing artifact)."""
    return sorted(out_dir.glob(f"{repo}-share-*-card.txt"))


def _register_repo(db_path: Path, name: str, mirror: Path) -> str:
    """Register *name* the way ``lcsas repo add`` does: under a fresh UUID
    repo_id that differs from the name (#571).  Returns the repo_id."""
    from lcsas.db.connection import locked_connection
    from lcsas.db.repos import register_repo
    from lcsas.db.schema import ensure_schema
    from lcsas.utils.labels import generate_uuid

    repo_id = generate_uuid()
    assert repo_id != name
    with locked_connection(db_path) as conn:
        ensure_schema(conn)
        register_repo(conn, repo_id, name, str(mirror.resolve()))
    return repo_id


def _config_file(
    tmp_path: Path,
    *,
    keys_password: bytes | None = PASSWORD,
    register: bool = True,
    **defaults: object,
) -> Path:
    """Write a minimal TOML config with optional [defaults] overrides.

    By default the repo mirror gets a real ``keys/`` file unlockable by
    ``PASSWORD`` (the configured password_file's content), so the default-on
    repo-unlock check passes.  Pass ``keys_password=None`` to omit ``keys/``
    (to exercise the fail-closed path) or a different password (to exercise
    the wrong-password path).

    By default ``alpha`` is also registered in the catalog under a UUID
    repo_id, as ``repo add`` would do, because ``password split --config``
    refuses a repository the catalog does not know (#571).  Pass
    ``register=False`` to leave the catalog absent.
    """
    pw_file = tmp_path / "alpha.pw"
    _write_pw_file(pw_file)
    mirror = tmp_path / "mirror"
    mirror.mkdir(exist_ok=True)
    if keys_password is not None:
        _make_key_file(mirror / "keys", keys_password)
    lines = [
        "[paths]",
        f'mirror_base = "{tmp_path / "mirror_base"}"',
        f'staging = "{tmp_path / "staging"}"',
        f'catalog = "{tmp_path / "catalog.db"}"',
    ]
    if defaults:
        lines.append("[defaults]")
        for k, v in defaults.items():
            lines.append(f"{k} = {v}")
    lines += [
        "[repos.alpha]",
        f'mirror_path = "{mirror}"',
        f'password_file = "{pw_file}"',
    ]
    cfg = tmp_path / "lcsas.toml"
    cfg.write_text("\n".join(lines) + "\n")
    if register:
        _register_repo(tmp_path / "catalog.db", "alpha", mirror)
    return cfg


# --------------------------------------------------------------------------
# Happy path: split via --password-file, combine back byte-identical.
# --------------------------------------------------------------------------

class TestSplitCombineRoundTrip:
    def test_split_then_combine_any_two(self, tmp_path: Path, capsys) -> None:
        pw_file = _write_pw_file(tmp_path / "pw")
        out = tmp_path / "shares"
        assert main([
            "password", "split", "--repo", "alpha",
            "--threshold", "2", "--shares", "5",
            "--password-file", str(pw_file), "--output", str(out),
        ]) == 1  # #1087: no config, so not recorded

        mfiles = _share_mnemonic_files(out)
        assert len(mfiles) == 5
        # Cards exist too.
        assert len(list(out.glob("alpha-share-*-card.txt"))) == 5

        recovered = tmp_path / "recovered"
        assert main([
            "password", "combine",
            "--share-file", str(mfiles[0]),
            "--share-file", str(mfiles[3]),
            "--output", str(recovered),
        ]) == 0
        assert recovered.read_bytes() == PASSWORD

    def test_combine_to_stdout_raw_no_newline(self, tmp_path: Path, capsys) -> None:
        pw_file = _write_pw_file(tmp_path / "pw")
        out = tmp_path / "shares"
        main([
            "password", "split", "--repo", "alpha",
            "--password-file", str(pw_file), "--output", str(out),
        ])
        capsys.readouterr()
        mfiles = _share_mnemonic_files(out)
        assert main([
            "password", "combine",
            "--share-file", str(mfiles[0]),
            "--share-file", str(mfiles[1]),
        ]) == 0
        captured = capsys.readouterr()
        # Raw bytes on stdout, no trailing newline added.
        assert captured.out.encode("utf-8", "surrogateescape") == PASSWORD

    def test_share_files_mode_0600(self, tmp_path: Path) -> None:
        pw_file = _write_pw_file(tmp_path / "pw")
        out = tmp_path / "shares"
        main([
            "password", "split", "--repo", "alpha",
            "--password-file", str(pw_file), "--output", str(out),
        ])
        for p in out.glob("alpha-share-*"):
            assert (os.stat(p).st_mode & 0o777) == 0o600

    def test_out_file_mode_0600(self, tmp_path: Path) -> None:
        pw_file = _write_pw_file(tmp_path / "pw")
        out = tmp_path / "shares"
        main([
            "password", "split", "--repo", "alpha",
            "--password-file", str(pw_file), "--output", str(out),
        ])
        mfiles = _share_mnemonic_files(out)
        recovered = tmp_path / "recovered"
        main([
            "password", "combine",
            "--share-file", str(mfiles[0]),
            "--share-file", str(mfiles[1]),
            "--output", str(recovered),
        ])
        assert (os.stat(recovered).st_mode & 0o777) == 0o600

    def test_default_out_dir(self, tmp_path: Path, monkeypatch) -> None:
        pw_file = _write_pw_file(tmp_path / "pw")
        monkeypatch.chdir(tmp_path)
        assert main([
            "password", "split", "--repo", "alpha",
            "--password-file", str(pw_file),
        ]) == 1  # #1087: no config, so not recorded
        assert (tmp_path / "shares-alpha").is_dir()
        assert len(_share_mnemonic_files(tmp_path / "shares-alpha")) == 5

    def test_cli_combine_accepts_card_files(
        self, tmp_path: Path, capsys
    ) -> None:
        """KEY-01: real -card.txt files reconstruct via `lcsas password combine`."""
        pw_file = _write_pw_file(tmp_path / "pw")
        out = tmp_path / "shares"
        assert main([
            "password", "split", "--repo", "alpha",
            "--threshold", "2", "--shares", "5",
            "--password-file", str(pw_file), "--output", str(out),
        ]) == 1  # #1087: no config, so not recorded
        capsys.readouterr()

        cards = _share_card_files(out)
        assert len(cards) == 5
        assert main([
            "password", "combine",
            "--share-file", str(cards[0]),
            "--share-file", str(cards[3]),
        ]) == 0
        captured = capsys.readouterr()
        assert captured.out.encode("utf-8", "surrogateescape") == PASSWORD

    def test_cli_combine_card_stdin(self, tmp_path: Path, capsys, monkeypatch) -> None:
        """KEY-01: concatenated card text on stdin reconstructs."""
        import io

        pw_file = _write_pw_file(tmp_path / "pw")
        out = tmp_path / "shares"
        assert main([
            "password", "split", "--repo", "alpha",
            "--password-file", str(pw_file), "--output", str(out),
        ]) == 1  # #1087: no config, so not recorded
        capsys.readouterr()

        cards = _share_card_files(out)
        piped = cards[0].read_text() + cards[1].read_text()
        monkeypatch.setattr("sys.stdin", io.StringIO(piped))
        assert main(["password", "combine"]) == 0
        captured = capsys.readouterr()
        assert captured.out.encode("utf-8", "surrogateescape") == PASSWORD

    def test_cli_combine_rejects_truncated_card(
        self, tmp_path: Path, capsys
    ) -> None:
        """KEY-01: a truncated card fails, naming the file and word count."""
        pw_file = _write_pw_file(tmp_path / "pw")
        out = tmp_path / "shares"
        assert main([
            "password", "split", "--repo", "alpha",
            "--password-file", str(pw_file), "--output", str(out),
        ]) == 1  # #1087: no config, so not recorded
        cards = _share_card_files(out)
        trunc = tmp_path / "trunc-card.txt"
        # Keep only the header (drop the share-words line) -> 0 share words.
        head = [
            ln for ln in cards[0].read_text().splitlines()
            if "THE SHARE WORDS" not in ln
        ]
        trunc.write_text("\n".join(head[:8]) + "\n")
        assert main([
            "password", "combine",
            "--share-file", str(trunc),
            "--share-file", str(cards[1]),
        ]) == 1

    def test_cli_combine_prefix_typed_cards(
        self, tmp_path: Path, capsys, monkeypatch
    ) -> None:
        """#797: cards typed as 4-letter prefixes rebuild, as files and on
        stdin."""
        import io

        pw_file = _write_pw_file(tmp_path / "pw")
        out = tmp_path / "shares"
        assert main([
            "password", "split", "--repo", "alpha",
            "--password-file", str(pw_file), "--output", str(out),
        ]) == 1  # #1087: no config, so not recorded
        capsys.readouterr()

        typed = []
        for i, card in enumerate(_share_card_files(out)[:2]):
            lines = card.read_text().splitlines()
            idx = next(
                n for n, ln in enumerate(lines) if "THE SHARE WORDS" in ln
            ) + 1
            words = lines[idx].split()
            lines[idx] = "  " + " ".join(
                w[:4].upper() if (i + n) % 2 else w for n, w in enumerate(words)
            )
            f = tmp_path / f"typed-{i}.txt"
            f.write_text("\n".join(lines) + "\n")
            typed.append(f)

        assert main([
            "password", "combine",
            "--share-file", str(typed[0]), "--share-file", str(typed[1]),
        ]) == 0
        captured = capsys.readouterr()
        assert captured.out.encode("utf-8", "surrogateescape") == PASSWORD

        piped = typed[0].read_text() + typed[1].read_text()
        monkeypatch.setattr("sys.stdin", io.StringIO(piped))
        assert main(["password", "combine"]) == 0
        captured = capsys.readouterr()
        assert captured.out.encode("utf-8", "surrogateescape") == PASSWORD

    def test_cli_combine_stdin_typo_is_named(
        self, tmp_path: Path, capsys, monkeypatch
    ) -> None:
        """#797: a share typed on stdin with a typo is checked and the word
        named, not dropped as prose (it was dropped before)."""
        import io

        pw_file = _write_pw_file(tmp_path / "pw")
        out = tmp_path / "shares"
        assert main([
            "password", "split", "--repo", "alpha",
            "--password-file", str(pw_file), "--output", str(out),
        ]) == 1  # #1087: no config, so not recorded
        capsys.readouterr()
        mfiles = _share_mnemonic_files(out)
        words = mfiles[0].read_text().split()
        words[6] = "buidling"
        piped = " ".join(words) + "\n" + mfiles[1].read_text()
        monkeypatch.setattr("sys.stdin", io.StringIO(piped))
        assert main(["password", "combine"]) == 1
        err = capsys.readouterr().err
        assert "share (stdin line 1): word 7 'buidling' is not a share word" in err

    def test_card_content(self, tmp_path: Path) -> None:
        pw_file = _write_pw_file(tmp_path / "pw")
        out = tmp_path / "shares"
        main([
            "password", "split", "--repo", "alpha",
            "--threshold", "2", "--shares", "5",
            "--password-file", str(pw_file), "--output", str(out),
        ])
        card = (out / "alpha-share-1-card.txt").read_text()
        assert "LCSAS SHARE CARD" in card
        assert "Share      : 1 of 5" in card
        assert "ANY 2 of the 5" in card
        assert "Other people each hold" in card
        assert "can never be rebuilt" in card


    @pytest.mark.parametrize("k,n,warned", [(3, 3, 1), (2, 3, 0)])
    def test_split_with_no_spare_card_warns_once(
        self, tmp_path: Path, capsys, k: int, n: int, warned: int,
    ) -> None:
        """#1220: K = N is allowed, but losing one card loses the password."""
        pw_file = _write_pw_file(tmp_path / "pw")
        out = tmp_path / "shares"
        main([
            "password", "split", "--repo", "alpha",
            "--threshold", str(k), "--shares", str(n),
            "--password-file", str(pw_file), "--output", str(out),
        ])
        said = capsys.readouterr()
        assert (said.out + said.err).count("has no spare card") == warned
        assert len(_share_card_files(out)) == n


# --------------------------------------------------------------------------
# FUP-03: weak-password advisory (warn, never block).
# --------------------------------------------------------------------------

class TestWeakPasswordWarning:
    def test_key_split_warns_on_short_password(
        self, tmp_path: Path, caplog
    ) -> None:
        """A short/low-entropy password file warns on stderr but the split
        still succeeds (exit code unchanged)."""
        import logging

        pw_file = _write_pw_file(tmp_path / "pw", pw=b"hunter2")
        out = tmp_path / "shares"
        with caplog.at_level(logging.WARNING, logger="lcsas.cli.main"):
            rc = main([
                "password", "split", "--repo", "alpha",
                "--allow-unchecked-password",
                "--password-file", str(pw_file), "--output", str(out),
            ])
        assert rc == 1  # warning, not a block; 1: no config, not recorded (#1087)
        msgs = "\n".join(r.getMessage() for r in caplog.records)
        assert "Weak password" in msgs
        assert "DISC_CONFIDENTIALITY.md" in msgs
        # The split still produced cards.
        assert len(_share_card_files(out)) == 5

    def test_key_split_no_warning_on_strong_password(
        self, tmp_path: Path, caplog
    ) -> None:
        """A long, mixed-class password does not trip the advisory."""
        import logging

        strong = b"Tr0ub4dor&3-correct-horse-battery-staple-7x"
        pw_file = _write_pw_file(tmp_path / "pw", pw=strong)
        out = tmp_path / "shares"
        with caplog.at_level(logging.WARNING, logger="lcsas.cli.main"):
            rc = main([
                "password", "split", "--repo", "alpha",
                "--allow-unchecked-password",
                "--password-file", str(pw_file), "--output", str(out),
            ])
        assert rc == 1  # #1087: no config, so not recorded
        msgs = "\n".join(r.getMessage() for r in caplog.records)
        assert "Weak password" not in msgs


    @pytest.mark.parametrize("password", [
        b"password12345678", b"a" * 16, b"a" * 40, b"12345678901234567890",
        b"abcdefghijklmnopqrstuvw", b"one two three", b"a b c d e f g h",
        b"word word word word word word", b"",
    ])
    def test_the_rules_catch(self, password: bytes) -> None:
        """#1220: the old estimate passed the first of these."""
        from lcsas.config.settings import weak_password_warning

        note = weak_password_warning(password)
        assert note is not None and note.startswith("Weak password: ")

    @pytest.mark.parametrize("password", [
        b"anvil copper dune ember fjord grape hazel",
        b"anvil-copper-dune-ember-fjord-grape",
        b"kX9mQ2vL7pR4nT8wZ1bC5dF3", b"\xffkX9mQ2vL7pR4nT8wZ1bC",
        # A known gap: the rules measure no strength.
        b"Summer2024!Summer2024!",
    ])
    def test_the_rules_let_pass(self, password: bytes) -> None:
        from lcsas.config.settings import weak_password_warning

        assert weak_password_warning(password) is None

    def test_password_card_warns_on_stderr_only(
        self, tmp_path: Path, capsys,
    ) -> None:
        weak = b"password12345678"
        cfg = _config_file(tmp_path, keys_password=weak)
        _write_pw_file(tmp_path / "alpha.pw", pw=weak)
        assert main(["--config", str(cfg), "password", "card"]) == 0
        said = capsys.readouterr()
        assert said.err.count("Repository 'alpha': Weak password: ") == 1
        assert "Weak password" not in said.out
        assert said.out.startswith("=")  # nothing but the card


# --------------------------------------------------------------------------
# Config-driven defaults for K/N.
# --------------------------------------------------------------------------

class TestConfigDefaults:
    def test_default_k_n_from_config(self, tmp_path: Path) -> None:
        cfg = _config_file(tmp_path)  # no overrides -> 2-of-5
        out = tmp_path / "shares"
        assert main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha", "--output", str(out),
        ]) == 0
        assert len(_share_mnemonic_files(out)) == 5  # default N=5

    def test_config_override_changes_k_n(self, tmp_path: Path) -> None:
        cfg = _config_file(tmp_path, split_threshold=3, split_shares=4)
        out = tmp_path / "shares"
        assert main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha", "--output", str(out),
        ]) == 0
        mfiles = _share_mnemonic_files(out)
        assert len(mfiles) == 4  # overridden N=4
        # And the threshold is genuinely 3: any 2 must NOT reconstruct.
        assert main([
            "password", "combine",
            "--share-file", str(mfiles[0]),
            "--share-file", str(mfiles[1]),
        ]) == 1


class TestSplitRecordsState:
    """KEY-08: --config split writes a key_escrow row + prints the next step."""

    def test_split_records_state(self, tmp_path: Path, capsys) -> None:
        from lcsas.config.settings import load_config
        from lcsas.db.connection import locked_connection
        from tests.unit.split_rows import read_split_row

        cfg = _config_file(tmp_path, split_threshold=3, split_shares=4)
        out = tmp_path / "shares"
        assert main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha", "--output", str(out),
        ]) == 0

        # The catalog records the 3/4 split under the repository's catalog
        # repo_id (a UUID), not under the name given to --repo (#571).
        config = load_config(cfg)
        with locked_connection(config.db_path) as conn:
            (repo_id,) = [
                r["repo_id"] for r in conn.execute(
                    "SELECT repo_id FROM repositories WHERE name = 'alpha'"
                )
            ]
            rec = read_split_row(conn, repo_id)
            by_name = read_split_row(conn, "alpha")
        assert repo_id != "alpha"
        assert rec is not None
        assert (rec.k, rec.n) == (3, 4)
        assert rec.split_id is not None and rec.split_id >= 0
        assert by_name is None

        # The success output names the key_split next step.
        captured = capsys.readouterr()
        assert "NEXT STEP" in captured.out
        assert "split = true" in captured.out
        assert "split_threshold = 3" in captured.out
        assert "split_shares = 4" in captured.out

    def test_no_config_warns_not_recorded(self, tmp_path: Path, capsys) -> None:
        pw_file = _write_pw_file(tmp_path / "pw")
        out = tmp_path / "shares"
        # #1087: a split that is not recorded does not exit 0.
        assert main([
            "password", "split", "--repo", "alpha",
            "--password-file", str(pw_file), "--output", str(out),
        ]) == 1
        # Reminder still printed; plus a loud "not recorded" error, on
        # stderr.
        captured = capsys.readouterr()
        assert "NEXT STEP" in captured.out
        assert "was NOT recorded" in captured.err
        # The cards stay valid: never "split again", which would make
        # cards that cannot combine with these (#1087).
        assert len(_share_mnemonic_files(out)) == 5
        assert "Re-run with --config" not in captured.err
        assert "Do NOT run 'password split' again" in captured.err
        assert (
            "password split --repo alpha --record-existing --share-file "
            f"{out / 'alpha-share-1-card.txt'}"
        ) in captured.err
        assert captured.err.rstrip().endswith("alpha-share-1-card.txt")

    def test_catalog_write_failure_advice_records_the_same_split(
        self, tmp_path: Path, capsys, monkeypatch,
    ) -> None:
        """#1087: when the catalog write fails after the cards are written,
        the split exits 1 and names the command that records THIS split
        from one card; running that command records it (same split ID),
        and makes no new shares."""
        import shlex

        import lcsas.cli.commands.key as key_mod
        from lcsas.config.settings import load_config
        from lcsas.config.table_join import Reads, TableJoin
        from lcsas.db.connection import locked_connection
        from lcsas.db.password_state import password_states
        from lcsas.keyshare import extract_mnemonic, share_identifier

        cfg = _config_file(tmp_path, split="true", split_threshold=2,
                           split_shares=3)
        out = tmp_path / "shares"
        real_record = key_mod._record_split_by_name

        def _disk_full(*a: object, **k: object) -> str:
            raise OSError("database or disk is full")

        monkeypatch.setattr(key_mod, "_record_split_by_name", _disk_full)
        assert main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha", "--output", str(out),
        ]) == 1
        text = capsys.readouterr().err
        assert "The split was NOT recorded in the catalog: database or disk is full." in text
        assert "re-run 'lcsas --config ... password split --repo" not in text
        assert "Do NOT run 'password split' again" in text
        assert "First set split = true" not in text  # the config has it
        advised = text.rstrip().split("(this makes no new shares): ")[-1]
        assert advised.startswith(f"lcsas --config {cfg} password split")

        monkeypatch.setattr(key_mod, "_record_split_by_name", real_record)
        cards = sorted(out.glob("alpha-share-*-card.txt"))
        mtimes = [c.stat().st_mtime_ns for c in cards]
        assert main(shlex.split(advised)[1:]) == 0
        assert [c.stat().st_mtime_ns for c in cards] == mtimes  # no new shares

        card_id = share_identifier(extract_mnemonic(
            (out / "alpha-share-1-card.txt").read_text(encoding="utf-8")))
        config = load_config(cfg)
        with locked_connection(config.db_path) as conn:
            repo = TableJoin.of(conn, None, reads=Reads.NONE).find("alpha")
            assert repo is not None
            rec = password_states(conn).record_for(repo.repo_id)
        assert rec is not None
        assert (rec.k, rec.n, rec.split_id) == (2, 3, card_id)

    def test_catalog_write_failure_without_split_config_says_set_it_first(
        self, tmp_path: Path, capsys, monkeypatch,
    ) -> None:
        """#1087: --record-existing checks the cards against lcsas.toml, so
        the advice says to set split = true (with K/N) first when the
        config does not say it yet."""
        import lcsas.cli.commands.key as key_mod

        cfg = _config_file(tmp_path)
        out = tmp_path / "shares"

        def _fail(*a: object, **k: object) -> str:
            raise OSError("locked")

        monkeypatch.setattr(key_mod, "_record_split_by_name", _fail)
        assert main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha", "-k", "2", "-n", "3",
            "--output", str(out),
        ]) == 1
        text = capsys.readouterr().err
        assert ("First set split = true, split_threshold = 2 and "
                "split_shares = 3 under [repos.alpha]") in text

    def test_config_password_file_used(self, tmp_path: Path) -> None:
        cfg = _config_file(tmp_path)
        out = tmp_path / "shares"
        assert main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha", "--output", str(out),
        ]) == 0
        mfiles = _share_mnemonic_files(out)
        recovered = tmp_path / "recovered"
        main([
            "password", "combine",
            "--share-file", str(mfiles[0]),
            "--share-file", str(mfiles[1]),
            "--output", str(recovered),
        ])
        assert recovered.read_bytes() == PASSWORD


class TestSplitRecordedUnderRepoId:
    """#571: ``password split --repo <name>`` records the split under the catalog
    repo_id that ``repo add`` assigned, which is the ID the stage preflight
    and the disc text look it up by.

    The end-to-end tests use only the CLI, the orchestrator and long-standing
    catalog helpers, so on the unfixed code they fail on the preflight
    ("records no split") rather than on an import.
    """

    @staticmethod
    def _repo_add_and_split(
        tmp_path: Path, *, k: int = 3, n: int = 4, **defaults: object
    ) -> Path:
        cfg = _config_file(
            tmp_path, register=False, split_threshold=k, split_shares=n, **defaults
        )
        assert main(["--config", str(cfg), "init"]) == 0
        assert main([
            "--config", str(cfg),
            "repo", "add", "--allow-no-repository", "alpha", str(tmp_path / "mirror"),
        ]) == 0
        assert main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha", "--output", str(tmp_path / "shares"),
        ]) == 0
        return cfg

    @staticmethod
    def _stage_one_volume(cfg: Path, *, allow_drift: bool = False) -> Path:
        """Seed one pack for ``alpha`` and run the orchestrator's prepare()
        against the CLI's catalog.  Returns the volume's staging root."""
        import dataclasses
        from unittest.mock import MagicMock

        from lcsas.burn.operator import NullOperatorPrompt
        from lcsas.burn.orchestrator import BurnOrchestrator
        from lcsas.config.media import MediaType
        from lcsas.config.settings import load_config
        from lcsas.db.connection import get_connection
        from lcsas.db.packs import register_pack

        config = load_config(cfg)
        mirror = config.repositories["alpha"].mirror_path
        for sub in ("data", "index", "snapshots", "keys"):
            (mirror / sub).mkdir(exist_ok=True)
        (mirror / "config").write_text('{"version": 2}')
        content = b"issue-571 pack " * 64
        sha = hashlib.sha256(content).hexdigest()
        (mirror / "data" / sha).write_bytes(content)
        config.staging_path.mkdir(parents=True, exist_ok=True)

        # The fake mirror has no real rustic data, so skip the FMT-03
        # decode proof (it needs a password_file to run at all).
        config = dataclasses.replace(
            config,
            default_media_type=MediaType.TEST_TINY,
            metadata_reserve_bytes=1000,
            label_prefix="TEST",
            allow_unverified_repo_format=True,
            repositories={
                "alpha": dataclasses.replace(
                    config.repositories["alpha"], password_file=None
                ),
            },
        )
        conn = get_connection(config.db_path)
        try:
            (repo_id,) = [
                r["repo_id"] for r in conn.execute(
                    "SELECT repo_id FROM repositories WHERE name = 'alpha'"
                )
            ]
            assert repo_id != "alpha"  # repo add assigns a UUID
            register_pack(conn, sha256=sha, size_bytes=len(content),
                          repo_id=repo_id)
            xorriso = MagicMock()
            xorriso.create_iso.side_effect = (
                lambda src, out, label, **kw: Path(out).write_bytes(b"iso")
            )
            orch = BurnOrchestrator(
                config, conn, xorriso, MagicMock(),
                prompt=NullOperatorPrompt(),
                allow_escrow_drift=allow_drift,
            )
            (manifest,) = orch.stage().manifests
        finally:
            conn.close()
        return manifest.staging_path

    def test_repo_add_split_then_stage_preflight_passes(
        self, tmp_path: Path
    ) -> None:
        """repo add -> password split -> stage with split=true: the preflight
        finds the split and the disc text names its K/N."""
        cfg = self._repo_add_and_split(tmp_path, split="true")
        root = self._stage_one_volume(cfg)  # must not raise SplitDriftError
        start_here = (root / "START_HERE.txt").read_text(encoding="utf-8")
        assert "YOUR PASSWORD IS SPLIT INTO 4 SHARE CARDS" in start_here
        assert "You need ANY 3 of them." in start_here
        info = (root / "PASSWORD_INFO.txt").read_text(encoding="utf-8")
        assert "password is SPLIT into 4 share cards." in info
        # One text for both files since #819 (START_HERE's "ANY").
        assert "You need ANY 3 of them.  Fewer than 3 cards do not reveal it." in info

    def test_recorded_kn_reaches_disc_text_over_config(
        self, tmp_path: Path
    ) -> None:
        """The disc text takes K/N from the recorded split, not lcsas.toml.

        Split 3-of-4, then claim 2-of-5 in the config and pass the drift
        override: the discs must still say 3-of-4.
        """
        cfg = self._repo_add_and_split(tmp_path)
        text = cfg.read_text().replace(
            "split_threshold = 3", "split_threshold = 2"
        ).replace("split_shares = 4", "split_shares = 5\nsplit = true")
        cfg.write_text(text)
        root = self._stage_one_volume(cfg, allow_drift=True)
        start_here = (root / "START_HERE.txt").read_text(encoding="utf-8")
        assert "YOUR PASSWORD IS SPLIT INTO 4 SHARE CARDS" in start_here
        assert "You need ANY 3 of them." in start_here
        info = (root / "PASSWORD_INFO.txt").read_text(encoding="utf-8")
        assert "password is SPLIT into 4 share cards." in info
        # One text for both files since #819 (START_HERE's "ANY").
        assert "You need ANY 3 of them.  Fewer than 3 cards do not reveal it." in info
        for name, text in (("START_HERE.txt", start_here),
                           ("PASSWORD_INFO.txt", info)):
            assert "split into 5" not in text.lower(), name
            assert "any 2" not in text.lower(), name

    def test_unregistered_repo_refused_before_any_share(
        self, tmp_path: Path, capsys
    ) -> None:
        cfg = _config_file(tmp_path, register=False)
        assert main(["--config", str(cfg), "init"]) == 0
        capsys.readouterr()
        out = tmp_path / "shares"
        assert main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha", "--output", str(out),
        ]) == 1
        got = capsys.readouterr()
        db = (tmp_path / "catalog.db").resolve()
        mirror = (tmp_path / "mirror").resolve()
        assert (
            f"Repository 'alpha' is not registered in the catalog at {db}. "
            f"Register it first with 'lcsas --config ... repo add alpha "
            f"{mirror}', then split again. No shares were written."
        ) in got.err
        assert not out.exists()
        assert "Wrote" not in got.out

    def test_no_catalog_refused_before_any_share(
        self, tmp_path: Path, capsys
    ) -> None:
        cfg = _config_file(tmp_path, register=False)
        out = tmp_path / "shares"
        assert main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha", "--output", str(out),
        ]) == 1
        msg = capsys.readouterr().err
        db = (tmp_path / "catalog.db").resolve()
        mirror = (tmp_path / "mirror").resolve()
        assert (
            f"No catalog at {db}, so the split would not be recorded. If the "
            f"catalog is on a drive that is not mounted, mount it and split "
            f"again. If this is a new archive, run 'lcsas --config ... init', "
            f"then 'lcsas --config ... repo add alpha {mirror}', then split "
            f"again. No shares were written."
        ) in msg
        assert not out.exists()
        # The refusal must not leave a fresh catalog behind.
        assert not (tmp_path / "catalog.db").exists()

    def test_two_repositories_with_one_name_refused(
        self, tmp_path: Path, capsys
    ) -> None:
        cfg = _config_file(tmp_path)  # registers alpha once ...
        _register_repo(tmp_path / "catalog.db", "alpha", tmp_path / "mirror")
        out = tmp_path / "shares"
        assert main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha", "--output", str(out),
        ]) == 1
        msg = capsys.readouterr().err
        assert "More than one repository in the catalog has the mirror path" in msg
        assert "No shares were written." in msg
        assert not out.exists()

    def test_unreadable_catalog_refused_before_any_share(
        self, tmp_path: Path, capsys
    ) -> None:
        """A catalog that exists but cannot be read: refused before any
        share is made (#968), where it used to split and then fail to
        record the split."""
        cfg = _config_file(tmp_path, register=False)
        (tmp_path / "catalog.db").write_bytes(b"this is not an SQLite file" * 64)
        out = tmp_path / "shares"
        assert main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha", "--output", str(out),
        ]) == 1
        msg = capsys.readouterr().err
        assert "Could not open the catalog at" in msg
        assert "No shares were written." in msg
        assert "Split succeeded but recording it in the catalog failed" not in msg
        assert not out.exists()

    def test_damaged_catalog_refused_before_any_share(
        self, tmp_path: Path, capsys, monkeypatch
    ) -> None:
        """get_connection raises RuntimeError when the catalog's integrity
        check fails.  That is a catalog that cannot be opened, so the split
        is refused before any share (#968), not main()'s "Unexpected
        error"."""
        import lcsas.db.connection as connection

        cfg = _config_file(tmp_path)  # catalog.db exists, alpha registered
        db = (tmp_path / "catalog.db").resolve()
        damage = "Catalog integrity check failed (test)"

        def _damaged(db_path: object, **_kwargs: object) -> object:
            raise RuntimeError(damage)

        monkeypatch.setattr(connection, "get_connection", _damaged)
        out = tmp_path / "shares"
        assert main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha", "--output", str(out),
        ]) == 1
        msg = capsys.readouterr().err
        assert f"Could not open the catalog at {db}: {damage}" in msg
        assert "No shares were written." in msg
        assert "Unexpected error" not in msg
        assert not out.exists()

    def test_resplit_replaces_a_record_made_under_the_name(
        self, tmp_path: Path
    ) -> None:
        from lcsas.db.connection import locked_connection
        from tests.unit.split_rows import (
            read_split_row,
            upgrade_split_rows,
            write_split_row,
        )

        cfg = _config_file(tmp_path, split_threshold=3, split_shares=4)
        db = tmp_path / "catalog.db"
        with locked_connection(db) as conn:
            write_split_row(conn, "alpha", 2, 5, 1)  # as builds before #571 did
            assert upgrade_split_rows(conn) == []
        # #1211: a recorded split, so the new split asks first: --yes.
        assert main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha", "--output", str(tmp_path / "s"),
            "--yes",
        ]) == 0
        with locked_connection(db) as conn:
            (repo_id,) = [
                r["repo_id"] for r in conn.execute(
                    "SELECT repo_id FROM repositories WHERE name = 'alpha'"
                )
            ]
            rec = read_split_row(conn, repo_id)
            legacy = read_split_row(conn, "alpha")
            rows = conn.execute("SELECT COUNT(*) FROM key_escrow").fetchone()[0]
        assert rec is not None and (rec.k, rec.n) == (3, 4)
        assert legacy is None
        assert rows == 1


# --------------------------------------------------------------------------
# Split error branches.
# --------------------------------------------------------------------------

class TestSplitErrors:
    def test_no_password_source_no_config(self, tmp_path: Path, capsys) -> None:
        assert main(["password", "split", "--repo", "alpha"]) == 1
        assert "No password source" in capsys.readouterr().err

    def test_repo_not_in_config(self, tmp_path: Path, capsys) -> None:
        cfg = _config_file(tmp_path)
        assert main([
            "--config", str(cfg), "password", "split", "--repo", "ghost",
        ]) == 1
        assert "not defined in the config" in capsys.readouterr().err

    def test_repo_has_no_password_file(self, tmp_path: Path, capsys) -> None:
        mirror = tmp_path / "mirror"
        mirror.mkdir()
        cfg = tmp_path / "lcsas.toml"
        cfg.write_text(textwrap.dedent(f"""
            [paths]
            mirror_base = "{tmp_path / 'mirror_base'}"
            staging = "{tmp_path / 'staging'}"
            catalog = "{tmp_path / 'catalog.db'}"
            [repos.alpha]
            mirror_path = "{mirror}"
        """))
        assert main([
            "--config", str(cfg), "password", "split", "--repo", "alpha",
        ]) == 1
        assert "no password_file configured" in capsys.readouterr().err

    def test_password_file_missing(self, tmp_path: Path, capsys) -> None:
        assert main([
            "password", "split", "--repo", "alpha",
            "--password-file", str(tmp_path / "nope"),
        ]) == 1
        assert "Password file does not exist" in capsys.readouterr().err

    def test_keyshare_error_surfaced(self, tmp_path: Path, capsys) -> None:
        # threshold > shares is invalid -> KeyShareError from split_secret.
        pw_file = _write_pw_file(tmp_path / "pw")
        assert main([
            "password", "split", "--repo", "alpha",
            "--threshold", "5", "--shares", "2",
            "--password-file", str(pw_file), "--output", str(tmp_path / "s"),
        ]) == 1
        assert "Could not split password" in capsys.readouterr().err

    def test_oversized_password_surfaced(self, tmp_path: Path, capsys) -> None:
        pw_file = tmp_path / "big"
        pw_file.write_bytes(b"\x01" * (0xFFFF + 5))  # no trailing \n to strip
        assert main([
            "password", "split", "--repo", "alpha",
            "--password-file", str(pw_file), "--output", str(tmp_path / "s"),
        ]) == 1
        assert "Could not split password" in capsys.readouterr().err

    def test_password_too_long_for_a_card_is_refused(
        self, tmp_path: Path, capsys,
    ) -> None:
        """#1220: lcsas-shares reads lines of up to 4095 bytes."""
        for size, fits in ((650, True), (720, False)):
            pw_file = tmp_path / f"pw{size}"
            pw_file.write_bytes(b"x" * size)
            out_dir = tmp_path / f"s{size}"
            # 1 for both: with no config the split is not recorded.
            assert main([
                "password", "split", "--repo", "alpha",
                "--password-file", str(pw_file), "--output", str(out_dir),
            ]) == 1
            assert out_dir.exists() is fits
            err = capsys.readouterr().err
            assert ("too long for share cards" in err) is not fits

    def test_missing_repo_arg_exits(self, tmp_path: Path) -> None:
        # argparse 'required=True' -> SystemExit(2).
        with pytest.raises(SystemExit):
            main(["password", "split", "--password-file", str(tmp_path / "x")])


# --------------------------------------------------------------------------
# Combine error branches + stdin path.
# --------------------------------------------------------------------------

def _assert_stdout_clean(capsys: pytest.CaptureFixture[str], message: str) -> Any:
    """stdout is the password channel of `password combine`: on failure it stays
    empty and the message is on stderr."""
    captured = capsys.readouterr()
    assert captured.out == ""
    assert message in captured.err
    return captured


class TestCombineErrors:
    def _make_shares(self, tmp_path: Path) -> list[Path]:
        pw_file = _write_pw_file(tmp_path / "pw")
        out = tmp_path / "shares"
        main([
            "password", "split", "--repo", "alpha",
            "--threshold", "2", "--shares", "5",
            "--password-file", str(pw_file), "--output", str(out),
        ])
        return _share_mnemonic_files(out)

    def test_no_shares_supplied(self, tmp_path: Path, capsys, monkeypatch) -> None:
        # No --share-file and empty stdin.
        import io
        monkeypatch.setattr("sys.stdin", io.StringIO(""))
        assert main(["password", "combine"]) == 1
        _assert_stdout_clean(capsys, "No shares supplied")

    def test_under_threshold_fails(self, tmp_path: Path, capsys) -> None:
        mfiles = self._make_shares(tmp_path)
        capsys.readouterr()  # drop the split's output
        assert main(["password", "combine", "--share-file", str(mfiles[0])]) == 1
        _assert_stdout_clean(capsys, "Could not reconstruct")

    def test_corrupted_share_fails(self, tmp_path: Path, capsys) -> None:
        mfiles = self._make_shares(tmp_path)
        capsys.readouterr()  # drop the split's output
        bad = tmp_path / "bad.txt"
        words = mfiles[1].read_text().strip().split()
        words[3] = "zzzzzz"  # not a valid wordlist word
        bad.write_text(" ".join(words))
        assert main([
            "password", "combine",
            "--share-file", str(mfiles[0]),
            "--share-file", str(bad),
        ]) == 1
        # A non-wordlist token poisons the line, so no complete share is
        # extracted; the line is nearly all share words, so it is kept and
        # the per-share check names the bad word (rc 1) before
        # reconstruction, as the C combiner does.  (#797: this was
        # "found 0 share words" before.) [KEY-01]
        captured = _assert_stdout_clean(capsys, "failed individual validation")
        assert f"share ({bad}): word 4 'zzzzzz' is not a share word" in captured.err

    def test_foreign_share_set_fails(self, tmp_path: Path, capsys) -> None:
        mine = self._make_shares(tmp_path)
        # A second, independent split -> different identifier.
        pw2 = _write_pw_file(tmp_path / "pw2", b"another-secret")
        out2 = tmp_path / "shares2"
        main([
            "password", "split", "--repo", "beta",
            "--threshold", "2", "--shares", "5",
            "--password-file", str(pw2), "--output", str(out2),
        ])
        foreign = _share_mnemonic_files(out2, "beta")
        capsys.readouterr()  # drop the splits' output
        assert main([
            "password", "combine",
            "--share-file", str(mine[0]),
            "--share-file", str(foreign[0]),
        ]) == 1
        _assert_stdout_clean(capsys, "Could not reconstruct")

    def test_share_file_missing(self, tmp_path: Path, capsys) -> None:
        assert main([
            "password", "combine", "--share-file", str(tmp_path / "nope.txt"),
        ]) == 1
        _assert_stdout_clean(capsys, "Share file does not exist")

    def test_blank_share_file_rejected(
        self, tmp_path: Path, capsys
    ) -> None:
        # A blank --share-file holds zero share words: the extractor names
        # the file and says no share words were found in it (#844) rather
        # than silently skipping it. [KEY-01]
        blank = tmp_path / "blank.txt"
        blank.write_text("   \n")
        assert main(["password", "combine", "--share-file", str(blank)]) == 1
        _assert_stdout_clean(capsys, "no share words were found in this file")

    def test_stdout_holds_only_the_password_subprocess(self, tmp_path: Path) -> None:
        """A real `lcsas password combine` process, stdout and stderr captured
        apart: on failure stdout is empty and the error is on stderr; with
        --output stdout is empty; otherwise stdout is exactly the password."""
        import subprocess
        import sys

        mfiles = self._make_shares(tmp_path)
        bad = tmp_path / "bad.txt"
        words = mfiles[1].read_text().split()
        words[3] = "zzzzzz"
        bad.write_text(" ".join(words) + "\n")
        env = dict(os.environ)
        env["PYTHONPATH"] = (
            str(Path(__file__).resolve().parents[2] / "src")
            + os.pathsep + env.get("PYTHONPATH", "")
        )

        def run(*args: str) -> subprocess.CompletedProcess[bytes]:
            return subprocess.run(
                [sys.executable, "-m", "lcsas.cli.main", "password", "combine", *args],
                capture_output=True, env=env, timeout=120, check=False,
                stdin=subprocess.DEVNULL,
            )

        # Too few shares: fails at the rebuild.
        proc = run("--share-file", str(mfiles[0]))
        assert proc.returncode == 1
        assert proc.stdout == b""
        assert b"Could not reconstruct the password" in proc.stderr
        # A mistyped share: fails at the per-share check.
        proc = run("--share-file", str(mfiles[0]), "--share-file", str(bad))
        assert proc.returncode == 1
        assert proc.stdout == b""
        assert b"word 4 'zzzzzz' is not a share word" in proc.stderr
        assert b"failed individual validation" in proc.stderr
        # A missing file.
        proc = run("--share-file", str(tmp_path / "nope.txt"))
        assert proc.returncode == 1
        assert proc.stdout == b""
        assert b"Share file does not exist" in proc.stderr
        # Success to a file: nothing on stdout.
        out = tmp_path / "pw-out"
        proc = run(
            "--share-file", str(mfiles[0]), "--share-file", str(mfiles[2]),
            "--output", str(out),
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout == b""
        assert out.read_bytes() == PASSWORD
        # Success to stdout: the password, byte for byte, and nothing else.
        proc = run("--share-file", str(mfiles[0]), "--share-file", str(mfiles[2]))
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout == PASSWORD

    def test_combine_from_stdin(self, tmp_path: Path, capsys, monkeypatch) -> None:
        import io
        mfiles = self._make_shares(tmp_path)
        stdin = "\n".join([
            mfiles[0].read_text().strip(),
            "",  # blank line is skipped
            mfiles[2].read_text().strip(),
        ]) + "\n"
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        capsys.readouterr()  # drop the split's stdout
        assert main(["password", "combine"]) == 0
        out = capsys.readouterr().out
        assert out.encode("utf-8", "surrogateescape") == PASSWORD


# --------------------------------------------------------------------------
# Router / usage branches.
# --------------------------------------------------------------------------

class TestKeyRouter:
    def test_key_no_subcommand(self, capsys) -> None:
        assert main(["password"]) == 2
        assert "Usage: lcsas password" in capsys.readouterr().err


# --------------------------------------------------------------------------
# _write_private_file refuses to clobber an existing file.
# --------------------------------------------------------------------------

class TestWritePrivateFile:
    def test_refuses_existing(self, tmp_path: Path) -> None:
        from lcsas.cli.main import _write_private_file
        from lcsas.exceptions import InputError

        target = tmp_path / "exists"
        target.write_bytes(b"old")
        with pytest.raises(InputError, match="never overwritten"):
            _write_private_file(target, b"new")
        assert target.read_bytes() == b"old"


# --------------------------------------------------------------------------
# Password <-> SLIP-0039 master-secret codec (kept in THIS file so the
# documented gate command, which runs only this file, covers codec.py 100%).
# --------------------------------------------------------------------------

class TestCodecRoundTrip:
    @pytest.mark.parametrize(
        "pw",
        [
            b"",                       # empty
            b"x",                      # 1 byte (odd body -> pad)
            b"odd",                    # 3 bytes
            b"even",                   # 4 bytes
            b"x" * 12,                 # body 14 -> exactly the 14-byte case
            b"x" * 14,                 # body 16
            b"x" * 16,                 # >16
            b"\x00\x01\x02\xff\x00",   # interior + leading/trailing zero bytes
            b"long" * 300,             # > 1KB
        ],
    )
    def test_roundtrip(self, pw: bytes) -> None:
        assert decode_master_secret(encode_master_secret(pw)) == pw

    def test_output_even_and_min_16(self) -> None:
        for pw in (b"", b"x", b"abc", b"a" * 13, b"a" * 100):
            ms = encode_master_secret(pw)
            assert len(ms) % 2 == 0
            assert len(ms) >= 16

    def test_body_14_pads_to_16(self) -> None:
        assert len(encode_master_secret(b"x" * 12)) == 16  # 2+12 body -> 16

    def test_body_16_stays_16(self) -> None:
        assert len(encode_master_secret(b"x" * 14)) == 16  # 2+14 body, already ok

    def test_odd_body_pads_even(self) -> None:
        assert len(encode_master_secret(b"x" * 15)) == 18  # 2+15=17 -> 18

    def test_max_length_ok(self) -> None:
        pw = b"\x00" * 0xFFFF
        assert decode_master_secret(encode_master_secret(pw)) == pw


class TestCodecErrors:
    def test_oversized_raises(self) -> None:
        with pytest.raises(KeyShareError, match="too long"):
            encode_master_secret(b"\x00" * (0xFFFF + 1))

    def test_decode_too_short_for_prefix(self) -> None:
        with pytest.raises(KeyShareError, match="too short"):
            decode_master_secret(b"\x00")

    def test_decode_empty_too_short(self) -> None:
        with pytest.raises(KeyShareError, match="too short"):
            decode_master_secret(b"")

    def test_decode_truncated_overruns(self) -> None:
        ms = (10).to_bytes(2, "big") + b"abc"  # claims 10, carries 3
        with pytest.raises(KeyShareError, match="corrupt or truncated"):
            decode_master_secret(ms)


class TestEntryPointExitCode:
    """Regression: `python -m lcsas` must propagate the handler's exit code.

    `src/lcsas/__main__.py` previously called `main()` without `sys.exit(...)`,
    so a failing command (e.g. `password combine` with too few shares) silently
    exited 0 under `python -m`.
    """

    def _run(self, args: list[str], stdin: str = "") -> int:
        import os
        import subprocess
        import sys
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")}
        return subprocess.run(
            [sys.executable, "-m", "lcsas", *args],
            input=stdin, text=True, capture_output=True, env=env,
        ).returncode

    def test_combine_no_shares_exits_nonzero(self) -> None:
        assert self._run(["password", "combine"], stdin="") != 0

    def test_combine_insufficient_shares_exits_nonzero(self, tmp_path: Path) -> None:
        # one valid share from a real 2-of-5 split is below threshold
        from lcsas.keyshare import split_secret
        from lcsas.keyshare.codec import encode_master_secret
        share = split_secret(encode_master_secret(b"pw12345678"), 2, 5)[0]
        f = tmp_path / "s.txt"
        f.write_text(share, encoding="utf-8")
        assert self._run(["password", "combine", "--share-file", str(f)]) != 0


# --------------------------------------------------------------------------
# KEY-03: verify-at-split + `lcsas password verify` drill.
# --------------------------------------------------------------------------


class TestSplitVerifiesAtWrite:
    def test_split_roundtrip_verifies(
        self, tmp_path: Path, capsys, monkeypatch
    ) -> None:
        """A corrupted written card is caught by the post-write recombine."""
        import lcsas.cli.commands.key as cli
        from lcsas.keyshare import is_mnemonic_line

        real_write = cli._write_private_file

        def corrupting_write(path: Path, data: bytes) -> None:
            # On exactly one card, swap one mnemonic word for a different
            # wordlist word so the card still parses as 20 share words but
            # no longer reconstructs the password (RS1024 checksum breaks).
            if path.name.endswith("-share-1-card.txt"):
                lines = data.decode("utf-8").splitlines()
                for i, ln in enumerate(lines):
                    if is_mnemonic_line(ln):
                        words = ln.split()
                        words[0] = "zero" if words[0] != "zero" else "academic"
                        lines[i] = "  " + " ".join(words)
                        break
                data = ("\n".join(lines) + "\n").encode("utf-8")
            real_write(path, data)

        monkeypatch.setattr(cli, "_write_private_file", corrupting_write)
        out = tmp_path / "shares"
        rc = main([
            "password", "split", "--repo", "alpha", "--allow-unchecked-password",
            "--threshold", "2", "--shares", "5",
            "--password-file", str(_write_pw_file(tmp_path / "pw")),
            "--output", str(out),
        ])
        assert rc == 1
        captured = capsys.readouterr()
        assert "FAILED VERIFICATION" in captured.err
        assert "Wrote" not in captured.out

    def test_split_rejects_wrong_repo_password(
        self, tmp_path: Path, capsys
    ) -> None:
        # keys/ unlockable only by a DIFFERENT password than the pw file.
        cfg = _config_file(tmp_path, keys_password=b"the-REAL-password")
        out = tmp_path / "shares"
        rc = main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha",
            "--output", str(out),
        ])
        assert rc == 1
        err = capsys.readouterr().err
        assert "does NOT unlock repository 'alpha'" in err
        assert "keys" in err
        assert "--allow-unchecked-password" in err
        assert not out.exists() or not list(out.glob("*"))

    def test_split_no_verify_repo_skips_unlock(
        self, tmp_path: Path, capsys, caplog
    ) -> None:
        cfg = _config_file(tmp_path, keys_password=b"the-REAL-password")
        out = tmp_path / "shares"
        rc = main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha",
            "--allow-unchecked-password", "--output", str(out),
        ])
        assert rc == 0
        assert "Wrote" in capsys.readouterr().out
        assert "Skipping repo-unlock check" in caplog.text

    def test_split_fails_closed_when_keys_dir_missing(
        self, tmp_path: Path, capsys
    ) -> None:
        cfg = _config_file(tmp_path, keys_password=None)  # no keys/
        out = tmp_path / "shares"
        rc = main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha",
            "--output", str(out),
        ])
        assert rc == 1
        err = capsys.readouterr().err
        assert "keys directory not found" in err
        assert str(tmp_path / "mirror" / "keys") in err
        assert not out.exists() or not list(out.glob("*"))

    # #481: a damaged key file in the mirror is not a wrong password.
    _BAD_KEY = b'{"salt": "abc", "N": 1024, "r": 8, "p": 1, "data": "AAAA"}'

    def test_split_corrupt_keys_are_not_called_a_wrong_password(
        self, tmp_path: Path, capsys
    ) -> None:
        cfg = _config_file(tmp_path)
        keys_dir = tmp_path / "mirror" / "keys"
        for kf in keys_dir.iterdir():
            kf.write_bytes(self._BAD_KEY)
        out = tmp_path / "shares"
        rc = main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha",
            "--output", str(out),
        ])
        assert rc == 1
        err = capsys.readouterr().err
        assert "unreadable or corrupt" in err
        assert "does NOT unlock" not in err
        assert "--allow-unchecked-password" in err
        assert not out.exists() or not list(out.glob("*"))

    def test_split_skips_a_corrupt_key_ahead_of_the_good_one(
        self, tmp_path: Path, capsys
    ) -> None:
        cfg = _config_file(tmp_path)
        (tmp_path / "mirror" / "keys" / ("00" * 32)).write_bytes(self._BAD_KEY)
        out = tmp_path / "shares"
        rc = main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha",
            "--output", str(out),
        ])
        assert rc == 0
        assert "Wrote" in capsys.readouterr().out

    def test_split_wrong_password_also_names_the_corrupt_key(
        self, tmp_path: Path, capsys
    ) -> None:
        cfg = _config_file(tmp_path, keys_password=b"the-REAL-password")
        (tmp_path / "mirror" / "keys" / ("00" * 32)).write_bytes(self._BAD_KEY)
        rc = main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha",
            "--output", str(tmp_path / "shares"),
        ])
        assert rc == 1
        err = capsys.readouterr().err
        assert "does NOT unlock repository 'alpha' (1 key file(s) checked" in err
        assert "1 more could not be read" in err
        assert "00" * 32 in err

    @pytest.mark.parametrize("command", ["card", "verify", "split"])
    def test_a_stray_file_is_not_a_damaged_key_file(
        self, tmp_path: Path, capsys, command: str,
    ) -> None:
        """#1220 (security-2): with a wrong password and a stray file in
        keys/, the owner was sent to repair the mirror's keys/."""
        cfg = _config_file(tmp_path, keys_password=b"the-REAL-password")
        keys = tmp_path / "mirror" / "keys"
        for stray in (".DS_Store", "Thumbs.db", KEY0 + ".bak"):
            (keys / stray).write_bytes(b"not a key")
        extra = {"card": [], "split": ["--output", str(tmp_path / "s")],
                 "verify": ["--password-file", str(tmp_path / "alpha.pw")]}
        assert main(["--config", str(cfg), "password", command, "--repo",
                     "alpha", *extra[command]]) == 1
        err = capsys.readouterr().err
        assert "does NOT unlock repository 'alpha' (1 key file(s) checked" in err
        assert "could not be read" not in err
        assert "Repair" not in err
        assert "Thumbs.db" not in err

    def test_only_stray_files_is_no_key_file(
        self, tmp_path: Path, capsys,
    ) -> None:
        cfg = _config_file(tmp_path, keys_password=None)
        keys = tmp_path / "mirror" / "keys"
        keys.mkdir()
        (keys / ".DS_Store").write_bytes(b"not a key")
        (keys / "Thumbs.db").write_bytes(b"not a key")
        assert main(["--config", str(cfg), "password", "verify", "--repo",
                     "alpha", "--password-file",
                     str(tmp_path / "alpha.pw")]) == 1
        assert f"no key files under {keys}" in capsys.readouterr().err
        # The card is made, and says that nothing was checked.
        assert main(["--config", str(cfg), "password", "card"]) == 0
        said = capsys.readouterr()
        assert f"{keys} holds no key file" in said.err

    def test_split_password_file_only_warns_unverified(
        self, tmp_path: Path, caplog
    ) -> None:
        out = tmp_path / "shares"
        rc = main([
            "password", "split", "--repo", "alpha",
            "--password-file", str(_write_pw_file(tmp_path / "pw")),
            "--output", str(out),
        ])
        assert rc == 1  # #1087: no config, so not recorded
        assert "NOT verified against any repository" in caplog.text


class TestCardsNameTheArchive:
    """#1220: a card found in a drawer says whose archive it is for."""

    @staticmethod
    def _split(tmp_path: Path, survivability: str) -> tuple[Path, list[Path]]:
        cfg = _config_file(tmp_path, split="true", split_threshold=2,
                           split_shares=3)
        cfg.write_text(cfg.read_text() + "[survivability]\n" + survivability)
        out = tmp_path / "shares"
        assert main(["--config", str(cfg), "password", "split", "--repo",
                     "alpha", "--output", str(out)]) == 0
        return cfg, _share_card_files(out)

    def test_split_and_card_print_the_owner_and_the_archive(
        self, tmp_path: Path, capsys,
    ) -> None:
        cfg, cards = self._split(
            tmp_path, 'archive_owner = "Ann Example"\n'
                      'archive_description = "Family photos"\n')
        for card in cards:
            lines = card.read_text(encoding="utf-8").splitlines()
            assert "Owner      : Ann Example" in lines
            assert "Archive    : Family photos" in lines
        capsys.readouterr()
        assert main(["--config", str(cfg), "password", "card"]) == 0
        lines = capsys.readouterr().out.splitlines()
        assert "Owner         : Ann Example" in lines
        assert "Archive       : Family photos" in lines

    def test_a_placeholder_is_left_out_and_not_refused(
        self, tmp_path: Path, capsys,
    ) -> None:
        cfg, cards = self._split(
            tmp_path, 'archive_owner = "EDIT ME: your full name"\n'
                      'archive_description = ""\n')
        capsys.readouterr()
        assert main(["--config", str(cfg), "password", "card"]) == 0
        for text in (cards[0].read_text(encoding="utf-8"),
                     capsys.readouterr().out):
            assert "EDIT ME" not in text
            assert "Owner  " not in text
            assert "Archive  " not in text

    @pytest.mark.parametrize("old_card", [False, True])
    def test_record_existing_reads_a_new_card_and_an_old_one(
        self, tmp_path: Path, capsys, old_card: bool,
    ) -> None:
        cfg, cards = self._split(
            tmp_path, 'archive_owner = "Ann Example"\n'
                      'archive_description = "academic acid acne acquire"\n')
        card = cards[0]
        if old_card:  # as rc17 printed it
            card.write_text("".join(
                ln for ln in card.read_text(encoding="utf-8")
                .splitlines(keepends=True)
                if not ln.startswith(("Owner  ", "Archive  "))),
                encoding="utf-8")
        assert main(["--config", str(cfg), "password", "unsplit", "--repo",
                     "alpha", "--yes"]) == 0
        capsys.readouterr()
        assert main(["--config", str(cfg), "password", "split", "--repo",
                     "alpha", "--record-existing", "--share-file",
                     str(card)]) == 0
        assert ("Recorded the existing 2-of-3 split of repository 'alpha'"
                in capsys.readouterr().out)


class TestCardStamps:
    def test_card_carries_split_date_and_id(self, tmp_path: Path) -> None:
        import re

        def split_into(out: Path) -> list[Path]:
            main([
                "password", "split", "--repo", "alpha", "--allow-unchecked-password",
                "--threshold", "2", "--shares", "5",
                "--password-file", str(_write_pw_file(tmp_path / "pw",
                                                      trailing_nl=False)),
                "--output", str(out),
            ])
            return _share_card_files(out)

        cards_a = split_into(tmp_path / "a")
        ids_a = set()
        for c in cards_a:
            text = c.read_text()
            assert re.search(r"^Split on   : \d{4}-\d\d-\d\d$", text,
                             re.MULTILINE)
            m = re.search(r"^Split ID   : (\d{5})$", text, re.MULTILINE)
            assert m
            ids_a.add(m.group(1))
        # All N cards of one split share one identifier.
        assert len(ids_a) == 1

        cards_b = split_into(tmp_path / "b")
        m_b = re.search(r"^Split ID   : (\d{5})$", cards_b[0].read_text(),
                        re.MULTILINE)
        assert m_b
        # Two independent splits almost certainly differ.
        assert m_b.group(1) != ids_a.pop()

    def test_stamped_cards_still_combine(self, tmp_path: Path, capsys) -> None:
        out = tmp_path / "shares"
        main([
            "password", "split", "--repo", "alpha", "--allow-unchecked-password",
            "--password-file", str(_write_pw_file(tmp_path / "pw")),
            "--output", str(out),
        ])
        capsys.readouterr()
        cards = _share_card_files(out)
        rc = main([
            "password", "combine",
            "--share-file", str(cards[0]),
            "--share-file", str(cards[1]),
        ])
        assert rc == 0
        assert capsys.readouterr().out.encode() == PASSWORD


class TestKeyVerify:
    def test_key_verify_ok_path(self, tmp_path: Path, capsys) -> None:
        cfg = _config_file(tmp_path)  # keys/ unlockable by PASSWORD
        out = tmp_path / "shares"
        main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha",
            "--output", str(out),
        ])
        capsys.readouterr()
        cards = _share_card_files(out)
        rc = main([
            "--config", str(cfg),
            "password", "verify", "--repo", "alpha",
            "--share-file", str(cards[0]), "--share-file", str(cards[1]),
        ])
        assert rc == 0
        assert "OK:" in capsys.readouterr().out

    def test_key_verify_prefix_typed_cards(self, tmp_path: Path, capsys) -> None:
        """#797: cards typed as 4-letter prefixes verify too."""
        cfg = _config_file(tmp_path)  # keys/ unlockable by PASSWORD
        out = tmp_path / "shares"
        main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha",
            "--output", str(out),
        ])
        capsys.readouterr()
        typed = []
        for i, card in enumerate(_share_card_files(out)[:2]):
            lines = card.read_text().splitlines()
            idx = next(
                n for n, ln in enumerate(lines) if "THE SHARE WORDS" in ln
            ) + 1
            lines[idx] = "  " + " ".join(w[:4] for w in lines[idx].split())
            f = tmp_path / f"typed-{i}.txt"
            f.write_text("\n".join(lines) + "\n")
            typed.append(f)
        rc = main([
            "--config", str(cfg),
            "password", "verify", "--repo", "alpha",
            "--share-file", str(typed[0]), "--share-file", str(typed[1]),
        ])
        assert rc == 0
        assert "OK:" in capsys.readouterr().out

    def test_key_verify_password_file_ok(self, tmp_path: Path, capsys) -> None:
        cfg = _config_file(tmp_path)
        rc = main([
            "--config", str(cfg),
            "password", "verify", "--repo", "alpha",
            "--password-file", str(tmp_path / "alpha.pw"),
        ])
        assert rc == 0
        assert "OK: the password unlocks 'alpha'" in capsys.readouterr().out

    def test_key_verify_does_not_count_a_stray_file(
        self, tmp_path: Path, capsys
    ) -> None:
        """#1220: a file beside the key files is no key file."""
        cfg = _config_file(tmp_path)
        keys = tmp_path / "mirror" / "keys"
        [key] = keys.iterdir()
        key.rename(keys / ("ab" * 32))
        (keys / ".DS_Store").write_bytes(b"not a key")
        rc = main([
            "--config", str(cfg),
            "password", "verify", "--repo", "alpha",
            "--password-file", str(tmp_path / "alpha.pw"),
        ])
        assert rc == 0
        assert "(1 key file(s) checked" in capsys.readouterr().out

    def test_key_verify_names_the_other_key_files(
        self, tmp_path: Path, capsys
    ) -> None:
        """#1220: a key file nobody remembers is another password."""
        cfg = _config_file(tmp_path)
        verify = ["--config", str(cfg), "password", "verify", "--repo",
                  "alpha", "--password-file", str(tmp_path / "alpha.pw")]
        assert main(verify) == 0
        assert "key files" not in capsys.readouterr().err
        other = "0b" * 32
        _make_key_file(tmp_path / "mirror" / "keys", b"another one", other)
        assert main(verify) == 0
        got = capsys.readouterr()
        assert "OK: the password unlocks 'alpha'" in got.out
        assert ("Repository 'alpha' has 2 key files, and every disc carries "
                f"them all. This password does not open 1 of them: {other}."
                ) in got.err
        assert (f"--password-file {tmp_path / 'alpha.pw'} key remove ID"
                ) in got.err

    def test_key_verify_of_an_old_password_never_offers_the_key_in_use(
        self, tmp_path: Path, capsys
    ) -> None:
        """#1220: the key file the old password does not open is the one
        backups and lcsas use."""
        cfg = _config_file(tmp_path)
        keys = tmp_path / "mirror" / "keys"
        (in_use,) = [p.name for p in keys.iterdir()]
        old, third = "0b" * 32, "0c" * 32
        _make_key_file(keys, b"the old password", old)
        old_file = _write_pw_file(tmp_path / "old.pw", pw=b"the old password")
        verify = ["--config", str(cfg), "password", "verify", "--repo",
                  "alpha", "--password-file", str(old_file)]
        assert main(verify) == 0
        err = capsys.readouterr().err
        assert (f"This password opens {old}, and the password in use, in "
                f"{tmp_path / 'alpha.pw'}, does not: it opens {in_use}. "
                "Remove neither until password_file holds the password you "
                "keep.") in err
        assert "key remove" not in err
        # One that neither opens may go: with the password in use.
        _make_key_file(keys, b"another one", third)
        assert main(verify) == 0
        err = capsys.readouterr().err
        assert f"Neither password opens 1 of them: {third}." in err
        assert (f"--password-file {tmp_path / 'alpha.pw'} key remove ID"
                ) in err
        assert str(old_file) not in err

    def test_key_verify_gives_no_removal_command_without_the_password_in_use(
        self, tmp_path: Path, capsys
    ) -> None:
        """#1220: password_file opens nothing, so no command can use it."""
        cfg = _config_file(tmp_path)
        good = _write_pw_file(tmp_path / "good.pw")
        _write_pw_file(tmp_path / "alpha.pw", pw=b"opens nothing")
        other = "0b" * 32
        _make_key_file(tmp_path / "mirror" / "keys", b"another one", other)
        assert main(["--config", str(cfg), "password", "verify", "--repo",
                     "alpha", "--password-file", str(good)]) == 0
        err = capsys.readouterr().err
        assert f"This password does not open 1 of them: {other}." in err
        assert "key remove" not in err
        assert "set password_file to the password you keep" in err

    def test_key_verify_detects_stale_shares(
        self, tmp_path: Path, capsys
    ) -> None:
        # Split against a keys/ for PASSWORD, then "re-key": replace keys/
        # with one derived from a different password.  The old cards no
        # longer unlock.
        cfg = _config_file(tmp_path)
        out = tmp_path / "shares"
        main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha",
            "--output", str(out),
        ])
        capsys.readouterr()
        cards = _share_card_files(out)

        keys_dir = tmp_path / "mirror" / "keys"
        for kf in keys_dir.iterdir():
            kf.unlink()
        _make_key_file(keys_dir, b"rotated-new-password")

        rc = main([
            "--config", str(cfg),
            "password", "verify", "--repo", "alpha",
            "--share-file", str(cards[0]), "--share-file", str(cards[1]),
        ])
        assert rc != 0
        assert "does NOT unlock repository 'alpha'" in capsys.readouterr().err

    def test_key_verify_reconstruction_failure(
        self, tmp_path: Path, capsys
    ) -> None:
        cfg = _config_file(tmp_path)
        out = tmp_path / "shares"
        main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha",
            "--output", str(out),
        ])
        capsys.readouterr()
        cards = _share_card_files(out)
        # One card is below threshold (K=2) → reconstruction fails.
        rc = main([
            "--config", str(cfg),
            "password", "verify", "--repo", "alpha",
            "--share-file", str(cards[0]),
        ])
        assert rc != 0
        assert "Reconstruction failed" in capsys.readouterr().err

    def test_key_verify_requires_config(self, tmp_path: Path, capsys) -> None:
        rc = main(["password", "verify", "--repo", "alpha",
                   "--password-file", str(tmp_path / "x")])
        assert rc == 1
        assert "A config is required for" in capsys.readouterr().err

    def test_key_verify_requires_exactly_one_source(
        self, tmp_path: Path, capsys
    ) -> None:
        cfg = _config_file(tmp_path)
        # Neither source.
        rc = main(["--config", str(cfg), "password", "verify", "--repo", "alpha"])
        assert rc == 2
        assert "EITHER" in capsys.readouterr().err
        # Both sources.
        out = tmp_path / "shares"
        main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha",
            "--output", str(out),
        ])
        capsys.readouterr()
        cards = _share_card_files(out)
        rc = main([
            "--config", str(cfg),
            "password", "verify", "--repo", "alpha",
            "--password-file", str(tmp_path / "alpha.pw"),
            "--share-file", str(cards[0]),
        ])
        assert rc == 2
        assert "EITHER" in capsys.readouterr().err

    def test_key_verify_unknown_repo(self, tmp_path: Path, capsys) -> None:
        cfg = _config_file(tmp_path)
        rc = main([
            "--config", str(cfg),
            "password", "verify", "--repo", "ghost",
            "--password-file", str(tmp_path / "alpha.pw"),
        ])
        assert rc == 1
        assert "not defined in the config" in capsys.readouterr().err

    def test_key_router_lists_verify(self, capsys) -> None:
        assert main(["password"]) == 2
        assert "verify" in capsys.readouterr().err


# --------------------------------------------------------------------------
# KEY-09: password card (`lcsas password card`)
# --------------------------------------------------------------------------

class TestKeyCard:
    def test_key_card_renders(self, tmp_path: Path, capsys) -> None:
        cfg = _config_file(tmp_path, label_prefix='"FAMILY"')
        # password_hints lives in [survivability]; append it.
        cfg.write_text(
            cfg.read_text()
            + '[survivability]\npassword_hints = "Safe at home; bank box #7"\n'
        )
        rc = main([
            "--config", str(cfg),
            "password", "card", "--repo", "alpha",
        ])
        assert rc == 0
        out = capsys.readouterr().out
        # Card carries the repo name, password file name, hints, a date, and code.
        assert "alpha" in out
        assert "alpha.pw" in out          # repo_cfg.password_file.name
        assert "Safe at home; bank box #7" in out
        assert "FAMILY_*" in out
        # ISO date is present.
        import datetime
        assert datetime.date.today().isoformat() in out
        # 4-char check code = first 4 hex of SHA-256(PASSWORD).
        expected_code = hashlib.sha256(PASSWORD).hexdigest()[:4]
        assert expected_code in out
        assert "Check code" in out
        # The password itself is NEVER printed.
        assert PASSWORD.decode("latin-1") not in out
        assert "correct horse" not in out

    def test_key_card_no_check_code(self, tmp_path: Path, capsys) -> None:
        cfg = _config_file(tmp_path)
        rc = main([
            "--config", str(cfg),
            "password", "card", "--repo", "alpha", "--no-check-code",
        ])
        assert rc == 0
        out = capsys.readouterr().out
        assert "TRANSCRIPTION CHECK CODE" not in out
        expected_code = hashlib.sha256(PASSWORD).hexdigest()[:4]
        assert expected_code not in out

    def test_key_card_single_repo_no_flag(self, tmp_path: Path, capsys) -> None:
        cfg = _config_file(tmp_path)
        rc = main(["--config", str(cfg), "password", "card"])
        assert rc == 0
        assert "alpha" in capsys.readouterr().out

    def test_key_card_to_file_mode_0600(self, tmp_path: Path) -> None:
        cfg = _config_file(tmp_path)
        out_file = tmp_path / "card.txt"
        rc = main([
            "--config", str(cfg),
            "password", "card", "--repo", "alpha", "--output", str(out_file),
        ])
        assert rc == 0
        assert out_file.exists()
        assert (os.stat(out_file).st_mode & 0o777) == 0o600

    def test_key_card_requires_config(self, capsys) -> None:
        rc = main(["password", "card", "--repo", "alpha"])
        assert rc == 1
        assert "config" in capsys.readouterr().err.lower()

    def test_key_card_unknown_repo(self, tmp_path: Path, capsys) -> None:
        cfg = _config_file(tmp_path)
        rc = main(["--config", str(cfg), "password", "card", "--repo", "ghost"])
        assert rc == 1
        assert "not defined in the config" in capsys.readouterr().err

    def test_key_card_check_mode(self, tmp_path: Path, capsys) -> None:
        pw_file = _write_pw_file(tmp_path / "typed.pw")
        code = hashlib.sha256(PASSWORD).hexdigest()[:4]
        # Correct transcription -> MATCH, rc 0.
        rc = main([
            "password", "card", "--check", str(pw_file), "--code", code,
        ])
        assert rc == 0
        assert "MATCH" in capsys.readouterr().out

    def test_key_card_check_mismatch(self, tmp_path: Path, capsys) -> None:
        # One-char typo in the typed password file.
        typo = PASSWORD[:-1] + bytes([PASSWORD[-1] ^ 0x01])
        pw_file = _write_pw_file(tmp_path / "typed.pw", pw=typo)
        code = hashlib.sha256(PASSWORD).hexdigest()[:4]
        rc = main([
            "password", "card", "--check", str(pw_file), "--code", code,
        ])
        assert rc == 1
        assert "MISMATCH" in capsys.readouterr().out

    def test_key_card_check_requires_code(self, tmp_path: Path, capsys) -> None:
        pw_file = _write_pw_file(tmp_path / "typed.pw")
        rc = main(["password", "card", "--check", str(pw_file)])
        assert rc == 2
        assert "--code" in capsys.readouterr().err

    def test_key_card_check_missing_file(self, tmp_path: Path, capsys) -> None:
        rc = main([
            "password", "card", "--check", str(tmp_path / "nope.pw"),
            "--code", "abcd",
        ])
        assert rc == 1
        assert "does not exist" in capsys.readouterr().err

    def test_key_card_code_without_check(self, capsys) -> None:
        rc = main(["password", "card", "--code", "abcd"])
        assert rc == 2
        assert "--check" in capsys.readouterr().err

    def test_key_card_missing_password_file(self, tmp_path: Path, capsys) -> None:
        cfg = _config_file(tmp_path)
        # Remove the configured password file so the check-code path errors.
        (tmp_path / "alpha.pw").unlink()
        rc = main(["--config", str(cfg), "password", "card", "--repo", "alpha"])
        assert rc == 1
        assert "does not exist" in capsys.readouterr().err

    def test_key_card_router_lists_card(self, capsys) -> None:
        assert main(["password"]) == 2
        assert "card" in capsys.readouterr().err


class TestPerRepoDefaults:
    """#587: `password split` takes K/N from the repository's own table."""

    def test_repo_table_kn_is_the_default(self, tmp_path: Path, capsys) -> None:
        cfg = _config_file(tmp_path)  # [repos.alpha] is the last table
        with cfg.open("a") as f:
            f.write("split_threshold = 3\nsplit_shares = 4\n")
        out = tmp_path / "shares"
        assert main([
            "--config", str(cfg),
            "password", "split", "--repo", "alpha", "--output", str(out),
        ]) == 0
        assert len(_share_mnemonic_files(out)) == 4
        captured = capsys.readouterr()
        assert "under [repos.alpha] in lcsas.toml" in captured.out
        assert "split_threshold = 3" in captured.out
