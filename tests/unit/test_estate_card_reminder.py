"""#1032 Q7/Q11: the estate-card reminder.

After a successful ``repo add``, ``password split`` and ``repo retire``,
the command's last line on stdout tells the owner to print the estate card
again, with the command that does it.  A failed command prints no such line.
"""

from __future__ import annotations

from pathlib import Path

from lcsas.cli.main import main

LEAD = "Next: print the estate card again (lcsas "


def _init(tmp_path: Path) -> Path:
    db = tmp_path / "catalog.db"
    assert main(["init", "--catalog", str(db)]) == 0
    return db


def _last_line(out: str) -> str:
    return out.rstrip("\n").splitlines()[-1]


def test_repo_add_reminds_last_on_stdout(tmp_path: Path, capsys) -> None:
    db = _init(tmp_path)
    capsys.readouterr()
    assert main(["--catalog", str(db), "repo", "add", "--allow-no-repository", "photos",
                 str(tmp_path / "photos")]) == 0
    out, err = capsys.readouterr()
    assert _last_line(out) == (
        f"Next: print the estate card again (lcsas --catalog {db} estate "
        "card --output <your cards folder>/estate-card.txt) so it names "
        "repository photos."
    )
    assert LEAD not in err

    # A refused add (the name is taken) says nothing of the card.
    assert main(["--catalog", str(db), "repo", "add", "--allow-no-repository", "photos",
                 str(tmp_path / "other")]) == 1
    assert LEAD not in capsys.readouterr().out


def test_password_split_reminds_last_on_stdout(tmp_path: Path, capsys) -> None:
    pw = tmp_path / "pw"
    pw.write_bytes(b"correct horse battery staple\n")
    shares = tmp_path / "shares"
    argv = ["password", "split", "--repo", "photos",
            "--threshold", "2", "--shares", "3",
            "--password-file", str(pw), "--output", str(shares)]
    # #1087: with no config the split is not recorded: exit 1, and the
    # error that says how to record it comes after the reminder.
    assert main(argv) == 1
    out, err = capsys.readouterr()
    assert "the split was NOT recorded" in err.rstrip("\n").splitlines()[-1]
    lines = out.rstrip("\n").splitlines()
    assert lines[-1] == (
        "Next: print the estate card again (lcsas estate card --output "
        "<your cards folder>/estate-card.txt) so it shows the share cards "
        "of repository photos."
    )
    # After the config step it depends on.
    assert lines[-2].startswith("NEXT STEP: set split = true")
    assert LEAD not in err

    # A second split into the same folder is refused: no reminder.
    assert main(argv) == 1
    assert LEAD not in capsys.readouterr().out


def test_repo_retire_reminds_once(tmp_path: Path, capsys) -> None:
    db = _init(tmp_path)
    assert main(["--catalog", str(db), "repo", "add", "--allow-no-repository", "photos",
                 str(tmp_path / "photos")]) == 0
    capsys.readouterr()

    assert main(["--catalog", str(db), "repo", "retire", "photos"]) == 0
    out, err = capsys.readouterr()
    assert _last_line(out) == (
        f"Next: print the estate card again (lcsas --catalog {db} estate "
        "card --output <your cards folder>/estate-card.txt) so it says "
        "repository photos is retired."
    )
    assert out.count(LEAD) == 1
    assert LEAD not in err

    # Already retired: nothing changed, so no reminder.
    assert main(["--catalog", str(db), "repo", "retire", "photos"]) == 0
    out = capsys.readouterr().out
    assert "already retired" in out
    assert LEAD not in out

    # An unknown set fails, with no reminder.
    assert main(["--catalog", str(db), "repo", "retire", "nosuch"]) == 1
    assert LEAD not in capsys.readouterr().out
