# pylint:disable=redefined-outer-name

import asyncio
import contextlib
import os
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
import xxhash
from common_library.async_tools import cancel_wait_task
from simcore_service_dynamic_sidecar.modules.outputs._signature import (
    CachedFile,
    PortDirectoryMissingError,
    PortSignatureCache,
    ScanMode,
    scan_port_directory,
)


def _content_digest(data: bytes) -> str:
    return xxhash.xxh3_128(data).hexdigest()


def _make_port_dir(base: Path, name: str) -> Path:
    path = base / name
    path.mkdir()
    return path


def _cached_entry_for(path: Path, *, digest: str | None = None) -> CachedFile:
    stat_result = path.lstat()
    return CachedFile(
        size=stat_result.st_size,
        mtime_ns=stat_result.st_mtime_ns,
        ctime_ns=stat_result.st_ctime_ns,
        digest=_content_digest(path.read_bytes()) if digest is None else digest,
    )


async def test_empty_port_directories_share_one_signature(tmp_path: Path):
    first = _make_port_dir(tmp_path, "first")
    second = _make_port_dir(tmp_path, "second")

    signature_first = await scan_port_directory(first, PortSignatureCache())
    signature_second = await scan_port_directory(second, PortSignatureCache())

    assert signature_first.is_stable
    assert signature_first.digest == signature_second.digest


async def test_empty_directory_differs_from_directory_with_empty_subdirectory(
    tmp_path: Path,
):
    empty = _make_port_dir(tmp_path, "empty")
    with_subdirectory = _make_port_dir(tmp_path, "with_subdirectory")
    (with_subdirectory / "sub").mkdir()

    signature_empty = await scan_port_directory(empty, PortSignatureCache())
    signature_with_sub = await scan_port_directory(with_subdirectory, PortSignatureCache())

    assert signature_empty.digest != signature_with_sub.digest


async def test_missing_port_directory_raises_missing_error(tmp_path: Path):
    with pytest.raises(PortDirectoryMissingError):
        await scan_port_directory(tmp_path / "absent", PortSignatureCache())


async def test_non_directory_port_root_raises_missing_error(tmp_path: Path):
    file_as_root = tmp_path / "port"
    file_as_root.write_bytes(b"x")

    with pytest.raises(PortDirectoryMissingError):
        await scan_port_directory(file_as_root, PortSignatureCache())


async def test_broken_symlink_port_root_raises_missing_error(tmp_path: Path):
    broken_root = tmp_path / "port"
    broken_root.symlink_to(tmp_path / "absent")

    with pytest.raises(PortDirectoryMissingError):
        await scan_port_directory(broken_root, PortSignatureCache())


async def test_signature_does_not_depend_on_creation_order(tmp_path: Path):
    first = _make_port_dir(tmp_path, "first")
    (first / "a.bin").write_bytes(b"content a")
    (first / "b.bin").write_bytes(b"content b")
    second = _make_port_dir(tmp_path, "second")
    (second / "b.bin").write_bytes(b"content b")
    (second / "a.bin").write_bytes(b"content a")

    signature_first = await scan_port_directory(first, PortSignatureCache())
    signature_second = await scan_port_directory(second, PortSignatureCache())

    assert signature_first.digest == signature_second.digest


async def test_signature_uses_relative_paths(tmp_path: Path):
    content = b"deep content"
    first = _make_port_dir(tmp_path, "first")
    (first / "sub" / "deep").mkdir(parents=True)
    (first / "sub" / "deep" / "f.bin").write_bytes(content)

    same = _make_port_dir(tmp_path, "same")
    (same / "sub" / "deep").mkdir(parents=True)
    (same / "sub" / "deep" / "f.bin").write_bytes(content)

    moved = _make_port_dir(tmp_path, "moved")
    (moved / "elsewhere" / "deep").mkdir(parents=True)
    (moved / "elsewhere" / "deep" / "f.bin").write_bytes(content)

    signature_first = await scan_port_directory(first, PortSignatureCache())
    signature_same = await scan_port_directory(same, PortSignatureCache())
    signature_moved = await scan_port_directory(moved, PortSignatureCache())

    assert signature_first.digest == signature_same.digest
    assert signature_first.digest != signature_moved.digest


