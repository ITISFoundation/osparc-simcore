# pylint: disable=protected-access
# pylint: disable=unused-argument
# pylint: disable=redefined-outer-name

import asyncio
import logging
import os
import shutil
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import IO, Annotated, Final
from unittest.mock import AsyncMock

import pytest
from annotated_types import doc
from pydantic import PositiveFloat
from pytest_mock import MockerFixture
from simcore_service_dynamic_sidecar.modules.outputs import _content_monitor as monitor_module
from simcore_service_dynamic_sidecar.modules.outputs._content_interface import (
    EMPTY_PORT_FINGERPRINT,
    ContentCheckResult,
    StabilityOutcome,
)
from simcore_service_dynamic_sidecar.modules.outputs._content_monitor import PortContentMonitor
from simcore_service_dynamic_sidecar.modules.outputs._upload_trust import PortUploadTrust
from tenacity.asyncio import AsyncRetrying
from tenacity.retry import retry_if_exception_type
from tenacity.stop import stop_after_delay
from tenacity.wait import wait_fixed

_PORT_KEY: Final[str] = "output_1"

_MOVING_QUIET: Final[Annotated[timedelta, doc("quiet period for tests that keep the port busy")]] = timedelta(
    seconds=0.4
)
_EVENT_GAP_S: Final[Annotated[PositiveFloat, doc("gap between events, below _MOVING_QUIET so quiet never elapses")]] = (
    0.08
)
_IDLE_QUIET: Final[Annotated[timedelta, doc("quiet period longer than any test: no armed check fires on its own")]] = (
    timedelta(seconds=10)
)
_REPORT_MARGIN_S: Final[
    Annotated[PositiveFloat, doc("wait past a zero-quiet check long enough to conclude no report is coming")]
] = 0.3


@pytest.fixture
def hash_executor() -> Iterator[ThreadPoolExecutor]:
    pool = ThreadPoolExecutor(max_workers=4)
    yield pool
    pool.shutdown(wait=True, cancel_futures=True)


@pytest.fixture
def port_directory(tmp_path: Path) -> Path:
    path = tmp_path / _PORT_KEY
    path.mkdir()
    return path


@pytest.fixture
def on_stable_content() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def monitor(
    port_directory: Path,
    hash_executor: ThreadPoolExecutor,
    on_stable_content: AsyncMock,
    with_disable_quiet_delay: None,
) -> PortContentMonitor:
    return PortContentMonitor(
        port_key=_PORT_KEY,
        directory=port_directory,
        hash_executor=hash_executor,
        on_stable_content=on_stable_content,
    )


@pytest.fixture
def upload_trust(monitor: PortContentMonitor) -> PortUploadTrust:
    return PortUploadTrust(port_key=_PORT_KEY, monitor=monitor)


async def _wait_for(cb: AsyncMock, *, calls: int = 1, timeout_s: float = 5.0) -> None:
    async for attempt in AsyncRetrying(
        reraise=True,
        retry=retry_if_exception_type(AssertionError),
        wait=wait_fixed(0.01),
        stop=stop_after_delay(timeout_s),
    ):
        with attempt:
            assert cb.call_count >= calls, f"callback called {cb.call_count} times, expected {calls}"


async def _assert_port_content_is_stable(monitor: PortContentMonitor) -> str:
    """Runs an immediate check and returns the proven fingerprint, failing when content is not stable"""
    result = await monitor.check_now()
    assert result.outcome is StabilityOutcome.STABLE
    assert result.fingerprint is not None
    return result.fingerprint


async def _assert_is_upload_completed(monitor: PortContentMonitor, upload_trust: PortUploadTrust) -> str:
    candidate = monitor.stable_fingerprint()
    assert candidate is not None
    upload_trust.note_upload_started(candidate)
    assert await upload_trust.verify_upload_completed() is True
    return candidate


@contextmanager
def _directory_unreadable_by_owner(path: Path) -> Iterator[None]:
    """chmod 000: scandir by the owner raises PermissionError inside the block"""
    path.chmod(0o000)
    try:
        yield
    finally:
        path.chmod(0o700)


def _build_deep_chain(port_directory: Path, depth: int) -> None:
    # Path.mkdir(parents=True) costs one frame per level: build the chain one mkdir at a time
    deep = port_directory
    for _ in range(depth):
        deep = deep / "a"
        deep.mkdir()
    (deep / "leaf.dat").write_bytes(b"leaf")


