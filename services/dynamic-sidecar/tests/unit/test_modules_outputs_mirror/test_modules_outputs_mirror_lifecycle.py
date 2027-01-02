# pylint: disable=redefined-outer-name

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Final

import pytest
from _mirror_fakes import GatedUploader, HeldPortScan, MemoryStore, OnceUnstableScan
from simcore_service_dynamic_sidecar.modules.outputs import _port_mirror
from simcore_service_dynamic_sidecar.modules.outputs._mirror_models import (
    MirrorState,
    PortUnstableError,
)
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
_QUEUED_REQUEST_WAIT_S: Final[float] = 0.1


@pytest.fixture
def create_unstable_scan(monkeypatch: pytest.MonkeyPatch) -> Callable[[str, int], OnceUnstableScan]:
    def _create(port_key: str, unstable_attempts: int) -> OnceUnstableScan:
        scan = OnceUnstableScan(port_key, unstable_attempts)
        monkeypatch.setattr(_port_mirror, "scan_port_directory", scan)
        return scan

    return _create


async def test_configure_ports_persists_file_and_non_file_keys(
    create_mirror: Callable[..., OutputsMirror],
    create_port: Callable[..., Path],
    state_store: MemoryStore,
):
    create_port("file_a", with_file=True)
    create_port("file_b", with_file=True)
    mirror = create_mirror()
    await mirror.start()

    await mirror.configure_ports(["file_a", "file_b"], ["non_file_a"])

    assert state_store.state.file_port_keys == ["file_a", "file_b"]
    assert state_store.state.non_file_port_keys == ["non_file_a"]
    assert mirror.non_file_port_keys == ["non_file_a"]


