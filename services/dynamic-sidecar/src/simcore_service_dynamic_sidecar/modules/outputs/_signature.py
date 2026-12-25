"""Content signature of one output port directory"""

import asyncio
import contextlib
import logging
import math
import secrets
import stat
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Annotated, Any, Final, Literal, NamedTuple

import xxhash
from annotated_types import doc
from common_library.errors_classes import OsparcErrorMixin
from common_library.logging.logging_errors import create_troubleshooting_log_kwargs
from pydantic import ByteSize, TypeAdapter

_logger: Final[logging.Logger] = logging.getLogger(__name__)

_HASH_CHUNK_SIZE: Final[Annotated[ByteSize, doc("bytes per file read while hashing")]] = TypeAdapter(
    ByteSize
).validate_python("4MiB")
_MAX_HASH_WORKERS: Final[int] = 2
_HASH_TASKS_PER_WORKER: Final[int] = 4

_MANIFEST_FIELD_SEPARATOR: Final[bytes] = b"\x00"

type _RelativePath = Path
type _Operation = Literal["stat", "list", "hash"]

_CANNOT_STAT_MSG: Final[str] = "Cannot stat an entry of an output port"
_CANNOT_LIST_MSG: Final[str] = "Cannot list a directory of an output port"
_CANNOT_READ_MSG: Final[str] = "Cannot read a file of an output port"
_UNREADABLE_ENTRY_TIP: Final[str] = (
    "The port is uploaded again at every scan until the entry can be read. "
    "Check the owner and mode of the path, of its link target and of its parent directory."
)


class _EntryKind(StrEnum):
    FILE = "f"
    DIRECTORY = "d"


class PortDirectoryMissingError(OsparcErrorMixin, RuntimeError):
    msg_template: str = "Port directory '{directory}' does not exist"


class PortDirectoryNotADirectoryError(OsparcErrorMixin, RuntimeError):
    msg_template: str = "Port path '{directory}' is not a directory"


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


class _FileStat(NamedTuple):
    size: int
    mtime_ns: int
    ctime_ns: int


class _DirectoryIdentity(NamedTuple):
    st_dev: int
    st_ino: int


class _DirFrame(NamedTuple):
    path: Path
    rel_path: _RelativePath
    ancestor_ids: frozenset[_DirectoryIdentity]


class _Candidate(NamedTuple):
    rel_path: _RelativePath
    path: Path
    file_stat: _FileStat | None


type _Candidates = list[_Candidate]
type _EmptyDirectories = list[_RelativePath]


class _Collected(NamedTuple):
    candidates: _Candidates
    empty_directories: _EmptyDirectories


class _Hashed(NamedTuple):
    rel_path: _RelativePath
    mtime_ns: int
    digest: str
    cached: CachedFile | None


class _ManifestEntry(NamedTuple):
    kind: _EntryKind
    rel_path: _RelativePath
    mtime_ns: int | None
    digest: str

    def to_bytes(self) -> bytes:
        mtime_part = b"" if self.mtime_ns is None else str(self.mtime_ns).encode()
        return _MANIFEST_FIELD_SEPARATOR.join(
            (self.kind.value.encode(), bytes(self.rel_path), mtime_part, self.digest.encode(), b"")
        )


def _as_safe_text(value: str | bytes | Path) -> str:
    # a file name can hold bytes that are not valid UTF-8 and break the log serialisation
    raw: bytes
    if isinstance(value, bytes):
        raw = value
    elif isinstance(value, str):
        raw = value.encode("utf-8", errors="surrogateescape")
    else:
        raw = bytes(value)
    return raw.decode("utf-8", errors="backslashreplace")


def _as_safe_error(error: OSError) -> OSError:
    # the log helper also serialises the error text, which carries the file name
    filename = error.filename
    if filename is None:
        return error
    safe_filename = _as_safe_text(filename)
    if str(filename) == safe_filename:
        return error
    return type(error)(error.errno, error.strerror, safe_filename)


def _describe_entry(path: Path, *, relative_path: _RelativePath) -> dict[str, Any]:
    description: dict[str, Any] = {
        "path": _as_safe_text(path),
        "relative_path": _as_safe_text(relative_path),
    }
    # every fact below is best effort: an entry that cannot be statted still reports its parent
    with contextlib.suppress(OSError):
        entry_stat = path.lstat()
        is_link = stat.S_ISLNK(entry_stat.st_mode)
        description["is_symlink"] = is_link
        if is_link:
            with contextlib.suppress(OSError):
                description["link_target"] = _as_safe_text(path.readlink())
            with contextlib.suppress(OSError):
                description["target_mode"] = oct(stat.S_IMODE(path.stat().st_mode))
        description["file_type"] = stat.filemode(entry_stat.st_mode)
        description["mode"] = oct(stat.S_IMODE(entry_stat.st_mode))
        description["uid"] = entry_stat.st_uid
        description["gid"] = entry_stat.st_gid
        description["size_bytes"] = entry_stat.st_size
        description["mtime_ns"] = entry_stat.st_mtime_ns
    with contextlib.suppress(OSError):
        description["parent_mode"] = oct(stat.S_IMODE(path.parent.lstat().st_mode))
    return description


