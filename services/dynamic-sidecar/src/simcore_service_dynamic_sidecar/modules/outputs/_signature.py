"""Content signature of one output port directory"""

import asyncio
import logging
import math
import secrets
import stat
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Annotated, Final, NamedTuple

import xxhash
from annotated_types import doc
from common_library.errors_classes import OsparcErrorMixin
from pydantic import ByteSize, TypeAdapter

_logger: Final[logging.Logger] = logging.getLogger(__name__)

_HASH_CHUNK_SIZE: Final[Annotated[ByteSize, doc("bytes per file read while hashing")]] = TypeAdapter(
    ByteSize
).validate_python("4MiB")
_MAX_HASH_WORKERS: Final[int] = 2
_HASH_TASKS_PER_WORKER: Final[Annotated[int, doc("splits the files into this many tasks per worker")]] = 4

_KIND_FILE: Final[str] = "f"
_KIND_DIR: Final[str] = "d"
_ENTRY_SEPARATOR: Final[Annotated[bytes, doc("null bytes cannot appear in names, so entries never collide")]] = b"\x00"

type _RelativePath = Path
type _DirectoryIdentity = tuple[int, int]
type _FileStat = tuple[int, int, int]
type _DirFrame = tuple[Path, _RelativePath, frozenset[_DirectoryIdentity]]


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
    files: dict[_RelativePath, CachedFile] = field(default_factory=dict)


class _Candidate(NamedTuple):
    rel_path: _RelativePath
    path: Path
    file_stat: _FileStat | None


class _Hashed(NamedTuple):
    rel_path: _RelativePath
    digest: str
    cached: CachedFile | None


def _walk_child(
    child: Path,
    child_rel_path: _RelativePath,
    ancestor_ids: frozenset[_DirectoryIdentity],
    stack: list[_DirFrame],
    candidates: list[_Candidate],
) -> None:
    try:
        child_stat = child.stat()
    except FileNotFoundError:
        # a dangling link or a removed entry contributes nothing
        return
    except OSError:
        _logger.warning("Failed stating entry: %s", child, exc_info=True)
        candidates.append(_Candidate(rel_path=child_rel_path, path=child, file_stat=None))
        return
    if stat.S_ISDIR(child_stat.st_mode):
        identity = (child_stat.st_dev, child_stat.st_ino)
        # a link onto an ancestor directory only counts as a child
        if identity not in ancestor_ids:
            stack.append((child, child_rel_path, ancestor_ids | {identity}))
    elif stat.S_ISREG(child_stat.st_mode):
        file_stat = (child_stat.st_size, child_stat.st_mtime_ns, child_stat.st_ctime_ns)
        candidates.append(_Candidate(rel_path=child_rel_path, path=child, file_stat=file_stat))


def _collect_candidates(port_directory: Path) -> tuple[list[_Candidate], list[_RelativePath]]:
    candidates: list[_Candidate] = []
    empty_directories: list[_RelativePath] = []
    try:
        root_stat = port_directory.stat()
    except (FileNotFoundError, NotADirectoryError) as error:
        # a root that exists but cannot be listed is not missing: reading it as empty would clear the remote copy
        raise PortDirectoryMissingError(directory=port_directory) from error
    except OSError:
        _logger.warning("Failed stating port directory: %s", port_directory, exc_info=True)
        root_ids: frozenset[_DirectoryIdentity] = frozenset()
    else:
        root_ids = frozenset({(root_stat.st_dev, root_stat.st_ino)})

    stack: list[_DirFrame] = [(port_directory, Path(), root_ids)]
    while stack:
        directory, rel_directory, ancestor_ids = stack.pop()
        try:
            # byte order keeps non-UTF-8 names byte-exact and locale independent
            children = sorted(directory.iterdir(), key=bytes)
        except OSError as error:
            if not rel_directory.parts and isinstance(error, FileNotFoundError | NotADirectoryError):
                raise PortDirectoryMissingError(directory=port_directory) from error
            _logger.warning("Failed listing directory: %s", directory, exc_info=True)
            # the root or a sub-directory that cannot be listed gets a random digest so the port uploads again
            candidates.append(_Candidate(rel_path=rel_directory, path=directory, file_stat=None))
            continue
        for child in children:
            _walk_child(child, rel_directory / child.name, ancestor_ids, stack, candidates)
        if rel_directory.parts and not children:
            empty_directories.append(rel_directory)
    return candidates, empty_directories


