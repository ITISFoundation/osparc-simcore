# pylint: disable=redefined-outer-name

import asyncio
import logging
import os
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Final

import pytest
from _mirror_fakes import GatedUploader, HeldPortScan, MemoryStore
from simcore_service_dynamic_sidecar.modules.outputs._mirror_models import (
    MirrorState,
    UploadPortsFailedError,
)
from simcore_service_dynamic_sidecar.modules.outputs._outputs_mirror import (
    OutputsMirror,
)
from simcore_service_dynamic_sidecar.modules.outputs._signature import ScanMode

_PORT_KEY: Final[str] = "first_port"
_PORT_MIRROR_LOGGER: Final[str] = "simcore_service_dynamic_sidecar.modules.outputs._port_mirror"
_FAILED_SCAN_WAIT_S: Final[float] = 0.3
_QUEUED_REQUEST_WAIT_S: Final[float] = 0.1
_QUEUED_SCAN_REPLACEMENT_WAIT_S: Final[float] = 0.5


def _cancellation_logs(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and "cancel" in record.getMessage().lower()
    ]


async def test_push_uploads_changed_port_without_quiet_wait(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
):
    mirror = await create_enabled_mirror(_PORT_KEY, quiet_period_s=30)

    (outputs_path / _PORT_KEY / "new.bin").write_bytes(b"new content")
    await mirror.push()

    assert gated_uploader.started == [_PORT_KEY]
    assert gated_uploader.uploaded == [_PORT_KEY]


async def test_push_drops_a_queued_scan_request_and_waits_for_every_upload(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    held_port_scan: HeldPortScan,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    mirror = await create_enabled_mirror(_PORT_KEY, quiet_period_s=0.02)
    gated_uploader.block()
    port_directory = outputs_path / _PORT_KEY
    (port_directory / "new.bin").write_bytes(b"first content")
    mirror.notify_changed(_PORT_KEY)
    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])

    # only the scans requested from here on are of interest
    held_port_scan.started.clear()
    held_port_scan.finished.clear()

    # one normal scan parked on the port lock, one further request queued behind it
    held_port_scan.hold(_PORT_KEY, ScanMode.NORMAL)
    held_port_scan.hold(_PORT_KEY, ScanMode.NORMAL)
    mirror.notify_changed(_PORT_KEY)
    await create_eventually(lambda: held_port_scan.started.count((_PORT_KEY, ScanMode.NORMAL)) == 1)
    mirror.notify_changed(_PORT_KEY)
    await asyncio.sleep(_QUEUED_REQUEST_WAIT_S)

    push_task = asyncio.create_task(mirror.push())

    # the queued scan must not run during the push nor see the later change
    held_port_scan.release(_PORT_KEY, ScanMode.NORMAL)
    await create_eventually(lambda: (_PORT_KEY, ScanMode.FULL) in held_port_scan.finished)
    (port_directory / "later.bin").write_bytes(b"change after the full scan")
    held_port_scan.release(_PORT_KEY, ScanMode.NORMAL)
    await asyncio.sleep(_QUEUED_SCAN_REPLACEMENT_WAIT_S)

    gated_uploader.release()
    await push_task

    assert gated_uploader.started == [_PORT_KEY]
    assert gated_uploader.uploaded == [_PORT_KEY]
    alive_upload_tasks = [
        task
        for task in asyncio.all_tasks()
        if task is not asyncio.current_task() and "upload_output_port" in task.get_name()
    ]
    assert not alive_upload_tasks


