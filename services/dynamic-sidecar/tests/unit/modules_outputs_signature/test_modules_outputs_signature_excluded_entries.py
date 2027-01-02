# pylint: disable=redefined-outer-name

import asyncio
import os
import socket
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Final

from simcore_service_dynamic_sidecar.modules.outputs._signature import (
    PortSignatureCache,
    scan_port_directory,
)

_SCAN_TIMEOUT: Final[timedelta] = timedelta(seconds=10)


async def test_fifo_is_excluded_and_never_opened(
    create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    with_file = create_port_dir("with_file")
    create_fixed_mtime_file(with_file / "f.bin", b"content")

    port = create_port_dir("port")
    create_fixed_mtime_file(port / "f.bin", b"content")
    os.mkfifo(port / "pipe")

    empty = create_port_dir("empty")
    only_fifo = create_port_dir("only_fifo")
    os.mkfifo(only_fifo / "pipe")

    async with asyncio.timeout(_SCAN_TIMEOUT.total_seconds()):
        digest_port = await scan_port_directory(port, PortSignatureCache())
        digest_only_fifo = await scan_port_directory(only_fifo, PortSignatureCache())

    digest_with_file = await scan_port_directory(with_file, PortSignatureCache())
    digest_empty = await scan_port_directory(empty, PortSignatureCache())

    assert digest_port == digest_with_file
    assert digest_only_fifo == digest_empty


async def test_link_to_fifo_is_excluded(
    tmp_path: Path, create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    outside_fifo = tmp_path / "pipe"
    os.mkfifo(outside_fifo)

    port = create_port_dir("port")
    create_fixed_mtime_file(port / "f.bin", b"content")
    (port / "link").symlink_to(outside_fifo)

    reference = create_port_dir("reference")
    create_fixed_mtime_file(reference / "f.bin", b"content")

    async with asyncio.timeout(_SCAN_TIMEOUT.total_seconds()):
        digest = await scan_port_directory(port, PortSignatureCache())
    digest_reference = await scan_port_directory(reference, PortSignatureCache())

    assert digest == digest_reference


async def test_dangling_link_is_excluded(
    tmp_path: Path, create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    port = create_port_dir("port")
    create_fixed_mtime_file(port / "f.bin", b"content")
    (port / "link").symlink_to(tmp_path / "absent")

    reference = create_port_dir("reference")
    create_fixed_mtime_file(reference / "f.bin", b"content")

    digest_first = await scan_port_directory(port, PortSignatureCache())
    digest_second = await scan_port_directory(port, PortSignatureCache())
    digest_reference = await scan_port_directory(reference, PortSignatureCache())

    assert digest_first == digest_second
    assert digest_first == digest_reference


async def test_port_with_only_excluded_entries_equals_empty_port(tmp_path: Path, create_port_dir):
    port = create_port_dir("port")
    os.mkfifo(port / "pipe")
    (port / "dangling").symlink_to(tmp_path / "absent")
    outside_fifo = tmp_path / "outside_pipe"
    os.mkfifo(outside_fifo)
    (port / "link_to_fifo").symlink_to(outside_fifo)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    listener.bind(os.fsencode(port / "socket"))

    empty = create_port_dir("empty")

    async with asyncio.timeout(_SCAN_TIMEOUT.total_seconds()):
        digest = await scan_port_directory(port, PortSignatureCache())
    digest_empty = await scan_port_directory(empty, PortSignatureCache())

    assert digest == digest_empty
    listener.close()
