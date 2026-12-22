"""Make a small data-bearing archive with an OLD release's lcsas (#1104).

Run by tests/recovery_hardening/test_old_release_restore.py, never
imported by it: this file runs in a process whose ``PYTHONPATH`` is the
``src`` folder of a release tag's worktree, so ``import lcsas`` is that
release's code.  It refuses to run when ``lcsas`` comes from anywhere
else (an editable install of the checkout would otherwise make a
release-tagged archive with today's code: a false green).

Only the owner's commands are used (``lcsas.cli.main.main``, as the
owner's ``lcsas`` runs them) and the rustic on ``PATH``, so the same
script works for every release that has those commands: ``init``,
``repo add``, ``scan`` and ``stage`` on TEST_TINY media.  The staged
disc folders are the discs (a disc is its staged folder, mastered).

Two backup sets, a few seeded files each, spread over 2+ discs.  Writes
``<work>/archive.json``: the lcsas version and file it ran, each disc's
folder by label, and each set's password file and files (relative path
-> SHA-256).

    PYTHONPATH=<worktree>/src python3 build_archive.py --work DIR --expect-src <worktree>/src
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import subprocess
import sys
from pathlib import Path

#: Set name -> {relative path: size in bytes}.  About 3 MB in all, so
#: the archive spreads over 2+ TEST_TINY (2 MB) discs at every listed
#: release.  No file is over 150 KB: a file under rustic's smallest chunk
#: (512 KiB) is one blob, and a blob never splits across packs, so a big
#: file makes a pack as big.  The disc metadata grows each release (#1284:
#: at rc16 a TEST_TINY disc has 809,853 bytes left for packs, and a
#: 900 KB file's pack no longer fit); with 128 KiB packs, a pack stays
#: under about 280 KB.
SETS: dict[str, dict[str, int]] = {
    "alpha": {**{f"photos/{i:02d}.jpg": 150_000 - 3_000 * i for i in range(10)},
              "letters/note.txt": 2_000, "empty.txt": 0},
    "beta": {**{f"tax/{2016 + i}.pdf": 150_000 - 2_000 * i for i in range(10)},
             "readme.md": 3_000},
}
PASSWORD = {"alpha": "old-release-alpha-pw", "beta": "old-release-beta-pw"}


def _rustic(root: Path, name: str, *args: str) -> None:
    subprocess.run(
        ["rustic", "-r", str(root / "repos" / name), "--password-file",
         str(root / "keys" / f"{name}.key"), *args],
        check=True, capture_output=True, text=True,
        env={**os.environ, "HOME": str(root / "tmp"), "TMPDIR": str(root / "tmp")},
    )


def _digest(folder: Path) -> dict[str, str]:
    return {
        p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(folder.rglob("*")) if p.is_file()
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--work", type=Path, required=True)
    ap.add_argument("--expect-src", type=Path, required=True,
                    help="the worktree's src: lcsas must load from here")
    args = ap.parse_args(argv)

    import lcsas
    from lcsas.cli.main import main as lcsas_main

    loaded = Path(lcsas.__file__).resolve()
    if not loaded.is_relative_to(args.expect_src.resolve()):
        print(f"lcsas loaded from {loaded}, not from {args.expect_src}", file=sys.stderr)
        return 3

    root = args.work
    for sub in ("keys", "repos", "data", "db", "mb", "st", "tmp"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    config = root / "lcsas.toml"
    text = (
        "[paths]\n"
        f'mirror_base = "{root / "mb"}"\n'
        f'staging = "{root / "st"}"\n'
        f'catalog = "{root / "db" / "catalog.db"}"\n'
        "[defaults]\n"
        'media_type = "TEST_TINY"\n'
        'location = "Home_Shelf"\n'
        'label_prefix = "LCSAS"\n'
        "metadata_reserve_mb = 0\n"
        "[survivability]\n"
        'archive_owner = "Test Owner"\n'
        'technical_contact = "Test Contact"\n'
        'password_hints = "Sealed envelope held by the test custodian"\n'
    )
    for name in SETS:
        text += (f"[repos.{name}]\n"
                 f'mirror_path = "{root / "repos" / name}"\n'
                 f'password_file = "{root / "keys" / f"{name}.key"}"\n')
    config.write_text(text)

    def lcsas_cmd(*argv: str) -> None:
        rc = lcsas_main(["--config", str(config), *argv])
        if rc != 0:
            raise SystemExit(f"lcsas {' '.join(argv)} exited {rc}")

    lcsas_cmd("init")
    rng = random.Random(1104)
    for name, files in SETS.items():
        (root / "keys" / f"{name}.key").write_text(PASSWORD[name] + "\n")
        _rustic(root, name, "init")
        _rustic(root, name, "config",
                "--set-datapack-size", "128KiB", "--set-datapack-size-limit", "256KiB",
                "--set-treepack-size", "128KiB", "--set-treepack-size-limit", "256KiB")
        for rel, size in files.items():
            path = root / "data" / name / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(rng.randbytes(size))
        _rustic(root, name, "backup", str(root / "data" / name), "--as-path", f"/{name}")
        lcsas_cmd("repo", "add", name, str(root / "repos" / name))
    lcsas_cmd("scan")
    lcsas_cmd("stage")

    discs = {
        tree.name: str(tree)
        for session in sorted((root / "st").iterdir()) if session.is_dir()
        for tree in sorted(session.iterdir())
        if tree.is_dir() and tree.name.startswith("LCSAS_")
    }
    (root / "archive.json").write_text(json.dumps({
        "lcsas_file": str(loaded),
        "version": getattr(lcsas, "__version__", ""),
        "discs": discs,
        "sets": {
            name: {"password_file": str(root / "keys" / f"{name}.key"),
                   "files": _digest(root / "data" / name)}
            for name in SETS
        },
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
