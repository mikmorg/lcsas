"""#1299: ``config check`` warns of a password file other users can read."""

from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.cli.commands.config import _others_can_read


@pytest.fixture
def password(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A password file in a folder anyone can enter.  pytest's own folders
    above it are private, so only the last folder is looked at."""
    folder = tmp_path / "passwords"
    folder.mkdir()
    folder.chmod(0o755)
    path = folder / "photos.txt"
    path.write_text("secret\n")
    monkeypatch.setattr("lcsas.cli.commands.config._folders_above",
                        lambda file: [file.parent])
    return path


@pytest.mark.parametrize(("mode", "said"), [
    (0o644, "0644"), (0o640, "0640"), (0o604, "0604"),
    (0o600, None), (0o400, None), (0o622, None),
])
def test_a_file_others_can_read_is_named(
    password: Path, mode: int, said: str | None,
) -> None:
    password.chmod(mode)
    assert _others_can_read(password) == said


def test_a_private_folder_protects_it(password: Path) -> None:
    password.chmod(0o644)
    password.parent.chmod(0o700)
    assert _others_can_read(password) is None


def test_no_file_is_not_its_business(tmp_path: Path) -> None:
    assert _others_can_read(None) is None
    assert _others_can_read(tmp_path / "gone.txt") is None


def test_config_check_says_it_and_stays_valid(
    password: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from lcsas.cli.main import main

    password.chmod(0o644)
    mirror = tmp_path / "mirror" / "photos"
    mirror.mkdir(parents=True)
    (tmp_path / "staging").mkdir()
    cfg = tmp_path / "lcsas.toml"
    cfg.write_text(
        f'[paths]\nmirror_base = "{tmp_path / "mirror"}"\n'
        f'staging = "{tmp_path / "staging"}"\n'
        f'catalog = "{tmp_path / "catalog.db"}"\n'
        '[survivability]\npassword_hints = "In the fire safe"\n'
        f'[repos.photos]\nmirror_path = "{mirror}"\n'
        f'password_file = "{password}"\n')
    assert main(["--config", str(cfg), "config", "check"]) == 0
    got = capsys.readouterr()
    assert f"Run: chmod 600 {password}" in got.err
    assert "Configuration is valid." in got.out
    password.chmod(0o600)
    assert main(["--config", str(cfg), "config", "check"]) == 0
    assert "chmod" not in capsys.readouterr().err
