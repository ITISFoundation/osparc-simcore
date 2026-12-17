"""Content signature of one output port directory

The scan follows links the way the upload follows them, and it may hash hidden
root entries even though the archive excludes them.
"""

import asyncio
import logging
import secrets
import stat
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Final

import xxhash
from annotated_types import doc
from common_library.errors_classes import OsparcErrorMixin
from pydantic import ByteSize

_logger: Final[logging.Logger] = logging.getLogger(__name__)

_HASH_CHUNK_SIZE: Final[Annotated[ByteSize, doc("bytes per file read while hashing")]] = ByteSize(4 * 1024 * 1024)

_KIND_FILE: Final[str] = "f"
_KIND_DIR: Final[str] = "d"
_KIND_OTHER: Final[str] = "o"
_ENTRY_SEPARATOR: Final[Annotated[bytes, doc("null bytes cannot appear in names, so entries never collide")]] = b"\x00"

type _DirectoryIdentity = tuple[int, int]
type _FileStat = tuple[int, int, int]
# an entry is its sort key (relative path bytes) and the bytes it hashes as
type _Entry = tuple[bytes, bytes]
type _FileSnapshot = tuple[Path, Path, _FileStat]
type _DirFrame = tuple[Path, Path, frozenset[_DirectoryIdentity]]
type _ScannedFiles = dict[str, CachedFile]


class PortDirectoryMissingError(OsparcErrorMixin, RuntimeError):
    code: str = "dynamic_sidecar.outputs_signature.port_directory_missing"  # type: ignore[assignment]
    msg_template: str = "Port directory '{directory}' does not exist or is not a directory"

    directory: Path


class ScanMode(StrEnum):
    USE_CACHE = "use_cache"
    NO_CACHE = "no_cache"


@dataclass(frozen=True, slots=True)
class CachedFile:
    size: int
    mtime_ns: int
    ctime_ns: int
    digest: str


@dataclass(slots=True)
class PortSignatureCache:
    """Reusable per-file hashes of one port, keyed by relative path"""

    files: dict[str, CachedFile] = field(default_factory=dict)


def _entry(kind: str, rel_path: Path, digest: str) -> _Entry:
    payload = _ENTRY_SEPARATOR.join((kind.encode(), bytes(rel_path), digest.encode(), b""))
    return bytes(rel_path), payload


def _file_entry(snapshot: _FileSnapshot, cache: PortSignatureCache, mode: ScanMode, scanned: _ScannedFiles) -> _Entry:
    rel_path, path, file_stat = snapshot
    key = str(rel_path)
    cached = None if mode is ScanMode.NO_CACHE else cache.files.get(key)
    if cached is not None and (cached.size, cached.mtime_ns, cached.ctime_ns) == file_stat:
        scanned[key] = cached
        return _entry(_KIND_FILE, rel_path, cached.digest)
    hasher = xxhash.xxh3_128()
    try:
        # a file swapped for a FIFO between stat() and open() blocks this read; O_NONBLOCK is deliberately not used
        with path.open("rb") as file:
            while chunk := file.read(_HASH_CHUNK_SIZE):
                hasher.update(chunk)
    except OSError:
        # a fresh digest each scan makes the port upload its data again
        _logger.warning("Failed hashing file: %s", path, exc_info=True)
        return _entry(_KIND_FILE, rel_path, secrets.token_hex(16))
    digest = hasher.hexdigest()
    scanned[key] = CachedFile(*file_stat, digest=digest)
    return _entry(_KIND_FILE, rel_path, digest)


