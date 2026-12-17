# pylint: disable=redefined-outer-name

import asyncio
import logging
import os
import random
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Final

import pytest
import xxhash
from common_library.async_tools import cancel_wait_task
from simcore_service_dynamic_sidecar.modules.outputs import _signature
from simcore_service_dynamic_sidecar.modules.outputs._signature import (
    CachedFile,
    PortDirectoryMissingError,
    PortSignatureCache,
    ScanMode,
    scan_port_directory,
)

_MULTI_CHUNK_FILE_SIZE: Final[int] = 9 * 1024 * 1024
_HUGE_FILE_SIZE: Final[int] = 256 * 1024 * 1024
_DEEP_TREE_DEPTH: Final[int] = 600
_MAX_CONCURRENT_HASHES: Final[int] = 2
_HASH_WORKER_SLEEP_S: Final[float] = 0.05
_SCHEDULING_JITTER_S: Final[float] = 0.02
_SCAN_TIMEOUT_S: Final[float] = 10


def _content_digest(data: bytes) -> str:
    return xxhash.xxh3_128(data).hexdigest()


def _cached_entry_for(path: Path, *, digest: str | None = None) -> CachedFile:
    stat_result = path.stat()
    return CachedFile(
        size=stat_result.st_size,
        mtime_ns=stat_result.st_mtime_ns,
        ctime_ns=stat_result.st_ctime_ns,
        digest=_content_digest(path.read_bytes()) if digest is None else digest,
    )


def _reference_port_digest(files: dict[str, bytes]) -> str:
    """Independent digest for a directory of plain files: xxh3_128 over kind, fsencoded
    relative path and content digest per entry, entries sorted by fsencoded byte order
    """
    hasher = xxhash.xxh3_128()
    for name, content in sorted(files.items(), key=lambda item: os.fsencode(item[0])):
        hasher.update(b"f\x00")
        hasher.update(os.fsencode(name))
        hasher.update(b"\x00")
        hasher.update(_content_digest(content).encode())
        hasher.update(b"\x00")
    return hasher.hexdigest()


@pytest.fixture
def create_port_dir(tmp_path: Path) -> Callable[[str], Path]:
    def _create(name: str) -> Path:
        path = tmp_path / name
        path.mkdir()
        return path

    return _create


async def test_empty_port_directories_share_one_digest(create_port_dir):
    first = create_port_dir("first")
    second = create_port_dir("second")

    digest_first = await scan_port_directory(first, PortSignatureCache())
    digest_second = await scan_port_directory(second, PortSignatureCache())

    assert digest_first == digest_second


async def test_empty_port_differs_from_port_with_empty_subdirectory(create_port_dir):
    empty = create_port_dir("empty")
    with_subdirectory = create_port_dir("with_subdirectory")
    (with_subdirectory / "sub").mkdir()

    digest_empty = await scan_port_directory(empty, PortSignatureCache())
    digest_with_sub = await scan_port_directory(with_subdirectory, PortSignatureCache())

    assert digest_empty != digest_with_sub


async def test_missing_port_directory_raises_missing_error(tmp_path: Path):
    missing = tmp_path / "absent"
    with pytest.raises(PortDirectoryMissingError, match=f"'{missing}' does not exist or is not a directory"):
        await scan_port_directory(missing, PortSignatureCache())


async def test_file_as_port_root_raises_missing_error(tmp_path: Path):
    file_as_root = tmp_path / "port"
    file_as_root.write_bytes(b"x")

    with pytest.raises(PortDirectoryMissingError):
        await scan_port_directory(file_as_root, PortSignatureCache())


async def test_broken_symlink_port_root_raises_missing_error(tmp_path: Path):
    broken_root = tmp_path / "port"
    broken_root.symlink_to(tmp_path / "absent")

    with pytest.raises(PortDirectoryMissingError):
        await scan_port_directory(broken_root, PortSignatureCache())


async def test_digest_does_not_depend_on_creation_order(create_port_dir):
    first = create_port_dir("first")
    (first / "a.bin").write_bytes(b"content a")
    (first / "b.bin").write_bytes(b"content b")
    second = create_port_dir("second")
    (second / "b.bin").write_bytes(b"content b")
    (second / "a.bin").write_bytes(b"content a")

    digest_first = await scan_port_directory(first, PortSignatureCache())
    digest_second = await scan_port_directory(second, PortSignatureCache())

    assert digest_first == digest_second