async def test_configure_ports_stops_a_dropped_port_without_leaving_work_behind(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    mirror = await create_enabled_mirror("port_a", "port_b", quiet_period_s=0.3)
    gated_uploader.block()
    (outputs_path / "port_b" / "new.bin").write_bytes(b"b content")
    mirror.notify_changed("port_b")
    await create_eventually(lambda: gated_uploader.started == ["port_b"])
    # a quiet timer for port_b is pending while its upload is still in flight
    (outputs_path / "port_b" / "later.bin").write_bytes(b"later content")
    mirror.notify_changed("port_b")

    await mirror.configure_ports(["port_a"], [])

    gated_uploader.release()
    await asyncio.sleep(0.6)
    assert gated_uploader.started == ["port_b"]
    assert gated_uploader.uploaded == []

    await mirror.shutdown()
    leftover = [
        task for task in asyncio.all_tasks() if task is not asyncio.current_task() and "port_b" in task.get_name()
    ]
    assert not leftover


async def test_configure_ports_drops_a_port_whose_push_scan_is_still_running(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    held_port_scan: HeldPortScan,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    mirror = await create_enabled_mirror("port_a", "port_b")
    (outputs_path / "port_b" / "new.bin").write_bytes(b"b content")
    held_port_scan.hold("port_b", ScanMode.FULL)
    held_port_scan.started.clear()
    push_task = asyncio.create_task(mirror.push())
    await create_eventually(lambda: ("port_b", ScanMode.FULL) in held_port_scan.started)

    await mirror.configure_ports(["port_a"], [])

    # the parked scan of the dropped port resumes after configure_ports returned
    held_port_scan.release("port_b", ScanMode.FULL)
    await push_task
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert gated_uploader.started == []


async def test_configure_ports_baselines_ports_without_registered_signature_without_uploading(
    create_mirror: Callable[..., OutputsMirror],
    create_port: Callable[..., Path],
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
):
    create_port("empty_port", with_file=False)
    create_port("full_port", with_file=True)
    mirror = create_mirror()
    await mirror.start()

    await mirror.configure_ports(["empty_port", "full_port"], [])

    assert mirror.is_enabled is False
    assert set(state_store.state.signatures) == {"empty_port", "full_port"}
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert gated_uploader.started == []

    await mirror.enable()

    assert mirror.is_enabled is True
    assert state_store.state.enabled is True
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert gated_uploader.started == []


async def test_enable_when_already_enabled_does_nothing(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    saves_before = len(state_store.saves)
    signatures_before = dict(state_store.state.signatures)

    await mirror.enable()

    assert len(state_store.saves) == saves_before
    assert state_store.state.signatures == signatures_before
    assert gated_uploader.started == []


async def test_enable_raises_and_stays_disabled_when_the_persist_fails(
    create_mirror: Callable[..., OutputsMirror],
    create_port: Callable[..., Path],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
):
    create_port(_PORT_KEY, with_file=True)
    mirror = create_mirror()
    await mirror.start()
    await mirror.configure_ports([_PORT_KEY], [])
    (outputs_path / _PORT_KEY / "later.bin").write_bytes(b"written while starting")
    state_store.fail_saves = True

    with pytest.raises(RuntimeError):
        await mirror.enable()

    assert mirror.is_enabled is False
    assert state_store.state.enabled is False
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert gated_uploader.started == []


async def test_configure_ports_with_missing_port_directory_raises_and_persists_nothing(
    create_mirror: Callable[..., OutputsMirror],
    create_port: Callable[..., Path],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
):
    create_port("full_port", with_file=True)
    create_port("present_later", with_file=False)
    outputs_path.joinpath("present_later").rmdir()
    mirror = create_mirror()
    await mirror.start()

    with pytest.raises(PortDirectoryMissingError):
        await mirror.configure_ports(["full_port", "present_later"], [])

    assert mirror.is_enabled is False
    assert state_store.state.file_port_keys == []
    assert state_store.state.signatures == {}

    create_port("present_later", with_file=True)
    await mirror.configure_ports(["full_port", "present_later"], [])
    assert set(state_store.state.signatures) == {"full_port", "present_later"}

    await mirror.enable()
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert gated_uploader.started == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads chmod-000 files anyway")
async def test_configure_ports_with_unstable_port_raises_and_stays_disabled(
    create_mirror: Callable[..., OutputsMirror],
    create_port: Callable[..., Path],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
):
    create_port(_PORT_KEY, with_file=True)
    hidden = outputs_path / _PORT_KEY / "hidden.bin"
    hidden.write_bytes(b"unreadable while hashing")
    hidden.chmod(0)
    try:
        mirror = create_mirror()
        await mirror.start()

        with pytest.raises(PortUnstableError):
            await mirror.configure_ports([_PORT_KEY], [])
    finally:
        hidden.chmod(0o600)

    assert mirror.is_enabled is False
    assert state_store.state.enabled is False
    assert _PORT_KEY not in state_store.state.signatures
    assert gated_uploader.started == []


async def test_configure_ports_baselines_a_port_that_settles_within_the_scan_attempts(
    create_mirror: Callable[..., OutputsMirror],
    create_port: Callable[..., Path],
    create_unstable_scan: Callable[[str, int], OnceUnstableScan],
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
):
    create_port(_PORT_KEY, with_file=True)
    # one unstable scan, as a service writing to the port would cause
    create_unstable_scan(_PORT_KEY, 1)

    mirror = create_mirror()
    await mirror.start()

    await mirror.configure_ports([_PORT_KEY], [])

    assert _PORT_KEY in state_store.state.signatures
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert gated_uploader.started == []


async def test_configure_ports_with_a_port_that_never_settles_raises_and_persists_nothing(
    create_mirror: Callable[..., OutputsMirror],
    create_port: Callable[..., Path],
    create_unstable_scan: Callable[[str, int], OnceUnstableScan],
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
):
    create_port(_PORT_KEY, with_file=True)
    create_unstable_scan(_PORT_KEY, 10)

    mirror = create_mirror()
    await mirror.start()

    with pytest.raises(PortUnstableError):
        await mirror.configure_ports([_PORT_KEY], [])

    assert mirror.is_enabled is False
    assert state_store.state.enabled is False
    assert state_store.state.file_port_keys == []
    assert _PORT_KEY not in state_store.state.signatures
    assert gated_uploader.started == []


async def test_configure_ports_keeps_a_persisted_registered_signature(
    create_mirror: Callable[..., OutputsMirror],
    create_port: Callable[..., Path],
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
):
    create_port(_PORT_KEY, with_file=True)
    state_store.state = MirrorState(file_port_keys=[_PORT_KEY], signatures={_PORT_KEY: "persisted_digest"})
    mirror = create_mirror()
    await mirror.start()

    await mirror.configure_ports([_PORT_KEY], [])

    assert state_store.state.signatures == {_PORT_KEY: "persisted_digest"}
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert gated_uploader.started == []


async def test_configure_ports_rolls_back_the_previous_state_when_the_persist_fails(
    create_mirror: Callable[..., OutputsMirror],
    create_port: Callable[..., Path],
    state_store: MemoryStore,
):
    create_port("kept_port", with_file=True)
    create_port("new_port", with_file=True)
    state_store.state = MirrorState(file_port_keys=["kept_port"])
    mirror = create_mirror()
    await mirror.start()
    state_store.fail_saves = True

    with pytest.raises(RuntimeError):
        await mirror.configure_ports(["kept_port", "new_port"], ["non_file_a"])

    # the in-memory keys, mirrors and baselines are the ones from before the call
    # pylint: disable=protected-access
    assert mirror.non_file_port_keys == []
    assert list(mirror._mirrors) == ["kept_port"]  # noqa: SLF001
    assert mirror._mirrors["kept_port"].registered is None  # noqa: SLF001
    assert state_store.state.file_port_keys == ["kept_port"]
    assert state_store.state.signatures == {}

    state_store.fail_saves = False
    await mirror.configure_ports(["kept_port", "new_port"], [])
    assert set(state_store.state.signatures) == {"kept_port", "new_port"}


async def test_configure_ports_while_enabled_baselines_a_new_port_without_uploading(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    create_port: Callable[..., Path],
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    registered_before = dict(state_store.state.signatures)
    create_port("new_port", with_file=True)

    await mirror.configure_ports([_PORT_KEY, "new_port"], [])

    assert state_store.state.signatures[_PORT_KEY] == registered_before[_PORT_KEY]
    assert "new_port" in state_store.state.signatures
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert gated_uploader.started == []


async def test_content_written_between_configure_ports_and_enable_uploads_after_enable(
    create_mirror: Callable[..., OutputsMirror],
    create_port: Callable[..., Path],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    create_port(_PORT_KEY, with_file=True)
    mirror = create_mirror()
    await mirror.start()
    await mirror.configure_ports([_PORT_KEY], [])
    baseline = state_store.state.signatures[_PORT_KEY]

    (outputs_path / _PORT_KEY / "started_content.bin").write_bytes(b"written while the containers started")
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert gated_uploader.started == []

    await mirror.enable()

    await create_eventually(lambda: gated_uploader.uploaded == [_PORT_KEY])
    await create_eventually(lambda: state_store.state.signatures[_PORT_KEY] != baseline)


async def test_unchanged_port_uploads_nothing_after_enable(
    create_mirror: Callable[..., OutputsMirror],
    create_port: Callable[..., Path],
    gated_uploader: GatedUploader,
):
    create_port(_PORT_KEY, with_file=True)
    mirror = create_mirror()
    await mirror.start()
    await mirror.configure_ports([_PORT_KEY], [])

    await mirror.enable()

    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert gated_uploader.started == []


async def test_events_and_periodic_check_do_nothing_while_disabled(
    create_mirror: Callable[..., OutputsMirror],
    create_port: Callable[..., Path],
    outputs_path: Path,
    gated_uploader: GatedUploader,
):
    create_port(_PORT_KEY, with_file=True)
    mirror = create_mirror(periodic_interval_s=0.05)
    await mirror.start()
    await mirror.configure_ports([_PORT_KEY], [])

    (outputs_path / _PORT_KEY / "new.bin").write_bytes(b"new content")
    mirror.notify_changed(_PORT_KEY)
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)

    assert gated_uploader.started == []


async def test_disable_cancels_pending_quiet_timer_and_enable_resumes(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    mirror = await create_enabled_mirror(_PORT_KEY, quiet_period_s=0.3)
    gated_uploader.block()

    (outputs_path / _PORT_KEY / "new.bin").write_bytes(b"new content")
    mirror.notify_changed(_PORT_KEY)
    await mirror.disable()
    await asyncio.sleep(0.6)
    assert gated_uploader.started == []

    await mirror.enable()
    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])


async def test_disable_drops_a_queued_scan_request(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    held_port_scan: HeldPortScan,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    mirror = await create_enabled_mirror(_PORT_KEY, quiet_period_s=0.02)
    held_port_scan.started.clear()

    # one normal scan parked on the port lock, one further request queued behind it
    held_port_scan.hold(_PORT_KEY, ScanMode.NORMAL)
    held_port_scan.hold(_PORT_KEY, ScanMode.NORMAL)
    mirror.notify_changed(_PORT_KEY)
    await create_eventually(lambda: held_port_scan.started.count((_PORT_KEY, ScanMode.NORMAL)) == 1)
    mirror.notify_changed(_PORT_KEY)
    await asyncio.sleep(_QUEUED_REQUEST_WAIT_S)

    await mirror.disable()

    # let the running scan finish: the queued request must not start a second scan
    held_port_scan.release(_PORT_KEY, ScanMode.NORMAL)
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert held_port_scan.started.count((_PORT_KEY, ScanMode.NORMAL)) == 1
    held_port_scan.release(_PORT_KEY, ScanMode.NORMAL)


async def test_disable_lets_running_upload_finish_and_register(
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
    mirror.notify_changed(_PORT_KEY)
    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])

    await mirror.disable()
    gated_uploader.release()

    await create_eventually(lambda: gated_uploader.uploaded == [_PORT_KEY])
    assert state_store.state.enabled is False
    assert state_store.state.signatures[_PORT_KEY] != baseline


async def test_failed_upload_is_logged_keeps_signature_and_does_not_retry_alone(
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
    baseline = state_store.state.signatures[_PORT_KEY]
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
        assert state_store.state.signatures[_PORT_KEY] == baseline

        await asyncio.sleep(_NO_UPLOAD_WAIT_S)
        assert gated_uploader.started == [_PORT_KEY]

        mirror.notify_changed(_PORT_KEY)
        await create_eventually(lambda: gated_uploader.started == [_PORT_KEY, _PORT_KEY])


async def test_registered_signature_persisted_only_after_successful_upload(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    gated_uploader.block()
    gated_uploader.fail_for(_PORT_KEY)
    baseline = state_store.state.signatures[_PORT_KEY]
    (outputs_path / _PORT_KEY / "new.bin").write_bytes(b"new content")

    mirror.notify_changed(_PORT_KEY)
    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])
    gated_uploader.release()
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert state_store.state.signatures[_PORT_KEY] == baseline

    gated_uploader.stop_failing(_PORT_KEY)
    mirror.notify_changed(_PORT_KEY)
    await create_eventually(lambda: gated_uploader.uploaded == [_PORT_KEY])
    await create_eventually(lambda: state_store.state.signatures[_PORT_KEY] != baseline)


async def test_post_upload_state_save_failure_does_not_fail_the_upload(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    """Only the saves after a finished upload are best-effort, the repair mark save is not"""
    mirror = await create_enabled_mirror(_PORT_KEY)
    gated_uploader.block()
    baseline = state_store.state.signatures[_PORT_KEY]
    (outputs_path / _PORT_KEY / "new.bin").write_bytes(b"new content")

    mirror.notify_changed(_PORT_KEY)
    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])
    # the mark save finished when the transfer started, from here saves may fail
    state_store.fail_saves_after(0)

    gated_uploader.release()

    await create_eventually(lambda: gated_uploader.uploaded == [_PORT_KEY])
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert state_store.state.signatures[_PORT_KEY] == baseline


async def test_last_save_wins_when_an_earlier_save_completes_late(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    gated_uploader.block()
    (outputs_path / _PORT_KEY / "new.bin").write_bytes(b"new content")
    mirror.notify_changed(_PORT_KEY)
    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])

    # the save of the finished upload stalls inside the store
    state_store.hold_next_save()
    gated_uploader.release()
    await create_eventually(lambda: state_store.in_flight == 1)

    disable_task = asyncio.create_task(mirror.disable())
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    state_store.release_saves()
    await disable_task
    await create_eventually(lambda: state_store.in_flight == 0)

    assert mirror.is_enabled is False
    assert state_store.state.enabled is False


async def test_concurrent_disable_and_enable_end_in_the_last_call_state(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    state_store: MemoryStore,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    mirror = await create_enabled_mirror(_PORT_KEY)

    state_store.hold_next_save()
    disable_task = asyncio.create_task(mirror.disable())
    await create_eventually(lambda: state_store.in_flight == 1)
    enable_task = asyncio.create_task(mirror.enable())
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    state_store.release_saves()
    await asyncio.gather(disable_task, enable_task)
    await create_eventually(lambda: state_store.in_flight == 0)

    # enable was called last, so the mirror ends enabled in memory and in the store
    assert mirror.is_enabled is True
    assert state_store.state.enabled is True


async def test_push_waits_for_the_state_save_of_a_finished_upload(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    gated_uploader.block()
    (outputs_path / _PORT_KEY / "new.bin").write_bytes(b"new content")
    mirror.notify_changed(_PORT_KEY)
    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])

    # the save that follows the successful upload stalls inside the store
    state_store.hold_next_save()
    gated_uploader.release()
    await create_eventually(lambda: gated_uploader.uploaded == [_PORT_KEY])
    await create_eventually(lambda: state_store.in_flight == 1)

    push_task = asyncio.create_task(mirror.push())
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert not push_task.done()

    state_store.release_saves()
    await push_task


async def test_shutdown_cancels_a_blocked_state_save_cleanly(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    gated_uploader.block()
    (outputs_path / _PORT_KEY / "new.bin").write_bytes(b"new content")
    mirror.notify_changed(_PORT_KEY)
    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])

    state_store.hold_next_save()
    gated_uploader.release()
    await create_eventually(lambda: gated_uploader.uploaded == [_PORT_KEY])
    await create_eventually(lambda: state_store.in_flight == 1)

    await mirror.shutdown()

    await create_eventually(lambda: state_store.in_flight == 0)