async def test_push_waits_for_inflight_upload_with_same_signature(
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

    push_task = asyncio.create_task(mirror.push())
    await asyncio.sleep(0.1)
    assert not push_task.done()
    assert gated_uploader.started == [_PORT_KEY]

    mirror.notify_changed(_PORT_KEY)
    gated_uploader.release()
    await push_task

    assert gated_uploader.started == [_PORT_KEY]
    assert gated_uploader.uploaded == [_PORT_KEY]
    await asyncio.sleep(0.1)
    assert gated_uploader.started == [_PORT_KEY]


async def test_push_cancels_inflight_upload_with_different_content_and_redoes_it(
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
        (port_directory / "new.bin").write_bytes(b"second, longer content")
        push_task = asyncio.create_task(mirror.push())

        await create_eventually(lambda: gated_uploader.started == [_PORT_KEY, _PORT_KEY])
        assert _cancellation_logs(caplog)
        assert not push_task.done()

        gated_uploader.release()
        await push_task

    assert gated_uploader.uploaded == [_PORT_KEY]


async def test_cancelled_push_leaves_the_running_upload_alive_and_registered(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    gated_uploader.block()
    baseline = state_store.state.signatures[_PORT_KEY]
    (outputs_path / _PORT_KEY / "new.bin").write_bytes(b"new content")

    push_task = asyncio.create_task(mirror.push())
    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])

    push_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await push_task

    gated_uploader.release()
    await create_eventually(lambda: gated_uploader.uploaded == [_PORT_KEY])
    await create_eventually(lambda: state_store.state.signatures[_PORT_KEY] != baseline)


async def test_push_uploads_port_without_registered_signature_as_from_empty_remote(
    create_mirror: Callable[..., OutputsMirror],
    create_port: Callable[..., Path],
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
):
    create_port(_PORT_KEY, with_file=True)
    # a persisted state can list a port key that has no registered signature
    state_store.state = MirrorState(file_port_keys=[_PORT_KEY])
    mirror = create_mirror()
    await mirror.start()

    await mirror.push()

    assert gated_uploader.started == [_PORT_KEY]
    assert gated_uploader.uploaded == [_PORT_KEY]


async def test_push_skips_empty_port_without_registered_signature(
    create_mirror: Callable[..., OutputsMirror],
    create_port: Callable[..., Path],
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
):
    create_port(_PORT_KEY, with_file=False)
    state_store.state = MirrorState(file_port_keys=[_PORT_KEY])
    mirror = create_mirror()
    await mirror.start()

    await mirror.push()

    assert gated_uploader.started == []
    assert gated_uploader.uploaded == []


async def test_push_with_missing_port_directory_raises_after_uploading_other_ports(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
):
    mirror = await create_enabled_mirror("port_a", "port_b")
    shutil.rmtree(outputs_path / "port_a")
    (outputs_path / "port_b" / "new.bin").write_bytes(b"new content")

    with pytest.raises(UploadPortsFailedError) as exec_info:
        await mirror.push()

    assert exec_info.value.failed_port_keys == ["port_a"]
    assert gated_uploader.uploaded == ["port_b"]


async def test_push_with_failed_upload_raises_and_can_be_retried(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    gated_uploader.fail_for(_PORT_KEY)
    (outputs_path / _PORT_KEY / "new.bin").write_bytes(b"new content")

    with pytest.raises(UploadPortsFailedError) as exec_info:
        await mirror.push()

    assert exec_info.value.failed_port_keys == [_PORT_KEY]
    assert gated_uploader.uploaded == []

    gated_uploader.stop_failing(_PORT_KEY)
    await mirror.push()

    assert gated_uploader.uploaded == [_PORT_KEY]


async def test_push_waits_for_the_upload_of_a_port_whose_final_scan_failed(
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
    shutil.rmtree(outputs_path / _PORT_KEY)

    push_task = asyncio.create_task(mirror.push())
    await asyncio.sleep(_FAILED_SCAN_WAIT_S)
    # the scan of the port failed, its upload must still be awaited
    assert not push_task.done()
    assert gated_uploader.uploaded == []

    gated_uploader.release()
    with pytest.raises(UploadPortsFailedError) as exec_info:
        await push_task

    assert exec_info.value.failed_port_keys == [_PORT_KEY]
    assert gated_uploader.uploaded == [_PORT_KEY]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads chmod-000 files anyway")
async def test_push_unstable_port_raises_after_bounded_rehash_attempts(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    caplog: pytest.LogCaptureFixture,
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    hidden = outputs_path / _PORT_KEY / "hidden.bin"
    hidden.write_bytes(b"unreadable while hashing")
    hidden.chmod(0)
    try:
        with (
            caplog.at_level(logging.WARNING, logger=_PORT_MIRROR_LOGGER),
            pytest.raises(UploadPortsFailedError) as exec_info,
        ):
            await mirror.push()
    finally:
        hidden.chmod(0o600)

    assert exec_info.value.failed_port_keys == [_PORT_KEY]
    assert gated_uploader.started == []
    assert len([record for record in caplog.records if "Retrying" in record.getMessage()]) >= 2


async def test_enable_during_a_push_arms_reconciles_when_the_push_ends(
    create_mirror: Callable[..., OutputsMirror],
    create_port: Callable[..., Path],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    create_port(_PORT_KEY, with_file=True)
    mirror = create_mirror()
    await mirror.start()
    await mirror.configure_ports([_PORT_KEY], [])

    (outputs_path / _PORT_KEY / "pushed.bin").write_bytes(b"pushed content")
    gated_uploader.block()
    push_task = asyncio.create_task(mirror.push())
    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])

    # written after the push has scanned, so only a reconcile after the push can upload it
    (outputs_path / _PORT_KEY / "before_enable.bin").write_bytes(b"written before enable")
    await mirror.enable()

    gated_uploader.release()
    await push_task

    await create_eventually(lambda: gated_uploader.uploaded == [_PORT_KEY, _PORT_KEY])
    assert gated_uploader.started == [_PORT_KEY, _PORT_KEY]


async def test_push_never_changes_the_persisted_enabled_flag(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    (outputs_path / _PORT_KEY / "new.bin").write_bytes(b"first content")

    await mirror.push()
    assert state_store.state.enabled is True

    await mirror.disable()
    (outputs_path / _PORT_KEY / "new.bin").write_bytes(b"second longer content")
    await mirror.push()

    assert state_store.state.enabled is False
    assert len(gated_uploader.uploaded) == 2
