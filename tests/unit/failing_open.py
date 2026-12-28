"""A file that opens, gives part of its bytes and then fails, as a scratched
disc or a full disk does; for the pack copy of ``restore/executor.py``."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest


class _Failing:
    """An open file: the first read is short, the next one fails; the
    first write fails."""

    def __init__(self, real: Any, code: int) -> None:
        self._real = real
        self._code = code
        self._reads = 0

    def __enter__(self) -> _Failing:
        return self

    def __exit__(self, *exc: object) -> None:
        self._real.close()

    def read(self, _size: int = -1) -> bytes:
        self._reads += 1
        if self._reads > 1:
            raise OSError(self._code, os.strerror(self._code))
        data: bytes = self._real.read(4)
        return data

    def write(self, _data: bytes) -> int:
        raise OSError(self._code, os.strerror(self._code))


def fail_open(monkeypatch: pytest.MonkeyPatch, path: Path, code: int) -> None:
    """Make the executor's ``open`` of *path* give a file that fails with
    the error number *code*; every other file is as it is."""

    def opened(name: Any, mode: str = "r") -> Any:
        real = open(name, mode)  # noqa: SIM115
        return _Failing(real, code) if Path(name) == path else real

    monkeypatch.setattr(
        "lcsas.restore.executor.open", opened, raising=False)