def test_digest_is_deterministic_across_processes(create_port_dir):
    port = create_port_dir("port")
    (port / os.fsdecode(b"weird\xffname.bin")).write_bytes(b"content")
    (port / "sub").mkdir()
    (port / "sub" / "f.bin").write_bytes(b"nested")

    script = (
        "import asyncio;"
        "from pathlib import Path;"
        "from simcore_service_dynamic_sidecar.modules.outputs._signature import "
        "PortSignatureCache, scan_port_directory;"
        f"print(asyncio.run(scan_port_directory(Path({str(port)!r}), PortSignatureCache())))"
    )
    completed = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
    )

    in_process_digest = asyncio.run(scan_port_directory(port, PortSignatureCache()))

    assert in_process_digest == completed.stdout.strip()


async def test_digest_uses_relative_paths(create_port_dir):
    content = b"deep content"
    first = create_port_dir("first")
    (first / "sub" / "deep").mkdir(parents=True)
    (first / "sub" / "deep" / "f.bin").write_bytes(content)

    same = create_port_dir("same")
    (same / "sub" / "deep").mkdir(parents=True)
    (same / "sub" / "deep" / "f.bin").write_bytes(content)

    moved = create_port_dir("moved")
    (moved / "elsewhere" / "deep").mkdir(parents=True)
    (moved / "elsewhere" / "deep" / "f.bin").write_bytes(content)

    digest_first = await scan_port_directory(first, PortSignatureCache())
    digest_same = await scan_port_directory(same, PortSignatureCache())
    digest_moved = await scan_port_directory(moved, PortSignatureCache())

    assert digest_first == digest_same
    assert digest_first != digest_moved


async def test_content_change_changes_digest(create_port_dir):
    port = create_port_dir("port")
    port_file = port / "f.bin"
    port_file.write_bytes(b"one")

    cache = PortSignatureCache()
    digest_before = await scan_port_directory(port, cache)

    port_file.write_bytes(b"a longer replacement")
    digest_after = await scan_port_directory(port, cache)

    assert digest_before != digest_after


async def test_equal_size_rewrite_with_restored_mtime_changes_digest(create_port_dir):
    port = create_port_dir("port")
    port_file = port / "f.bin"
    port_file.write_bytes(b"AAAA")

    before_stat = port_file.stat()
    cache = PortSignatureCache()
    digest_before = await scan_port_directory(port, cache)

    port_file.write_bytes(b"BBBB")
    os.utime(port_file, ns=(before_stat.st_atime_ns, before_stat.st_mtime_ns))
    digest_after = await scan_port_directory(port, cache)

    assert digest_before != digest_after


async def test_touch_invalidates_the_cached_digest(create_port_dir):
    port = create_port_dir("port")
    port_file = port / "f.bin"
    port_file.write_bytes(b"content")

    cache = PortSignatureCache(
        files={Path("f.bin"): _cached_entry_for(port_file, digest=_content_digest(b"wrong content"))}
    )
    digest_cached = await scan_port_directory(port, cache)
    assert digest_cached == _reference_port_digest({"f.bin": b"wrong content"})

    os.utime(port_file, ns=(0, 0))
    digest_after_touch = await scan_port_directory(port, cache)

    assert digest_after_touch == _reference_port_digest({"f.bin": b"content"})


async def test_use_cache_reuses_cached_hash_when_stat_unchanged(create_port_dir):
    port = create_port_dir("port")
    port_file = port / "f.bin"
    port_file.write_bytes(b"content on disk")

    reference = create_port_dir("reference")
    (reference / "f.bin").write_bytes(b"content in cache")

    on_disk_reference = create_port_dir("on_disk_reference")
    (on_disk_reference / "f.bin").write_bytes(b"content on disk")

    cache = PortSignatureCache(
        files={Path("f.bin"): _cached_entry_for(port_file, digest=_content_digest(b"content in cache"))}
    )

    digest_default = await scan_port_directory(port, cache)
    digest_explicit = await scan_port_directory(port, PortSignatureCache(), mode=ScanMode.USE_CACHE)
    digest_reference = await scan_port_directory(reference, PortSignatureCache())
    digest_on_disk = await scan_port_directory(on_disk_reference, PortSignatureCache())

    assert digest_default == digest_reference
    assert digest_explicit == digest_on_disk