def _log_unreadable_entry(
    operation: _Operation,
    user_msg: str,
    path: Path,
    relative_path: _RelativePath,
    error: OSError,
) -> None:
    try:
        _logger.warning(
            **create_troubleshooting_log_kwargs(
                user_msg,
                error=_as_safe_error(error),
                error_context={"operation": operation, **_describe_entry(path, relative_path=relative_path)},
                tip=_UNREADABLE_ENTRY_TIP,
            )
        )
    except Exception as logging_error:  # pylint: disable=broad-exception-caught
        # the scan must survive a failure to log the entry
        _logger.warning("Cannot log an unreadable entry of an output port: %s", logging_error)


def _port_root_error(
    error: OSError, port_directory: Path
) -> PortDirectoryMissingError | PortDirectoryNotADirectoryError:
    if isinstance(error, NotADirectoryError):
        return PortDirectoryNotADirectoryError(directory=port_directory)
    return PortDirectoryMissingError(directory=port_directory)


def _root_ancestor_ids(port_directory: Path) -> frozenset[_DirectoryIdentity]:
    try:
        root_stat = port_directory.stat()
    except (FileNotFoundError, NotADirectoryError) as error:
        raise _port_root_error(error, port_directory) from error
    except OSError as error:
        _log_unreadable_entry("stat", _CANNOT_STAT_MSG, port_directory, Path(), error)
        return frozenset()
    return frozenset({_DirectoryIdentity(st_dev=root_stat.st_dev, st_ino=root_stat.st_ino)})


def _walk_child(
    child: Path,
    child_rel_path: _RelativePath,
    ancestor_ids: frozenset[_DirectoryIdentity],
    stack: list[_DirFrame],
    candidates: _Candidates,
) -> None:
    try:
        child_stat = child.stat()
    except FileNotFoundError:
        # a dangling link or a removed entry contributes nothing
        return
    except OSError as error:
        _log_unreadable_entry("stat", _CANNOT_STAT_MSG, child, child_rel_path, error)
        candidates.append(_Candidate(rel_path=child_rel_path, path=child, file_stat=None))
        return
    if stat.S_ISDIR(child_stat.st_mode):
        identity = _DirectoryIdentity(st_dev=child_stat.st_dev, st_ino=child_stat.st_ino)
        # a link onto an ancestor directory only counts as a child
        if identity not in ancestor_ids:
            stack.append(_DirFrame(path=child, rel_path=child_rel_path, ancestor_ids=ancestor_ids | {identity}))
    elif stat.S_ISREG(child_stat.st_mode):
        file_stat = _FileStat(size=child_stat.st_size, mtime_ns=child_stat.st_mtime_ns, ctime_ns=child_stat.st_ctime_ns)
        candidates.append(_Candidate(rel_path=child_rel_path, path=child, file_stat=file_stat))


def _collect_candidates(port_directory: Path) -> _Collected:
    candidates: _Candidates = []
    empty_directories: _EmptyDirectories = []
    stack = [
        _DirFrame(
            path=port_directory,
            rel_path=Path(),
            ancestor_ids=_root_ancestor_ids(port_directory),
        )
    ]
    while stack:
        directory, rel_directory, ancestor_ids = stack.pop()
        try:
            # byte order keeps non-UTF-8 names byte-exact and locale independent
            children = sorted(directory.iterdir(), key=bytes)
        except (FileNotFoundError, NotADirectoryError) as error:
            if not rel_directory.parts:
                # reading an unlistable root as empty would clear the remote copy
                raise _port_root_error(error, port_directory) from error
            _log_unreadable_entry("list", _CANNOT_LIST_MSG, directory, rel_directory, error)
            candidates.append(_Candidate(rel_path=rel_directory, path=directory, file_stat=None))
            continue
        except OSError as error:
            _log_unreadable_entry("list", _CANNOT_LIST_MSG, directory, rel_directory, error)
            # the root or a sub-directory that cannot be listed gets a random digest so the port uploads again
            candidates.append(_Candidate(rel_path=rel_directory, path=directory, file_stat=None))
            continue
        for child in children:
            _walk_child(child, rel_directory / child.name, ancestor_ids, stack, candidates)
        if rel_directory.parts and not children:
            empty_directories.append(rel_directory)
    return _Collected(candidates=candidates, empty_directories=empty_directories)


