# pylint: disable=protected-access
# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable

import asyncio
import json
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable
from inspect import signature
from pathlib import Path
from typing import Any, Final
from unittest.mock import AsyncMock
from uuid import uuid4

import aiodocker
import aiofiles
import pytest
import yaml
from aiodocker.volumes import DockerVolume
from aiofiles.os import mkdir
from async_asgi_testclient import TestClient
from common_library.serialization import model_dump_with_secrets
from faker import Faker
from fastapi import FastAPI, status
from models_library.api_schemas_dynamic_sidecar.containers import ActivityInfo
from models_library.services_creation import CreateServiceMetricsAdditionalParams
from models_library.services_io import ServiceOutput
from pydantic import TypeAdapter
from pytest_mock.plugin import MockerFixture
from pytest_simcore.helpers.monkeypatch_envs import EnvVarsDict, setenvs_from_dict
from servicelib.docker_constants import SUFFIX_EGRESS_PROXY_NAME
from servicelib.long_running_tasks.models import TaskId
from settings_library.rabbit import RabbitSettings
from simcore_sdk.node_ports_v2.port_utils import is_file_type
from simcore_service_dynamic_sidecar._meta import API_VTAG
from simcore_service_dynamic_sidecar.core.application import AppState
from simcore_service_dynamic_sidecar.core.docker_compose_utils import (
    docker_compose_create,
)
from simcore_service_dynamic_sidecar.core.settings import ApplicationSettings
from simcore_service_dynamic_sidecar.core.utils import async_command
from simcore_service_dynamic_sidecar.core.validation import parse_compose_spec
from simcore_service_dynamic_sidecar.models.shared_store import SharedStore
from simcore_service_dynamic_sidecar.modules.inputs import InputsState
from simcore_service_dynamic_sidecar.modules.outputs import OutputsMirror
from tenacity import AsyncRetrying, stop_after_delay, wait_fixed

pytest_simcore_core_services_selection = [
    "rabbit",
]

_FAST_POLLING_INTERVAL: Final[float] = 0.1
_NO_UPLOAD_OBSERVATION_WINDOW_S: Final[float] = 1.0


# UTILS


def _create_network_aliases(network_name: str) -> list[str]:
    return [f"alias_{i}_{network_name}" for i in range(10)]


async def _assert_enable_output_ports(test_client: TestClient) -> None:
    response = await test_client.patch(
        f"/{API_VTAG}/containers/ports/io",
        json={"enable_outputs": True, "enable_inputs": False},
    )
    assert response.status_code == status.HTTP_204_NO_CONTENT, response.text
    assert response.text == ""


async def _assert_disable_output_ports(test_client: TestClient) -> None:
    response = await test_client.patch(
        f"/{API_VTAG}/containers/ports/io",
        json={"enable_outputs": False, "enable_inputs": False},
    )
    assert response.status_code == status.HTTP_204_NO_CONTENT, response.text
    assert response.text == ""


async def _start_containers(
    test_client: TestClient,
    compose_spec: str,
    mock_metrics_params: CreateServiceMetricsAdditionalParams,
) -> list[str]:
    # start containers
    response = await test_client.post(
        f"/{API_VTAG}/containers/compose-spec",
        json={"docker_compose_yaml": compose_spec},
    )
    assert response.status_code == status.HTTP_202_ACCEPTED, response.text
    assert response.json() is None

    response = await test_client.post(
        f"/{API_VTAG}/containers",
        json={"metrics_params": mock_metrics_params.model_dump()},
    )
    assert response.status_code == status.HTTP_202_ACCEPTED, response.text
    task_id: TaskId = response.json()

    async for attempt in AsyncRetrying(
        wait=wait_fixed(_FAST_POLLING_INTERVAL),
        stop=stop_after_delay(100 * _FAST_POLLING_INTERVAL),
        reraise=True,
    ):
        with attempt:
            response = await test_client.get(f"/task/{task_id}")
            assert response.status_code == status.HTTP_200_OK
            task_status = response.json()
            if not task_status["done"]:
                msg = f"Waiting for task to complete, got: {task_status}"
                raise RuntimeError(msg)

    response = await test_client.get(f"/task/{task_id}/result")
    assert response.status_code == status.HTTP_200_OK
    result_response = response.json()
    response_containers = result_response

    shared_store: SharedStore = test_client.application.state.shared_store
    container_names = shared_store.container_names
    assert response_containers == container_names

    return container_names


