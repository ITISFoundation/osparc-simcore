"""Content signature of one output port directory

The scan follows links the way the upload follows them, and it may hash hidden
root entries even though the archive excludes them.
"""

import asyncio
import logging
import os
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Final

import xxhash
from annotated_types import doc
from common_library.errors_classes import OsparcErrorMixin

_logger: Final[logging.Logger] = logging.getLogger(__name__)

_HASH_CHUNK_SIZE: Final[Annotated[int, doc("bytes per file read while hashing")]] = 4 * 1024 * 1024

_KIND_FILE: Final[str] = "f"
_KIND_EMPTY_DIR: Final[str] = "d"
_ENTRY_SEPARATOR: Final[
    Annotated[bytes, doc("null bytes cannot appear in names, so no entry serializes ambiguously")]
] = b"\x00"

type _DirectoryIdentity = tuple[int, int]


class PortDirectoryMissingError(OsparcErrorMixin, RuntimeError):
    code: str = "dynamic_sidecar.outputs_signature.port_directory_missing"  # type: ignore[assignment]
    msg_template: str = "Port directory {directory} does not exist or is not a directory"

    directory: Path


class ScanMode(StrEnum):
    NORMAL = "normal"
    FULL = "full"


@dataclass(frozen=True, slots=True)
class PortSignature:
    """Digest of the port content; an unstable scan carries no digest to compare"""

    digest: str | None
    is_stable: bool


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


def _file_content_digest(path: Path) -> str:
    hasher = xxhash.xxh3_128()
    with path.open("rb") as file:
        while chunk := file.read(_HASH_CHUNK_SIZE):
            hasher.update(chunk)
    return hasher.hexdigest()


def _directory_identity(stat_result: os.stat_result) -> _DirectoryIdentity:
    return (stat_result.st_dev, stat_result.st_ino)


def _same_stat(first: os.stat_result, second: os.stat_result) -> bool:
    return (first.st_ino, first.st_size, first.st_mtime_ns, first.st_ctime_ns) == (
        second.st_ino,
        second.st_size,
        second.st_mtime_ns,
        second.st_ctime_ns,
    )


def _matches_cache(before: os.stat_result, cached: CachedFile) -> bool:
    return (before.st_size, before.st_mtime_ns, before.st_ctime_ns) == (
        cached.size,
        cached.mtime_ns,
        cached.ctime_ns,
    )


@dataclass(slots=True)
class _DirFrame:
    dir_path: str
    rel_prefix: str
    marker_rel_path: str | None
    ancestor_ids: frozenset[_DirectoryIdentity]
    has_entries: bool = False


