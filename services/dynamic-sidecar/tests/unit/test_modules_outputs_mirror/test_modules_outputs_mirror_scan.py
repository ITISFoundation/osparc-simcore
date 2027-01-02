# pylint: disable=redefined-outer-name

import asyncio
import logging
import os
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Final

import pytest
from _mirror_fakes import GatedUploader, MemoryStore
from simcore_service_dynamic_sidecar.modules.outputs._mirror_models import (
    MirrorState,
)
from simcore_service_dynamic_sidecar.modules.outputs._outputs_mirror import (
    OutputsMirror,
)
from simcore_service_dynamic_sidecar.modules.outputs._signature import (
    PortSignatureCache,
    scan_port_directory,
)

_PORT_KEY: Final[str] = "first_port"
_NO_UPLOAD_WAIT_S: Final[float] = 0.3
_PORT_MIRROR_LOGGER: Final[str] = "simcore_service_dynamic_sidecar.modules.outputs._port_mirror"
_SLOW_SCAN_FILE_SIZE_BYTES: Final[int] = 512 * 1024 * 1024
_FAST_PERIODIC_INTERVAL_S: Final[float] = 0.005
_MAX_PENDING_SCANS_PER_PORT: Final[int] = 2
_TEST_TIMEOUT_S: Final[float] = 10.0
_TEST_POLL_INTERVAL_S: Final[float] = 0.005
_PERIODIC_TASK_NAME: Final[str] = "outputs_mirror_periodic_check"


def _mirror_scan_tasks(tasks_before_start: set[asyncio.Task[Any]]) -> list[asyncio.Task[Any]]:
    """Scan tasks the mirror started since, the periodic task itself excluded"""
    return [
        task
        for task in asyncio.all_tasks() - tasks_before_start
        if task is not asyncio.current_task() and task.get_name() != _PERIODIC_TASK_NAME
    ]


def _cancellation_logs(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and "cancel" in record.getMessage().lower()
    ]


async def test_change_after_quiet_period_uploads_port(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    gated_uploader.block()

    (outputs_path / _PORT_KEY / "new.bin").write_bytes(b"new content")
    mirror.notify_changed(_PORT_KEY)

    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])
    gated_uploader.release()
    await create_eventually(lambda: gated_uploader.uploaded == [_PORT_KEY])


async def test_events_during_quiet_period_rearm_it_into_a_single_upload(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    mirror = await create_enabled_mirror(_PORT_KEY, quiet_period_s=0.5)
    gated_uploader.block()
    port_directory = outputs_path / _PORT_KEY

    for index in range(4):
        (port_directory / f"part{index}.bin").write_bytes(b"x" * index)
        mirror.notify_changed(_PORT_KEY)
        await asyncio.sleep(0.1)

    # less than one quiet period after the last event: nothing settled yet
    await asyncio.sleep(0.2)
    assert gated_uploader.started == []

    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])
    gated_uploader.release()
    await create_eventually(lambda: gated_uploader.uploaded == [_PORT_KEY])
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert gated_uploader.started == [_PORT_KEY]


async def test_event_on_unchanged_content_uploads_nothing(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    gated_uploader: GatedUploader,
):
    mirror = await create_enabled_mirror(_PORT_KEY)

    mirror.notify_changed(_PORT_KEY)
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)

    assert gated_uploader.started == []


async def test_same_signature_event_does_not_cancel_inflight_upload(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    gated_uploader.block()
    (outputs_path / _PORT_KEY / "new.bin").write_bytes(b"new content")
    mirror.notify_changed(_PORT_KEY)
    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])

    mirror.notify_changed(_PORT_KEY)
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert gated_uploader.started == [_PORT_KEY]

    gated_uploader.release()
    await create_eventually(lambda: gated_uploader.uploaded == [_PORT_KEY])
    assert gated_uploader.started == [_PORT_KEY]


async def test_content_change_during_upload_cancels_only_that_upload_and_reuploads(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
    caplog: pytest.LogCaptureFixture,
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    gated_uploader.block()
    port_directory = outputs_path / _PORT_KEY
    (port_directory / "new.bin").write_bytes(b"first content")
    mirror.notify_changed(_PORT_KEY)
    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])

    with caplog.at_level(logging.WARNING, logger=_PORT_MIRROR_LOGGER):
        (port_directory / "new.bin").write_bytes(b"a different, longer content")
        mirror.notify_changed(_PORT_KEY)

        await create_eventually(lambda: gated_uploader.started == [_PORT_KEY, _PORT_KEY])
        assert _cancellation_logs(caplog)
        assert any(_PORT_KEY in record.getMessage() for record in _cancellation_logs(caplog))

        gated_uploader.release()
        await create_eventually(lambda: gated_uploader.uploaded == [_PORT_KEY])
        # only the replacement upload completed, the cancelled one never did
        assert gated_uploader.started == [_PORT_KEY, _PORT_KEY]


