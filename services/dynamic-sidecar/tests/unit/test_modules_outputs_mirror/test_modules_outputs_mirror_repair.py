# pylint: disable=redefined-outer-name

import asyncio
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Final

import pytest
from _mirror_fakes import GatedUploader, MemoryStore
from simcore_service_dynamic_sidecar.modules.outputs._mirror_models import (
    MirrorState,
    UploadPortsFailedError,
)
from simcore_service_dynamic_sidecar.modules.outputs._outputs_mirror import (
    OutputsMirror,
)

_PORT_KEY: Final[str] = "first_port"
_PORT_MIRROR_LOGGER: Final[str] = "simcore_service_dynamic_sidecar.modules.outputs._port_mirror"
_NO_UPLOAD_WAIT_S: Final[float] = 0.3


async def test_repair_mark_is_persisted_before_the_transfer_starts(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    gated_uploader.block()
    state_store.hold_next_save()

    (outputs_path / _PORT_KEY / "new.bin").write_bytes(b"new content")
    mirror.notify_changed(_PORT_KEY)
    await create_eventually(lambda: state_store.in_flight == 1)
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)

    # the transfer starts only after the save carrying the mark finished
    assert gated_uploader.started == []

    state_store.release_saves()
    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])
    assert _PORT_KEY in state_store.state.repair_required_port_keys


async def test_upload_failure_keeps_the_repair_mark_and_the_next_scan_uploads_again(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
    caplog: pytest.LogCaptureFixture,
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    gated_uploader.block()
    gated_uploader.fail_for(_PORT_KEY)
    port_directory = outputs_path / _PORT_KEY

    (port_directory / "new.bin").write_bytes(b"partially transferred content")
    mirror.notify_changed(_PORT_KEY)
    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])
    with caplog.at_level(logging.ERROR, logger=_PORT_MIRROR_LOGGER):
        gated_uploader.release()
        await create_eventually(
            lambda: any(
                record.levelno == logging.ERROR and _PORT_KEY in record.getMessage() for record in caplog.records
            )
        )
    assert _PORT_KEY in state_store.state.repair_required_port_keys

    # the port content matches the registered signature again
    (port_directory / "new.bin").unlink()
    gated_uploader.stop_failing(_PORT_KEY)
    mirror.notify_changed(_PORT_KEY)

    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY, _PORT_KEY])
    await create_eventually(lambda: gated_uploader.uploaded == [_PORT_KEY])


async def test_successful_upload_clears_the_repair_mark_and_persists_it(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
    caplog: pytest.LogCaptureFixture,
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    gated_uploader.block()
    gated_uploader.fail_for(_PORT_KEY)
    (outputs_path / _PORT_KEY / "new.bin").write_bytes(b"new content")
    mirror.notify_changed(_PORT_KEY)
    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])
    with caplog.at_level(logging.ERROR, logger=_PORT_MIRROR_LOGGER):
        gated_uploader.release()
        await create_eventually(
            lambda: any(
                record.levelno == logging.ERROR and _PORT_KEY in record.getMessage() for record in caplog.records
            )
        )
    assert state_store.state.repair_required_port_keys == [_PORT_KEY]

    gated_uploader.stop_failing(_PORT_KEY)
    mirror.notify_changed(_PORT_KEY)

    await create_eventually(lambda: gated_uploader.uploaded == [_PORT_KEY])
    await create_eventually(lambda: state_store.state.repair_required_port_keys == [])
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert gated_uploader.started == [_PORT_KEY, _PORT_KEY]


async def test_restart_with_a_persisted_repair_mark_uploads_the_unchanged_port(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    create_mirror: Callable[..., OutputsMirror],
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    signatures = dict(state_store.state.signatures)
    await mirror.shutdown()
    state_store.state = MirrorState(
        enabled=True,
        file_port_keys=[_PORT_KEY],
        signatures=signatures,
        repair_required_port_keys=[_PORT_KEY],
    )

    restarted = create_mirror()
    await restarted.start()

    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])
    await create_eventually(lambda: gated_uploader.uploaded == [_PORT_KEY])
    await create_eventually(lambda: state_store.state.repair_required_port_keys == [])


async def test_push_with_a_persisted_repair_mark_uploads_the_unchanged_port(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    create_mirror: Callable[..., OutputsMirror],
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    signatures = dict(state_store.state.signatures)
    await mirror.shutdown()
    state_store.state = MirrorState(
        file_port_keys=[_PORT_KEY],
        signatures=signatures,
        repair_required_port_keys=[_PORT_KEY],
    )

    restarted = create_mirror()
    await restarted.start()
    await restarted.push()

    assert gated_uploader.started == [_PORT_KEY]
    assert gated_uploader.uploaded == [_PORT_KEY]


async def test_push_fails_without_uploading_when_the_repair_mark_persist_fails(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    signatures_before = dict(state_store.state.signatures)
    (outputs_path / _PORT_KEY / "new.bin").write_bytes(b"new content")
    state_store.fail_saves = True

    with pytest.raises(UploadPortsFailedError) as exec_info:
        await mirror.push()

    # the transfer never starts when its repair mark could not be persisted
    assert exec_info.value.failed_port_keys == [_PORT_KEY]
    assert gated_uploader.started == []
    assert state_store.state.signatures == signatures_before