@pytest.mark.parametrize("changed_field", ["size", "mtime_ns", "ctime_ns"])
async def test_use_cache_rehashes_when_stat_field_changed(create_port_dir, changed_field: str):
    port = create_port_dir("port")
    port_file = port / "f.bin"
    port_file.write_bytes(b"content on disk")

    reference = create_port_dir("reference")
    (reference / "f.bin").write_bytes(b"content on disk")

    entry = _cached_entry_for(port_file, digest=_content_digest(b"stale content"))
    stale_entry = replace(entry, **{changed_field: getattr(entry, changed_field) + 1})
    cache = PortSignatureCache(files={Path("f.bin"): stale_entry})

    digest = await scan_port_directory(port, cache)
    digest_reference = await scan_port_directory(reference, PortSignatureCache())

    assert digest == digest_reference


async def test_no_cache_scan_rehashes_regardless_of_cache(create_port_dir):
    port = create_port_dir("port")
    port_file = port / "f.bin"
    port_file.write_bytes(b"content on disk")

    reference = create_port_dir("reference")
    (reference / "f.bin").write_bytes(b"content on disk")

    cache = PortSignatureCache(
        files={Path("f.bin"): _cached_entry_for(port_file, digest=_content_digest(b"content in cache"))}
    )

    digest = await scan_port_directory(port, cache, mode=ScanMode.NO_CACHE)
    digest_reference = await scan_port_directory(reference, PortSignatureCache())

    assert digest == digest_reference


async def test_no_cache_scan_refreshes_cache(create_port_dir):
    port = create_port_dir("port")
    port_file = port / "f.bin"
    content = os.urandom(3 * 1024 * 1024)
    port_file.write_bytes(content)

    stale = _cached_entry_for(port_file, digest=_content_digest(b"stale content"))
    cache = PortSignatureCache(files={Path("other.bin"): stale})

    await scan_port_directory(port, cache, mode=ScanMode.NO_CACHE)

    assert cache.files == {Path("f.bin"): _cached_entry_for(port_file)}


async def test_cached_digest_of_chunked_file_matches_whole_file_reference(create_port_dir):
    port = create_port_dir("port")
    port_file = port / "big.bin"
    content = os.urandom(_MULTI_CHUNK_FILE_SIZE)
    port_file.write_bytes(content)

    cache = PortSignatureCache()
    await scan_port_directory(port, cache)

    assert cache.files == {Path("big.bin"): _cached_entry_for(port_file, digest=_content_digest(content))}


async def test_non_utf8_names_are_stable_and_sorted_by_encoded_bytes(create_port_dir):
    port = create_port_dir("port")
    files = {
        os.fsdecode(b"\x80.bin"): b"first in byte order",
        os.fsdecode(b"\xc3\xa9.bin"): b"second in byte order",
    }
    for name, content in files.items():
        (port / name).write_bytes(content)

    digest = await scan_port_directory(port, PortSignatureCache())
    repeated = await scan_port_directory(port, PortSignatureCache())

    assert digest == repeated
    assert digest == _reference_port_digest(files)


async def test_non_utf8_link_target_is_hashed_by_content(tmp_path: Path, create_port_dir):
    port = create_port_dir("port")
    target = tmp_path / os.fsdecode(b"target\xff.bin")
    target.write_bytes(b"content")
    (port / "link").symlink_to(target)

    reference = create_port_dir("reference")
    (reference / "link").write_bytes(b"content")

    digest = await scan_port_directory(port, PortSignatureCache())
    repeated = await scan_port_directory(port, PortSignatureCache())
    digest_reference = await scan_port_directory(reference, PortSignatureCache())

    assert digest == repeated
    assert digest == digest_reference


async def test_link_to_file_matches_regular_file_of_same_content(tmp_path: Path, create_port_dir):
    port = create_port_dir("port")
    outside_file = tmp_path / "outside.bin"
    outside_file.write_bytes(b"outside content")
    (port / "link").symlink_to(outside_file)

    reference = create_port_dir("reference")
    (reference / "link").write_bytes(b"outside content")

    digest_link = await scan_port_directory(port, PortSignatureCache())
    digest_reference = await scan_port_directory(reference, PortSignatureCache())

    assert digest_link == digest_reference


