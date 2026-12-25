# pylint: disable=redefined-outer-name

import asyncio
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Final

import pytest
import xxhash
from pydantic import ByteSize, TypeAdapter
from simcore_service_dynamic_sidecar.modules.outputs._signature import (
    CachedFile,
    PortSignatureCache,
    ScanMode,
    scan_port_directory,
)

_MULTI_CHUNK_FILE_SIZE: Final[ByteSize] = TypeAdapter(ByteSize).validate_python("9MiB")
_MTIME_OFFSET_NS: Final[int] = 1000000000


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


def _reference_port_digest(files: dict[str, tuple[bytes, int]]) -> str:
    """Independent digest for a directory of plain files: xxh3_128 over kind, fsencoded
    relative path, mtime_ns and content digest per entry, entries sorted by fsencoded
    byte order
    """
    hasher = xxhash.xxh3_128()
    for name, (content, mtime_ns) in sorted(files.items(), key=lambda item: os.fsencode(item[0])):
        hasher.update(b"f\x00")
        hasher.update(os.fsencode(name))
        hasher.update(b"\x00")
        hasher.update(str(mtime_ns).encode())
        hasher.update(b"\x00")
        hasher.update(_content_digest(content).encode())
        hasher.update(b"\x00")
    return hasher.hexdigest()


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