async def _docker_ps_a_container_names() -> list[str]:
    command = 'docker ps -a --format "{{.Names}}"'
    success, stdout, *_ = await async_command(command=command, timeout=None)

    assert success is True, stdout
    return stdout.split("\n")


async def _assert_compose_spec_pulled(compose_spec: str, settings: ApplicationSettings):
    """ensures all containers inside compose_spec are pulled"""

    result = await docker_compose_create(compose_spec, settings)

    assert result.success is True, result.message

    dict_compose_spec = json.loads(compose_spec)
    expected_services_count = len(dict_compose_spec["services"])

    docker_ps_names = await _docker_ps_a_container_names()
    started_containers = [x for x in docker_ps_names if x.startswith(settings.DYNAMIC_SIDECAR_COMPOSE_NAMESPACE)]
    assert len(started_containers) == expected_services_count


@pytest.fixture
def mock_environment(
    monkeypatch: pytest.MonkeyPatch,
    rabbit_service: RabbitSettings,
    mock_environment: EnvVarsDict,
) -> EnvVarsDict:
    return setenvs_from_dict(
        monkeypatch,
        {
            **mock_environment,
            "RABBIT_SETTINGS": json.dumps(model_dump_with_secrets(rabbit_service, show_secrets=True)),
            # tiny mirror timings so events settle within the test's patience
            "DY_SIDECAR_OUTPUTS_MIRROR_QUIET_PERIOD": "0.1",
            "DY_SIDECAR_OUTPUTS_MIRROR_PERIODIC_CHECK_INTERVAL": "3600",
        },
    )


@pytest.fixture
def app(app: FastAPI) -> FastAPI:
    app.state.shared_store = SharedStore()  # emulate on_startup event
    return app


@pytest.fixture
async def test_client(
    ensure_shared_store_dir: Path,
    ensure_external_volumes: tuple[DockerVolume],
    test_client: TestClient,
    cleanup_containers: AsyncIterator[None],
    ensure_run_in_sequence_context_is_empty: None,
) -> TestClient:
    """creates external volumes and provides a client to dy-sidecar service"""
    return test_client


@pytest.fixture
def dynamic_sidecar_network_name() -> str:
    return "entrypoint_container_network"


@pytest.fixture
def compose_spec(dynamic_sidecar_network_name: str) -> str:
    return json.dumps(
        {
            "version": "3",
            "services": {
                "first-box": {
                    "image": "busybox:latest",
                    "networks": {
                        dynamic_sidecar_network_name: None,
                    },
                    "labels": {"io.osparc.test-label": "mark-entrypoint"},
                },
                "second-box": {"image": "busybox:latest"},
                "egress": {
                    "image": "busybox:latest",
                    "networks": {
                        dynamic_sidecar_network_name: None,
                    },
                },
            },
            "networks": {dynamic_sidecar_network_name: None},
        }
    )


@pytest.fixture
def compose_spec_single_service() -> str:
    return json.dumps(
        {
            "version": "3",
            "services": {
                "solo-box": {
                    "image": "busybox:latest",
                    "labels": {"io.osparc.test-label": "mark-entrypoint"},
                },
            },
        }
    )


@pytest.fixture(params=["compose_spec", "compose_spec_single_service"])
def selected_spec(request, compose_spec: str, compose_spec_single_service: str) -> str:
    # check that fixture_name is present in this function's parameters
    fixture_name = request.param
    sig = signature(selected_spec)
    assert fixture_name in sig.parameters, (
        f"Provided fixture name {fixture_name} was not found as a parameter in the signature {sig}"
    )

    # returns the parameter by name from the ones declared in the signature
    result: str = locals()[fixture_name]
    return result


@pytest.fixture
async def started_containers(
    test_client: TestClient,
    compose_spec: str,
    mock_metrics_params: CreateServiceMetricsAdditionalParams,
) -> list[str]:
    settings: ApplicationSettings = test_client.application.state.settings
    await _assert_compose_spec_pulled(compose_spec, settings)

    return await _start_containers(test_client, compose_spec, mock_metrics_params)


@pytest.fixture
def not_started_containers() -> list[str]:
    return [f"missing-container-{i}" for i in range(5)]


@pytest.fixture
def mock_outputs_labels() -> dict[str, ServiceOutput]:
    return {
        "output_port_1": TypeAdapter(ServiceOutput).validate_python(ServiceOutput.model_json_schema()["examples"][3]),
        "output_port_2": TypeAdapter(ServiceOutput).validate_python(ServiceOutput.model_json_schema()["examples"][3]),
    }