async def test_quiet_port_directory_scan_is_stable(tmp_path: Path):
    port = _make_port_dir(tmp_path, "port")
    (port / "a.bin").write_bytes(b"content a")
    (port / "sub").mkdir()
    (port / "sub" / "b.bin").write_bytes(b"content b")

    signature = await scan_port_directory(port, PortSignatureCache())

    assert signature.is_stable


async def test_normal_scan_reuses_cached_hash_when_stat_unchanged(tmp_path: Path):
    port = _make_port_dir(tmp_path, "port")
    port_file = port / "f.bin"
    port_file.write_bytes(b"content on disk")

    reference = _make_port_dir(tmp_path, "reference")
    (reference / "f.bin").write_bytes(b"content in cache")

    cache = PortSignatureCache(
        files={"f.bin": _cached_entry_for(port_file, digest=_content_digest(b"content in cache"))}
    )

    signature = await scan_port_directory(port, cache)
    reference_signature = await scan_port_directory(reference, PortSignatureCache())

    assert signature.is_stable
    assert signature.digest == reference_signature.digest


@pytest.mark.parametrize("changed_field", ["size", "mtime_ns", "ctime_ns"])
async def test_normal_scan_rehashes_when_stat_field_changed(tmp_path: Path, changed_field: str):
    port = _make_port_dir(tmp_path, "port")
    port_file = port / "f.bin"
    port_file.write_bytes(b"content on disk")

    reference = _make_port_dir(tmp_path, "reference")
    (reference / "f.bin").write_bytes(b"content on disk")

    entry = _cached_entry_for(port_file, digest=_content_digest(b"stale content"))
    stale_entry = replace(entry, **{changed_field: getattr(entry, changed_field) + 1})
    cache = PortSignatureCache(files={"f.bin": stale_entry})

    signature = await scan_port_directory(port, cache)
    reference_signature = await scan_port_directory(reference, PortSignatureCache())

    assert signature.digest == reference_signature.digest


async def test_normal_scan_rehashes_equal_size_content_change(tmp_path: Path):
    port = _make_port_dir(tmp_path, "port")
    port_file = port / "f.bin"
    port_file.write_bytes(b"AAAA")

    before_stat = port_file.lstat()
    cache = PortSignatureCache()
    signature_before = await scan_port_directory(port, cache)

    port_file.write_bytes(b"BBBB")
    os.utime(port_file, ns=(before_stat.st_atime_ns, before_stat.st_mtime_ns))
    signature_after = await scan_port_directory(port, cache)

    assert signature_after.is_stable
    assert signature_before.digest != signature_after.digest


async def test_new_mtime_alone_keeps_signature_unchanged(tmp_path: Path):
    port = _make_port_dir(tmp_path, "port")
    port_file = port / "f.bin"
    port_file.write_bytes(b"content")

    cache = PortSignatureCache()
    signature_before = await scan_port_directory(port, cache)

    os.utime(port_file, ns=(0, 0))
    signature_after = await scan_port_directory(port, cache)

    assert signature_after.is_stable
    assert signature_before.digest == signature_after.digest


async def test_full_scan_rehashes_regardless_of_cache(tmp_path: Path):
    port = _make_port_dir(tmp_path, "port")
    port_file = port / "f.bin"
    port_file.write_bytes(b"content on disk")

    reference = _make_port_dir(tmp_path, "reference")
    (reference / "f.bin").write_bytes(b"content on disk")

    cache = PortSignatureCache(
        files={"f.bin": _cached_entry_for(port_file, digest=_content_digest(b"content in cache"))}
    )

    signature = await scan_port_directory(port, cache, mode=ScanMode.FULL)
    reference_signature = await scan_port_directory(reference, PortSignatureCache())

    assert signature.digest == reference_signature.digest


