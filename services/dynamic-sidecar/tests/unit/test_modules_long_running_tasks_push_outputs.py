# pylint: disable=protected-access
# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from typing import Final
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from pytest_mock.plugin import MockerFixture
from servicelib.long_running_tasks.models import TaskProgress
from simcore_service_dynamic_sidecar.modules import long_running_tasks
from simcore_service_dynamic_sidecar.modules.long_running_tasks import (
    push_user_services_output_ports,
)
from simcore_service_dynamic_sidecar.modules.outputs._mirror_models import (
    UploadPortsFailedError,
)
from simcore_service_dynamic_sidecar.modules.outputs._outputs_mirror import OutputsMirror

_NO_FILE_PORT_KEYS: Final[list[str]] = ["num_1", "num_2"]


@pytest.fixture
def fake_post_sidecar_log_message(mocker: MockerFixture) -> AsyncMock:
    return mocker.patch.object(long_running_tasks, "post_sidecar_log_message", autospec=True)


@pytest.fixture
def call_order() -> list[str]:
    return []


@pytest.fixture
def fake_non_file_ports_uploader(mocker: MockerFixture, call_order: list[str]) -> AsyncMock:
    async def _record_upload(port_keys: list[str]) -> None:
        call_order.append(f"non_file:{','.join(port_keys)}")

    uploader = AsyncMock(side_effect=_record_upload)
    factory = mocker.patch.object(long_running_tasks, "create_non_file_ports_uploader", autospec=True)
    factory.return_value = uploader
    return uploader


@pytest.fixture
async def configured_mirror(
    create_mirror_app: Callable[[], AbstractAsyncContextManager[FastAPI]],
    fake_file_port_upload: AsyncMock,
) -> AsyncIterator[tuple[FastAPI, OutputsMirror]]:
    async with create_mirror_app() as app:
        port_directory = app.state.mounted_volumes.disk_outputs_path / "file_1"
        port_directory.mkdir()
        (port_directory / "data.bin").write_bytes(b"content")

        mirror: OutputsMirror = app.state.outputs_mirror
        await mirror.configure_ports(["file_1"], _NO_FILE_PORT_KEYS)
        yield app, mirror


async def test_push_mirrors_the_ports_before_uploading_the_non_file_ports(
    configured_mirror: tuple[FastAPI, OutputsMirror],
    create_mirror_app: Callable[[], AbstractAsyncContextManager[FastAPI]],
    fake_non_file_ports_uploader: AsyncMock,
    fake_post_sidecar_log_message: AsyncMock,
    call_order: list[str],
):
    app, mirror = configured_mirror

    real_push = mirror.push

    async def _ordered_push() -> None:
        call_order.append("mirror.push")
        await real_push()

    mirror.push = _ordered_push  # type: ignore[method-assign]

    await push_user_services_output_ports(TaskProgress.create(), app=app, outputs_mirror=mirror)

    assert call_order == ["mirror.push", f"non_file:{','.join(_NO_FILE_PORT_KEYS)}"]
    fake_non_file_ports_uploader.assert_awaited_once_with(_NO_FILE_PORT_KEYS)


async def test_a_failing_mirror_push_fails_the_task_without_uploading_the_non_file_ports(
    configured_mirror: tuple[FastAPI, OutputsMirror],
    create_mirror_app: Callable[[], AbstractAsyncContextManager[FastAPI]],
    fake_non_file_ports_uploader: AsyncMock,
    fake_post_sidecar_log_message: AsyncMock,
):
    app, mirror = configured_mirror
    mirror.push = AsyncMock(side_effect=UploadPortsFailedError(failed_port_keys=["file_1"]))

    with pytest.raises(UploadPortsFailedError):
        await push_user_services_output_ports(TaskProgress.create(), app=app, outputs_mirror=mirror)

    fake_non_file_ports_uploader.assert_not_awaited()


async def test_a_mirror_without_non_file_ports_uploads_no_non_file_ports(
    create_mirror_app: Callable[[], AbstractAsyncContextManager[FastAPI]],
    fake_file_port_upload: AsyncMock,
    fake_non_file_ports_uploader: AsyncMock,
    fake_post_sidecar_log_message: AsyncMock,
    call_order: list[str],
    monkeypatch: pytest.MonkeyPatch,
):
    async with create_mirror_app() as app:
        mirror: OutputsMirror = app.state.outputs_mirror
        await mirror.configure_ports([], [])

        await push_user_services_output_ports(TaskProgress.create(), app=app, outputs_mirror=mirror)

    assert not call_order
    fake_non_file_ports_uploader.assert_not_awaited()


async def test_the_push_uploads_the_ports_of_the_persisted_configuration(
    configured_mirror: tuple[FastAPI, OutputsMirror],
    create_mirror_app: Callable[[], AbstractAsyncContextManager[FastAPI]],
    fake_file_port_upload: AsyncMock,
    fake_non_file_ports_uploader: AsyncMock,
    fake_post_sidecar_log_message: AsyncMock,
):
    app, mirror = configured_mirror

    await push_user_services_output_ports(TaskProgress.create(), app=app, outputs_mirror=mirror)

    # an unregistered non-empty port takes the final push as its upload, not a baseline
    assert [c.args[1] for c in fake_file_port_upload.await_args_list] == ["file_1"]
