# pylint: disable=protected-access
# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument

import pytest
from simcore_service_dynamic_sidecar.modules.outputs._manager import _PortKeyTracker


@pytest.fixture
def port_key_tracker() -> _PortKeyTracker:
    return _PortKeyTracker()


@pytest.fixture
async def port_key_tracker_with_ports(port_key_tracker: _PortKeyTracker, port_keys: list[str]) -> _PortKeyTracker:
    for port_key in port_keys:
        await port_key_tracker.add_pending(port_key)
    return port_key_tracker


async def test_port_key_tracker_add_pending(port_key_tracker: _PortKeyTracker, port_keys: list[str]):
    for key in port_keys:
        await port_key_tracker.add_pending(key)
        assert key in port_key_tracker._pending_port_keys  # noqa: SLF001
    for key in port_keys:
        assert key not in port_key_tracker._uploading_port_keys  # noqa: SLF001


async def test_port_key_tracker_add_pending_unless_uploading(port_key_tracker: _PortKeyTracker):
    assert await port_key_tracker.add_pending_unless_uploading("port_a") is True
    assert "port_a" in port_key_tracker._pending_port_keys  # noqa: SLF001

    await port_key_tracker.move_all_ports_to_uploading()

    # the port is uploading: the schedule request is refused inside the same lock
    assert await port_key_tracker.add_pending_unless_uploading("port_a") is False
    assert "port_a" not in port_key_tracker._pending_port_keys  # noqa: SLF001


async def test_port_key_tracker_are_pending_ports_uploading(
    port_key_tracker_with_ports: _PortKeyTracker, port_keys: list[str]
):
    await port_key_tracker_with_ports.move_all_ports_to_uploading()

    assert await port_key_tracker_with_ports.are_pending_ports_uploading() is False

    for port_key in port_keys:
        await port_key_tracker_with_ports.add_pending(port_key)
    assert await port_key_tracker_with_ports.are_pending_ports_uploading() is True


async def test_port_key_tracker_can_schedule_ports_to_upload(
    port_key_tracker_with_ports: _PortKeyTracker,
):
    assert await port_key_tracker_with_ports.can_schedule_ports_to_upload() is True

    await port_key_tracker_with_ports.move_all_ports_to_uploading()

    assert await port_key_tracker_with_ports.can_schedule_ports_to_upload() is False


async def test_port_key_tracker_move_all_ports_to_uploading(
    port_key_tracker_with_ports: _PortKeyTracker,
):
    previous_pending = set(port_key_tracker_with_ports._pending_port_keys)  # noqa: SLF001
    assert len(port_key_tracker_with_ports._uploading_port_keys) == 0  # noqa: SLF001
    await port_key_tracker_with_ports.move_all_ports_to_uploading()
    assert len(port_key_tracker_with_ports._pending_port_keys) == 0  # noqa: SLF001
    assert port_key_tracker_with_ports._uploading_port_keys == previous_pending  # noqa: SLF001


async def test_port_key_tracker_move_all_uploading_to_pending(
    port_key_tracker_with_ports: _PortKeyTracker,
):
    initial_pending = set(port_key_tracker_with_ports._pending_port_keys)  # noqa: SLF001
    initial_uploading = set(port_key_tracker_with_ports._uploading_port_keys)  # noqa: SLF001

    assert len(port_key_tracker_with_ports._uploading_port_keys) == 0  # noqa: SLF001
    await port_key_tracker_with_ports.move_all_uploading_to_pending()
    assert port_key_tracker_with_ports._pending_port_keys == initial_pending  # noqa: SLF001
    assert port_key_tracker_with_ports._uploading_port_keys == initial_uploading  # noqa: SLF001

    assert len(port_key_tracker_with_ports._uploading_port_keys) == 0  # noqa: SLF001
    await port_key_tracker_with_ports.move_all_ports_to_uploading()
    await port_key_tracker_with_ports.move_all_uploading_to_pending()
    assert port_key_tracker_with_ports._pending_port_keys == initial_pending  # noqa: SLF001
    assert port_key_tracker_with_ports._uploading_port_keys == initial_uploading  # noqa: SLF001


async def test_port_key_tracker_remove_all_uploading(
    port_key_tracker_with_ports: _PortKeyTracker,
):
    initial_pending = set(port_key_tracker_with_ports._pending_port_keys)  # noqa: SLF001
    initial_uploading = set(port_key_tracker_with_ports._uploading_port_keys)  # noqa: SLF001

    assert len(initial_uploading) == 0
    await port_key_tracker_with_ports.move_all_ports_to_uploading()
    assert len(initial_pending) == len(port_key_tracker_with_ports._uploading_port_keys)  # noqa: SLF001

    await port_key_tracker_with_ports.remove_all_uploading()
    assert len(port_key_tracker_with_ports._uploading_port_keys) == 0  # noqa: SLF001


async def test_port_key_tracker_workflow(port_key_tracker: _PortKeyTracker, port_keys: list[str]):
    for port_key in port_keys:
        await port_key_tracker.add_pending(port_key)

    assert await port_key_tracker.are_pending_ports_uploading() is False

    assert await port_key_tracker.can_schedule_ports_to_upload() is True
    await port_key_tracker.move_all_ports_to_uploading()
    expected_uploading = set(port_key_tracker._uploading_port_keys)  # noqa: SLF001
    assert len(expected_uploading) > 0

    assert await port_key_tracker.can_schedule_ports_to_upload() is False

    assert set(await port_key_tracker.get_uploading()) == expected_uploading