@dataclass(slots=True)
class _ScanState:
    cache: PortSignatureCache
    mode: ScanMode
    entries: list[tuple[str, str, str]] = field(default_factory=list)
    scanned_files: dict[str, CachedFile] = field(default_factory=dict)
    stable: bool = True

    def process_file(self, entry: os.DirEntry[str], rel_path: str) -> None:
        try:
            # entry.stat follows links, so the cache validity checks the target's stat
            before = entry.stat()
            cached = None if self.mode is ScanMode.FULL else self.cache.files.get(rel_path)
            if cached is not None and _matches_cache(before, cached):
                digest = cached.digest
            else:
                file_path = Path(entry.path)
                digest = _file_content_digest(file_path)
                # DirEntry.stat caches, so the after stat needs a fresh Path.stat
                if not _same_stat(before, file_path.stat()):
                    _logger.warning("File changed while hashing: %s", entry.path)
                    self.stable = False
                    return
        except OSError:
            _logger.warning("Failed hashing file: %s", entry.path, exc_info=True)
            self.stable = False
            return
        self.scanned_files[rel_path] = CachedFile(
            size=before.st_size,
            mtime_ns=before.st_mtime_ns,
            ctime_ns=before.st_ctime_ns,
            digest=digest,
        )
        self.entries.append((_KIND_FILE, rel_path, digest))

    @staticmethod
    def push_directory(
        entry: os.DirEntry[str],
        rel_path: str,
        frame: _DirFrame,
        stack: list[_DirFrame],
    ) -> None:
        identity = _directory_identity(entry.stat())
        if identity in frame.ancestor_ids:
            # a link back onto the ancestor chain would make the walk loop
            return
        stack.append(
            _DirFrame(
                dir_path=os.path.realpath(entry.path),
                rel_prefix=f"{rel_path}/",
                marker_rel_path=rel_path,
                ancestor_ids=frame.ancestor_ids | {identity},
            ),
        )

    def process_entry(
        self,
        entry: os.DirEntry[str],
        rel_path: str,
        frame: _DirFrame,
        stack: list[_DirFrame],
    ) -> None:
        try:
            if entry.is_dir():
                frame.has_entries = True
                self.push_directory(entry, rel_path, frame, stack)
            elif entry.is_file():
                frame.has_entries = True
                self.process_file(entry, rel_path)
            elif entry.is_symlink():
                # is_dir and is_file follow links, so this link reaches no hashable content
                _logger.warning("Link does not reach a file or directory: %s", entry.path)
                self.stable = False
            else:
                # the platform archiver blocks forever on a FIFO, so this port cannot be archived
                _logger.warning("Special file in port directory: %s", entry.path)
                self.stable = False
        except OSError:
            _logger.warning("Failed reading entry: %s", entry.path, exc_info=True)
            self.stable = False

    def walk(self, root_path: str) -> None:
        """Scan the tree with an explicit stack, so depth is not bounded by the recursion limit"""
        stack: list[_DirFrame] = [
            _DirFrame(
                dir_path=root_path,
                rel_prefix="",
                marker_rel_path=None,
                ancestor_ids=frozenset({_directory_identity(Path(root_path).stat())}),
            )
        ]
        while stack:
            frame = stack.pop()
            try:
                with os.scandir(frame.dir_path) as scan:
                    # sorted: the path that hashes a shared directory must not depend on scan order
                    for entry in sorted(scan, key=lambda entry: entry.name):
                        self.process_entry(entry, f"{frame.rel_prefix}{entry.name}", frame, stack)
            except OSError:
                _logger.warning("Failed scanning directory: %s", frame.dir_path, exc_info=True)
                self.stable = False
            if frame.marker_rel_path is not None and not frame.has_entries:
                self.entries.append((_KIND_EMPTY_DIR, frame.marker_rel_path, ""))


def _scan_directory(port_directory: Path, cache: PortSignatureCache, mode: ScanMode) -> PortSignature:
    if not port_directory.is_dir():
        raise PortDirectoryMissingError(directory=port_directory)

    scan = _ScanState(cache=cache, mode=mode)
    scan.walk(str(port_directory))

    hasher = xxhash.xxh3_128()
    for kind, rel_path, value in sorted(scan.entries, key=lambda e: (e[1], e[0], e[2])):
        # os.fsencode keeps non-UTF-8 names byte-exact
        hasher.update(kind.encode())
        hasher.update(_ENTRY_SEPARATOR)
        hasher.update(os.fsencode(rel_path))
        hasher.update(_ENTRY_SEPARATOR)
        hasher.update(os.fsencode(value))
        hasher.update(_ENTRY_SEPARATOR)

    signature = PortSignature(
        digest=hasher.hexdigest() if scan.stable else None,
        is_stable=scan.stable,
    )
    if scan.stable:
        cache.files = scan.scanned_files
    return signature


async def scan_port_directory(
    port_directory: Path,
    cache: PortSignatureCache,
    *,
    mode: ScanMode = ScanMode.NORMAL,
) -> PortSignature:
    """Scan a port directory off the event loop

    NORMAL mode reuses a cached file hash when size, mtime and ctime are
    unchanged; FULL mode re-hashes every file. A stable scan replaces the
    cache and an unstable one carries no digest. A missing port directory
    raises PortDirectoryMissingError.
    """
    return await asyncio.to_thread(_scan_directory, port_directory, cache, mode)
