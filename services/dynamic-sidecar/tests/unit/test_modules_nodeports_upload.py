# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument

import asyncio
import json
import logging
import os
import time
from asyncio import Future, Lock, get_running_loop
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final, cast
from unittest import mock
from unittest.mock import AsyncMock

import meteorjson
import pytest
from pytest_mock.plugin import MockerFixture
from pytest_simcore.helpers.monkeypatch_envs import EnvVarsDict
from servicelib.progress_bar import ProgressBarData
from simcore_sdk.node_ports_v2 import Nodeports, Port
from simcore_sdk.node_ports_v2.port import SetKWargs
from simcore_service_dynamic_sidecar.modules import nodeports as nodeports_module
from simcore_service_dynamic_sidecar.modules.nodeports import (
    NotAFileOutputPortError,
    OutputPortDirectoryMissingError,
    upload_file_port,
    upload_non_file_ports,
)
from simcore_service_dynamic_sidecar.modules.notifications._notifications_ports import (
    PortNotifier,
)

_FILE_PORT_TYPE: Final[str] = "data:*/*"
_NON_FILE_PORT_TYPE: Final[str] = "number"
_KEY_VALUE_FILE_NAME: Final[str] = "key_values.json"
_HEARTBEAT_INTERVAL_S: Final[float] = 0.001
_BLOCKING_SCAN_S: Final[float] = 0.1


@pytest.fixture(autouse=True)
def _sidecar_environment(mock_environment: EnvVarsDict) -> EnvVarsDict:
    """the uploaders read the sidecar settings from the environment"""
    return mock_environment


@pytest.fixture
def outputs_path(tmp_path: Path) -> Path:
    path = tmp_path / "outputs"
    path.mkdir()
    return path


@pytest.fixture
def commit_lock() -> Lock:
    return Lock()


@pytest.fixture
def port_notifier() -> PortNotifier:
    return mock.create_autospec(PortNotifier, instance=True)


@pytest.fixture
def progress_bar() -> ProgressBarData:
    return ProgressBarData(num_steps=10, description="testing")


@pytest.fixture
def create_port() -> Callable[..., Port]:
    def _create(key: str, property_type: str = _FILE_PORT_TYPE) -> Port:
        port = mock.create_autospec(Port, instance=True)
        port.key = key
        port.property_type = property_type
        return port

    return _create


@pytest.fixture
def create_mock_nodeports(mocker: MockerFixture) -> Callable[..., AsyncMock]:
    def _create(*ports: Port) -> AsyncMock:
        mock_nodeports_ = mock.create_autospec(Nodeports, instance=True)
        outputs: Future[dict[str, Port]] = get_running_loop().create_future()
        outputs.set_result({port.key: port for port in ports})
        mock_nodeports_.outputs = outputs
        mocker.patch.object(
            nodeports_module.node_ports_v2,
            "ports",
            AsyncMock(return_value=mock_nodeports_),
        )
        mocker.patch.object(nodeports_module.node_ports_v2, "DBManager", autospec=True)
        return mock_nodeports_

    return _create


def _logged_upload_sizes(caplog: pytest.LogCaptureFixture) -> list[int]:
    sizes: list[int] = []
    for record in caplog.records:
        message = record.getMessage()
        if message.startswith("Uploaded "):
            logged, _, _ = message.partition(" bytes in")
            sizes.append(int(logged.removeprefix("Uploaded ")))
    return sizes


def _upload_started_mock(port_notifier: PortNotifier) -> AsyncMock:
    """autospec serves an AsyncMock for the notifier's async methods at runtime"""
    return cast(AsyncMock, port_notifier.send_output_port_upload_started)