async def test_full_scan_refreshes_cache(tmp_path: Path):
    port = _make_port_dir(tmp_path, "port")
    port_file = port / "f.bin"
    content = os.urandom(3 * 1024 * 1024)
    port_file.write_bytes(content)

    stale = _cached_entry_for(port_file, digest=_content_digest(b"stale content"))
    cache = PortSignatureCache(files={"other.bin": stale})

    await scan_port_directory(port, cache, mode=ScanMode.FULL)

    assert cache.files == {"f.bin": _cached_entry_for(port_file)}


async def test_normal_scan_stores_chunked_file_hash_in_cache(tmp_path: Path):
    port = _make_port_dir(tmp_path, "port")
    port_file = port / "big.bin"
    port_file.write_bytes(os.urandom(5 * 1024 * 1024))

    cache = PortSignatureCache()
    await scan_port_directory(port, cache)

    assert cache.files == {"big.bin": _cached_entry_for(port_file)}


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads chmod-000 files anyway")
async def test_unstable_scan_leaves_cache_untouched(tmp_path: Path):
    port = _make_port_dir(tmp_path, "port")
    port_file = port / "f.bin"
    port_file.write_bytes(b"content")

    cache = PortSignatureCache()
    await scan_port_directory(port, cache)
    cached_before = dict(cache.files)

    # f.bin is gone, so a replacing scan would empty the cache and differ
    port_file.unlink()
    hidden = port / "hidden.bin"
    hidden.write_bytes(b"content")
    hidden.chmod(0)
    try:
        signature = await scan_port_directory(port, cache)
    finally:
        hidden.chmod(0o600)

    assert not signature.is_stable
    assert cache.files == cached_before