def _place_name(port_directory: Path, name: str, *, as_directory: bool) -> None:
    target = port_directory / name
    if target.is_dir():
        target.rmdir()
    if as_directory:
        target.mkdir()
    else:
        target.write_bytes(b"")


async def test_event_then_quiet_period_reports_stable_content(
    monitor: PortContentMonitor, on_stable_content: AsyncMock, port_directory: Path
):
    (port_directory / "a.dat").write_bytes(b"hello")

    monitor.record_filesystem_event()
    await _wait_for(on_stable_content)

    on_stable_content.assert_awaited_once_with(_PORT_KEY, await _assert_port_content_is_stable(monitor))


async def test_quiet_period_restarts_on_late_events(
    port_directory: Path, hash_executor: ThreadPoolExecutor, on_stable_content: AsyncMock, mocker: MockerFixture
):
    # events arriving before the quiet period ends must postpone the check
    mocker.patch.object(monitor_module, "_NO_EVENTS_COOLDOWN", _MOVING_QUIET)
    monitor = PortContentMonitor(
        port_key=_PORT_KEY,
        directory=port_directory,
        hash_executor=hash_executor,
        on_stable_content=on_stable_content,
    )
    (port_directory / "a.dat").write_bytes(b"hello")

    monitor.record_filesystem_event()
    for _ in range(int(_MOVING_QUIET.total_seconds() / _EVENT_GAP_S)):
        await asyncio.sleep(_EVENT_GAP_S)
        monitor.record_filesystem_event()

    assert on_stable_content.call_count == 0
    await _wait_for(on_stable_content)


async def test_event_during_check_abandons_the_check(
    monitor: PortContentMonitor, on_stable_content: AsyncMock, port_directory: Path, mocker: MockerFixture
):
    (port_directory / "a.dat").write_bytes(b"hello")

    original_scan = monitor._scan  # noqa: SLF001

    async def _scan_with_event_in_between():
        await original_scan()
        monitor.record_filesystem_event()  # an event lands while the check is running

    mocker.patch.object(monitor, "_scan", _scan_with_event_in_between)

    monitor.record_filesystem_event()
    await asyncio.sleep(_REPORT_MARGIN_S)

    assert on_stable_content.call_count == 0


async def test_content_that_never_settles_never_reports(
    port_directory: Path,
    hash_executor: ThreadPoolExecutor,
    on_stable_content: AsyncMock,
    with_disable_quiet_delay: None,
):
    monitor = PortContentMonitor(
        port_key=_PORT_KEY,
        directory=port_directory,
        hash_executor=hash_executor,
        on_stable_content=on_stable_content,
    )
    # a file that cannot be hashed marks every scan pending: no two scans ever agree
    poison = port_directory / "poison.dat"
    poison.write_bytes(b"secret")
    poison.chmod(0o000)
    try:
        monitor.record_filesystem_event()
        await asyncio.sleep(_REPORT_MARGIN_S)
        assert on_stable_content.call_count == 0
    finally:
        poison.chmod(0o600)

    # a later event re-arms the mechanism once the content can settle
    monitor.record_filesystem_event()
    await _wait_for(on_stable_content)


async def test_new_file_hashes_before_stable(monitor: PortContentMonitor, port_directory: Path):
    (port_directory / "a.dat").write_bytes(b"hello")

    assert (await monitor.check_now()).outcome is StabilityOutcome.STABLE


async def test_check_matching_the_last_upload_is_certified(
    monitor: PortContentMonitor, upload_trust: PortUploadTrust, port_directory: Path
):
    (port_directory / "a.dat").write_bytes(b"hello")
    first = await _assert_port_content_is_stable(monitor)
    assert upload_trust.is_certified(first) is False
    await _assert_is_upload_completed(monitor, upload_trust)

    assert upload_trust.is_certified(await _assert_port_content_is_stable(monitor)) is True


async def test_unstable_content_never_requests_upload(
    monitor: PortContentMonitor, port_directory: Path, on_stable_content: AsyncMock
):
    # an unreadable directory keeps a pending hash across scans: scans cannot agree
    with _directory_unreadable_by_owner(port_directory):
        assert (await monitor.check_now()).outcome is StabilityOutcome.UNSTABLE
        assert monitor.stable_fingerprint() is None

    assert on_stable_content.call_count == 0


async def test_stable_but_unrecorded_content_has_a_candidate(monitor: PortContentMonitor, port_directory: Path):
    (port_directory / "a.dat").write_bytes(b"hello")
    await _assert_port_content_is_stable(monitor)

    assert monitor.stable_fingerprint() is not None