async def test_link_target_content_change_changes_digest(tmp_path: Path, create_port_dir):
    port = create_port_dir("port")
    target = tmp_path / "target.bin"
    target.write_bytes(b"one")
    (port / "link").symlink_to(target)

    digest_before = await scan_port_directory(port, PortSignatureCache())

    target.write_bytes(b"a longer replacement")
    digest_after = await scan_port_directory(port, PortSignatureCache())

    assert digest_before != digest_after


async def test_retargeting_link_to_identical_bytes_keeps_digest(tmp_path: Path, create_port_dir):
    port = create_port_dir("port")
    first_target = tmp_path / "target-a.bin"
    first_target.write_bytes(b"same bytes")
    link = port / "link"
    link.symlink_to(first_target)

    digest_before = await scan_port_directory(port, PortSignatureCache())

    second_target = tmp_path / "target-b.bin"
    second_target.write_bytes(b"same bytes")
    link.unlink()
    link.symlink_to(second_target)
    digest_after = await scan_port_directory(port, PortSignatureCache())

    assert digest_before == digest_after


async def test_link_to_file_cache_validity_uses_target_stat(tmp_path: Path, create_port_dir):
    port = create_port_dir("port")
    target = tmp_path / "target.bin"
    target.write_bytes(b"AAAA")
    link = port / "link"
    link.symlink_to(target)

    cache = PortSignatureCache()
    digest_before = await scan_port_directory(port, cache)

    # rewriting the target leaves the link's own stat untouched
    target.write_bytes(b"BBBB")
    digest_after = await scan_port_directory(port, cache)

    assert digest_before != digest_after


async def test_link_to_directory_hashes_target_under_the_link_path(tmp_path: Path, create_port_dir):
    outside_directory = tmp_path / "outside_dir"
    (outside_directory / "nested").mkdir(parents=True)
    (outside_directory / "nested" / "f.bin").write_bytes(b"nested content")

    port = create_port_dir("port")
    (port / "data").symlink_to(outside_directory)

    reference = create_port_dir("reference")
    (reference / "data" / "nested").mkdir(parents=True)
    (reference / "data" / "nested" / "f.bin").write_bytes(b"nested content")

    digest_link = await scan_port_directory(port, PortSignatureCache())
    digest_reference = await scan_port_directory(reference, PortSignatureCache())

    assert digest_link == digest_reference


async def test_link_to_directory_content_change_changes_digest(tmp_path: Path, create_port_dir):
    outside_directory = tmp_path / "outside_dir"
    outside_directory.mkdir()
    target_file = outside_directory / "f.bin"
    target_file.write_bytes(b"one")

    port = create_port_dir("port")
    (port / "data").symlink_to(outside_directory)

    digest_before = await scan_port_directory(port, PortSignatureCache())

    target_file.write_bytes(b"a longer replacement")
    digest_after = await scan_port_directory(port, PortSignatureCache())

    assert digest_before != digest_after


async def test_link_back_to_port_root_adds_no_content(create_port_dir):
    port = create_port_dir("port")
    (port / "f.bin").write_bytes(b"content")
    (port / "self").symlink_to(port)

    reference = create_port_dir("reference")
    (reference / "f.bin").write_bytes(b"content")

    digest_port = await scan_port_directory(port, PortSignatureCache())
    digest_reference = await scan_port_directory(reference, PortSignatureCache())

    assert digest_port == digest_reference


async def test_cyclic_links_terminate_and_changes_detected(create_port_dir):
    port = create_port_dir("port")
    (port / "a").mkdir()
    (port / "b").mkdir()
    (port / "a" / "link_b").symlink_to(port / "b")
    (port / "b" / "link_a").symlink_to(port / "a")
    target_file = port / "b" / "f.bin"
    target_file.write_bytes(b"one")

    digest_before = await scan_port_directory(port, PortSignatureCache())

    target_file.write_bytes(b"a longer replacement")
    digest_after = await scan_port_directory(port, PortSignatureCache())

    assert digest_before != digest_after