async def test_empty_port_directory_clears_the_remote_copy(
    outputs_path: Path,
    commit_lock: Lock,
    port_notifier: PortNotifier,
    progress_bar: ProgressBarData,
    create_port: Callable[..., Port],
    create_mock_nodeports: Callable[..., AsyncMock],
):
    port_key = "out_1"
    (outputs_path / port_key).mkdir()
    mock_ports = create_mock_nodeports(create_port(port_key))

    await upload_file_port(
        outputs_path,
        port_key,
        commit_lock=commit_lock,
        io_log_redirect_cb=None,
        progress_bar=progress_bar,
        port_notifier=port_notifier,
    )

    mock_ports.set_one.assert_awaited_once()
    args, kwargs = mock_ports.set_one.call_args
    assert args == (port_key, None)
    assert kwargs["commit_lock"] is commit_lock
    assert kwargs["outputs_callbacks"].port_notifier is port_notifier


async def test_single_file_is_uploaded_directly_with_its_base_path(
    outputs_path: Path,
    commit_lock: Lock,
    port_notifier: PortNotifier,
    progress_bar: ProgressBarData,
    create_port: Callable[..., Port],
    create_mock_nodeports: Callable[..., AsyncMock],
):
    port_key = "out_1"
    port_directory = outputs_path / port_key
    port_directory.mkdir()
    port_file = port_directory / "single.txt"
    port_file.write_text("hello")
    mock_ports = create_mock_nodeports(create_port(port_key))

    await upload_file_port(
        outputs_path,
        port_key,
        commit_lock=commit_lock,
        io_log_redirect_cb=None,
        progress_bar=progress_bar,
        port_notifier=port_notifier,
    )

    mock_ports.set_one.assert_awaited_once()
    args, kwargs = mock_ports.set_one.call_args
    assert args == (port_key, port_file)
    assert kwargs["set_kwargs"].file_base_path == Path(outputs_path.name)
    _upload_started_mock(port_notifier).assert_awaited_once_with(port_key)


async def test_directory_is_uploaded_as_an_archive_removed_afterwards(
    outputs_path: Path,
    commit_lock: Lock,
    port_notifier: PortNotifier,
    progress_bar: ProgressBarData,
    create_port: Callable[..., Port],
    create_mock_nodeports: Callable[..., AsyncMock],
):
    port_key = "out_1"
    port_directory = outputs_path / port_key
    port_directory.mkdir()
    (port_directory / "a.txt").write_text("a")
    (port_directory / "b.txt").write_text("bb")
    mock_ports = create_mock_nodeports(create_port(port_key))

    uploads: list[tuple[Any, bool]] = []

    async def _record(port_key_arg: str, value: Any, **kwargs) -> None:
        uploads.append((value, bool(value) and value.is_file()))

    mock_ports.set_one = AsyncMock(side_effect=_record)

    await upload_file_port(
        outputs_path,
        port_key,
        commit_lock=commit_lock,
        io_log_redirect_cb=None,
        progress_bar=progress_bar,
        port_notifier=port_notifier,
    )

    assert len(uploads) == 1
    archive, archive_existed_during_upload = uploads[0]
    assert archive.suffix == ".zip"
    assert archive_existed_during_upload
    assert not archive.is_file()