async def test_check_now_cancels_an_armed_check(
    monitor: PortContentMonitor, port_directory: Path, mocker: MockerFixture
):
    mocker.patch.object(monitor_module, "_NO_EVENTS_COOLDOWN", _IDLE_QUIET)
    (port_directory / "a.dat").write_bytes(b"hello")

    monitor.record_filesystem_event()
    assert monitor.has_pending_work() is True

    assert (await monitor.check_now()).outcome is StabilityOutcome.STABLE
    assert monitor.has_pending_work() is False


async def test_cancelling_an_armed_check_stops_it_without_report(
    monitor: PortContentMonitor, on_stable_content: AsyncMock, port_directory: Path, mocker: MockerFixture
):
    # cancellation from outside must stop the check before any scan or report
    mocker.patch.object(monitor_module, "_NO_EVENTS_COOLDOWN", _IDLE_QUIET)
    (port_directory / "a.dat").write_bytes(b"hello")

    monitor.record_filesystem_event()
    check_task = monitor._check_task  # noqa: SLF001
    assert check_task is not None
    await asyncio.sleep(0)  # let the check reach its quiet-period sleep

    check_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await check_task

    await asyncio.sleep(_REPORT_MARGIN_S)
    assert on_stable_content.call_count == 0


async def test_check_now_propagates_cancellation_of_its_caller(
    monitor: PortContentMonitor, port_directory: Path, mocker: MockerFixture
):
    # a cancellation aimed at check_now must propagate, not end in the armed-check cleanup
    mocker.patch.object(monitor_module, "_NO_EVENTS_COOLDOWN", _IDLE_QUIET)
    (port_directory / "a.dat").write_bytes(b"hello")

    monitor.record_filesystem_event()  # leaves an armed check for check_now to cancel
    caller = asyncio.create_task(monitor.check_now())
    await asyncio.sleep(0)  # let check_now reach the await on the check it cancelled

    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller


async def test_upload_of_content_that_changed_during_put_is_not_certified(
    monitor: PortContentMonitor, upload_trust: PortUploadTrust, port_directory: Path
):
    (port_directory / "a.dat").write_bytes(b"hello")
    candidate = await _assert_port_content_is_stable(monitor)
    upload_trust.note_upload_started(candidate)

    (port_directory / "a.dat").write_bytes(b"grew during the put")
    assert await upload_trust.verify_upload_completed() is False


async def test_upload_completed_records_the_fingerprint(
    monitor: PortContentMonitor, upload_trust: PortUploadTrust, port_directory: Path
):
    (port_directory / "a.dat").write_bytes(b"hello")
    await _assert_port_content_is_stable(monitor)
    recorded = await _assert_is_upload_completed(monitor, upload_trust)

    assert upload_trust._uploaded_fingerprint == recorded  # noqa: SLF001
    assert upload_trust.is_certified(await _assert_port_content_is_stable(monitor)) is True


async def test_sweep_reports_drift_without_events(
    monitor: PortContentMonitor, on_stable_content: AsyncMock, port_directory: Path
):
    # the content changed and no inotify event arrived
    (port_directory / "a.dat").write_bytes(b"hello")

    await monitor.sweep()
    await _wait_for(on_stable_content)


async def test_sweep_skips_armed_ports(monitor: PortContentMonitor, port_directory: Path, mocker: MockerFixture):
    mocker.patch.object(monitor_module, "_NO_EVENTS_COOLDOWN", _IDLE_QUIET)
    (port_directory / "a.dat").write_bytes(b"hello")

    monitor.record_filesystem_event()
    scan_spy = mocker.spy(monitor, "_scan")
    await monitor.sweep()
    assert scan_spy.call_count == 0


async def test_same_size_replacement_with_restored_mtime_is_detected(monitor: PortContentMonitor, port_directory: Path):
    # tools like tar and rsync replace a file and restore its mtime; ctime still proves the rewrite
    file_path = port_directory / "a.dat"
    file_path.write_bytes(b"content-v1-aaaa")
    first = await _assert_port_content_is_stable(monitor)

    before = file_path.stat()
    file_path.write_bytes(b"content-v2-bbbb")  # same length as v1
    os.utime(file_path, ns=(before.st_atime_ns, before.st_mtime_ns))

    assert (await monitor.check_now()).outcome is StabilityOutcome.STABLE
    assert monitor._fingerprint != first  # noqa: SLF001


