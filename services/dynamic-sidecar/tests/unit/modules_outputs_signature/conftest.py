# pylint: disable=redefined-outer-name

import os
from collections.abc import Callable
from pathlib import Path
from typing import Final

import pytest

_FIXED_MTIME_NS: Final[int] = 1700000000000000000


@pytest.fixture
def create_port_dir(tmp_path: Path) -> Callable[[str], Path]:
    def _create(name: str) -> Path:
        path = tmp_path / name
        path.mkdir()
        return path

    return _create


@pytest.fixture
def create_fixed_mtime_file() -> Callable[[Path, bytes], Path]:
    """Write a file with a fixed mtime so equal content gives equal digests across ports"""

    def _create(path: Path, content: bytes) -> Path:
        path.write_bytes(content)
        os.utime(path, ns=(_FIXED_MTIME_NS, _FIXED_MTIME_NS))
        return path

    return _create