async def test_each_added_link_to_hashed_directory_changes_digest(create_port_dir):
    port = create_port_dir("port")
    (port / "data").mkdir()
    (port / "data" / "f.bin").write_bytes(b"content")

    digest_plain = await scan_port_directory(port, PortSignatureCache())

    (port / "latest").symlink_to(port / "data")
    digest_one_link = await scan_port_directory(port, PortSignatureCache())

    (port / "second").symlink_to(port / "data")
    digest_two_links = await scan_port_directory(port, PortSignatureCache())

    (port / "second").unlink()
    digest_after_removal = await scan_port_directory(port, PortSignatureCache())

    (port / "latest").unlink()
    digest_after_both_removals = await scan_port_directory(port, PortSignatureCache())

    assert digest_one_link != digest_plain
    assert digest_two_links != digest_one_link
    assert digest_after_removal == digest_one_link
    assert digest_after_both_removals == digest_plain


async def test_directory_link_matches_real_copy_under_both_names(create_port_dir):
    port = create_port_dir("port")
    (port / "data" / "sub").mkdir(parents=True)
    (port / "data" / "f.bin").write_bytes(b"content")
    (port / "data" / "sub" / "g.bin").write_bytes(b"nested content")
    (port / "latest").symlink_to(port / "data")

    reference = create_port_dir("reference")
    for name in ("data", "latest"):
        (reference / name / "sub").mkdir(parents=True)
        (reference / name / "f.bin").write_bytes(b"content")
        (reference / name / "sub" / "g.bin").write_bytes(b"nested content")

    digest_port = await scan_port_directory(port, PortSignatureCache())
    digest_reference = await scan_port_directory(reference, PortSignatureCache())

    assert digest_port == digest_reference


async def test_sibling_directory_link_hashes_content_under_both_paths(create_port_dir):
    port = create_port_dir("port")
    (port / "a" / "sub").mkdir(parents=True)
    (port / "a" / "sub" / "f.bin").write_bytes(b"content")
    (port / "b").symlink_to(port / "a")

    single_copy = create_port_dir("single_copy")
    (single_copy / "a" / "sub").mkdir(parents=True)
    (single_copy / "a" / "sub" / "f.bin").write_bytes(b"content")

    both_copies = create_port_dir("both_copies")
    for name in ("a", "b"):
        (both_copies / name / "sub").mkdir(parents=True)
        (both_copies / name / "sub" / "f.bin").write_bytes(b"content")

    digest_port = await scan_port_directory(port, PortSignatureCache())
    digest_single = await scan_port_directory(single_copy, PortSignatureCache())
    digest_both = await scan_port_directory(both_copies, PortSignatureCache())

    assert digest_port == digest_both
    assert digest_port != digest_single


async def test_link_to_ancestor_directory_terminates_scan(create_port_dir):
    port = create_port_dir("port")
    deep = port / "sub" / "deep"
    deep.mkdir(parents=True)
    (deep / "f.bin").write_bytes(b"content")
    (deep / "up").symlink_to(port / "sub")
    (deep / "itself").symlink_to(deep)

    digest = await scan_port_directory(port, PortSignatureCache())
    repeated = await scan_port_directory(port, PortSignatureCache())

    assert digest == repeated


async def test_symlinked_port_root_matches_target_directory_digest(tmp_path: Path, create_port_dir):
    target = create_port_dir("target")
    (target / "f.bin").write_bytes(b"content")
    (target / "sub").mkdir()
    linked_root = tmp_path / "port"
    linked_root.symlink_to(target)

    digest_target = await scan_port_directory(target, PortSignatureCache())
    digest_linked = await scan_port_directory(linked_root, PortSignatureCache())

    assert digest_linked == digest_target