async def test_file_modified_while_hashing_is_unstable(tmp_path: Path):
    port = _make_port_dir(tmp_path, "port")
    big_file = port / "big.bin"
    full_size: int = 40 * 1024 * 1024
    big_file.write_bytes(b"a" * full_size)

    stop = threading.Event()

    def _churn() -> None:
        with big_file.open("r+b") as handle:
            while not stop.is_set():
                handle.truncate(full_size // 2)
                handle.truncate(full_size)
                time.sleep(0)

    churner = threading.Thread(target=_churn)
    churner.start()
    cache = PortSignatureCache()
    try:
        unstable_seen = False
        for _ in range(10):
            signature = await scan_port_directory(port, cache)
            if not signature.is_stable:
                unstable_seen = True
                break
    finally:
        stop.set()
        churner.join()

    assert unstable_seen
    assert (await scan_port_directory(port, cache)).is_stable


async def test_symlinks_are_never_followed(tmp_path: Path):
    port = _make_port_dir(tmp_path, "port")
    outside_file = tmp_path / "outside.bin"
    outside_file.write_bytes(b"one")
    outside_directory = tmp_path / "outside_dir"
    outside_directory.mkdir()
    (port / "file_link").symlink_to(outside_file)
    (port / "dir_link").symlink_to(outside_directory)

    signature_before = await scan_port_directory(port, PortSignatureCache())

    outside_file.write_bytes(b"a longer replacement")
    (outside_directory / "added.bin").write_bytes(b"x")
    signature_after = await scan_port_directory(port, PortSignatureCache())

    assert signature_before.is_stable
    assert signature_after.is_stable
    assert signature_before.digest == signature_after.digest


async def test_symlink_target_change_changes_signature(tmp_path: Path):
    port = _make_port_dir(tmp_path, "port")
    link = port / "link"
    link.symlink_to(tmp_path / "target-a")

    signature_before = await scan_port_directory(port, PortSignatureCache())

    link.unlink()
    link.symlink_to(tmp_path / "target-b")
    signature_after = await scan_port_directory(port, PortSignatureCache())

    assert signature_before.digest != signature_after.digest


async def test_symlinked_port_root_matches_target_directory_signature(tmp_path: Path):
    target = _make_port_dir(tmp_path, "target")
    (target / "f.bin").write_bytes(b"content")
    (target / "sub").mkdir()
    linked_root = tmp_path / "port"
    linked_root.symlink_to(target)

    signature_target = await scan_port_directory(target, PortSignatureCache())
    signature_linked = await scan_port_directory(linked_root, PortSignatureCache())

    assert signature_linked.is_stable
    assert signature_linked.digest == signature_target.digest


async def test_non_utf8_file_name_gets_stable_signature(tmp_path: Path):
    port = _make_port_dir(tmp_path, "port")
    (port / os.fsdecode(b"bad\xffname.bin")).write_bytes(b"content")

    signature = await scan_port_directory(port, PortSignatureCache())
    repeated = await scan_port_directory(port, PortSignatureCache())

    assert signature.is_stable
    assert signature.digest is not None
    assert signature.digest == repeated.digest


async def test_non_utf8_symlink_target_gets_stable_signature(tmp_path: Path):
    port = _make_port_dir(tmp_path, "port")
    (port / "link").symlink_to(os.fsdecode(b"target\xff"))

    signature = await scan_port_directory(port, PortSignatureCache())
    repeated = await scan_port_directory(port, PortSignatureCache())

    assert signature.is_stable
    assert signature.digest is not None
    assert signature.digest == repeated.digest


def _make_deep_directory(base: Path, depth: int) -> Path:
    path = base
    for _ in range(depth):
        path /= "d"
    path.mkdir(parents=True)
    return path


async def test_deeply_nested_tree_is_scanned_iteratively(tmp_path: Path):
    first_leaf = _make_deep_directory(_make_port_dir(tmp_path, "first"), 600)
    (first_leaf / "f.bin").write_bytes(b"deep content")
    second_leaf = _make_deep_directory(_make_port_dir(tmp_path, "second"), 600)
    (second_leaf / "f.bin").write_bytes(b"deep content")

    signature_first = await scan_port_directory(tmp_path / "first", PortSignatureCache())
    signature_second = await scan_port_directory(tmp_path / "second", PortSignatureCache())

    assert signature_first.is_stable
    assert signature_first.digest == signature_second.digest


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads chmod-000 files anyway")
async def test_unreadable_file_yields_unstable_signature_without_digest(tmp_path: Path):
    port = _make_port_dir(tmp_path, "port")
    hidden = port / "f.bin"
    hidden.write_bytes(b"content")
    hidden.chmod(0)

    try:
        signature = await scan_port_directory(port, PortSignatureCache())
    finally:
        hidden.chmod(0o600)

    empty_signature = await scan_port_directory(_make_port_dir(tmp_path, "empty"), PortSignatureCache())

    assert not signature.is_stable
    assert signature.digest is None
    assert signature.digest != empty_signature.digest


def _create_port_files(port: Path, count: int) -> None:
    for index in range(count):
        (port / f"f{index}.bin").write_bytes(b"x")


def _unlink_port_files(port: Path, stop: threading.Event) -> None:
    while not stop.is_set():
        with os.scandir(port) as scan:
            for entry in scan:
                with contextlib.suppress(OSError):
                    Path(entry.path).unlink()


async def test_file_deleted_during_scan_yields_unstable_signature_without_digest(tmp_path: Path):
    port = _make_port_dir(tmp_path, "port")

    unstable_seen = False
    for _ in range(10):
        # Fresh files and a fresh thread per retry: a Thread starts only once
        _create_port_files(port, 2000)
        stop = threading.Event()
        deleter = threading.Thread(target=_unlink_port_files, args=(port, stop))
        deleter.start()
        try:
            signature = await scan_port_directory(port, PortSignatureCache())
        finally:
            stop.set()
            deleter.join()
        if not signature.is_stable:
            unstable_seen = True
            break

    assert unstable_seen
    assert signature.digest is None


async def test_directory_with_only_special_file_signs_as_empty_directory(tmp_path: Path):
    port = _make_port_dir(tmp_path, "port")
    os.mkfifo(port / "pipe")
    empty = _make_port_dir(tmp_path, "empty")

    signature_port = await scan_port_directory(port, PortSignatureCache())
    signature_empty = await scan_port_directory(empty, PortSignatureCache())

    assert signature_port.is_stable
    assert signature_port.digest == signature_empty.digest


async def test_scan_does_not_block_the_event_loop(tmp_path: Path):
    port = _make_port_dir(tmp_path, "port")
    (port / "huge.bin").write_bytes(b"a" * (256 * 1024 * 1024))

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