@pytest.fixture
async def attachable_networks_and_ids(faker: Faker) -> AsyncIterable[dict[str, str]]:
    # generate some network names
    unique_id = faker.uuid4()
    network_names = {f"test_network_{i}_{unique_id}": "" for i in range(10)}

    # create networks
    async with aiodocker.Docker() as client:
        for network_name in network_names:
            network_config = {
                "Name": network_name,
                "Driver": "overlay",
                "Attachable": True,
                "Internal": True,
            }
            network = await client.networks.create(network_config)
            network_names[network_name] = network.id

    yield network_names

    # remove networks
    async with aiodocker.Docker() as client:
        for network_id in network_names.values():
            network = await client.networks.get(network_id)
            assert await network.delete() is True


@pytest.fixture
def mock_aiodocker_containers_get(mocker: MockerFixture, faker: Faker) -> int:
    """raises a DockerError with a random HTTP status which is also returned"""
    mock_status_code = faker.random_int(1, 999)

    async def mock_get(*args: str, **kwargs: Any) -> None:
        raise aiodocker.exceptions.DockerError(status=mock_status_code, message="aiodocker_mocked_error")

    mocker.patch("aiodocker.containers.DockerContainers.get", side_effect=mock_get)

    return mock_status_code


# TESTS


def test_ensure_api_vtag_is_v1():
    assert API_VTAG == "v1"


async def test_start_same_space_twice(compose_spec: str, test_client: TestClient):
    settings = test_client.application.state.settings

    settings_1 = settings.model_copy(update={"DYNAMIC_SIDECAR_COMPOSE_NAMESPACE": "test_name_space_1"}, deep=True)
    await _assert_compose_spec_pulled(compose_spec, settings_1)

    settings_2 = settings.model_copy(update={"DYNAMIC_SIDECAR_COMPOSE_NAMESPACE": "test_name_space_2"}, deep=True)
    await _assert_compose_spec_pulled(compose_spec, settings_2)


async def test_containers_get(
    test_client: TestClient,
    started_containers: list[str],
    ensure_external_volumes: None,
):
    response = await test_client.get(f"/{API_VTAG}/containers")
    assert response.status_code == status.HTTP_200_OK, response.text

    decoded_response = response.json()
    assert set(decoded_response) == set(started_containers)
    for entry in decoded_response.values():
        assert "Status" not in entry
        assert "Error" not in entry


async def test_containers_get_status(
    test_client: TestClient,
    started_containers: list[str],
    ensure_external_volumes: None,
):
    response = await test_client.get(f"/{API_VTAG}/containers", query_string={"only_status": True})
    assert response.status_code == status.HTTP_200_OK, response.text

    decoded_response = response.json()
    assert set(decoded_response) == set(started_containers)

    def assert_keys_exist(result: dict[str, Any]) -> bool:
        for entry in result.values():
            assert "Status" in entry
            assert "Error" in entry
        return True

    assert assert_keys_exist(decoded_response) is True


async def test_containers_docker_status_docker_error(
    test_client: TestClient,
    started_containers: list[str],
    mock_aiodocker_containers_get: int,
):
    response = await test_client.get(f"/{API_VTAG}/containers")
    assert response.status_code == mock_aiodocker_containers_get, response.text


async def test_container_missing_container(test_client: TestClient, not_started_containers: list[str]):
    def _expected_error_string(container: str) -> dict[str, str]:
        return {"detail": f"No container='{container}' was found in started_containers='[]'"}

    for container in not_started_containers:
        # inspect container
        response = await test_client.get(f"/{API_VTAG}/containers/{container}")
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.text
        assert response.json() == _expected_error_string(container)


async def test_container_docker_error(
    test_client: TestClient,
    started_containers: list[str],
    mock_aiodocker_containers_get: int,
):
    def _expected_error_string(status_code: int) -> dict[str, Any]:
        return {
            "errors": [f"An unexpected Docker error occurred status_code={status_code}, message=aiodocker_mocked_error"]
        }

    for container in started_containers:
        # inspect container
        response = await test_client.get(f"/{API_VTAG}/containers/{container}")
        assert response.status_code == mock_aiodocker_containers_get, response.text
        assert response.json() == _expected_error_string(mock_aiodocker_containers_get)


