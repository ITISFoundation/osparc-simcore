# pylint: disable=protected-access
# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any, Final
from unittest import mock

import pytest
from simcore_service_dynamic_sidecar.modules.outputs._mirror_watcher import (
    OutputsMirrorWatcher,
)
from simcore_service_dynamic_sidecar.modules.outputs._outputs_mirror import (
    OutputsMirror,
)

_NO_MORE_EVENTS_WINDOW_S: Final[float] = 1.0
_DELIVERY_WAIT_TIMEOUT_S: Final[float] = 10.0


@pytest.fixture
def outputs_path(tmp_path: Path) -> Path:
    path = tmp_path / "outputs"
    path.mkdir()
    return path


@pytest.fixture
def outputs_mirror() -> Any:
    return mock.create_autospec(OutputsMirror, instance=True)


def _delivered_port_keys(outputs_mirror: Any) -> set[str]:
    return {c.args[0] for c in outputs_mirror.notify_changed.call_args_list}


async def _wait_for_delivered(
    wait_until: Callable[..., Awaitable[None]],
    outputs_mirror: Any,
    port_keys: set[str],
) -> None:
    await wait_until(lambda: port_keys <= _delivered_port_keys(outputs_mirror), timeout_s=_DELIVERY_WAIT_TIMEOUT_S)


@pytest.fixture
async def create_running_watcher(
    outputs_path: Path,
    outputs_mirror: Any,
) -> AsyncIterator[Callable[[], OutputsMirrorWatcher]]:
    started: list[OutputsMirrorWatcher] = []

    def _create() -> OutputsMirrorWatcher:
        watcher = OutputsMirrorWatcher(outputs_path=outputs_path, mirror=outputs_mirror)
        watcher.start()
        started.append(watcher)
        return watcher

    yield _create

    for watcher in started:
        watcher.stop()


async def test_changes_in_two_ports_are_delivered_as_their_own_port_keys(
    create_running_watcher: Callable[[], OutputsMirrorWatcher],
    outputs_path: Path,
    outputs_mirror: Any,
    create_wait_until: Callable[..., Awaitable[None]],
):
    create_running_watcher()

    for port_key in ("port_a", "port_b"):
        port_directory = outputs_path / port_key
        port_directory.mkdir()
        (port_directory / "data.bin").write_bytes(b"content")

    await _wait_for_delivered(create_wait_until, outputs_mirror, {"port_a", "port_b"})
    assert _delivered_port_keys(outputs_mirror) == {"port_a", "port_b"}


async def test_a_file_in_a_port_directory_is_delivered_as_the_port_key(
    create_running_watcher: Callable[[], OutputsMirrorWatcher],
    outputs_path: Path,
    outputs_mirror: Any,
    create_wait_until: Callable[..., Awaitable[None]],
):
    create_running_watcher()

    port_directory = outputs_path / "port_a"
    port_directory.mkdir()
    await _wait_for_delivered(create_wait_until, outputs_mirror, {"port_a"})
    outputs_mirror.notify_changed.reset_mock()

    (port_directory / "nested").mkdir()
    (port_directory / "nested" / "data.bin").write_bytes(b"x")

    await _wait_for_delivered(create_wait_until, outputs_mirror, {"port_a"})
    assert _delivered_port_keys(outputs_mirror) == {"port_a"}


async def test_top_level_paths_are_not_delivered(
    create_running_watcher: Callable[[], OutputsMirrorWatcher],
    outputs_path: Path,
    outputs_mirror: Any,
    create_wait_until: Callable[..., Awaitable[None]],
):
    create_running_watcher()

    (outputs_path / "port_a").mkdir()
    await _wait_for_delivered(create_wait_until, outputs_mirror, {"port_a"})
    outputs_mirror.notify_changed.reset_mock()

    (outputs_path / "key_values.json").write_text("{}")
    (outputs_path / "stray.txt").write_text("x")

    # the serial observer thread makes this anchor event prove the drop
    (outputs_path / "port_b").mkdir()
    await _wait_for_delivered(create_wait_until, outputs_mirror, {"port_b"})

    assert _delivered_port_keys(outputs_mirror) == {"port_b"}