async def test_unstatable_entry_with_failing_readlink_survives_check(
    monitor: PortContentMonitor, port_directory: Path, mocker: MockerFixture
):
    # a link too deep for stat also breaks readlink (ENAMETOOLONG on deep trees)
    (port_directory / "deep_loop").symlink_to(port_directory / "deep_loop")
    mocker.patch.object(Path, "readlink", side_effect=OSError(36, "File name too long"))

    assert (await monitor.check_now()).outcome is StabilityOutcome.STABLE

    (port_directory / "deep_loop").unlink()  # the self-loop would block tmp cleanup


async def test_unreadable_file_keeps_upload_eligible(
    monitor: PortContentMonitor, port_directory: Path, caplog: pytest.LogCaptureFixture
):
    # a file that never hashes must keep the port eligible for upload, not stuck pending
    poison = port_directory / "poison.dat"
    poison.write_bytes(b"secret")
    poison.chmod(0o000)
    try:
        with caplog.at_level(logging.DEBUG):
            outcome = await monitor.check_now()

        assert outcome.outcome is StabilityOutcome.UNSTABLE  # a new random digest per scan: always a change
        assert monitor._pending_hashes == 0  # noqa: SLF001
        assert monitor.stable_fingerprint() is not None
        assert any("poison.dat" in r.message for r in caplog.records)
    finally:
        poison.chmod(0o600)


def _patch_open_to_rewrite_once_after_first_chunk(mocker: MockerFixture, target: Path, final_bytes: bytes) -> None:
    """Wraps Path.open so the first read of `target` is rewritten mid-hash, once"""
    real_open = Path.open
    rewrite_pending = True

    class _RewriteAfterFirstChunk:
        def __init__(self, handle: IO[bytes]):
            self._handle, self._reads = handle, 0

        def read(self, size: int) -> bytes:
            self._reads += 1
            nonlocal rewrite_pending
            if self._reads == 2 and rewrite_pending:
                rewrite_pending = False
                with open(self._handle.name, "r+b") as writer:  # noqa: PTH123  # Path.open is patched; the builtin avoids recursion
                    writer.seek(0)
                    writer.write(final_bytes)
            return self._handle.read(size)

        def fileno(self) -> int:
            return self._handle.fileno()

        def __enter__(self):
            return self

        def __exit__(self, *exc: object) -> None:
            self._handle.close()

    def _open_then_rewrite(self: Path, *args, **kwargs):
        handle = real_open(self, *args, **kwargs)  # pylint: disable=consider-using-with  # the monitor wraps the returned handle in with
        if args and args[0] == "rb" and self == target:
            return _RewriteAfterFirstChunk(handle)
        return handle

    mocker.patch.object(Path, "open", new=_open_then_rewrite)


async def test_chunk_rewritten_while_hashing_is_not_cached(
    monitor: PortContentMonitor,
    port_directory: Path,
    tmp_path: Path,
    hash_executor: ThreadPoolExecutor,
    mocker: MockerFixture,
):
    # a rewrite between the last read and the final fstat would otherwise cache a stale digest under fresh metadata
    target = port_directory / "big.dat"
    target.write_bytes(b"a" * 12)
    final_bytes = b"b" * 12
    mocker.patch.object(monitor_module, "_HASH_CHUNK_SIZE", 4)

    reference_dir = tmp_path / "reference"
    reference_dir.mkdir()
    (reference_dir / "big.dat").write_bytes(final_bytes)
    reference = PortContentMonitor(
        port_key=_PORT_KEY,
        directory=reference_dir,
        hash_executor=hash_executor,
        on_stable_content=AsyncMock(),
    )
    reference_fingerprint = await _assert_port_content_is_stable(reference)

    _patch_open_to_rewrite_once_after_first_chunk(mocker, target, final_bytes)

    result: ContentCheckResult | None = None
    for _ in range(3):  # the refused digest must return the port to a re-hash, never to a cache
        result = await monitor.check_now()
        if result.outcome is StabilityOutcome.STABLE:
            break

    assert result is not None
    assert result.outcome is StabilityOutcome.STABLE
    assert result.fingerprint == reference_fingerprint


async def test_unreadable_port_directory_cannot_be_certified(
    monitor: PortContentMonitor, port_directory: Path, caplog: pytest.LogCaptureFixture
):
    # an unlistable port must not look like an empty port that is already uploaded
    (port_directory / "a.dat").write_bytes(b"hello")
    with _directory_unreadable_by_owner(port_directory), caplog.at_level(logging.WARNING):
        outcome = await monitor.check_now()

    assert outcome.outcome is StabilityOutcome.UNSTABLE
    assert monitor.stable_fingerprint() is None
    assert any("cannot be listed" in r.message for r in caplog.records)


