# pylint: disable=redefined-outer-name

from pathlib import Path

import pytest
from simcore_service_dynamic_sidecar.modules.outputs._signature import (
    PortDirectoryMissingError,
    PortDirectoryNotADirectoryError,
    PortSignatureCache,
    scan_port_directory,
)


async def test_missing_port_directory_raises_missing_error(tmp_path: Path):
    missing = tmp_path / "absent"
    with pytest.raises(PortDirectoryMissingError, match=f"'{missing}' does not exist"):
        await scan_port_directory(missing, PortSignatureCache())


async def test_file_as_port_root_raises_not_a_directory_error(tmp_path: Path):
    file_as_root = tmp_path / "port"
    file_as_root.write_bytes(b"x")

    with pytest.raises(PortDirectoryNotADirectoryError, match=f"'{file_as_root}' is not a directory"):
        await scan_port_directory(file_as_root, PortSignatureCache())


async def test_port_under_regular_file_raises_not_a_directory_error(tmp_path: Path):
    parent_file = tmp_path / "not-a-dir"
    parent_file.write_bytes(b"x")

    with pytest.raises(PortDirectoryNotADirectoryError, match="is not a directory"):
        await scan_port_directory(parent_file / "port", PortSignatureCache())


async def test_broken_symlink_port_root_raises_missing_error(tmp_path: Path):
    broken_root = tmp_path / "port"
    broken_root.symlink_to(tmp_path / "absent")

    with pytest.raises(PortDirectoryMissingError, match=f"'{broken_root}' does not exist"):
        await scan_port_directory(broken_root, PortSignatureCache())