async def test_failed_directory_scan_announces_no_upload(
    outputs_path: Path,
    commit_lock: Lock,
    port_notifier: PortNotifier,
    progress_bar: ProgressBarData,
    create_port: Callable[..., Port],
    create_mock_nodeports: Callable[..., AsyncMock],
    mocker: MockerFixture,
):
    """a scan failure must never leave the port announced as uploading

    The scan is patched to raise PermissionError so the test runs for root too.
    """
    port_key = "out_1"
    (outputs_path / port_key).mkdir()
    create_mock_nodeports(create_port(port_key))

    def _scan_denied(directory: Path) -> list[Path]:
        message = f"Permission denied: {directory}"
        raise PermissionError(message)

    mocker.patch.object(nodeports_module, "_list_port_directory", _scan_denied)

    with pytest.raises(PermissionError):
        await upload_file_port(
            outputs_path,
            port_key,
            commit_lock=commit_lock,
            io_log_redirect_cb=None,
            progress_bar=progress_bar,
            port_notifier=port_notifier,
        )

    _upload_started_mock(port_notifier).assert_not_awaited()
    cast(AsyncMock, port_notifier.send_output_port_upload_was_aborted).assert_not_awaited()
    cast(AsyncMock, port_notifier.send_output_port_upload_finished_with_error).assert_not_awaited()


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="root reads any directory")
async def test_unreadable_port_directory_raises_and_never_clears(
    outputs_path: Path,
    commit_lock: Lock,
    port_notifier: PortNotifier,
    progress_bar: ProgressBarData,
    create_port: Callable[..., Port],
    create_mock_nodeports: Callable[..., AsyncMock],
):
    port_key = "out_1"
    port_directory = outputs_path / port_key
    port_directory.mkdir()
    (port_directory / "a.txt").write_text("a")
    mock_ports = create_mock_nodeports(create_port(port_key))

    port_directory.chmod(0o000)
    try:
        with pytest.raises(PermissionError):
            await upload_file_port(
                outputs_path,
                port_key,
                commit_lock=commit_lock,
                io_log_redirect_cb=None,
                progress_bar=progress_bar,
                port_notifier=port_notifier,
            )
    finally:
        port_directory.chmod(0o755)

    mock_ports.set_one.assert_not_awaited()
    _upload_started_mock(port_notifier).assert_not_awaited()


async def test_the_port_directory_is_scanned_off_the_event_loop(
    outputs_path: Path,
    commit_lock: Lock,
    port_notifier: PortNotifier,
    progress_bar: ProgressBarData,
    create_port: Callable[..., Port],
    create_mock_nodeports: Callable[..., AsyncMock],
    mocker: MockerFixture,
):
    port_key = "out_1"
    port_directory = outputs_path / port_key
    port_directory.mkdir()
    (port_directory / "a.txt").write_text("a")
    create_mock_nodeports(create_port(port_key))

    ticks = 0

    async def _beat() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(_HEARTBEAT_INTERVAL_S)

    tick_windows: list[tuple[int, int]] = []

    def _blocking_list_port_directory(directory: Path) -> list[Path]:
        # simulate a scan slow enough to block the event loop
        ticks_at_start = ticks
        time.sleep(_BLOCKING_SCAN_S)
        tick_windows.append((ticks_at_start, ticks))
        return [directory / "a.txt"]

    mocker.patch.object(nodeports_module, "_list_port_directory", _blocking_list_port_directory)

    heartbeat_task: asyncio.Task[None] = asyncio.create_task(_beat())
    try:
        await upload_file_port(
            outputs_path,
            port_key,
            commit_lock=commit_lock,
            io_log_redirect_cb=None,
            progress_bar=progress_bar,
            port_notifier=port_notifier,
        )
    finally:
        heartbeat_task.cancel()
        await asyncio.gather(heartbeat_task, return_exceptions=True)

    # the heartbeat can tick during the sleep only when the scan runs off the loop
    assert len(tick_windows) == 1
    ticks_at_start, ticks_at_end = tick_windows[0]
    assert ticks_at_end > ticks_at_start


async def test_single_symlink_is_uploaded_directly(
    outputs_path: Path,
    commit_lock: Lock,
    port_notifier: PortNotifier,
    progress_bar: ProgressBarData,
    create_port: Callable[..., Port],
    create_mock_nodeports: Callable[..., AsyncMock],
):
    port_key = "out_1"
    port_directory = outputs_path / port_key
    port_directory.mkdir()
    symlink_target = outputs_path.parent / "outside.txt"
    symlink_target.write_text("target")
    port_symlink = port_directory / "link.txt"
    port_symlink.symlink_to(symlink_target)
    mock_ports = create_mock_nodeports(create_port(port_key))

    await upload_file_port(
        outputs_path,
        port_key,
        commit_lock=commit_lock,
        io_log_redirect_cb=None,
        progress_bar=progress_bar,
        port_notifier=port_notifier,
    )

    mock_ports.set_one.assert_awaited_once()
    args, kwargs = mock_ports.set_one.call_args
    assert args == (port_key, port_symlink)
    assert kwargs["set_kwargs"].file_base_path == Path(outputs_path.name)


