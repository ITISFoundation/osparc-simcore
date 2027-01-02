# pylint:disable=unused-argument
# pylint:disable=redefined-outer-name
# pylint:disable=protected-access
import asyncio
from typing import Final
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from models_library.services_io import ServiceOutput
from pydantic import TypeAdapter
from pytest_mock import MockerFixture
from servicelib.rabbitmq import RabbitMQRPCClient, RPCServerError
from servicelib.rabbitmq.rpc_interfaces.dynamic_sidecar import container_extensions
from simcore_sdk.node_ports_v2.port_utils import is_file_type
from simcore_service_dynamic_sidecar.core.application import AppState
from simcore_service_dynamic_sidecar.core.settings import ApplicationSettings
from simcore_service_dynamic_sidecar.modules.inputs import InputsState
from simcore_service_dynamic_sidecar.modules.outputs import OutputsMirror

pytest_simcore_core_services_selection = [
    "rabbit",
]

_WAIT_FOR_MIRROR_SETTLEMENT_S: Final[float] = 1.0


def _assert_inputs_pulling(app: FastAPI, is_enabled: bool) -> None:
    inputs_state: InputsState = app.state.inputs_state
    assert inputs_state.inputs_pulling_enabled is is_enabled


def _assert_mirror_enabled_state(app: FastAPI, is_enabled: bool) -> None:
    outputs_mirror: OutputsMirror = app.state.outputs_mirror
    assert outputs_mirror.is_enabled is is_enabled


@pytest.fixture
def spy_outputs_mirror(mocker: MockerFixture) -> dict[str, AsyncMock]:
    return {
        "enable": mocker.spy(OutputsMirror, "enable"),
        "disable": mocker.spy(OutputsMirror, "disable"),
    }


@pytest.mark.parametrize("enabled", [True, False])
async def test_toggle_ports_io(
    app: FastAPI,
    rpc_client: RabbitMQRPCClient,
    enabled: bool,
    spy_outputs_mirror: dict[str, AsyncMock],
):
    settings: ApplicationSettings = app.state.settings

    result = await container_extensions.toggle_ports_io(
        rpc_client,
        node_id=settings.DY_SIDECAR_NODE_ID,
        enable_outputs=enabled,
        enable_inputs=enabled,
    )
    assert result is None

    _assert_inputs_pulling(app, enabled)
    _assert_mirror_enabled_state(app, enabled)
    EXPECTED_TOGGLE_CALLS = 1
    assert spy_outputs_mirror["enable" if enabled else "disable"].call_count == EXPECTED_TOGGLE_CALLS


async def test_toggle_ports_io_reports_the_ports_that_blocked_the_mirror_enable(
    app: FastAPI,
    rpc_client: RabbitMQRPCClient,
):
    app_state = AppState(app)
    outputs_mirror: OutputsMirror = app.state.outputs_mirror

    # a configured port whose directory does not exist blocks the enable
    missing_port_key = f"missing_port_{uuid4()}"
    await outputs_mirror.configure_ports([missing_port_key], [])

    with pytest.raises(RPCServerError) as exec_info:
        await container_extensions.toggle_ports_io(
            rpc_client,
            node_id=app_state.settings.DY_SIDECAR_NODE_ID,
            enable_outputs=True,
            enable_inputs=True,
        )

    error_message = f"{exec_info.value}"
    assert "OutputsMirrorEnableError" in error_message
    assert missing_port_key in error_message
    assert outputs_mirror.is_enabled is False
    # the inputs side of the same call is applied even though the enable failed
    _assert_inputs_pulling(app, is_enabled=True)


@pytest.fixture
def mock_outputs_labels() -> dict[str, ServiceOutput]:
    return {
        "output_port_1": TypeAdapter(ServiceOutput).validate_python(ServiceOutput.model_json_schema()["examples"][3]),
        "output_port_2": TypeAdapter(ServiceOutput).validate_python(ServiceOutput.model_json_schema()["examples"][3]),
    }