async def test_missing_port_directory_scans_as_empty_content(
    hash_executor: ThreadPoolExecutor,
    on_stable_content: AsyncMock,
    with_disable_quiet_delay: None,
    tmp_path: Path,
):
    # a port directory that does not exist holds no content: the scan must say so, not stay pending
    monitor = PortContentMonitor(
        port_key=_PORT_KEY,
        directory=tmp_path / "no-such-port",
        hash_executor=hash_executor,
        on_stable_content=on_stable_content,
    )

    result = await monitor.check_now()

    assert result.outcome is StabilityOutcome.STABLE
    assert result.fingerprint == EMPTY_PORT_FINGERPRINT


async def test_deleting_the_port_directory_reports_empty_content(
    monitor: PortContentMonitor, port_directory: Path, upload_trust: PortUploadTrust
):
    (port_directory / "f.dat").write_bytes(b"payload")
    await _assert_port_content_is_stable(monitor)
    await _assert_is_upload_completed(monitor, upload_trust)

    shutil.rmtree(port_directory)
    result = await monitor.check_now()

    assert result.outcome is StabilityOutcome.STABLE
    assert result.fingerprint == EMPTY_PORT_FINGERPRINT
    assert upload_trust.is_certified(result.fingerprint) is False


async def test_deep_directory_chain_is_scanned_without_recursion(monitor: PortContentMonitor, port_directory: Path):
    # recursive scans exhaust the recursion limit on deep trees
    _build_deep_chain(port_directory, depth=1200)

    assert (await monitor.check_now()).outcome is StabilityOutcome.STABLE
    assert any(key.endswith("leaf.dat") for key in monitor._entries)  # noqa: SLF001


async def test_symlink_with_undecodable_target_is_scanned(
    monitor: PortContentMonitor, port_directory: Path, caplog: pytest.LogCaptureFixture
):
    (port_directory / "link").symlink_to(os.fsdecode(b"missing-\xff\xfe-target"))

    with caplog.at_level(logging.WARNING):
        outcome = await monitor.check_now()

    assert outcome.outcome is StabilityOutcome.STABLE
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_adding_or_removing_a_symlink_changes_the_fingerprint(
    monitor: PortContentMonitor, port_directory: Path, tmp_path: Path
):
    # a symlink is an entry of its own: its presence joins the fingerprint, like any file
    (port_directory / "a.dat").write_bytes(b"hello")
    first = (await monitor.check_now()).fingerprint

    (tmp_path / "outside.dat").write_bytes(b"target")
    (port_directory / "link.dat").symlink_to(tmp_path / "outside.dat")
    with_link = (await monitor.check_now()).fingerprint

    (port_directory / "link.dat").unlink()
    without_link = (await monitor.check_now()).fingerprint

    assert with_link != first
    assert without_link == first


async def test_names_that_are_not_valid_utf8_are_distinguished(monitor: PortContentMonitor, port_directory: Path):
    (port_directory / os.fsdecode(b"calf\xe9")).write_bytes(b"x")
    await _assert_port_content_is_stable(monitor)
    first = monitor._fingerprint  # noqa: SLF001

    (port_directory / os.fsdecode(b"calf\xe9")).unlink()
    (port_directory / os.fsdecode(b"calf\xea")).write_bytes(b"x")
    await _assert_port_content_is_stable(monitor)

    assert monitor._fingerprint != first  # noqa: SLF001


async def test_empty_file_and_directory_at_the_same_name_differ(monitor: PortContentMonitor, port_directory: Path):
    # the sentinel classifies a record: its size does not
    _place_name(port_directory, "x", as_directory=True)
    await _assert_port_content_is_stable(monitor)
    first = monitor._fingerprint  # noqa: SLF001

    _place_name(port_directory, "x", as_directory=False)
    await _assert_port_content_is_stable(monitor)

    assert monitor._fingerprint != first  # noqa: SLF001


async def test_uncertified_upload_is_never_matched_against(
    monitor: PortContentMonitor, upload_trust: PortUploadTrust, port_directory: Path
):
    # a PUT of unidentified content must not certify the port
    (port_directory / "a.dat").write_bytes(b"hello")
    await _assert_port_content_is_stable(monitor)
    await _assert_is_upload_completed(monitor, upload_trust)
    assert upload_trust.is_certified(await _assert_port_content_is_stable(monitor)) is True

    upload_trust.note_upload_uncertified()

    new_fingerprint = await _assert_port_content_is_stable(monitor)
    assert upload_trust.is_certified(new_fingerprint) is False
