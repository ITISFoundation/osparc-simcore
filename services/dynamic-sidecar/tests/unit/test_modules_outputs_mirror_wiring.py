# pylint: disable=protected-access
# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument

import asyncio
import threading
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Final
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from pytest_mock.plugin import MockerFixture
from pytest_simcore.helpers.monkeypatch_envs import EnvVarsDict, setenvs_from_dict
from simcore_service_dynamic_sidecar.modules.outputs._mirror_watcher import (
    OutputsMirrorWatcher,
)
from simcore_service_dynamic_sidecar.modules.outputs._outputs_mirror import OutputsMirror

_NO_MORE_UPLOADS_WINDOW_S: Final[float] = 0.5
_WATCHER_THREAD_NAME: Final[str] = "outputs-mirror-watcher"


@pytest.fixture
def outputs_mirror_env(monkeypatch: pytest.MonkeyPatch, mock_environment: EnvVarsDict) -> EnvVarsDict:
    return setenvs_from_dict(
        monkeypatch,
        {
            "DY_SIDECAR_OUTPUTS_MIRROR_QUIET_PERIOD": "0.1",
            "DY_SIDECAR_OUTPUTS_MIRROR_PERIODIC_CHECK_INTERVAL": "3600",
        },
    )


def _watcher_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == _WATCHER_THREAD_NAME]


def _upload_port_keys(fake_file_port_upload: AsyncMock) -> list[str]:
    return [c.args[1] for c in fake_file_port_upload.await_args_list]


async def test_the_app_starts_a_mirror_and_a_watcher_and_stops_both(
    outputs_mirror_env: EnvVarsDict,
    create_mirror_app: Callable[[], AbstractAsyncContextManager[FastAPI]],
):
    tasks_before = asyncio.all_tasks()

    async with create_mirror_app() as app:
        mirror: OutputsMirror = app.state.outputs_mirror
        assert isinstance(mirror, OutputsMirror)
        assert mirror.is_enabled is False
        assert _watcher_threads()

    assert not _watcher_threads()
    assert not asyncio.all_tasks() - tasks_before


async def test_an_enabled_mirror_uploads_a_change_made_while_the_app_was_down(
    outputs_mirror_env: EnvVarsDict,
    create_mirror_app: Callable[[], AbstractAsyncContextManager[FastAPI]],
    fake_file_port_upload: AsyncMock,
    create_wait_until: Callable[..., Awaitable[None]],
):
    async with create_mirror_app() as app:
        outputs_path: Path = app.state.mounted_volumes.disk_outputs_path
        port_directory = outputs_path / "out_1"
        port_directory.mkdir()

        mirror: OutputsMirror = app.state.outputs_mirror
        await mirror.configure_ports(["out_1"], [])
        await mirror.enable()

        (port_directory / "first.bin").write_bytes(b"1")
        await create_wait_until(lambda: fake_file_port_upload.await_count == 1)

    # the app is down: the change cannot be seen by any watcher
    (port_directory / "second.bin").write_bytes(b"2")

    async with create_mirror_app() as restarted_app:
        restarted_mirror: OutputsMirror = restarted_app.state.outputs_mirror
        assert restarted_mirror.is_enabled is True

        await create_wait_until(lambda: fake_file_port_upload.await_count == 2)

    assert _upload_port_keys(fake_file_port_upload) == ["out_1", "out_1"]


async def test_a_failing_watcher_start_shuts_the_started_mirror_down(
    outputs_mirror_env: EnvVarsDict,
    create_mirror_app: Callable[[], AbstractAsyncContextManager[FastAPI]],
    mocker: MockerFixture,
):
    mocker.patch.object(OutputsMirrorWatcher, "start", side_effect=RuntimeError("watcher start failed"))
    shutdown = mocker.spy(OutputsMirror, "shutdown")

    with pytest.raises(Exception, match="watcher start failed"):
        async with create_mirror_app():
            pytest.fail("the lifespan must not pass a failing watcher start")

    EXPECTED_SHUTDOWN_CALLS = 1
    assert shutdown.call_count == EXPECTED_SHUTDOWN_CALLS
    assert not _watcher_threads()


async def test_a_real_filesystem_event_reaches_the_mirror_and_uploads_once(
    outputs_mirror_env: EnvVarsDict,
    create_mirror_app: Callable[[], AbstractAsyncContextManager[FastAPI]],
    fake_file_port_upload: AsyncMock,
    create_wait_until: Callable[..., Awaitable[None]],
):
    async with create_mirror_app() as app:
        outputs_path: Path = app.state.mounted_volumes.disk_outputs_path
        port_directory = outputs_path / "out_1"
        port_directory.mkdir()

        mirror: OutputsMirror = app.state.outputs_mirror
        await mirror.configure_ports(["out_1"], [])
        await mirror.enable()
        fake_file_port_upload.reset_mock()

        (port_directory / "data.bin").write_bytes(b"1")
        await create_wait_until(lambda: fake_file_port_upload.await_count == 1)

        # a second settled change proves the first upload was the event, not a scan
        (port_directory / "data.bin").write_bytes(b"22")
        await create_wait_until(lambda: fake_file_port_upload.await_count == 2)
        assert _upload_port_keys(fake_file_port_upload) == ["out_1", "out_1"]

        # the port settles: the quiet period and one scan do not add uploads
        await asyncio.sleep(_NO_MORE_UPLOADS_WINDOW_S)
        assert fake_file_port_upload.await_count == 2
