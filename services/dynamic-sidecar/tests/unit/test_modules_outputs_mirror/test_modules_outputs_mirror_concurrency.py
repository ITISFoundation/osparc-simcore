# pylint: disable=redefined-outer-name

import asyncio
import logging
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Final

import pytest
from _mirror_fakes import GatedUploader, HeldPortScan, MemoryStore
from simcore_service_dynamic_sidecar.modules.outputs._outputs_mirror import (
    OutputsMirror,
)
from simcore_service_dynamic_sidecar.modules.outputs._signature import (
    PortDirectoryMissingError,
    ScanMode,
)

_PORT_KEY: Final[str] = "first_port"
_NO_UPLOAD_WAIT_S: Final[float] = 0.3
_PORT_MIRROR_LOGGER: Final[str] = "simcore_service_dynamic_sidecar.modules.outputs._port_mirror"


async def test_change_of_one_port_never_delays_another_uploading_port(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    mirror = await create_enabled_mirror("port_a", "port_b")
    gated_uploader.block()

    (outputs_path / "port_a" / "new.bin").write_bytes(b"a content")
    mirror.notify_changed("port_a")
    await create_eventually(lambda: gated_uploader.started == ["port_a"])

    (outputs_path / "port_b" / "new.bin").write_bytes(b"b content")
    mirror.notify_changed("port_b")

    await create_eventually(lambda: gated_uploader.started == ["port_a", "port_b"])
    assert gated_uploader.uploaded == []

    gated_uploader.release()
    await create_eventually(lambda: sorted(gated_uploader.uploaded) == ["port_a", "port_b"])


async def test_change_of_one_port_never_cancels_another_uploading_port(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
    caplog: pytest.LogCaptureFixture,
):
    mirror = await create_enabled_mirror("port_a", "port_b")
    gated_uploader.block()
    (outputs_path / "port_a" / "new.bin").write_bytes(b"a content")
    mirror.notify_changed("port_a")
    await create_eventually(lambda: gated_uploader.started == ["port_a"])

    (outputs_path / "port_b" / "new.bin").write_bytes(b"b content")
    mirror.notify_changed("port_b")
    await create_eventually(lambda: gated_uploader.started == ["port_a", "port_b"])

    with caplog.at_level(logging.WARNING, logger=_PORT_MIRROR_LOGGER):
        gated_uploader.release()
        await create_eventually(lambda: sorted(gated_uploader.uploaded) == ["port_a", "port_b"])
        assert not [
            record
            for record in caplog.records
            if record.levelno == logging.WARNING and "cancel" in record.getMessage().lower()
        ]


async def test_at_most_two_concurrent_uploads_across_four_ports(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    port_keys = ["port_1", "port_2", "port_3", "port_4"]
    mirror = await create_enabled_mirror(*port_keys)
    gated_uploader.block()

    for port_key in port_keys:
        (outputs_path / port_key / "new.bin").write_bytes(b"new content")
        mirror.notify_changed(port_key)

    await create_eventually(lambda: len(gated_uploader.started) == 2)
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert len(gated_uploader.started) == 2

    gated_uploader.release()
    await create_eventually(lambda: len(gated_uploader.uploaded) == 4)
    assert gated_uploader.max_concurrent == 2


async def test_upload_waiting_for_a_slot_is_cancelled_by_a_new_change(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
    caplog: pytest.LogCaptureFixture,
):
    mirror = await create_enabled_mirror("port_a", "port_b", max_concurrent_uploads=1)
    gated_uploader.block()

    (outputs_path / "port_a" / "new.bin").write_bytes(b"a content")
    mirror.notify_changed("port_a")
    await create_eventually(lambda: gated_uploader.started == ["port_a"])

    (outputs_path / "port_b" / "new.bin").write_bytes(b"first b content")
    mirror.notify_changed("port_b")
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    # port_b's upload task exists but waits for a slot, so the uploader never ran for it
    assert gated_uploader.started == ["port_a"]

    with caplog.at_level(logging.WARNING, logger=_PORT_MIRROR_LOGGER):
        (outputs_path / "port_b" / "new.bin").write_bytes(b"second, longer b content")
        mirror.notify_changed("port_b")
        await create_eventually(
            lambda: any(
                record.levelno == logging.WARNING
                and "port_b" in record.getMessage()
                and "cancel" in record.getMessage().lower()
                for record in caplog.records
            )
        )

        gated_uploader.release()
        await create_eventually(lambda: len(gated_uploader.uploaded) == 2)
        # the slot-waiting task never reached the uploader, only its replacement did
        assert gated_uploader.started == ["port_a", "port_b"]


async def test_failed_configure_ports_never_persists_its_keys_under_a_concurrent_save(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    create_port: Callable[..., Path],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
    held_port_scan: HeldPortScan,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    """The save of an upload finishing during the baseline may only see the state from before the call"""
    mirror = await create_enabled_mirror("port_a", "port_b")
    gated_uploader.block()
    (outputs_path / "port_b" / "new.bin").write_bytes(b"b content")
    mirror.notify_changed("port_b")
    await create_eventually(lambda: gated_uploader.started == ["port_b"])

    create_port("port_c", with_file=True)
    held_port_scan.hold("port_c", ScanMode.FULL)
    configure_task = asyncio.create_task(mirror.configure_ports(["port_a", "port_c", "port_b"], []))
    await create_eventually(lambda: ("port_c", ScanMode.FULL) in held_port_scan.started)

    # the upload finishes while the baseline of port_c is still held
    gated_uploader.release()
    await create_eventually(lambda: gated_uploader.uploaded == ["port_b"])

    shutil.rmtree(outputs_path / "port_c")
    held_port_scan.release("port_c", ScanMode.FULL)
    with pytest.raises(PortDirectoryMissingError):
        await configure_task

    # pylint: disable=protected-access
    assert list(mirror._mirrors) == ["port_a", "port_b"]  # noqa: SLF001
    assert all("port_c" not in saved.file_port_keys for saved in state_store.saves)
    assert state_store.state.file_port_keys == ["port_a", "port_b"]


async def test_a_second_push_waits_for_the_first_and_keeps_the_scan_gate_closed(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    held_port_scan: HeldPortScan,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    mirror = await create_enabled_mirror(_PORT_KEY, quiet_period_s=0.02)
    gated_uploader.block()
    (outputs_path / _PORT_KEY / "new.bin").write_bytes(b"new content")
    held_port_scan.started.clear()

    push1_task = asyncio.create_task(mirror.push())
    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])

    # only the scans requested from here on are of interest
    held_port_scan.started.clear()
    held_port_scan.hold(_PORT_KEY, ScanMode.FULL)
    push2_task = asyncio.create_task(mirror.push())
    gated_uploader.release()
    await push1_task
    await create_eventually(lambda: (_PORT_KEY, ScanMode.FULL) in held_port_scan.started)

    # while the second push runs, the first one finishing must not open the gate
    mirror.notify_changed(_PORT_KEY)
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert not push2_task.done()

    held_port_scan.release(_PORT_KEY, ScanMode.FULL)
    await push2_task
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)

    assert (_PORT_KEY, ScanMode.NORMAL) not in held_port_scan.started
    assert gated_uploader.uploaded == [_PORT_KEY]
