"""Build orchestration for the C89 recovery toolchain.

Wraps ``recovery/Makefile`` so the Python orchestrator can:

* Build the host-arch lcsas-restore binary on demand.
* Run its test suite.
* Verify reproducibility.
* Compute a MANIFEST.sha256 over the produced artifacts.

The binaries the meta disc ships are not built here: their one table of
targets and flags is ``recovery/scripts/bin_parity.py`` (#1223).

The recovery toolchain is otherwise self-contained: it has no Python
imports.  This module is the *only* bridge from the orchestrator into
the recovery tree.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class RecoveryArtifacts:
    """Result of a successful recovery toolchain build."""

    arch: str
    lcsas_restore: Path


class RecoveryBuilder:
    """Drive ``recovery/Makefile`` from the Python orchestrator.

    Parameters
    ----------
    recovery_dir : Path
        Root of the standalone ``recovery/`` tree (containing the
        Makefile, src/, vendored/, etc.).
    """

    def __init__(self, recovery_dir: Path) -> None:
        self._dir = recovery_dir.resolve()
        if not (self._dir / "Makefile").is_file():
            raise FileNotFoundError(
                f"Not a recovery tree (missing Makefile): {self._dir}"
            )

    @property
    def root(self) -> Path:
        return self._dir

    def build_host(self, verbose: bool = False) -> RecoveryArtifacts:
        """Build lcsas-restore for the host architecture."""
        arch = self._host_arch()
        env = os.environ.copy()
        env.setdefault("SOURCE_DATE_EPOCH", "1735689600")
        cmd = ["make", "-C", str(self._dir), "all"]
        out = subprocess.run(
            cmd,
            env=env,
            capture_output=not verbose,
            text=True,
            check=False,
        )
        if out.returncode != 0:
            raise RuntimeError(
                f"recovery make failed (rc={out.returncode}):\n"
                f"{out.stderr if not verbose else ''}"
            )

        build = self._dir / "build"
        return RecoveryArtifacts(
            arch=arch,
            lcsas_restore=build / "lcsas-restore",
        )

    def run_tests(self, verbose: bool = False) -> bool:
        """Run the recovery toolchain's unit-test suite.

        Returns True on success.  Does not raise on test failure;
        callers should check the return value.
        """
        out = subprocess.run(
            ["make", "-C", str(self._dir), "test"],
            capture_output=not verbose, text=True, check=False,
        )
        return out.returncode == 0

    def write_manifest(self, manifest_path: Path | None = None) -> Path:
        """Compute SHA-256 of every tracked file under recovery/.

        Excludes the build/ tree (artifacts are deterministic but
        rebuildable; the manifest covers source).  Result is sorted by
        path for deterministic diffs.  Written to build/MANIFEST.sha256
        by default.  This is a developer's listing, not the meta disc's
        manifest: ``lcsas meta build`` computes that one from the files it
        bundles (#894); ``make -C recovery manifest`` previews it.
        """
        if manifest_path is None:
            manifest_path = self._dir / "build" / "MANIFEST.sha256"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)

        lines: list[str] = []
        for root, dirs, files in os.walk(self._dir):
            dirs[:] = [d for d in dirs if d not in {"build", "__pycache__", ".git"}]
            for fname in files:
                if fname == "MANIFEST.sha256":
                    continue
                fpath = Path(root) / fname
                with fpath.open("rb") as fh:
                    digest = hashlib.sha256(fh.read()).hexdigest()
                rel = fpath.relative_to(self._dir)
                lines.append(f"{digest}  {rel}")
        lines.sort(key=lambda s: s.split("  ", 1)[1])
        manifest_path.write_text("\n".join(lines) + "\n")
        return manifest_path

    def _host_arch(self) -> str:
        import platform
        m = platform.machine().lower()
        if m in ("amd64", "x86_64"):
            return "x86_64"
        if m in ("aarch64", "arm64"):
            return "aarch64"
        raise RuntimeError(f"unsupported host arch: {m}")