async def _write_port_data(outputs_path: Path, port_key: str, payload: bytes) -> None:
    async with aiofiles.open(outputs_path / port_key / "data.bin", "wb") as file:
        await file.write(payload)


async def test_port_events_upload_only_while_the_mirror_is_enabled(
    test_client: TestClient,
    fake_file_port_upload: AsyncMock,
    create_wait_until: Callable[..., Awaitable[None]],
):
    assert isinstance(test_client.application, FastAPI)
    outputs_path: Path = AppState(test_client.application).mounted_volumes.disk_outputs_path
    outputs_mirror: OutputsMirror = test_client.application.state.outputs_mirror

    port_key = f"{uuid4()}"
    await outputs_mirror.configure_ports([port_key], [])
    await mkdir(outputs_path / port_key)

    async def _wait_for_upload_count(expected: int) -> None:
        await create_wait_until(lambda: fake_file_port_upload.await_count == expected)

    async def _assert_no_further_uploads(expected: int) -> None:
        # bounded window: an upload for these writes lands within this module's tiny quiet period
        await asyncio.sleep(_NO_UPLOAD_OBSERVATION_WINDOW_S)
        assert fake_file_port_upload.await_count == expected

    # by default the mirror is disabled: changes never upload
    assert outputs_mirror.is_enabled is False
    await _write_port_data(outputs_path, port_key, b"disabled-1")
    await _assert_no_further_uploads(0)

    await _assert_disable_output_ports(test_client)
    await _write_port_data(outputs_path, port_key, b"disabled-2")
    await _assert_no_further_uploads(0)

    # after enabling, a settled change uploads; the enable baseline itself does not
    await _assert_enable_output_ports(test_client)
    assert outputs_mirror.is_enabled is True
    await _write_port_data(outputs_path, port_key, b"enabled-1")
    await _wait_for_upload_count(1)
    await _write_port_data(outputs_path, port_key, b"enabled-2")
    await _wait_for_upload_count(2)

    # disabling again, changes no longer upload
    await _assert_disable_output_ports(test_client)
    assert outputs_mirror.is_enabled is False
    await _write_port_data(outputs_path, port_key, b"disabled-3")
    await _assert_no_further_uploads(2)


async def test_toggling_ports_io_reports_the_ports_that_blocked_the_mirror_enable(
    test_client: TestClient,
):
    assert isinstance(test_client.application, FastAPI)
    outputs_mirror: OutputsMirror = test_client.application.state.outputs_mirror

    # a configured port whose directory does not exist blocks the enable
    missing_port_key = f"missing_port_{uuid4()}"
    await outputs_mirror.configure_ports([missing_port_key], [])

    response = await test_client.patch(
        f"/{API_VTAG}/containers/ports/io",
        json={"enable_outputs": True, "enable_inputs": True},
    )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR, response.text
    assert missing_port_key in response.text
    assert outputs_mirror.is_enabled is False
    # the inputs side of the same call is applied even though the enable failed
    inputs_state: InputsState = test_client.application.state.inputs_state
    assert inputs_state.inputs_pulling_enabled is True


async def test_container_create_outputs_dirs(
    test_client: TestClient,
    mock_outputs_labels: dict[str, ServiceOutput],
    fake_file_port_upload: AsyncMock,
):
    assert isinstance(test_client.application, FastAPI)
    mounted_volumes = AppState(test_client.application).mounted_volumes
    outputs_mirror: OutputsMirror = test_client.application.state.outputs_mirror

    # by default the mirror is disabled
    assert outputs_mirror.is_enabled is False

    json_outputs_labels = {k: v.model_dump(by_alias=True) for k, v in mock_outputs_labels.items()}
    response = await test_client.post(
        f"/{API_VTAG}/containers/ports/outputs/dirs",
        json={"outputs_labels": json_outputs_labels},
    )
    assert response.status_code == status.HTTP_204_NO_CONTENT, response.text
    assert response.text == ""

    for dir_name in mock_outputs_labels:
        assert (mounted_volumes.disk_outputs_path / dir_name).is_dir()

    persisted = test_client.application.state.shared_store.outputs_mirror_state
    assert set(persisted.file_port_keys) == set(mock_outputs_labels)
    assert persisted.non_file_port_keys == []

    # creating the port directories must not upload anything
    await asyncio.sleep(_NO_UPLOAD_OBSERVATION_WINDOW_S)
    assert fake_file_port_upload.await_count == 0