def _snapshot_child(
    child: Path,
    rel_path: Path,
    ancestor_ids: frozenset[_DirectoryIdentity],
    stack: list[_DirFrame],
    snapshots: list[_FileSnapshot],
) -> _Entry | None:
    try:
        # one stat follows links, classifies and supplies the cache validity stat
        stat_result = child.stat()
    except FileNotFoundError:
        # FileNotFoundError means a dangling link or an entry removed after listing
        return _entry(_KIND_OTHER, rel_path, xxhash.xxh3_128(bytes(rel_path)).hexdigest())
    except OSError:
        # Path.is_dir() and Path.is_file() would return False here
        _logger.warning("Failed stating entry: %s", child, exc_info=True)
        return _entry(_KIND_OTHER, rel_path, secrets.token_hex(16))
    if stat.S_ISDIR(stat_result.st_mode):
        identity = (stat_result.st_dev, stat_result.st_ino)
        # a link onto an ancestor directory only counts as a child
        if identity not in ancestor_ids:
            stack.append((child, rel_path, ancestor_ids | {identity}))
        return None
    if stat.S_ISREG(stat_result.st_mode):
        file_stat = (stat_result.st_size, stat_result.st_mtime_ns, stat_result.st_ctime_ns)
        snapshots.append((rel_path, child, file_stat))
        return None
    # a FIFO, socket or device is never opened
    return _entry(_KIND_OTHER, rel_path, xxhash.xxh3_128(bytes(rel_path)).hexdigest())


def _list_children(path: Path, root: Path, *, is_root: bool) -> list[Path] | None:
    """Children in byte order, or None when the directory cannot be listed"""
    try:
        # bytes order keeps non-UTF-8 names byte-exact and locale-independent
        return sorted(path.iterdir(), key=bytes)
    except OSError as error:
        if is_root and isinstance(error, FileNotFoundError | NotADirectoryError):
            raise PortDirectoryMissingError(directory=root) from error
        _logger.warning("Failed listing directory: %s", path, exc_info=True)
        return None


def _snapshot(root: Path) -> tuple[list[_Entry], list[_FileSnapshot]]:
    entries: list[_Entry] = []
    snapshots: list[_FileSnapshot] = []
    try:
        root_stat = root.stat()
        ancestor_ids: frozenset[_DirectoryIdentity] = frozenset({(root_stat.st_dev, root_stat.st_ino)})
    except (FileNotFoundError, NotADirectoryError) as error:
        raise PortDirectoryMissingError(directory=root) from error
    except OSError:
        _logger.warning("Failed stating port directory: %s", root, exc_info=True)
        ancestor_ids = frozenset()
    stack: list[_DirFrame] = [(root, Path(), ancestor_ids)]
    while stack:
        path, rel_dir, frame_ancestors = stack.pop()
        is_root = rel_dir == Path()
        children = _list_children(path, root, is_root=is_root)
        if children is None:
            entries.append(_entry(_KIND_DIR, rel_dir, secrets.token_hex(16)))
            continue
        for child in children:
            entry = _snapshot_child(child, rel_dir / child.name, frame_ancestors, stack, snapshots)
            if entry is not None:
                entries.append(entry)
        if not is_root and not children:
            entries.append(_entry(_KIND_DIR, rel_dir, ""))
    return entries, snapshots


def _scan_directory(port_directory: Path, cache: PortSignatureCache, mode: ScanMode) -> str:
    entries, snapshots = _snapshot(port_directory)
    scanned: _ScannedFiles = {}
    entries.extend(_file_entry(snapshot, cache, mode, scanned) for snapshot in snapshots)
    cache.files = scanned
    hasher = xxhash.xxh3_128()
    # entries hash in byte order of their relative paths
    for _, payload in sorted(entries):
        hasher.update(payload)
    return hasher.hexdigest()


async def scan_port_directory(
    port_directory: Path,
    cache: PortSignatureCache,
    *,
    mode: ScanMode = ScanMode.USE_CACHE,
) -> str:
    """Return the digest of the port content, off the event loop

    USE_CACHE mode reuses a cached file hash when size, mtime and ctime are
    unchanged; NO_CACHE mode re-hashes every file. The scan replaces the cache
    with the file hashes it used. An entry that cannot be read contributes a
    fresh random digest, so its port is uploaded again.

    Raises:
        PortDirectoryMissingError: if the port directory does not exist or is not a directory
    """
    return await asyncio.to_thread(_scan_directory, port_directory, cache, mode)