async def test_the_logged_upload_size_is_the_size_of_the_uploaded_value(
    outputs_path: Path,
    commit_lock: Lock,
    port_notifier: PortNotifier,
    progress_bar: ProgressBarData,
    create_port: Callable[..., Port],
    create_mock_nodeports: Callable[..., AsyncMock],
    caplog: pytest.LogCaptureFixture,
):
    port_key = "out_1"
    port_directory = outputs_path / port_key
    port_directory.mkdir()
    content = b"x" * 1234
    (port_directory / "single.txt").write_bytes(content)
    create_mock_nodeports(create_port(port_key))

    with caplog.at_level(logging.INFO, logger=nodeports_module.__name__):
        await upload_file_port(
            outputs_path,
            port_key,
            commit_lock=commit_lock,
            io_log_redirect_cb=None,
            progress_bar=progress_bar,
            port_notifier=port_notifier,
        )

    assert _logged_upload_sizes(caplog) == [len(content)]


async def test_file_renamed_during_the_commit_still_logs_a_successful_upload(
    outputs_path: Path,
    commit_lock: Lock,
    port_notifier: PortNotifier,
    progress_bar: ProgressBarData,
    create_port: Callable[..., Port],
    create_mock_nodeports: Callable[..., AsyncMock],
    caplog: pytest.LogCaptureFixture,
):
    """a rename landing while the DB write is in flight must not fail the committed upload"""
    port_key = "out_1"
    port_directory = outputs_path / port_key
    port_directory.mkdir()
    port_file = port_directory / "single.txt"
    content = b"x" * 1234
    port_file.write_bytes(content)
    mock_ports = create_mock_nodeports(create_port(port_key))

    async def _rename_away(key: str, value: Any, **kwargs) -> None:
        port_file.rename(port_directory / "renamed.txt")

    mock_ports.set_one = AsyncMock(side_effect=_rename_away)

    with caplog.at_level(logging.INFO, logger=nodeports_module.__name__):
        await upload_file_port(
            outputs_path,
            port_key,
            commit_lock=commit_lock,
            io_log_redirect_cb=None,
            progress_bar=progress_bar,
            port_notifier=port_notifier,
        )

    assert _logged_upload_sizes(caplog) == [len(content)]


async def test_the_logged_upload_size_of_an_archive_is_the_uploaded_archive_size(
    outputs_path: Path,
    commit_lock: Lock,
    port_notifier: PortNotifier,
    progress_bar: ProgressBarData,
    create_port: Callable[..., Port],
    create_mock_nodeports: Callable[..., AsyncMock],
    caplog: pytest.LogCaptureFixture,
):
    port_key = "out_1"
    port_directory = outputs_path / port_key
    port_directory.mkdir()
    (port_directory / "a.txt").write_bytes(b"a" * 3000)
    (port_directory / "b.txt").write_bytes(b"b" * 4000)
    mock_ports = create_mock_nodeports(create_port(port_key))

    uploaded_sizes: list[int] = []

    async def _record(key: str, value: Any, **kwargs) -> None:
        uploaded_sizes.append(value.stat().st_size)

    mock_ports.set_one = AsyncMock(side_effect=_record)

    with caplog.at_level(logging.INFO, logger=nodeports_module.__name__):
        await upload_file_port(
            outputs_path,
            port_key,
            commit_lock=commit_lock,
            io_log_redirect_cb=None,
            progress_bar=progress_bar,
            port_notifier=port_notifier,
        )

    assert len(uploaded_sizes) == 1
    assert _logged_upload_sizes(caplog) == uploaded_sizes