async def test_hidden_root_file_changes_digest(create_port_dir):
    port = create_port_dir("port")
    (port / "f.bin").write_bytes(b"content")

    digest_before = await scan_port_directory(port, PortSignatureCache())

    (port / ".hidden").write_bytes(b"hidden content")
    digest_after = await scan_port_directory(port, PortSignatureCache())

    assert digest_before != digest_after


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads chmod-000 files anyway")
async def test_unreadable_file_gets_new_random_digest_each_scan(create_port_dir, caplog: pytest.LogCaptureFixture):
    port = create_port_dir("port")
    unreadable = port / "f.bin"
    unreadable.write_bytes(b"content")
    unreadable.chmod(0)

    cache = PortSignatureCache()
    caplog.set_level(logging.WARNING)
    try:
        digest_first = await scan_port_directory(port, cache)
        digest_second = await scan_port_directory(port, cache)
    finally:
        unreadable.chmod(0o600)

    assert digest_first != digest_second
    assert "f.bin" in caplog.text
    assert Path("f.bin") not in cache.files


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists chmod-000 directories anyway")
async def test_unreadable_directory_gets_new_random_digest_each_scan(
    create_port_dir,
    caplog: pytest.LogCaptureFixture,
):
    port = create_port_dir("port")
    locked = port / "locked"
    locked.mkdir()
    (locked / "f.bin").write_bytes(b"content")
    locked.chmod(0)

    caplog.set_level(logging.WARNING)
    try:
        digest_first = await scan_port_directory(port, PortSignatureCache())
        digest_second = await scan_port_directory(port, PortSignatureCache())
    finally:
        locked.chmod(0o755)

    assert digest_first != digest_second
    assert "locked" in caplog.text


@pytest.mark.skipif(os.geteuid() == 0, reason="root stats entries in chmod-444 directories anyway")
async def test_unstatable_child_gets_new_random_digest_and_is_not_cached(
    create_port_dir,
    caplog: pytest.LogCaptureFixture,
):
    port = create_port_dir("port")
    unsearchable = port / "locked"
    unsearchable.mkdir()
    hidden = unsearchable / "f.bin"
    hidden.write_bytes(b"one")
    unsearchable.chmod(0o444)

    cache = PortSignatureCache()
    caplog.set_level(logging.WARNING)
    try:
        digest_first = await scan_port_directory(port, cache)

        unsearchable.chmod(0o755)
        hidden.write_bytes(b"a longer replacement")
        unsearchable.chmod(0o444)

        digest_second = await scan_port_directory(port, cache)
    finally:
        unsearchable.chmod(0o755)

    assert digest_first != digest_second
    assert "f.bin" in caplog.text
    assert cache.files == {}


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists chmod-000 directories anyway")
async def test_unlistable_root_gets_new_random_digest_each_scan(
    create_port_dir,
    caplog: pytest.LogCaptureFixture,
):
    port = create_port_dir("port")
    (port / "f.bin").write_bytes(b"content")
    port.chmod(0)

    caplog.set_level(logging.WARNING)
    try:
        digest_first = await scan_port_directory(port, PortSignatureCache())
        digest_second = await scan_port_directory(port, PortSignatureCache())
    finally:
        port.chmod(0o755)

    assert digest_first != digest_second
    assert "port" in caplog.text


async def test_file_that_vanishes_at_open_gets_random_digest(
    create_port_dir,
    monkeypatch: pytest.MonkeyPatch,
):
    port = create_port_dir("port")
    (port / "gone.bin").write_bytes(b"content")
    (port / "keep.bin").write_bytes(b"content")

    real_open = Path.open

    def _open(self: Path, *args, **kwargs):
        if self.name == "gone.bin":
            raise FileNotFoundError(self)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _open)

    cache = PortSignatureCache()
    digest_first = await scan_port_directory(port, cache)
    assert Path("gone.bin") not in cache.files
    assert Path("keep.bin") in cache.files
    digest_second = await scan_port_directory(port, cache)

    assert digest_first != digest_second


async def test_entry_that_vanishes_before_stat_is_excluded(
    create_port_dir,
    monkeypatch: pytest.MonkeyPatch,
):
    port = create_port_dir("port")
    (port / "f.bin").write_bytes(b"content")
    (port / "gone.bin").write_bytes(b"content")

    reference = create_port_dir("reference")
    (reference / "f.bin").write_bytes(b"content")

    real_stat = Path.stat

    def _stat(self: Path, **kwargs):
        if self.name == "gone.bin":
            raise FileNotFoundError(self)
        return real_stat(self, **kwargs)

    monkeypatch.setattr(Path, "stat", _stat)

    digest = await scan_port_directory(port, PortSignatureCache())
    digest_reference = await scan_port_directory(reference, PortSignatureCache())

    assert digest == digest_reference