def _hash_file(path: Path) -> str:
    hasher = xxhash.xxh3_128()
    with path.open("rb") as file:
        while chunk := file.read(_HASH_CHUNK_SIZE):
            hasher.update(chunk)
    return hasher.hexdigest()


def _random_digest(path: Path, *, exc_info: bool = False) -> str:
    _logger.warning("Cannot read entry for hashing: %s", path, exc_info=exc_info)
    # a random digest makes the port upload its data again
    return secrets.token_hex(16)


def _hash_candidate(candidate: _Candidate, cache: PortSignatureCache, mode: ScanMode) -> _Hashed:
    rel_path, path, file_stat = candidate
    if file_stat is None:
        # a candidate without a stat cannot be compared: it must never look unchanged
        return _Hashed(rel_path=rel_path, digest=_random_digest(path), cached=None)
    if mode is ScanMode.USE_CACHE:
        cached = cache.files.get(rel_path)
        if cached is not None and (cached.size, cached.mtime_ns, cached.ctime_ns) == file_stat:
            return _Hashed(rel_path=rel_path, digest=cached.digest, cached=cached)
    try:
        digest = _hash_file(path)
    except OSError:
        # content that cannot be read may differ from the cached digest
        return _Hashed(rel_path=rel_path, digest=_random_digest(path, exc_info=True), cached=None)
    return _Hashed(rel_path=rel_path, digest=digest, cached=CachedFile(*file_stat, digest=digest))


def _hash_chunk(chunk: list[_Candidate], cache: PortSignatureCache, mode: ScanMode) -> list[_Hashed]:
    hash_one = partial(_hash_candidate, cache=cache, mode=mode)
    return [hash_one(candidate) for candidate in chunk]


def _hash_candidates(candidates: list[_Candidate], cache: PortSignatureCache, mode: ScanMode) -> list[_Hashed]:
    if not candidates:
        return []
    chunk_size = max(1, math.ceil(len(candidates) / (_MAX_HASH_WORKERS * _HASH_TASKS_PER_WORKER)))
    chunks = [candidates[start : start + chunk_size] for start in range(0, len(candidates), chunk_size)]
    hash_chunk = partial(_hash_chunk, cache=cache, mode=mode)
    with ThreadPoolExecutor(max_workers=_MAX_HASH_WORKERS) as executor:
        return [hashed for chunk_hashes in executor.map(hash_chunk, chunks) for hashed in chunk_hashes]


def _manifest_digest(hashed: list[_Hashed], empty_directories: list[_RelativePath]) -> str:
    entries: list[tuple[bytes, _RelativePath, str]] = [
        *[(_KIND_FILE.encode(), item.rel_path, item.digest) for item in hashed],
        *[(_KIND_DIR.encode(), rel_path, "") for rel_path in empty_directories],
    ]
    hasher = xxhash.xxh3_128()
    for kind, rel_path, digest in sorted(entries, key=lambda entry: bytes(entry[1])):
        hasher.update(_ENTRY_SEPARATOR.join((kind, bytes(rel_path), digest.encode(), b"")))
    return hasher.hexdigest()


def _scan(port_directory: Path, cache: PortSignatureCache, mode: ScanMode) -> str:
    candidates, empty_directories = _collect_candidates(port_directory)
    hashed = _hash_candidates(candidates, cache, mode)
    cache.files = {item.rel_path: item.cached for item in hashed if item.cached is not None}
    return _manifest_digest(hashed, empty_directories)


async def scan_port_directory(
    port_directory: Path,
    cache: PortSignatureCache,
    *,
    mode: ScanMode = ScanMode.USE_CACHE,
) -> str:
    """Return the digest of the port content

    USE_CACHE reuses the hash of a file whose size, mtime and ctime did not
    change; NO_CACHE hashes every file.

    Raises:
        PortDirectoryMissingError: if the port directory does not exist or is not a directory
    """
    return await asyncio.to_thread(_scan, port_directory, cache, mode)