async def test_container_create_outputs_dirs_splits_file_and_non_file_ports_over_rest(
    test_client: TestClient,
    mock_mixed_outputs_labels: dict[str, ServiceOutput],
    fake_file_port_upload: AsyncMock,
):
    assert isinstance(test_client.application, FastAPI)
    mounted_volumes = AppState(test_client.application).mounted_volumes
    file_port_keys = [key for key, label in mock_mixed_outputs_labels.items() if is_file_type(label.property_type)]
    non_file_port_keys = [
        key for key, label in mock_mixed_outputs_labels.items() if not is_file_type(label.property_type)
    ]
    assert file_port_keys
    assert non_file_port_keys

    json_outputs_labels = {k: v.model_dump(by_alias=True) for k, v in mock_mixed_outputs_labels.items()}
    for attempt in range(2):
        response = await test_client.post(
            f"/{API_VTAG}/containers/ports/outputs/dirs",
            json={"outputs_labels": json_outputs_labels},
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT, response.text

        persisted = test_client.application.state.shared_store.outputs_mirror_state
        assert persisted.file_port_keys == file_port_keys, f"on call {attempt}"
        assert persisted.non_file_port_keys == non_file_port_keys, f"on call {attempt}"

    for port_key in file_port_keys:
        assert (mounted_volumes.disk_outputs_path / port_key).is_dir()
    for port_key in non_file_port_keys:
        assert not (mounted_volumes.disk_outputs_path / port_key).exists()

    await asyncio.sleep(_NO_UPLOAD_OBSERVATION_WINDOW_S)
    assert fake_file_port_upload.await_count == 0


def _get_entrypoint_container_name(test_client: TestClient) -> str:
    parsed_spec = parse_compose_spec(test_client.application.state.shared_store.compose_spec)
    container_name = None
    for service_name, service_details in parsed_spec["services"].items():
        if service_details.get("labels", None) is not None:
            container_name = service_name
            break
    assert container_name is not None
    return container_name


@pytest.mark.parametrize("include_exclude_filter_option", [True, False])
async def test_containers_entrypoint_name_ok(
    test_client: TestClient,
    dynamic_sidecar_network_name: str,
    started_containers: list[str],
    include_exclude_filter_option: bool,
):
    filters_dict = {"network": dynamic_sidecar_network_name}
    if include_exclude_filter_option:
        filters_dict["exclude"] = SUFFIX_EGRESS_PROXY_NAME
    filters = json.dumps(filters_dict)

    response = await test_client.get(f"/{API_VTAG}/containers/name?filters={filters}")
    assert response.status_code == status.HTTP_200_OK, response.text
    container_name = response.json()
    assert container_name == _get_entrypoint_container_name(test_client)
    assert SUFFIX_EGRESS_PROXY_NAME not in container_name


@pytest.mark.parametrize("include_exclude_filter_option", [True, False])
async def test_containers_entrypoint_name_containers_not_started(
    test_client: TestClient,
    dynamic_sidecar_network_name: str,
    started_containers: list[str],
    include_exclude_filter_option: bool,
):
    entrypoint_container = _get_entrypoint_container_name(test_client)

    # remove the container from the spec
    parsed_spec = parse_compose_spec(test_client.application.state.shared_store.compose_spec)
    del parsed_spec["services"][entrypoint_container]
    test_client.application.state.shared_store.compose_spec = yaml.safe_dump(parsed_spec)

    filters_dict = {"network": dynamic_sidecar_network_name}
    if include_exclude_filter_option:
        filters_dict["exclude"] = SUFFIX_EGRESS_PROXY_NAME
    filters = json.dumps(filters_dict)
    response = await test_client.get(f"/{API_VTAG}/containers/name?filters={filters}")

    if include_exclude_filter_option:
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.text
        assert response.json() == {
            "detail": "No container found for network=entrypoint_container_network and exclude=egress"
        }
    else:
        assert response.status_code == status.HTTP_200_OK, response.text
        found_container = response.json()
        assert found_container in started_containers
        assert SUFFIX_EGRESS_PROXY_NAME in found_container


async def test_attach_detach_container_to_network(
    docker_swarm: None,
    test_client: TestClient,
    selected_spec: str,
    attachable_networks_and_ids: dict[str, str],
    mock_metrics_params: CreateServiceMetricsAdditionalParams,
):
    container_names = await _start_containers(test_client, selected_spec, mock_metrics_params)

    async with aiodocker.Docker() as docker:
        for container_name in container_names:
            for network_name, network_id in attachable_networks_and_ids.items():
                network_aliases = _create_network_aliases(network_name)

                # attach network to containers
                for _ in range(2):  # calling 2 times in a row
                    response = await test_client.post(
                        f"/{API_VTAG}/containers/{container_name}/networks:attach",
                        json={
                            "network_id": network_id,
                            "network_aliases": network_aliases,
                        },
                    )
                    assert response.status_code == status.HTTP_204_NO_CONTENT, response.text

                container = await docker.containers.get(container_name)
                container_inspect = await container.show()
                networks = container_inspect["NetworkSettings"]["Networks"]
                assert network_id in networks
                assert set(network_aliases).issubset(set(networks[network_id]["Aliases"]))

                # detach network from containers
                for _ in range(2):  # running twice in a row
                    response = await test_client.post(
                        f"/{API_VTAG}/containers/{container_name}/networks:detach",
                        json={"network_id": network_id},
                    )
                    assert response.status_code == status.HTTP_204_NO_CONTENT, response.text

                container = await docker.containers.get(container_name)
                container_inspect = await container.show()
                networks = container_inspect["NetworkSettings"]["Networks"]
                assert network_id not in networks


@pytest.fixture
def define_inactivity_command(mock_environment: EnvVarsDict, monkeypatch: pytest.MonkeyPatch) -> None:
    setenvs_from_dict(
        monkeypatch,
        {
            "DY_SIDECAR_CALLBACKS_MAPPING": json.dumps(
                {
                    "inactivity": {
                        "service": "mock_container_name",
                        "command": "",
                        "timeout": 4,
                    }
                }
            )
        },
    )


@pytest.fixture
def mock_shared_store(app: FastAPI) -> None:
    shared_store: SharedStore = app.state.shared_store
    shared_store.original_to_container_names["mock_container_name"] = "mock_container_name"


async def test_containers_activity_command_failed(
    define_inactivity_command: None, test_client: TestClient, mock_shared_store: None
):
    response = await test_client.get(f"/{API_VTAG}/containers/activity")
    assert response.status_code == 200, response.text
    assert response.json() is None


async def test_containers_activity_no_inactivity_defined(test_client: TestClient, mock_shared_store: None):
    response = await test_client.get(f"/{API_VTAG}/containers/activity")
    assert response.status_code == 200, response.text
    assert response.json() is None


@pytest.fixture
def activity_response() -> ActivityInfo:
    return ActivityInfo(seconds_inactive=10)


@pytest.fixture
def mock_inactive_since_command_response(
    mocker: MockerFixture,
    activity_response: ActivityInfo,
) -> None:
    mocker.patch(
        "simcore_service_dynamic_sidecar.services.containers.run_command_in_container",
        return_value=activity_response.model_dump_json(),
    )


async def test_containers_activity_inactive_since(
    define_inactivity_command: None,
    mock_inactive_since_command_response: None,
    test_client: TestClient,
    mock_shared_store: None,
    activity_response: ActivityInfo,
):
    response = await test_client.get(f"/{API_VTAG}/containers/activity")
    assert response.status_code == 200, response.text
    assert response.json() == activity_response.model_dump()


@pytest.fixture
def mock_inactive_response_wrong_format(mocker: MockerFixture) -> None:
    mocker.patch(
        "simcore_service_dynamic_sidecar.services.containers.run_command_in_container",
        return_value="This is an unparsable json response {}",
    )


async def test_containers_activity_unexpected_response(
    define_inactivity_command: None,
    mock_inactive_response_wrong_format: None,
    test_client: TestClient,
    mock_shared_store: None,
):
    response = await test_client.get(f"/{API_VTAG}/containers/activity")
    assert response.status_code == 200, response.text
    assert response.json() is None


@pytest.fixture
def define_inactivity_command_unknown_service(define_inactivity_command: None, app: FastAPI) -> None:
    """Overrides shared_store so inactivity.service doesn't match any container."""
    shared_store: SharedStore = app.state.shared_store
    shared_store.original_to_container_names.clear()
    shared_store.original_to_container_names["other_service"] = "other_service"


async def test_containers_activity_service_not_in_container_names(
    define_inactivity_command_unknown_service: None,
    test_client: TestClient,
):
    """Regression: inactivity.service referencing a name not present in
    original_to_container_names should return None and log a warning,
    not crash with KeyError."""
    response = await test_client.get(f"/{API_VTAG}/containers/activity")

    assert response.status_code == 200, response.text
    assert response.json() is None