async def test_directory_archive_is_committed_with_the_outputs_base_path(
    outputs_path: Path,
    commit_lock: Lock,
    port_notifier: PortNotifier,
    progress_bar: ProgressBarData,
    create_port: Callable[..., Port],
    create_mock_nodeports: Callable[..., AsyncMock],
):
    port_key = "out_1"
    port_directory = outputs_path / port_key
    port_directory.mkdir()
    (port_directory / "nested").mkdir()
    (port_directory / "nested" / "a.txt").write_text("a")
    mock_ports = create_mock_nodeports(create_port(port_key))

    await upload_file_port(
        outputs_path,
        port_key,
        commit_lock=commit_lock,
        io_log_redirect_cb=None,
        progress_bar=progress_bar,
        port_notifier=port_notifier,
    )

    mock_ports.set_one.assert_awaited_once()
    kwargs = mock_ports.set_one.call_args.kwargs
    # outputs_path is a direct child of outputs_path.parent, named "outputs"
    expected_file_base_path = Path("outputs")

    assert kwargs["set_kwargs"] == SetKWargs(file_base_path=expected_file_base_path)


async def test_missing_port_directory_raises_and_never_clears(
    outputs_path: Path,
    commit_lock: Lock,
    port_notifier: PortNotifier,
    progress_bar: ProgressBarData,
    create_port: Callable[..., Port],
    create_mock_nodeports: Callable[..., AsyncMock],
):
    port_key = "out_1"
    mock_ports = create_mock_nodeports(create_port(port_key))

    with pytest.raises(OutputPortDirectoryMissingError):
        await upload_file_port(
            outputs_path,
            port_key,
            commit_lock=commit_lock,
            io_log_redirect_cb=None,
            progress_bar=progress_bar,
            port_notifier=port_notifier,
        )

    mock_ports.set_one.assert_not_awaited()


@pytest.mark.parametrize(
    "create_ports",
    [
        pytest.param(lambda create: [create("out_1", _NON_FILE_PORT_TYPE)], id="string port"),
        pytest.param(lambda create: [create("other", _FILE_PORT_TYPE)], id="unbound port key"),
    ],
)
async def test_port_key_which_is_not_a_file_output_raises(
    create_ports: Callable[[Callable[..., Port]], list[Port]],
    outputs_path: Path,
    commit_lock: Lock,
    port_notifier: PortNotifier,
    progress_bar: ProgressBarData,
    create_port: Callable[..., Port],
    create_mock_nodeports: Callable[..., AsyncMock],
):
    mock_ports = create_mock_nodeports(*create_ports(create_port))

    with pytest.raises(NotAFileOutputPortError):
        await upload_file_port(
            outputs_path,
            "out_1",
            commit_lock=commit_lock,
            io_log_redirect_cb=None,
            progress_bar=progress_bar,
            port_notifier=port_notifier,
        )

    mock_ports.set_one.assert_not_awaited()


async def test_non_file_ports_only_set_values_present_in_the_key_value_file(
    outputs_path: Path,
    port_notifier: PortNotifier,
    progress_bar: ProgressBarData,
    create_port: Callable[..., Port],
    create_mock_nodeports: Callable[..., AsyncMock],
):
    (outputs_path / _KEY_VALUE_FILE_NAME).write_text(json.dumps({"num_1": 42}))
    mock_ports = create_mock_nodeports(
        create_port("num_1", _NON_FILE_PORT_TYPE),
        create_port("num_2", _NON_FILE_PORT_TYPE),
        create_port("file_1", _FILE_PORT_TYPE),
    )

    await upload_non_file_ports(
        outputs_path,
        ["num_1", "num_2", "file_1"],
        io_log_redirect_cb=None,
        progress_bar=progress_bar,
        port_notifier=port_notifier,
    )

    mock_ports.set_multiple.assert_awaited_once()
    args, kwargs = mock_ports.set_multiple.call_args
    ports_values = args[0]
    # a value missing from the key-value file never erases the port
    assert set(ports_values) == {"num_1"}
    assert ports_values["num_1"][0] == 42
    assert kwargs["outputs_callbacks"].port_notifier is port_notifier


