# pylint: disable=redefined-outer-name

import asyncio
import os
import random
import threading
import time
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Final

import pytest
from common_library.async_tools import cancel_wait_task
from pydantic import ByteSize, TypeAdapter
from simcore_service_dynamic_sidecar.modules.outputs import _signature
from simcore_service_dynamic_sidecar.modules.outputs._signature import (
    PortSignatureCache,
    scan_port_directory,
)

_HUGE_FILE_SIZE: Final[ByteSize] = TypeAdapter(ByteSize).validate_python("256MiB")
_DEEP_TREE_DEPTH: Final[int] = 600
_MAX_CONCURRENT_HASHES: Final[int] = 2
_HASH_WORKER_SLEEP: Final[timedelta] = timedelta(milliseconds=50)
_SCHEDULING_JITTER: Final[timedelta] = timedelta(milliseconds=20)
_MULTI_CHUNK_FILE_SIZE: Final[ByteSize] = TypeAdapter(ByteSize).validate_python("9MiB")


def _make_deep_directory(base: Path, depth: int) -> Path:
    path = base
    for _ in range(depth):
        path /= "d"
    path.mkdir(parents=True)
    return path


async def test_at_most_two_files_are_hashed_concurrently(
    create_port_dir,
    monkeypatch: pytest.MonkeyPatch,
):
    port = create_port_dir("port")
    for index in range(8):
        (port / f"f{index}.bin").write_bytes(os.urandom(4096))

    real_hash_file = _signature._hash_file  # noqa: SLF001  # pylint: disable=protected-access
    lock = threading.Lock()
    active = 0
    peak = 0

    def _counting_hash_file(path: Path) -> str:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(_HASH_WORKER_SLEEP.total_seconds())
        try:
            return real_hash_file(path)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(_signature, "_hash_file", _counting_hash_file)

    await scan_port_directory(port, PortSignatureCache())

    assert peak == _MAX_CONCURRENT_HASHES


async def test_digest_does_not_depend_on_worker_scheduling(
    create_port_dir,
    monkeypatch: pytest.MonkeyPatch,
):
    port = create_port_dir("port")
    for index in range(8):
        (port / f"f{index}.bin").write_bytes(os.urandom(int(_MULTI_CHUNK_FILE_SIZE) // 2))

    real_hash_file = _signature._hash_file  # noqa: SLF001  # pylint: disable=protected-access
    rng = random.Random()  # noqa: S311  # jitter only, reseeded every run

    def _jittered_hash_file(path: Path) -> str:
        time.sleep(rng.random() * _SCHEDULING_JITTER.total_seconds())
        return real_hash_file(path)

    monkeypatch.setattr(_signature, "_hash_file", _jittered_hash_file)

    digests = {await scan_port_directory(port, PortSignatureCache()) for _ in range(5)}

    assert len(digests) == 1


async def test_deeply_nested_tree_is_scanned_iteratively(
    tmp_path: Path, create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    first_leaf = _make_deep_directory(create_port_dir("first"), _DEEP_TREE_DEPTH)
    create_fixed_mtime_file(first_leaf / "f.bin", b"deep content")
    second_leaf = _make_deep_directory(create_port_dir("second"), _DEEP_TREE_DEPTH)
    create_fixed_mtime_file(second_leaf / "f.bin", b"deep content")

    digest_first = await scan_port_directory(tmp_path / "first", PortSignatureCache())
    digest_second = await scan_port_directory(tmp_path / "second", PortSignatureCache())

    assert digest_first == digest_second


async def test_scan_does_not_block_the_event_loop(create_port_dir):
    port = create_port_dir("port")
    (port / "huge.bin").write_bytes(b"a" * int(_HUGE_FILE_SIZE))

    ticks: list[int] = []

    async def _beat() -> None:
        while True:
            await asyncio.sleep(0.001)
            ticks.append(1)

    beating = asyncio.create_task(_beat())
    try:
        await scan_port_directory(port, PortSignatureCache())
    finally:
        await cancel_wait_task(beating, max_delay=1)

    assert len(ticks) >= 5
