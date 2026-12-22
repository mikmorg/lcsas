"""#1299: lint reports syntax that the oldest supported Python cannot read.

An f-string that Python 3.11 refuses passed ruff, mypy and every check run
on 3.12, and stopped the whole CLI from starting on 3.11.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path


def test_ruff_reads_the_code_as_the_oldest_supported_python() -> None:
    root = Path(__file__).resolve().parents[2]
    config = tomllib.loads((root / "pyproject.toml").read_text())
    floor = re.fullmatch(r">=(\d+)\.(\d+)",
                         config["project"]["requires-python"])
    assert floor is not None
    assert config["tool"]["ruff"]["target-version"] == (
        f"py{floor[1]}{floor[2]}")