async def test_cancel_error_of_a_replaced_upload_still_logs_the_cancel_and_reuploads(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
    caplog: pytest.LogCaptureFixture,
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    gated_uploader.block()
    gated_uploader.error_on_cancel(_PORT_KEY)
    baseline = state_store.state.signatures[_PORT_KEY]
    port_directory = outputs_path / _PORT_KEY
    (port_directory / "new.bin").write_bytes(b"first content")
    mirror.notify_changed(_PORT_KEY)
    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])

    with caplog.at_level(logging.WARNING, logger=_PORT_MIRROR_LOGGER):
        (port_directory / "new.bin").write_bytes(b"a different, longer content")
        mirror.notify_changed(_PORT_KEY)

        # the warning is logged before the awaited cancellation can raise
        await create_eventually(lambda: gated_uploader.started == [_PORT_KEY, _PORT_KEY])
        assert any(record.levelno == logging.WARNING and _PORT_KEY in record.getMessage() for record in caplog.records)
        assert state_store.state.signatures[_PORT_KEY] == baseline

        gated_uploader.release()
        await create_eventually(lambda: gated_uploader.uploaded == [_PORT_KEY])
        assert state_store.state.signatures[_PORT_KEY] != baseline
        assert any(record.levelno == logging.ERROR and _PORT_KEY in record.getMessage() for record in caplog.records)


async def test_empty_port_at_baseline_uploads_nothing_and_gets_empty_signature(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    tmp_path: Path,
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
):
    await create_enabled_mirror(_PORT_KEY, with_file=False)

    await asyncio.sleep(_NO_UPLOAD_WAIT_S)

    assert gated_uploader.started == []
    baseline = state_store.state.signatures[_PORT_KEY]
    empty_directory = tmp_path / "empty_remote"
    empty_directory.mkdir()
    empty_signature = await scan_port_directory(empty_directory, PortSignatureCache())
    assert baseline == empty_signature.digest


async def test_deleting_all_files_uploads_clear_once(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    gated_uploader.block()
    port_directory = outputs_path / _PORT_KEY
    for entry in port_directory.iterdir():
        entry.unlink()

    mirror.notify_changed(_PORT_KEY)
    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])
    gated_uploader.release()
    await create_eventually(lambda: gated_uploader.uploaded == [_PORT_KEY])

    mirror.notify_changed(_PORT_KEY)
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert gated_uploader.started == [_PORT_KEY]


async def test_missing_port_directory_in_background_logs_error_and_uploads_nothing(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    caplog: pytest.LogCaptureFixture,
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    shutil.rmtree(outputs_path / _PORT_KEY)

    with caplog.at_level(logging.ERROR, logger=_PORT_MIRROR_LOGGER):
        mirror.notify_changed(_PORT_KEY)
        await asyncio.sleep(_NO_UPLOAD_WAIT_S)

    assert gated_uploader.started == []
    assert any(record.levelno == logging.ERROR and _PORT_KEY in record.getMessage() for record in caplog.records)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads chmod-000 files anyway")
async def test_unstable_scan_rearms_quiet_timer_until_port_uploads(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    mirror = await create_enabled_mirror(_PORT_KEY, with_file=False)
    gated_uploader.block()
    port_directory = outputs_path / _PORT_KEY
    hidden = port_directory / "hidden.bin"
    hidden.write_bytes(b"unreadable while hashing")
    hidden.chmod(0)
    try:
        (port_directory / "data.bin").write_bytes(b"new payload")
        mirror.notify_changed(_PORT_KEY)
        await asyncio.sleep(_NO_UPLOAD_WAIT_S)
        assert gated_uploader.started == []
    finally:
        hidden.chmod(0o600)

    # only a re-armed quiet timer can still notice the settled content
    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])


async def test_periodic_check_uploads_change_whose_event_was_lost(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    await create_enabled_mirror(_PORT_KEY, periodic_interval_s=0.05)
    gated_uploader.block()

    (outputs_path / _PORT_KEY / "new.bin").write_bytes(b"new content")

    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])


async def test_periodic_checks_of_a_slowly_scanning_port_are_coalesced(
    create_mirror: Callable[..., OutputsMirror],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
):
    port_directory = outputs_path / _PORT_KEY
    port_directory.mkdir()
    big_file = port_directory / "big.bin"
    big_file.touch()
    os.truncate(big_file, _SLOW_SCAN_FILE_SIZE_BYTES)
    state_store.state = MirrorState(enabled=True, file_port_keys=[_PORT_KEY])

    tasks_before_start = set(asyncio.all_tasks())
    mirror = create_mirror(periodic_interval_s=_FAST_PERIODIC_INTERVAL_S)
    await mirror.start()

    peak_pending_scans = 0
    async with asyncio.timeout(_TEST_TIMEOUT_S):
        while _PORT_KEY not in state_store.state.signatures:
            pending = _mirror_scan_tasks(tasks_before_start)
            peak_pending_scans = max(peak_pending_scans, len(pending))
            await asyncio.sleep(_TEST_POLL_INTERVAL_S)

    assert peak_pending_scans <= _MAX_PENDING_SCANS_PER_PORT
    assert gated_uploader.started == []