async def test_fifo_is_excluded_and_never_opened(create_port_dir):
    with_file = create_port_dir("with_file")
    (with_file / "f.bin").write_bytes(b"content")

    port = create_port_dir("port")
    (port / "f.bin").write_bytes(b"content")
    os.mkfifo(port / "pipe")

    empty = create_port_dir("empty")
    only_fifo = create_port_dir("only_fifo")
    os.mkfifo(only_fifo / "pipe")

    async with asyncio.timeout(_SCAN_TIMEOUT_S):
        digest_port = await scan_port_directory(port, PortSignatureCache())
        digest_only_fifo = await scan_port_directory(only_fifo, PortSignatureCache())

    digest_with_file = await scan_port_directory(with_file, PortSignatureCache())
    digest_empty = await scan_port_directory(empty, PortSignatureCache())

    assert digest_port == digest_with_file
    assert digest_only_fifo == digest_empty


async def test_link_to_fifo_is_excluded(tmp_path: Path, create_port_dir):
    outside_fifo = tmp_path / "pipe"
    os.mkfifo(outside_fifo)

    port = create_port_dir("port")
    (port / "f.bin").write_bytes(b"content")
    (port / "link").symlink_to(outside_fifo)

    reference = create_port_dir("reference")
    (reference / "f.bin").write_bytes(b"content")

    async with asyncio.timeout(_SCAN_TIMEOUT_S):
        digest = await scan_port_directory(port, PortSignatureCache())
    digest_reference = await scan_port_directory(reference, PortSignatureCache())

    assert digest == digest_reference


async def test_dangling_link_is_excluded(tmp_path: Path, create_port_dir):
    port = create_port_dir("port")
    (port / "f.bin").write_bytes(b"content")
    (port / "link").symlink_to(tmp_path / "absent")

    reference = create_port_dir("reference")
    (reference / "f.bin").write_bytes(b"content")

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

    async with asyncio.timeout(_SCAN_TIMEOUT_S):
        digest = await scan_port_directory(port, PortSignatureCache())
    digest_empty = await scan_port_directory(empty, PortSignatureCache())

    assert digest == digest_empty
    listener.close()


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
        time.sleep(_HASH_WORKER_SLEEP_S)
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
        (port / f"f{index}.bin").write_bytes(os.urandom(_MULTI_CHUNK_FILE_SIZE // 2))

    real_hash_file = _signature._hash_file  # noqa: SLF001  # pylint: disable=protected-access
    rng = random.Random()  # noqa: S311  # jitter only, reseeded every run

    def _jittered_hash_file(path: Path) -> str:
        time.sleep(rng.random() * _SCHEDULING_JITTER_S)
        return real_hash_file(path)

    monkeypatch.setattr(_signature, "_hash_file", _jittered_hash_file)

    digests = {await scan_port_directory(port, PortSignatureCache()) for _ in range(5)}

    assert len(digests) == 1


def _make_deep_directory(base: Path, depth: int) -> Path:
    path = base
    for _ in range(depth):
        path /= "d"
    path.mkdir(parents=True)
    return path


async def test_deeply_nested_tree_is_scanned_iteratively(tmp_path: Path, create_port_dir):
    first_leaf = _make_deep_directory(create_port_dir("first"), _DEEP_TREE_DEPTH)
    (first_leaf / "f.bin").write_bytes(b"deep content")
    second_leaf = _make_deep_directory(create_port_dir("second"), _DEEP_TREE_DEPTH)
    (second_leaf / "f.bin").write_bytes(b"deep content")

    digest_first = await scan_port_directory(tmp_path / "first", PortSignatureCache())
    digest_second = await scan_port_directory(tmp_path / "second", PortSignatureCache())

    assert digest_first == digest_second


async def test_scan_does_not_block_the_event_loop(create_port_dir):
    port = create_port_dir("port")
    (port / "huge.bin").write_bytes(b"a" * _HUGE_FILE_SIZE)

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


async def test_overlapping_scans_of_one_cache_agree(create_port_dir):
    port = create_port_dir("port")
    (port / "a.bin").write_bytes(b"content a")
    (port / "sub").mkdir()
    (port / "sub" / "b.bin").write_bytes(b"content b")

    cache = PortSignatureCache()
    digests = await asyncio.gather(*(scan_port_directory(port, cache) for _ in range(12)))

    assert len(set(digests)) == 1