async def test_digest_does_not_depend_on_creation_order(
    create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    first = create_port_dir("first")
    create_fixed_mtime_file(first / "a.bin", b"content a")
    create_fixed_mtime_file(first / "b.bin", b"content b")
    second = create_port_dir("second")
    create_fixed_mtime_file(second / "b.bin", b"content b")
    create_fixed_mtime_file(second / "a.bin", b"content a")

    digest_first = await scan_port_directory(first, PortSignatureCache())
    digest_second = await scan_port_directory(second, PortSignatureCache())

    assert digest_first == digest_second


def test_digest_is_deterministic_across_processes(
    create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    port = create_port_dir("port")
    create_fixed_mtime_file(port / os.fsdecode(b"weird\xffname.bin"), b"content")
    (port / "sub").mkdir()
    create_fixed_mtime_file(port / "sub" / "f.bin", b"nested")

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


async def test_digest_uses_relative_paths(create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]):
    content = b"deep content"
    first = create_port_dir("first")
    (first / "sub" / "deep").mkdir(parents=True)
    create_fixed_mtime_file(first / "sub" / "deep" / "f.bin", content)

    same = create_port_dir("same")
    (same / "sub" / "deep").mkdir(parents=True)
    create_fixed_mtime_file(same / "sub" / "deep" / "f.bin", content)

    moved = create_port_dir("moved")
    (moved / "elsewhere" / "deep").mkdir(parents=True)
    create_fixed_mtime_file(moved / "elsewhere" / "deep" / "f.bin", content)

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


async def test_equal_size_rewrite_with_restored_mtime_changes_digest(
    create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    port = create_port_dir("port")
    port_file = create_fixed_mtime_file(port / "f.bin", b"AAAA")
    fixed_mtime_ns = port_file.stat().st_mtime_ns

    cache = PortSignatureCache()
    digest_before = await scan_port_directory(port, cache)

    port_file.write_bytes(b"BBBB")
    os.utime(port_file, ns=(fixed_mtime_ns, fixed_mtime_ns))
    digest_after = await scan_port_directory(port, cache)

    assert digest_before != digest_after


async def test_mtime_only_change_changes_digest(
    create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    port = create_port_dir("port")
    port_file = create_fixed_mtime_file(port / "f.bin", b"content")

    cache = PortSignatureCache()
    digest_before = await scan_port_directory(port, cache)

    touched_mtime_ns = port_file.stat().st_mtime_ns + _MTIME_OFFSET_NS
    os.utime(port_file, ns=(touched_mtime_ns, touched_mtime_ns))
    digest_after_touch = await scan_port_directory(port, cache)

    assert digest_before != digest_after_touch


async def test_restoring_mtime_restores_digest(create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]):
    port = create_port_dir("port")
    port_file = create_fixed_mtime_file(port / "f.bin", b"content")
    fixed_mtime_ns = port_file.stat().st_mtime_ns

    cache = PortSignatureCache()
    digest_before = await scan_port_directory(port, cache)

    touched_mtime_ns = fixed_mtime_ns + _MTIME_OFFSET_NS
    os.utime(port_file, ns=(touched_mtime_ns, touched_mtime_ns))
    await scan_port_directory(port, cache)

    os.utime(port_file, ns=(fixed_mtime_ns, fixed_mtime_ns))
    digest_restored = await scan_port_directory(port, cache)

    assert digest_restored == digest_before


async def test_rewrite_with_same_content_and_new_mtime_changes_digest(
    create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    port = create_port_dir("port")
    port_file = create_fixed_mtime_file(port / "f.bin", b"content")
    new_mtime_ns = port_file.stat().st_mtime_ns + _MTIME_OFFSET_NS

    cache = PortSignatureCache()
    digest_before = await scan_port_directory(port, cache)

    port_file.write_bytes(b"content")
    os.utime(port_file, ns=(new_mtime_ns, new_mtime_ns))
    digest_after = await scan_port_directory(port, cache)

    assert digest_before != digest_after


async def test_rewrite_with_changed_content_and_restored_mtime_changes_digest(
    create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    port = create_port_dir("port")
    port_file = create_fixed_mtime_file(port / "f.bin", b"AAAA")
    fixed_mtime_ns = port_file.stat().st_mtime_ns

    cache = PortSignatureCache()
    digest_before = await scan_port_directory(port, cache)

    port_file.write_bytes(b"BBBB")
    os.utime(port_file, ns=(fixed_mtime_ns, fixed_mtime_ns))
    digest_after = await scan_port_directory(port, cache)

    assert digest_before != digest_after


async def test_touching_directory_does_not_change_digest(
    create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    port = create_port_dir("port")
    create_fixed_mtime_file(port / "f.bin", b"content")
    sub = port / "sub"
    sub.mkdir()

    cache = PortSignatureCache()
    digest_before = await scan_port_directory(port, cache)

    os.utime(port, ns=(port.stat().st_mtime_ns + _MTIME_OFFSET_NS,) * 2)
    os.utime(sub, ns=(sub.stat().st_mtime_ns + _MTIME_OFFSET_NS,) * 2)
    digest_after = await scan_port_directory(port, cache)

    assert digest_after == digest_before


async def test_touch_invalidates_the_cached_digest(
    create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    port = create_port_dir("port")
    port_file = create_fixed_mtime_file(port / "f.bin", b"content")
    fixed_mtime_ns = port_file.stat().st_mtime_ns

    cache = PortSignatureCache(
        files={Path("f.bin"): _cached_entry_for(port_file, digest=_content_digest(b"wrong content"))}
    )
    digest_cached = await scan_port_directory(port, cache)
    assert digest_cached == _reference_port_digest({"f.bin": (b"wrong content", fixed_mtime_ns)})

    os.utime(port_file, ns=(0, 0))
    digest_after_touch = await scan_port_directory(port, cache)

    assert digest_after_touch == _reference_port_digest({"f.bin": (b"content", 0)})


async def test_use_cache_reuses_cached_hash_when_stat_unchanged(
    create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    port = create_port_dir("port")
    port_file = create_fixed_mtime_file(port / "f.bin", b"content on disk")

    reference = create_port_dir("reference")
    create_fixed_mtime_file(reference / "f.bin", b"content in cache")

    on_disk_reference = create_port_dir("on_disk_reference")
    create_fixed_mtime_file(on_disk_reference / "f.bin", b"content on disk")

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
async def test_use_cache_rehashes_when_stat_field_changed(
    create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path], changed_field: str
):
    port = create_port_dir("port")
    port_file = create_fixed_mtime_file(port / "f.bin", b"content on disk")

    reference = create_port_dir("reference")
    create_fixed_mtime_file(reference / "f.bin", b"content on disk")

    entry = _cached_entry_for(port_file, digest=_content_digest(b"stale content"))
    stale_entry = replace(entry, **{changed_field: getattr(entry, changed_field) + 1})
    cache = PortSignatureCache(files={Path("f.bin"): stale_entry})

    digest = await scan_port_directory(port, cache)
    digest_reference = await scan_port_directory(reference, PortSignatureCache())

    assert digest == digest_reference


async def test_no_cache_scan_rehashes_regardless_of_cache(
    create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    port = create_port_dir("port")
    port_file = create_fixed_mtime_file(port / "f.bin", b"content on disk")

    reference = create_port_dir("reference")
    create_fixed_mtime_file(reference / "f.bin", b"content on disk")

    cache = PortSignatureCache(
        files={Path("f.bin"): _cached_entry_for(port_file, digest=_content_digest(b"content in cache"))}
    )

    digest = await scan_port_directory(port, cache, mode=ScanMode.NO_CACHE)
    digest_reference = await scan_port_directory(reference, PortSignatureCache())

    assert digest == digest_reference


async def test_no_cache_scan_refreshes_cache(create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]):
    port = create_port_dir("port")
    port_file = create_fixed_mtime_file(port / "f.bin", os.urandom(3 * 1024 * 1024))

    stale = _cached_entry_for(port_file, digest=_content_digest(b"stale content"))
    cache = PortSignatureCache(files={Path("other.bin"): stale})

    await scan_port_directory(port, cache, mode=ScanMode.NO_CACHE)

    assert cache.files == {Path("f.bin"): _cached_entry_for(port_file)}


async def test_cached_digest_of_chunked_file_matches_whole_file_reference(
    create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    port = create_port_dir("port")
    port_file = create_fixed_mtime_file(port / "big.bin", os.urandom(_MULTI_CHUNK_FILE_SIZE))

    cache = PortSignatureCache()
    await scan_port_directory(port, cache)

    assert cache.files == {Path("big.bin"): _cached_entry_for(port_file)}


async def test_non_utf8_names_are_stable_and_sorted_by_encoded_bytes(
    create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    port = create_port_dir("port")
    files = {
        os.fsdecode(b"\x80.bin"): b"first in byte order",
        os.fsdecode(b"\xc3\xa9.bin"): b"second in byte order",
    }
    for name, content in files.items():
        create_fixed_mtime_file(port / name, content)

    digest = await scan_port_directory(port, PortSignatureCache())
    repeated = await scan_port_directory(port, PortSignatureCache())

    assert digest == repeated
    assert digest == _reference_port_digest(
        {name: (content, (port / name).stat().st_mtime_ns) for name, content in files.items()}
    )


async def test_hidden_root_file_changes_digest(create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]):
    port = create_port_dir("port")
    create_fixed_mtime_file(port / "f.bin", b"content")

    digest_before = await scan_port_directory(port, PortSignatureCache())

    create_fixed_mtime_file(port / ".hidden", b"hidden content")
    digest_after = await scan_port_directory(port, PortSignatureCache())

    assert digest_before != digest_after


async def test_overlapping_scans_of_one_cache_agree(
    create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    port = create_port_dir("port")
    create_fixed_mtime_file(port / "a.bin", b"content a")
    (port / "sub").mkdir()
    create_fixed_mtime_file(port / "sub" / "b.bin", b"content b")

    cache = PortSignatureCache()
    digests = await asyncio.gather(*(scan_port_directory(port, cache) for _ in range(12)))

    assert len(set(digests)) == 1