def _hash_file(path: Path) -> str:
    hasher = xxhash.xxh3_128()
    with path.open("rb") as file:
        while chunk := file.read(_HASH_CHUNK_SIZE):
            hasher.update(chunk)
    return hasher.hexdigest()


def _random_digest() -> str:
    # a random digest makes the port upload its data again
    return secrets.token_hex(16)


def _hash_candidate(candidate: _Candidate, cache: PortSignatureCache, mode: ScanMode) -> _Hashed:
    rel_path, path, file_stat = candidate
    if file_stat is None:
        # a candidate without a stat cannot be compared: it must never look unchanged
        return _Hashed(rel_path=rel_path, mtime_ns=0, digest=_random_digest(), cached=None)
    if mode is ScanMode.USE_CACHE:
        cached = cache.files.get(rel_path)
        if cached is not None and file_stat == _FileStat(cached.size, cached.mtime_ns, cached.ctime_ns):
            return _Hashed(rel_path=rel_path, mtime_ns=file_stat.mtime_ns, digest=cached.digest, cached=cached)
    try:
        digest = _hash_file(path)
    except FileNotFoundError:
        # an entry that vanished between listing and open contributes a random digest only
        return _Hashed(rel_path=rel_path, mtime_ns=file_stat.mtime_ns, digest=_random_digest(), cached=None)
    except OSError as error:
        # content that cannot be read may differ from the cached digest
        _log_unreadable_entry("hash", _CANNOT_READ_MSG, path, rel_path, error)
        return _Hashed(rel_path=rel_path, mtime_ns=file_stat.mtime_ns, digest=_random_digest(), cached=None)
    return _Hashed(
        rel_path=rel_path,
        mtime_ns=file_stat.mtime_ns,
        digest=digest,
        cached=CachedFile(
            size=file_stat.size,
            mtime_ns=file_stat.mtime_ns,
            ctime_ns=file_stat.ctime_ns,
            digest=digest,
        ),
    )


def _hash_chunk(chunk: _Candidates, cache: PortSignatureCache, mode: ScanMode) -> list[_Hashed]:
    hash_one = partial(_hash_candidate, cache=cache, mode=mode)
    return [hash_one(candidate) for candidate in chunk]


def _hash_candidates(candidates: _Candidates, cache: PortSignatureCache, mode: ScanMode) -> list[_Hashed]:
    if not candidates:
        return []
    chunk_size = max(1, math.ceil(len(candidates) / (_MAX_HASH_WORKERS * _HASH_TASKS_PER_WORKER)))
    chunks = [candidates[start : start + chunk_size] for start in range(0, len(candidates), chunk_size)]
    hash_chunk = partial(_hash_chunk, cache=cache, mode=mode)
    with ThreadPoolExecutor(max_workers=_MAX_HASH_WORKERS) as executor:
        return [hashed for chunk_hashes in executor.map(hash_chunk, chunks) for hashed in chunk_hashes]


def _manifest_digest(hashed: list[_Hashed], empty_directories: _EmptyDirectories) -> str:
    entries: list[_ManifestEntry] = [
        *[
            _ManifestEntry(kind=_EntryKind.FILE, rel_path=item.rel_path, mtime_ns=item.mtime_ns, digest=item.digest)
            for item in hashed
        ],
        *[
            _ManifestEntry(kind=_EntryKind.DIRECTORY, rel_path=rel_path, mtime_ns=None, digest="")
            for rel_path in empty_directories
        ],
    ]
    hasher = xxhash.xxh3_128()
    for entry in sorted(entries, key=lambda entry: bytes(entry.rel_path)):
        hasher.update(entry.to_bytes())
    return hasher.hexdigest()


def _scan(port_directory: Path, cache: PortSignatureCache, mode: ScanMode) -> str:
    collected = _collect_candidates(port_directory)
    hashed = _hash_candidates(collected.candidates, cache, mode)
    cache.files = {item.rel_path: item.cached for item in hashed if item.cached is not None}
    return _manifest_digest(hashed, collected.empty_directories)


async def scan_port_directory(
    port_directory: Path,
    cache: PortSignatureCache,
    *,
    mode: ScanMode = ScanMode.USE_CACHE,
) -> str:
    """Return the digest of the port content

    The digest covers the path, the modification time and the content hash of
    every file.

    USE_CACHE reuses the hash of a file whose size, mtime and ctime did not
    change; NO_CACHE hashes every file.

    Raises:
        PortDirectoryMissingError: if the port directory does not exist
        PortDirectoryNotADirectoryError: if the port path is not a directory
    """
    return await asyncio.to_thread(_scan, port_directory, cache, mode)