async def test_shutdown_stays_final_across_a_later_push(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    outputs_path: Path,
    gated_uploader: GatedUploader,
):
    mirror = await create_enabled_mirror(_PORT_KEY, quiet_period_s=0.05)
    await mirror.shutdown()

    (outputs_path / _PORT_KEY / "early.bin").write_bytes(b"early content")
    mirror.notify_changed(_PORT_KEY)
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert gated_uploader.uploaded == []

    # a push only ends its own pause, it never resumes a shut down mirror
    await mirror.push()
    assert gated_uploader.uploaded == [_PORT_KEY]

    (outputs_path / _PORT_KEY / "late.bin").write_bytes(b"late content")
    mirror.notify_changed(_PORT_KEY)
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert gated_uploader.uploaded == [_PORT_KEY]


async def test_configure_ports_disable_and_enable_after_shutdown_are_no_ops(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    create_port: Callable[..., Path],
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    await mirror.shutdown()
    create_port("late_port", with_file=True)
    saves_before = len(state_store.saves)

    await mirror.configure_ports(["late_port"], ["non_file_a"])
    await mirror.disable()
    await mirror.enable()

    assert len(state_store.saves) == saves_before
    assert state_store.state.file_port_keys == [_PORT_KEY]
    assert mirror.non_file_port_keys == []
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert gated_uploader.started == []


async def test_shutdown_waits_for_a_running_configure_ports_to_persist(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    create_port: Callable[..., Path],
    state_store: MemoryStore,
    held_port_scan: HeldPortScan,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    create_port("new_port", with_file=True)
    held_port_scan.hold("new_port", ScanMode.FULL)
    configure_task = asyncio.create_task(mirror.configure_ports([_PORT_KEY, "new_port"], []))
    await create_eventually(lambda: ("new_port", ScanMode.FULL) in held_port_scan.started)

    shutdown_task = asyncio.create_task(mirror.shutdown())
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    try:
        assert not shutdown_task.done()
    finally:
        held_port_scan.release("new_port", ScanMode.FULL)
        await shutdown_task

    # configure_ports completed and persisted before shutdown returned
    assert configure_task.done()
    assert not configure_task.exception()
    assert state_store.state.file_port_keys == [_PORT_KEY, "new_port"]


async def test_restart_resumes_enabled_mirror_and_uploads_change_made_while_down(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    create_mirror: Callable[..., OutputsMirror],
    outputs_path: Path,
    gated_uploader: GatedUploader,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    (outputs_path / _PORT_KEY / "new.bin").write_bytes(b"written while down")
    await mirror.shutdown()

    restarted = create_mirror()
    await restarted.start()

    assert restarted.is_enabled is True
    await create_eventually(lambda: gated_uploader.started == [_PORT_KEY])
    await create_eventually(lambda: gated_uploader.uploaded == [_PORT_KEY])


async def test_resume_baselines_port_without_registered_signature_without_uploading(
    create_mirror: Callable[..., OutputsMirror],
    create_port: Callable[..., Path],
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
    create_eventually: Callable[[Callable[[], bool]], Awaitable[None]],
):
    create_port(_PORT_KEY, with_file=True)
    state_store.state = MirrorState(enabled=True, file_port_keys=[_PORT_KEY])

    mirror = create_mirror()
    await mirror.start()

    await create_eventually(lambda: _PORT_KEY in state_store.state.signatures)
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)
    assert gated_uploader.started == []


async def test_start_with_disabled_state_never_reconciles(
    create_enabled_mirror: Callable[..., Awaitable[OutputsMirror]],
    create_mirror: Callable[..., OutputsMirror],
    outputs_path: Path,
    gated_uploader: GatedUploader,
):
    mirror = await create_enabled_mirror(_PORT_KEY)
    (outputs_path / _PORT_KEY / "new.bin").write_bytes(b"new content")
    await mirror.disable()
    await mirror.shutdown()

    restarted = create_mirror(periodic_interval_s=0.05)
    await restarted.start()
    restarted.notify_changed(_PORT_KEY)
    await asyncio.sleep(_NO_UPLOAD_WAIT_S)

    assert restarted.is_enabled is False
    assert gated_uploader.started == []
