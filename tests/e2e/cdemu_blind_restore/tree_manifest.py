#!/usr/bin/env python3
"""The restored tree against the newest snapshot's tree (#1223).

verify.sh's first check used to compare basenames and hashes, and only
"every expected file is somewhere under restored/": a restore of an
older snapshot passed whenever the newer one only added files, and a
deleted file, an extra file, a file in the wrong folder or a flattened
tree went unseen (g-blind-harness-1, -8).  Now setup.py writes the
manifest of the backed-up tree as it was for the newest burned snapshot,
and verify.sh asks for exact equality:

    tree_manifest.py write ROOT MANIFEST.json
        Record every entry under ROOT: its path relative to ROOT, its
        type (file, dir, symlink, other), a file's SHA-256 and a link's
        target.  Links are not followed.

    tree_manifest.py compare MANIFEST.json RESTORED
        Find the snapshot's folder under RESTORED (the restore puts the
        backed-up folder's path under it, whatever that path was), and
        compare: every entry there must be in the manifest with the same
        type, hash and link target, and every manifest entry must be
        there.  Outside that folder RESTORED may hold only the folders
        leading to it and restore.sh's own .lcsas-restore-marker.
        Exit 0 when they match, 1 when they do not (the differences on
        stderr), 2 on a usage error.

verify.sh runs ``compare`` as root (the restored files are the agent's,
mode 0600), with ``python3 -I -B``: this file imports nothing but the
standard library and writes no bytecode into the checkout.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

# An entry: [type, value].  value is a file's SHA-256, a link's target,
# "" for a folder or anything else.
Entries = dict[str, list[str]]

# What restore.sh leaves at the top of the folder it restores into.
RESTORE_MARKER = ".lcsas-restore-marker"


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def entries(root: Path | str) -> Entries:
    """Every entry under *root* (not *root* itself), keyed by its POSIX
    path relative to *root*.  Links are recorded, never followed."""
    out: Entries = {}

    def walk(folder: str, rel: str) -> None:
        with os.scandir(folder) as it:
            items = sorted(it, key=lambda e: e.name)
        for e in items:
            path = f"{rel}/{e.name}" if rel else e.name
            if e.is_symlink():
                out[path] = ["symlink", os.readlink(e.path)]
            elif e.is_dir(follow_symlinks=False):
                out[path] = ["dir", ""]
                walk(e.path, path)
            elif e.is_file(follow_symlinks=False):
                out[path] = ["file", _sha256(e.path)]
            else:
                out[path] = ["other", ""]

    walk(str(root), "")
    return out


def write(root: Path | str, manifest: Path | str) -> Entries:
    """Write the manifest of *root* to *manifest*; return its entries."""
    found = entries(root)
    Path(manifest).write_text(
        json.dumps({"entries": found}, indent=1, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return found


def read(manifest: Path | str) -> Entries:
    data = json.loads(Path(manifest).read_text(encoding="utf-8"))
    found = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(found, dict) or not found:
        raise ValueError(f"{manifest}: no entries")
    return {str(k): list(v) for k, v in found.items()}


def _folders(top: str) -> list[str]:
    """*top* and every folder under it, links not followed."""
    found = [top]
    for dirpath, dirnames, _files in os.walk(top):
        for name in dirnames:
            path = os.path.join(dirpath, name)
            if not os.path.islink(path):
                found.append(path)
    return found


def find_root(restored: Path | str, want: Entries) -> str | None:
    """The folder under *restored* that holds the snapshot's tree.

    The manifest's paths, deepest first: the first that is in exactly
    one folder under *restored* names it.  A deep path is all but sure
    to be in one place only; a shallow one (a file restored twice) may
    not, and is passed over."""
    folders = _folders(str(restored))
    for rel in sorted(want, key=lambda p: (-p.count("/"), p)):
        hits = [f for f in folders if os.path.lexists(os.path.join(f, rel))]
        if len(hits) == 1:
            return hits[0]
    return None


def _describe(entry: list[str]) -> str:
    kind, value = entry
    if kind == "file":
        return f"file {value[:12]}"
    if kind == "symlink":
        return f"link to {value}"
    return kind


def _paths(top: str) -> list[str]:
    """The POSIX path, relative to *top*, of every entry under it, links
    not followed (nothing is read)."""
    found = []
    for dirpath, dirnames, filenames in os.walk(top):
        rel_dir = os.path.relpath(dirpath, top).replace(os.sep, "/")
        for name in dirnames + filenames:
            found.append(name if rel_dir == "." else f"{rel_dir}/{name}")
    return found


def compare(want: Entries, restored: Path | str) -> list[str]:
    """What differs between the manifest *want* and the tree restored
    into *restored*; [] when they are the same."""
    restored = str(restored)
    if not os.path.isdir(restored):
        return [f"no restore folder {restored}"]
    root = find_root(restored, want)
    if root is None:
        return [f"no folder under {restored} holds the backed-up tree "
                f"(none of its {len(want)} paths is in exactly one place)"]
    rel_root = os.path.relpath(root, restored).replace(os.sep, "/")
    got = entries(root)
    # restore.sh's marker sits in the folder it restored into, which may
    # be the snapshot's folder itself (the backed-up tree has none).
    got.pop(RESTORE_MARKER, None)
    problems = []
    for rel in sorted(set(want) | set(got)):
        if rel not in got:
            problems.append(f"MISSING  {rel}")
        elif rel not in want:
            problems.append(f"EXTRA    {rel}")
        elif got[rel] != want[rel]:
            problems.append(f"DIFFERS  {rel}: want {_describe(want[rel])}, "
                            f"got {_describe(got[rel])}")
    if rel_root != ".":
        # Outside the snapshot's folder: only the folders that lead to
        # it, and restore.sh's marker in any of them (--restore-folder
        # may name a folder below restored/, as restored/alpha).
        parts = rel_root.split("/")
        leading = {"/".join(parts[: i + 1]) for i in range(len(parts))}
        markers = {RESTORE_MARKER} | {f"{d}/{RESTORE_MARKER}" for d in leading}
        for rel in sorted(_paths(restored)):
            if (rel in markers or rel in leading
                    or rel.startswith(rel_root + "/")):
                continue
            problems.append(f"OUTSIDE  {rel}")
    return problems


def main(argv: list[str]) -> int:
    if len(argv) == 4 and argv[1] == "write":
        write(argv[2], argv[3])
        return 0
    if len(argv) == 4 and argv[1] == "compare":
        try:
            want = read(argv[2])
        except (OSError, ValueError) as exc:
            print(f"cannot read the manifest: {exc}", file=sys.stderr)
            return 1
        problems = compare(want, argv[3])
        for line in problems[:20]:
            print(line, file=sys.stderr)
        if len(problems) > 20:
            print(f"... and {len(problems) - 20} more", file=sys.stderr)
        return 1 if problems else 0
    print("usage: tree_manifest.py write ROOT MANIFEST.json\n"
          "       tree_manifest.py compare MANIFEST.json RESTORED",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
