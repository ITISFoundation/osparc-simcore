# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument

from asyncio import Lock
from pathlib import Path
from typing import Any
from unittest import mock
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from models_library.rabbitmq_messages import ProgressType
from pytest_mock.plugin import MockerFixture
from pytest_simcore.helpers.monkeypatch_envs import EnvVarsDict
from servicelib.progress_bar import ProgressBarData
from simcore_service_dynamic_sidecar.core.settings import ApplicationSettings
from simcore_service_dynamic_sidecar.modules.mounted_fs import MountedVolumes
from simcore_service_dynamic_sidecar.modules.outputs import _uploader
from simcore_service_dynamic_sidecar.modules.outputs._uploader import (
    create_file_port_uploader,
    create_non_file_ports_uploader,
)


@pytest.fixture
def outputs_path(tmp_path: Path) -> Path:
    return tmp_path / "outputs"


@pytest.fixture
def app(mock_environment: EnvVarsDict, outputs_path: Path) -> FastAPI:
    app_ = FastAPI()
    app_.state.settings = ApplicationSettings.create_from_envs()
    mounted_volumes = mock.create_autospec(MountedVolumes, instance=True)
    mounted_volumes.disk_outputs_path = outputs_path
    app_.state.mounted_volumes = mounted_volumes
    return app_


@pytest.fixture
def mock_post_progress_message(mocker: MockerFixture) -> AsyncMock:
    return mocker.patch.object(_uploader, "post_progress_message", autospec=True)


@pytest.fixture
def mock_upload_file_port(mocker: MockerFixture) -> AsyncMock:
    async def _consume_progress(*args: Any, **kwargs: Any) -> None:
        await kwargs["progress_bar"].update()

    return mocker.patch.object(
        _uploader,
        "upload_file_port",
        autospec=True,
        side_effect=_consume_progress,
    )


async def test_uploader_calls_upload_file_port_with_the_wired_collaborators(
    app: FastAPI,
    outputs_path: Path,
    mock_upload_file_port: AsyncMock,
    mock_post_progress_message: AsyncMock,
):
    commit_lock = Lock()

    await create_file_port_uploader(app, commit_lock)("out_1")

    mock_upload_file_port.assert_awaited_once()
    assert mock_upload_file_port.await_args is not None
    args, kwargs = mock_upload_file_port.await_args
    assert args == (outputs_path, "out_1")
    assert kwargs["commit_lock"] is commit_lock
    assert kwargs["io_log_redirect_cb"] is not None
    assert kwargs["progress_bar"] is not None
    port_notifier = kwargs["port_notifier"]
    assert port_notifier.app is app
    settings: ApplicationSettings = app.state.settings
    assert port_notifier.user_id == settings.DY_SIDECAR_USER_ID
    assert port_notifier.project_id == settings.DY_SIDECAR_PROJECT_ID
    assert port_notifier.node_id == settings.DY_SIDECAR_NODE_ID

    progress_types = {call_args.args[1] for call_args in mock_post_progress_message.await_args_list}
    assert progress_types == {ProgressType.SERVICE_OUTPUTS_PUSHING}


async def test_uploader_propagates_upload_errors(
    app: FastAPI,
    mock_upload_file_port: AsyncMock,
    mock_post_progress_message: AsyncMock,
):
    mock_upload_file_port.side_effect = RuntimeError("upload failed")

    with pytest.raises(RuntimeError, match="upload failed"):
        await create_file_port_uploader(app, Lock())("out_1")


async def test_uploader_without_rabbit_settings_passes_no_log_redirect(
    app: FastAPI,
    mock_upload_file_port: AsyncMock,
    mock_post_progress_message: AsyncMock,
):
    settings_with_rabbit: ApplicationSettings = app.state.settings
    app.state.settings = settings_with_rabbit.model_copy(update={"RABBIT_SETTINGS": None})

    await create_file_port_uploader(app, Lock())("out_1")

    mock_upload_file_port.assert_awaited_once()
    assert mock_upload_file_port.await_args is not None
    assert mock_upload_file_port.await_args.kwargs["io_log_redirect_cb"] is None


async def test_uploader_passes_a_fresh_progress_bar_to_every_call(
    app: FastAPI,
    mock_upload_file_port: AsyncMock,
):
    progress_bars: list[ProgressBarData] = []

    async def _record(*args: Any, **kwargs: Any) -> None:
        progress_bars.append(kwargs["progress_bar"])

    mock_upload_file_port.side_effect = _record

    uploader = create_file_port_uploader(app, Lock())
    await uploader("out_1")
    await uploader("out_1")

    assert len(progress_bars) == 2
    assert all(isinstance(bar, ProgressBarData) for bar in progress_bars)
    assert progress_bars[0] is not progress_bars[1]


@pytest.fixture
def mock_upload_non_file_ports(mocker: MockerFixture) -> AsyncMock:
    async def _consume_progress(*args: Any, **kwargs: Any) -> None:
        await kwargs["progress_bar"].update()

    return mocker.patch.object(
        _uploader,
        "upload_non_file_ports",
        autospec=True,
        side_effect=_consume_progress,
    )


async def test_non_file_uploader_calls_upload_non_file_ports_with_the_wired_collaborators(
    app: FastAPI,
    outputs_path: Path,
    mock_upload_non_file_ports: AsyncMock,
    mock_post_progress_message: AsyncMock,
):
    await create_non_file_ports_uploader(app)(["num_1", "num_2"])

    mock_upload_non_file_ports.assert_awaited_once()
    assert mock_upload_non_file_ports.await_args is not None
    args, kwargs = mock_upload_non_file_ports.await_args
    assert args == (outputs_path, ["num_1", "num_2"])
    assert kwargs["io_log_redirect_cb"] is not None
    assert kwargs["progress_bar"] is not None
    port_notifier = kwargs["port_notifier"]
    assert port_notifier.app is app
    settings: ApplicationSettings = app.state.settings
    assert port_notifier.user_id == settings.DY_SIDECAR_USER_ID
    assert port_notifier.project_id == settings.DY_SIDECAR_PROJECT_ID
    assert port_notifier.node_id == settings.DY_SIDECAR_NODE_ID

    progress_types = {call_args.args[1] for call_args in mock_post_progress_message.await_args_list}
    assert progress_types == {ProgressType.SERVICE_OUTPUTS_PUSHING}


async def test_non_file_uploader_propagates_upload_errors(
    app: FastAPI,
    mock_upload_non_file_ports: AsyncMock,
    mock_post_progress_message: AsyncMock,
):
    mock_upload_non_file_ports.side_effect = RuntimeError("upload failed")

    with pytest.raises(RuntimeError, match="upload failed"):
        await create_non_file_ports_uploader(app)(["num_1"])


async def test_non_file_uploader_without_rabbit_settings_passes_no_log_redirect(
    app: FastAPI,
    mock_upload_non_file_ports: AsyncMock,
    mock_post_progress_message: AsyncMock,
):
    settings_with_rabbit: ApplicationSettings = app.state.settings
    app.state.settings = settings_with_rabbit.model_copy(update={"RABBIT_SETTINGS": None})

    await create_non_file_ports_uploader(app)(["num_1"])

    mock_upload_non_file_ports.assert_awaited_once()
    assert mock_upload_non_file_ports.await_args is not None
    assert mock_upload_non_file_ports.await_args.kwargs["io_log_redirect_cb"] is None