async def test_events_moved_into_a_port_are_delivered_as_the_port_key(
    create_running_watcher: Callable[[], OutputsMirrorWatcher],
    outputs_path: Path,
    outputs_mirror: Any,
    create_wait_until: Callable[..., Awaitable[None]],
):
    create_running_watcher()

    (outputs_path / "port_a").mkdir()
    (outputs_path / "port_b").mkdir()
    await _wait_for_delivered(create_wait_until, outputs_mirror, {"port_a", "port_b"})
    outputs_mirror.notify_changed.reset_mock()

    outside = outputs_path.parent / "staged.bin"
    outside.write_bytes(b"1")
    outside.rename(outputs_path / "port_b" / "staged.bin")

    await _wait_for_delivered(create_wait_until, outputs_mirror, {"port_b"})
    assert "port_a" not in _delivered_port_keys(outputs_mirror)
    assert _delivered_port_keys(outputs_mirror) == {"port_b"}


async def test_a_file_moved_from_one_port_to_another_delivers_both_port_keys(
    create_running_watcher: Callable[[], OutputsMirrorWatcher],
    outputs_path: Path,
    outputs_mirror: Any,
    create_wait_until: Callable[..., Awaitable[None]],
):
    create_running_watcher()

    (outputs_path / "port_a").mkdir()
    (outputs_path / "port_b").mkdir()
    moved_file = outputs_path / "port_a" / "data.bin"
    moved_file.write_bytes(b"1")
    await _wait_for_delivered(create_wait_until, outputs_mirror, {"port_a", "port_b"})
    outputs_mirror.notify_changed.reset_mock()

    moved_file.rename(outputs_path / "port_b" / "data.bin")

    await _wait_for_delivered(create_wait_until, outputs_mirror, {"port_a", "port_b"})
    assert _delivered_port_keys(outputs_mirror) == {"port_a", "port_b"}


async def test_a_moved_port_directory_is_delivered_under_its_new_key(
    create_running_watcher: Callable[[], OutputsMirrorWatcher],
    outputs_path: Path,
    outputs_mirror: Any,
    create_wait_until: Callable[..., Awaitable[None]],
):
    create_running_watcher()

    port_directory = outputs_path / "port_a"
    port_directory.mkdir()
    (port_directory / "data.bin").write_bytes(b"1")
    await _wait_for_delivered(create_wait_until, outputs_mirror, {"port_a"})
    outputs_mirror.notify_changed.reset_mock()

    port_directory.rename(outputs_path / "port_b")

    # only the move destination event carries the new port key
    await _wait_for_delivered(create_wait_until, outputs_mirror, {"port_a", "port_b"})
    assert _delivered_port_keys(outputs_mirror) == {"port_a", "port_b"}


async def test_a_file_moved_out_of_the_tree_is_delivered_as_the_source_port_key_only(
    create_running_watcher: Callable[[], OutputsMirrorWatcher],
    outputs_path: Path,
    outputs_mirror: Any,
    create_wait_until: Callable[..., Awaitable[None]],
):
    create_running_watcher()

    (outputs_path / "port_a").mkdir()
    moved_file = outputs_path / "port_a" / "data.bin"
    moved_file.write_bytes(b"1")
    await _wait_for_delivered(create_wait_until, outputs_mirror, {"port_a"})
    outputs_mirror.notify_changed.reset_mock()

    moved_file.rename(outputs_path.parent / "staged.bin")

    # the serial observer thread makes this anchor event prove nothing followed
    (outputs_path / "port_c").mkdir()
    await _wait_for_delivered(create_wait_until, outputs_mirror, {"port_c"})

    assert _delivered_port_keys(outputs_mirror) == {"port_a", "port_c"}


async def test_stopping_delivers_no_further_port_keys(
    create_running_watcher: Callable[[], OutputsMirrorWatcher],
    outputs_path: Path,
    outputs_mirror: Any,
    create_wait_until: Callable[..., Awaitable[None]],
):
    watcher = create_running_watcher()

    port_directory = outputs_path / "port_a"
    port_directory.mkdir()
    await _wait_for_delivered(create_wait_until, outputs_mirror, {"port_a"})

    watcher.stop()
    outputs_mirror.notify_changed.reset_mock()

    (port_directory / "more.bin").write_bytes(b"x")
    await asyncio.sleep(_NO_MORE_EVENTS_WINDOW_S)

    assert not outputs_mirror.notify_changed.call_args_list