async def test_non_file_ports_announce_only_ports_with_a_value(
    outputs_path: Path,
    port_notifier: PortNotifier,
    progress_bar: ProgressBarData,
    create_port: Callable[..., Port],
    create_mock_nodeports: Callable[..., AsyncMock],
):
    """keys absent from the key-value file or null in it are not announced"""
    (outputs_path / _KEY_VALUE_FILE_NAME).write_text(json.dumps({"num_1": 1, "num_2": None}))
    mock_ports = create_mock_nodeports(
        create_port("num_1", _NON_FILE_PORT_TYPE),
        create_port("num_2", _NON_FILE_PORT_TYPE),
        create_port("num_3", _NON_FILE_PORT_TYPE),
    )

    await upload_non_file_ports(
        outputs_path,
        [],
        io_log_redirect_cb=None,
        progress_bar=progress_bar,
        port_notifier=port_notifier,
    )

    announced = {call.args[0] for call in _upload_started_mock(port_notifier).await_args_list}
    assert announced == {"num_1"}
    mock_ports.set_multiple.assert_awaited_once()
    assert set(mock_ports.set_multiple.call_args.args[0]) == {"num_1"}


async def test_non_file_ports_with_empty_key_list_set_every_port_with_a_value(
    outputs_path: Path,
    port_notifier: PortNotifier,
    progress_bar: ProgressBarData,
    create_port: Callable[..., Port],
    create_mock_nodeports: Callable[..., AsyncMock],
):
    (outputs_path / _KEY_VALUE_FILE_NAME).write_text(json.dumps({"num_1": 1, "num_2": 2}))
    mock_ports = create_mock_nodeports(
        create_port("num_1", _NON_FILE_PORT_TYPE),
        create_port("num_2", _NON_FILE_PORT_TYPE),
        create_port("file_1", _FILE_PORT_TYPE),
    )

    await upload_non_file_ports(
        outputs_path,
        [],
        io_log_redirect_cb=None,
        progress_bar=progress_bar,
        port_notifier=port_notifier,
    )

    mock_ports.set_multiple.assert_awaited_once()
    ports_values = mock_ports.set_multiple.call_args.args[0]
    assert ports_values == {"num_1": (1, None), "num_2": (2, None)}


async def test_non_file_ports_malformed_key_value_file_raises(
    outputs_path: Path,
    port_notifier: PortNotifier,
    progress_bar: ProgressBarData,
    create_port: Callable[..., Port],
    create_mock_nodeports: Callable[..., AsyncMock],
):
    """a malformed key-value file raises before any port is announced"""
    (outputs_path / _KEY_VALUE_FILE_NAME).write_text("{not json}")
    mock_ports = create_mock_nodeports(create_port("num_1", _NON_FILE_PORT_TYPE))

    with pytest.raises(meteorjson.JSONDecodeError):
        await upload_non_file_ports(
            outputs_path,
            ["num_1"],
            io_log_redirect_cb=None,
            progress_bar=progress_bar,
            port_notifier=port_notifier,
        )

    mock_ports.set_multiple.assert_not_awaited()
    _upload_started_mock(port_notifier).assert_not_awaited()


async def test_non_file_ports_without_key_value_file_set_nothing(
    outputs_path: Path,
    port_notifier: PortNotifier,
    progress_bar: ProgressBarData,
    create_port: Callable[..., Port],
    create_mock_nodeports: Callable[..., AsyncMock],
):
    mock_ports = create_mock_nodeports(create_port("num_1", _NON_FILE_PORT_TYPE))

    await upload_non_file_ports(
        outputs_path,
        ["num_1"],
        io_log_redirect_cb=None,
        progress_bar=progress_bar,
        port_notifier=port_notifier,
    )

    mock_ports.set_multiple.assert_awaited_once()
    assert mock_ports.set_multiple.call_args.args[0] == {}