async def test_toggle_ports_io_enabling_twice_keeps_the_registered_signatures(
    app: FastAPI,
    rpc_client: RabbitMQRPCClient,
    mock_outputs_labels: dict[str, ServiceOutput],
    fake_file_port_upload: AsyncMock,
):
    app_state = AppState(app)

    await container_extensions.create_output_dirs(
        rpc_client,
        node_id=app_state.settings.DY_SIDECAR_NODE_ID,
        outputs_labels=mock_outputs_labels,
    )
    await container_extensions.toggle_ports_io(
        rpc_client,
        node_id=app_state.settings.DY_SIDECAR_NODE_ID,
        enable_outputs=True,
        enable_inputs=True,
    )
    await asyncio.sleep(_WAIT_FOR_MIRROR_SETTLEMENT_S)

    signatures_after_first_enable = dict(app.state.shared_store.outputs_mirror_state.signatures)
    assert set(signatures_after_first_enable) == set(mock_outputs_labels)

    await container_extensions.toggle_ports_io(
        rpc_client,
        node_id=app_state.settings.DY_SIDECAR_NODE_ID,
        enable_outputs=True,
        enable_inputs=True,
    )
    await asyncio.sleep(_WAIT_FOR_MIRROR_SETTLEMENT_S)

    assert dict(app.state.shared_store.outputs_mirror_state.signatures) == signatures_after_first_enable


async def test_container_create_outputs_dirs(
    app: FastAPI,
    rpc_client: RabbitMQRPCClient,
    mock_outputs_labels: dict[str, ServiceOutput],
    fake_file_port_upload: AsyncMock,
):
    app_state = AppState(app)
    outputs_mirror: OutputsMirror = app.state.outputs_mirror

    # by default the mirror is disabled
    assert outputs_mirror.is_enabled is False

    result = await container_extensions.create_output_dirs(
        rpc_client,
        node_id=app_state.settings.DY_SIDECAR_NODE_ID,
        outputs_labels=mock_outputs_labels,
    )
    assert result is None

    for dir_name in mock_outputs_labels:
        assert (app_state.mounted_volumes.disk_outputs_path / dir_name).is_dir()

    persisted = app.state.shared_store.outputs_mirror_state
    assert set(persisted.file_port_keys) == set(mock_outputs_labels)
    assert persisted.non_file_port_keys == []

    # creating the port directories must not upload anything
    await asyncio.sleep(_WAIT_FOR_MIRROR_SETTLEMENT_S)
    assert fake_file_port_upload.await_count == 0


async def test_container_create_outputs_dirs_splits_file_and_non_file_ports_over_rpc(
    app: FastAPI,
    rpc_client: RabbitMQRPCClient,
    mock_mixed_outputs_labels: dict[str, ServiceOutput],
):
    app_state = AppState(app)
    file_port_keys = [key for key, label in mock_mixed_outputs_labels.items() if is_file_type(label.property_type)]
    non_file_port_keys = [
        key for key, label in mock_mixed_outputs_labels.items() if not is_file_type(label.property_type)
    ]
    assert file_port_keys
    assert non_file_port_keys

    for attempt in range(2):
        result = await container_extensions.create_output_dirs(
            rpc_client,
            node_id=app_state.settings.DY_SIDECAR_NODE_ID,
            outputs_labels=mock_mixed_outputs_labels,
        )
        assert result is None, f"on call {attempt}"

        persisted = app.state.shared_store.outputs_mirror_state
        assert persisted.file_port_keys == file_port_keys, f"on call {attempt}"
        assert persisted.non_file_port_keys == non_file_port_keys, f"on call {attempt}"

    for port_key in file_port_keys:
        assert (app_state.mounted_volumes.disk_outputs_path / port_key).is_dir()
    for port_key in non_file_port_keys:
        assert not (app_state.mounted_volumes.disk_outputs_path / port_key).exists()
