# pylint: disable=redefined-outer-name
# pylint: disable=too-many-arguments
# pylint: disable=unused-argument
# pylint: disable=unused-variable

import asyncio
import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from random import choice
from typing import Any, Final
from unittest import mock
from uuid import UUID, uuid4

import pytest
import socketio
import sqlalchemy as sa
from aiohttp.test_utils import TestClient
from aioresponses import aioresponses
from faker import Faker
from models_library.api_schemas_directorv2.dynamic_services import DynamicServiceGet
from models_library.api_schemas_directorv2.dynamic_services_service import (
    RunningDynamicServiceDetails,
)
from models_library.api_schemas_resource_usage_tracker.pricing_plans import (
    RutPricingUnitGet,
)
from models_library.api_schemas_storage.storage_schemas import (
    FileMetaDataGet,
    PresignedLink,
)
from models_library.api_schemas_webserver.projects_nodes import NodeGetIdle
from models_library.generics import Envelope
from models_library.projects import ProjectID
from models_library.projects_nodes import Node, NodeShareStatus
from models_library.projects_nodes_io import NodeID
from models_library.services_resources import (
    DEFAULT_SINGLE_SERVICE_NAME,
    SERVICE_RESOURCES_DICT_EXAMPLES,
    ServiceResourcesDict,
)
from models_library.utils.fastapi_encoders import jsonable_encoder
from pydantic import AnyUrl, NonNegativeFloat, NonNegativeInt, TypeAdapter
from pytest_mock import MockerFixture
from pytest_simcore.helpers.assert_checks import assert_status
from pytest_simcore.helpers.monkeypatch_envs import setenvs_from_dict
from pytest_simcore.helpers.project_nodes_pricing import get_node_pricing_state
from pytest_simcore.helpers.webserver_parametrizations import (
    ExpectedResponse,
    MockedStorageSubsystem,
    standard_role_response,
)
from pytest_simcore.helpers.webserver_projects import NewProject
from pytest_simcore.helpers.webserver_users import NewUser, UserInfoDict
from servicelib.aiohttp import status
from settings_library.rabbit import RabbitSettings
from settings_library.redis import RedisSettings
from simcore_postgres_database.models.projects_nodes import projects_nodes
from simcore_service_webserver.db.models import UserRole
from simcore_service_webserver.projects._controller.nodes_rest import (
    _ProjectNodePreview,
)
from simcore_service_webserver.projects._projects_repository_legacy import ProjectDBAPI
from simcore_service_webserver.projects.models import ProjectDict
from simcore_service_webserver.socketio.constants import SOCKET_IO_NODE_UPDATED_EVENT
from sqlalchemy.ext.asyncio import AsyncEngine
from tenacity import (
    AsyncRetrying,
    RetryError,
    retry_if_exception_type,
    retry_unless_exception_type,
    stop_after_delay,
    wait_fixed,
)

pytest_simcore_core_services_selection = [
    "postgres",
    "redis",
    "rabbit",
]


@pytest.mark.parametrize(
    "user_role,expected",
    [
        (UserRole.ANONYMOUS, status.HTTP_401_UNAUTHORIZED),
        (UserRole.GUEST, status.HTTP_200_OK),
        (UserRole.USER, status.HTTP_200_OK),
        (UserRole.TESTER, status.HTTP_200_OK),
    ],
)
async def test_get_node_resources(
    client: TestClient,
    user_project: dict[str, Any],
    expected: HTTPStatus,
):
    assert client.app
    for node_id in user_project["workbench"]:
        url = client.app.router["get_node_resources"].url_for(project_id=user_project["uuid"], node_id=node_id)
        response = await client.get(f"{url}")
        data, error = await assert_status(response, expected)
        if data:
            assert not error
            node_resources = TypeAdapter[ServiceResourcesDict](ServiceResourcesDict).validate_python(data)
            assert node_resources
            assert DEFAULT_SINGLE_SERVICE_NAME in node_resources
            assert TypeAdapter[ServiceResourcesDict](ServiceResourcesDict).dump_python(
                node_resources, mode="json"
            ) == next(iter(SERVICE_RESOURCES_DICT_EXAMPLES))
        else:
            assert not data
            assert error


@pytest.mark.parametrize(
    "user_role,expected",
    [
        (UserRole.TESTER, status.HTTP_404_NOT_FOUND),
    ],
)
async def test_get_wrong_project_raises_not_found_error(
    client: TestClient,
    user_project: dict[str, Any],
    expected: HTTPStatus,
):
    assert client.app
    for node_id in user_project["workbench"]:
        url = client.app.router["get_node_resources"].url_for(project_id=f"{uuid4()}", node_id=node_id)
        response = await client.get(f"{url}")
        await assert_status(response, expected)


@pytest.mark.parametrize(
    "user_role,expected",
    [
        (UserRole.TESTER, status.HTTP_404_NOT_FOUND),
    ],
)
async def test_get_wrong_node_raises_not_found_error(
    client: TestClient,
    user_project: dict[str, Any],
    expected: HTTPStatus,
):
    assert client.app
    url = client.app.router["get_node_resources"].url_for(project_id=user_project["uuid"], node_id=f"{uuid4()}")
    response = await client.get(f"{url}")
    await assert_status(response, expected)


@pytest.mark.parametrize(
    "user_role,expected",
    [
        (UserRole.ANONYMOUS, status.HTTP_401_UNAUTHORIZED),
        (UserRole.GUEST, status.HTTP_403_FORBIDDEN),
        (UserRole.USER, status.HTTP_403_FORBIDDEN),
        (UserRole.TESTER, status.HTTP_403_FORBIDDEN),
    ],
)
async def test_replace_node_resources_is_forbidden_by_default(
    client: TestClient,
    user_project: dict[str, Any],
    expected: HTTPStatus,
):
    assert client.app
    for node_id in user_project["workbench"]:
        url = client.app.router["replace_node_resources"].url_for(project_id=user_project["uuid"], node_id=node_id)
        response = await client.put(
            f"{url}",
            json=TypeAdapter[ServiceResourcesDict](ServiceResourcesDict).dump_python(
                TypeAdapter[ServiceResourcesDict](ServiceResourcesDict).validate_python(
                    SERVICE_RESOURCES_DICT_EXAMPLES[0]
                ),
                mode="json",
            ),
        )
        data, error = await assert_status(response, expected)
        if data:
            assert not error
            node_resources = TypeAdapter[ServiceResourcesDict](ServiceResourcesDict).validate_python(data)
            assert node_resources
            assert DEFAULT_SINGLE_SERVICE_NAME in node_resources
            assert node_resources == TypeAdapter[ServiceResourcesDict](ServiceResourcesDict).validate_python(
                SERVICE_RESOURCES_DICT_EXAMPLES[0]
            )


@pytest.mark.parametrize(
    "user_role,expected",
    [
        (UserRole.ANONYMOUS, status.HTTP_401_UNAUTHORIZED),
        (UserRole.GUEST, status.HTTP_200_OK),
        (UserRole.USER, status.HTTP_200_OK),
        (UserRole.TESTER, status.HTTP_200_OK),
    ],
)
async def test_replace_node_resources_is_ok_if_explicitly_authorized(
    client: TestClient,
    user_project: dict[str, Any],
    expected: HTTPStatus,
    with_permitted_override_services_specifications: None,
):
    assert client.app
    for node_id in user_project["workbench"]:
        url = client.app.router["replace_node_resources"].url_for(project_id=user_project["uuid"], node_id=node_id)
        response = await client.put(
            f"{url}",
            json=TypeAdapter[ServiceResourcesDict](ServiceResourcesDict).dump_python(
                TypeAdapter[ServiceResourcesDict](ServiceResourcesDict).validate_python(
                    SERVICE_RESOURCES_DICT_EXAMPLES[0]
                ),
                mode="json",
            ),
        )
        data, error = await assert_status(response, expected)
        if data:
            assert not error
            node_resources = TypeAdapter[ServiceResourcesDict](ServiceResourcesDict).validate_python(data)
            assert node_resources
            assert DEFAULT_SINGLE_SERVICE_NAME in node_resources
            assert (
                TypeAdapter[ServiceResourcesDict](ServiceResourcesDict).dump_python(node_resources, mode="json")
                == SERVICE_RESOURCES_DICT_EXAMPLES[0]
            )


@pytest.mark.parametrize(
    "user_role,expected",
    [
        (UserRole.TESTER, status.HTTP_409_CONFLICT),
    ],
)
async def test_replace_node_resources_raises_409_if_pricing_unit_is_connected(
    client: TestClient,
    user_project: dict[str, Any],
    expected: HTTPStatus,
    with_permitted_override_services_specifications: None,
):
    assert client.app
    db = ProjectDBAPI.get_from_app_context(client.app)
    for node_id in user_project["workbench"]:
        get_url = client.app.router["get_node_resources"].url_for(project_id=user_project["uuid"], node_id=node_id)
        response = await client.get(f"{get_url}")
        resources_before, _ = await assert_status(response, status.HTTP_200_OK)

        await db.connect_pricing_unit_to_project_node(
            ProjectID(user_project["uuid"]), NodeID(node_id), pricing_plan_id=1, pricing_unit_id=1
        )

        url = client.app.router["replace_node_resources"].url_for(project_id=user_project["uuid"], node_id=node_id)
        response = await client.put(
            f"{url}",
            json=TypeAdapter[ServiceResourcesDict](ServiceResourcesDict).dump_python(
                TypeAdapter[ServiceResourcesDict](ServiceResourcesDict).validate_python(
                    SERVICE_RESOURCES_DICT_EXAMPLES[0]
                ),
                mode="json",
            ),
        )
        await assert_status(response, expected)

        response = await client.get(f"{get_url}")
        resources_after, _ = await assert_status(response, status.HTTP_200_OK)
        assert resources_after == resources_before


@pytest.mark.parametrize(
    "user_role,expected",
    [
        (UserRole.TESTER, status.HTTP_422_UNPROCESSABLE_CONTENT),
    ],
)
async def test_replace_node_resources_raises_422_if_resource_does_not_validate(
    client: TestClient,
    user_project: dict[str, Any],
    expected: HTTPStatus,
):
    assert client.app
    for node_id in user_project["workbench"]:
        url = client.app.router["replace_node_resources"].url_for(project_id=user_project["uuid"], node_id=node_id)
        response = await client.put(
            f"{url}",
            json=TypeAdapter[ServiceResourcesDict](ServiceResourcesDict).dump_python(
                TypeAdapter[ServiceResourcesDict](ServiceResourcesDict).validate_python(
                    # NOTE: we apply a different resource set
                    SERVICE_RESOURCES_DICT_EXAMPLES[1]
                ),
                mode="json",
            ),
        )
        await assert_status(response, expected)


@pytest.mark.parametrize(
    "user_role,expected",
    [
        (UserRole.TESTER, status.HTTP_404_NOT_FOUND),
    ],
)
async def test_replace_node_resources_raises_404_if_wrong_project_id_used(
    client: TestClient,
    user_project: dict[str, Any],
    expected: HTTPStatus,
    faker: Faker,
):
    assert client.app
    for node_id in user_project["workbench"]:
        url = client.app.router["replace_node_resources"].url_for(project_id=faker.uuid4(), node_id=node_id)
        response = await client.put(
            f"{url}",
            json={},
        )
        await assert_status(response, expected)


@pytest.mark.parametrize(
    "user_role,expected",
    [
        (UserRole.TESTER, status.HTTP_404_NOT_FOUND),
    ],
)
async def test_replace_node_resources_raises_404_if_wrong_node_id_used(
    client: TestClient,
    user_project: dict[str, Any],
    expected: HTTPStatus,
    faker: Faker,
):
    assert client.app
    for node_id in user_project["workbench"]:
        assert node_id
        url = client.app.router["replace_node_resources"].url_for(
            project_id=user_project["uuid"], node_id=faker.uuid4()
        )
        response = await client.put(
            f"{url}",
            json={},
        )
        await assert_status(response, expected)


@pytest.mark.parametrize(*standard_role_response(), ids=str)
async def test_create_node_returns_422_if_body_is_missing(
    client: TestClient,
    user_project: ProjectDict,
    expected: ExpectedResponse,
    faker: Faker,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
):
    assert client.app
    url = client.app.router["create_node"].url_for(project_id=user_project["uuid"])
    for partial_body in [
        {},
        {"service_key": faker.pystr()},
        {"service_version": f"{faker.random_int()}.{faker.random_int()}.{faker.random_int()}"},
    ]:
        response = await client.post(url.path, json=partial_body)
        assert response.status == expected.unprocessable
    # this does not start anything in the backend
    mocked_dynamic_services_interface["dynamic_scheduler.api.run_dynamic_service"].assert_not_called()


@pytest.mark.parametrize(
    "node_class, expect_run_service_call",
    [("dynamic", True), ("comp", False), ("frontend", False)],
)
@pytest.mark.parametrize(*standard_role_response(), ids=str)
async def test_create_node(
    node_class: str,
    expect_run_service_call: bool,
    *,
    mock_dynamic_scheduler: None,
    client: TestClient,
    user_project: ProjectDict,
    expected: ExpectedResponse,
    faker: Faker,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    mock_catalog_api: dict[str, mock.Mock],
    mock_service_resources: ServiceResourcesDict,
    mock_rut_default_pricing_unit: RutPricingUnitGet,
    mocked_director_v2_node_sizing: mock.AsyncMock,
    postgres_db: sa.engine.Engine,
    sqlalchemy_async_engine: AsyncEngine,
):
    """Creates a node of each class as every role.

    CHARACTERIZATION of the pricing/resources state at node creation: no node gets a pricing
    link here, because this test's product does not pay for computational resources. Every node
    keeps the catalog's default resources, which `PUT .../nodes/{node_id}/resources` can still
    rewrite. Linking and sizing a computational node is characterized in
    `test_projects_nodes_pricing_state.py::test_node_creation_links_default_unit_and_sizes_it`.
    """
    assert client.app
    url = client.app.router["create_node"].url_for(project_id=user_project["uuid"])

    body = {
        "service_key": f"simcore/services/{node_class}/{faker.pystr().lower()}",
        "service_version": faker.numerify("%.#.#"),
    }
    response = await client.post(url.path, json=body)
    data, error = await assert_status(response, expected.created)
    if data:
        assert not error
        mocked_dynamic_services_interface["director_v2.api.create_or_update_pipeline"].assert_called_once()
        if expect_run_service_call:
            mocked_dynamic_services_interface["dynamic_scheduler.api.run_dynamic_service"].assert_called_once()
        else:
            mocked_dynamic_services_interface["dynamic_scheduler.api.run_dynamic_service"].assert_not_called()

        # check database is updated
        assert "node_id" in data
        node_id = data["node_id"]
        with postgres_db.connect() as conn:
            result = conn.execute(
                sa.select(sa.literal(1))
                .where((projects_nodes.c.project_uuid == user_project["uuid"]) & (projects_nodes.c.node_id == node_id))
                .limit(1)
            )
        assert result.scalar() is not None

        state = await get_node_pricing_state(sqlalchemy_async_engine, user_project["uuid"])
        new_node_state = state[NodeID(node_id)]
        mocked_director_v2_node_sizing.assert_not_called()
        assert new_node_state.pricing_plan_id is None
        assert new_node_state.pricing_unit_id is None
        assert new_node_state.required_resources == jsonable_encoder(mock_service_resources)
    else:
        assert error


def standard_user_role() -> tuple[str, tuple]:
    all_roles = standard_role_response()

    return (all_roles[0], (pytest.param(*all_roles[1][2], id="standard user role"),))


@pytest.mark.parametrize(*standard_user_role())
async def test_create_node_ignores_client_supplied_service_id(
    mock_dynamic_scheduler: None,
    client: TestClient,
    user_project: ProjectDict,
    expected: ExpectedResponse,
    faker: Faker,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    mock_catalog_api: dict[str, mock.Mock],
    mock_service_resources: ServiceResourcesDict,
    mock_rut_default_pricing_unit: RutPricingUnitGet,
    mocked_director_v2_node_sizing: mock.AsyncMock,
):
    assert client.app
    url = client.app.router["create_node"].url_for(project_id=user_project["uuid"])

    client_supplied_node_id = f"{uuid4()}"
    body = {
        "service_key": f"simcore/services/comp/{faker.pystr().lower()}",
        "service_version": faker.numerify("%.#.#"),
        "service_id": client_supplied_node_id,
    }
    response = await client.post(url.path, json=body)
    data, _ = await assert_status(response, expected.created)

    assert data
    node_id = data["node_id"]
    assert node_id != client_supplied_node_id
    assert UUID(node_id)


@pytest.mark.parametrize(*standard_user_role())
@pytest.mark.docker_exclusive(
    reason="150 node creations and 150 deletions in parallel saturate this worker's event loop "
    "and the shared services, which makes other workers lose their redis locks and socketio "
    "notifications"
)
async def test_create_and_delete_many_nodes_in_parallel(
    mock_dynamic_scheduler: None,
    disable_max_number_of_running_dynamic_nodes: dict[str, str],
    client: TestClient,
    user_project: ProjectDict,
    expected: ExpectedResponse,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    mock_catalog_api: dict[str, mock.Mock],
    faker: Faker,
    postgres_db: sa.engine.Engine,
    storage_subsystem_mock: MockedStorageSubsystem,
    mock_get_total_project_dynamic_nodes_creation_interval: None,
    create_dynamic_service_mock: Callable[..., Awaitable[DynamicServiceGet]],
):
    assert client.app

    @dataclass
    class _RunningServices:
        running_services_uuids: list[str] = field(default_factory=list)

        def num_services(
            self,
            *_args,
            **kwargs,  # noqa: ARG002
        ) -> list[DynamicServiceGet]:
            return [
                RunningDynamicServiceDetails.model_validate(
                    RunningDynamicServiceDetails.model_json_schema()["examples"][1]
                    | {"service_uuid": service_uuid, "project_id": user_project["uuid"]}
                )
                for service_uuid in self.running_services_uuids
            ]

        def inc_running_services(self, *args, **kwargs):  # noqa: ARG002
            self.running_services_uuids.append(kwargs["dynamic_service_start"].node_uuid)

    # let's count the started services
    running_services = _RunningServices()
    assert running_services.running_services_uuids == []
    mocked_dynamic_services_interface[
        "dynamic_scheduler.api.list_dynamic_services"
    ].side_effect = running_services.num_services
    mocked_dynamic_services_interface[
        "dynamic_scheduler.api.run_dynamic_service"
    ].side_effect = running_services.inc_running_services

    # let's create many nodes
    num_services_in_project = len(user_project["workbench"])
    url = client.app.router["create_node"].url_for(project_id=user_project["uuid"])
    body = {
        "service_key": f"simcore/services/dynamic/{faker.pystr().lower()}",
        "service_version": faker.numerify("%.#.#"),
    }
    NUM_DY_SERVICES = 150
    responses = await asyncio.gather(*(client.post(f"{url}", json=body) for _ in range(NUM_DY_SERVICES)))
    # all shall have worked
    _data_errors_list = await asyncio.gather(*(assert_status(r, expected.created) for r in responses))

    # but only the allowed number of services should have started
    assert mocked_dynamic_services_interface["dynamic_scheduler.api.run_dynamic_service"].call_count == NUM_DY_SERVICES
    assert len(running_services.running_services_uuids) == NUM_DY_SERVICES
    assert len(set(running_services.running_services_uuids)) == NUM_DY_SERVICES
    # check that we do have NUM_DY_SERVICES nodes in the project
    with postgres_db.connect() as conn:
        result = conn.execute(
            sa.select(projects_nodes.c.node_id).where(projects_nodes.c.project_uuid == user_project["uuid"])
        )
        assert result
        node_ids = result.scalars().all()
    assert len(node_ids) == NUM_DY_SERVICES + num_services_in_project
    assert {f"{i}" for i in running_services.running_services_uuids}.issubset(node_ids)
    print(f"--> {NUM_DY_SERVICES} nodes were created concurrently")

    #
    # delete now
    #
    delete_node_tasks = []

    for node_id in node_ids:
        delete_url = client.app.router["delete_node"].url_for(project_id=user_project["uuid"], node_id=node_id)

        delete_node_tasks.append(client.delete(f"{delete_url}"))
    responses = await asyncio.gather(*delete_node_tasks)
    await asyncio.gather(*(assert_status(r, expected.no_content) for r in responses))
    print("--> deleted all nodes concurrently")


@pytest.mark.parametrize(*standard_user_role())
async def test_create_node_does_not_start_dynamic_node_if_there_are_already_too_many_running(
    mock_dynamic_scheduler: None,
    client: TestClient,
    user_project_with_num_dynamic_services: Callable[[int], Awaitable[ProjectDict]],
    expected: ExpectedResponse,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    mock_catalog_api: dict[str, mock.Mock],
    faker: Faker,
    max_amount_of_auto_started_dyn_services: int,
):
    assert client.app
    project = await user_project_with_num_dynamic_services(max_amount_of_auto_started_dyn_services)
    all_service_uuids = list(project["workbench"])
    mocked_dynamic_services_interface["dynamic_scheduler.api.list_dynamic_services"].return_value = [
        {"service_uuid": service_uuid} for service_uuid in all_service_uuids
    ]
    url = client.app.router["create_node"].url_for(project_id=project["uuid"])
    body = {
        "service_key": f"simcore/services/dynamic/{faker.pystr().lower()}",
        "service_version": faker.numerify("%.#.#"),
    }
    response = await client.post(f"{url}", json=body)
    await assert_status(response, expected.created)
    mocked_dynamic_services_interface["dynamic_scheduler.api.run_dynamic_service"].assert_not_called()


@pytest.mark.parametrize(*standard_user_role())
async def test_create_many_nodes_in_parallel_still_is_limited_to_the_defined_maximum(
    mock_dynamic_scheduler: None,
    client: TestClient,
    user_project_with_num_dynamic_services: Callable[[int], Awaitable[ProjectDict]],
    expected: ExpectedResponse,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    mock_catalog_api: dict[str, mock.Mock],
    faker: Faker,
    max_amount_of_auto_started_dyn_services: int,
    postgres_db: sa.engine.Engine,
    mock_get_total_project_dynamic_nodes_creation_interval: None,
):
    assert client.app
    # create a starting project with no dy-services
    project = await user_project_with_num_dynamic_services(0)

    SERVICE_IS_RUNNING_AFTER_S: Final[NonNegativeFloat] = 0.1

    @dataclass
    class _RunningServices:
        running_services_uuids: list[str] = field(default_factory=list)

        async def num_services(
            self,
            *_args,
            **kwargs,  # noqa: ARG002
        ) -> list[dict[str, Any]]:
            return [{"service_uuid": service_uuid} for service_uuid in self.running_services_uuids]

        async def inc_running_services(self, *args, **kwargs):  # noqa: ARG002
            # simulate delay when service is starting
            # reproduces real world conditions and makes test to fail
            await asyncio.sleep(SERVICE_IS_RUNNING_AFTER_S)
            self.running_services_uuids.append(kwargs["dynamic_service_start"].node_uuid)

    # let's count the started services
    running_services = _RunningServices()
    assert running_services.running_services_uuids == []
    mocked_dynamic_services_interface[
        "dynamic_scheduler.api.list_dynamic_services"
    ].side_effect = running_services.num_services
    mocked_dynamic_services_interface[
        "dynamic_scheduler.api.run_dynamic_service"
    ].side_effect = running_services.inc_running_services

    # let's create more than the allowed max amount in parallel
    url = client.app.router["create_node"].url_for(project_id=project["uuid"])
    body = {
        "service_key": f"simcore/services/dynamic/{faker.pystr().lower()}",
        "service_version": faker.numerify("%.#.#"),
    }
    NUM_DY_SERVICES: Final[NonNegativeInt] = 150
    responses = await asyncio.gather(*(client.post(f"{url}", json=body) for _ in range(NUM_DY_SERVICES)))
    # all shall have worked
    await asyncio.gather(*(assert_status(r, expected.created) for r in responses))

    # but only the allowed number of services should have started
    assert (
        mocked_dynamic_services_interface["dynamic_scheduler.api.run_dynamic_service"].call_count
        == max_amount_of_auto_started_dyn_services
    )
    assert len(running_services.running_services_uuids) == max_amount_of_auto_started_dyn_services
    # check that we do have NUM_DY_SERVICES nodes in the project
    with postgres_db.connect() as conn:
        result = conn.execute(
            sa.select(projects_nodes.c.node_id).where(projects_nodes.c.project_uuid == project["uuid"])
        )
        assert result
        node_ids = result.scalars().all()
    assert len(node_ids) == NUM_DY_SERVICES


@pytest.mark.parametrize(*standard_user_role())
async def test_create_node_does_start_dynamic_node_if_max_num_set_to_0(
    mock_dynamic_scheduler: None,
    disable_max_number_of_running_dynamic_nodes: dict[str, str],
    client: TestClient,
    user_project_with_num_dynamic_services: Callable[[int], Awaitable[ProjectDict]],
    expected: ExpectedResponse,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    mock_catalog_api: dict[str, mock.Mock],
    faker: Faker,
):
    assert client.app
    project = await user_project_with_num_dynamic_services(faker.pyint(min_value=3, max_value=50))
    all_service_uuids = list(project["workbench"])
    mocked_dynamic_services_interface["dynamic_scheduler.api.list_dynamic_services"].return_value = [
        {"service_uuid": service_uuid} for service_uuid in all_service_uuids
    ]
    url = client.app.router["create_node"].url_for(project_id=project["uuid"])
    body = {
        "service_key": f"simcore/services/dynamic/{faker.pystr().lower()}",
        "service_version": faker.numerify("%.#.#"),
    }
    response = await client.post(f"{url}", json=body)
    await assert_status(response, expected.created)
    mocked_dynamic_services_interface["dynamic_scheduler.api.run_dynamic_service"].assert_called_once()


@pytest.mark.parametrize(
    "node_class",
    [("dynamic"), ("comp"), ("frontend")],
)
@pytest.mark.parametrize(*standard_role_response(), ids=str)
async def test_creating_deprecated_node_returns_406_not_acceptable(
    mock_dynamic_scheduler: None,
    client: TestClient,
    user_project: ProjectDict,
    expected: ExpectedResponse,
    faker: Faker,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    mock_catalog_api: dict[str, mock.Mock],
    node_class: str,
):
    mock_catalog_api["get_service"].return_value["deprecated"] = (datetime.now(tz=UTC) - timedelta(days=1)).isoformat()
    assert client.app
    url = client.app.router["create_node"].url_for(project_id=user_project["uuid"])

    body = {
        "service_key": f"simcore/services/{node_class}/{faker.pystr().lower()}",
        "service_version": f"{faker.random_int()}.{faker.random_int()}.{faker.random_int()}",
    }
    response = await client.post(url.path, json=body)
    data, error = await assert_status(response, expected.not_acceptable)
    assert error
    assert not data
    # this does not start anything in the backend since this node is deprecated
    mocked_dynamic_services_interface["dynamic_scheduler.api.run_dynamic_service"].assert_not_called()


@pytest.fixture
async def socket_io_node_updated_mock(
    mocker: MockerFixture,
    client: TestClient,
    logged_user,
    create_socketio_connection: Callable[[str | None, TestClient | None], Awaitable[tuple[socketio.AsyncClient, str]]],
) -> mock.Mock:
    socket_io_conn, _ = await create_socketio_connection(None, client)
    mock_node_updated_handler = mocker.MagicMock()
    socket_io_conn.on(SOCKET_IO_NODE_UPDATED_EVENT, handler=mock_node_updated_handler)
    return mock_node_updated_handler


@pytest.mark.parametrize(*standard_role_response(), ids=str)
async def test_start_node(
    client: TestClient,
    user_project_with_num_dynamic_services: Callable[[int], Awaitable[ProjectDict]],
    user_role: UserRole,
    expected: ExpectedResponse,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    mock_catalog_api: dict[str, mock.Mock],
    faker: Faker,
    max_amount_of_auto_started_dyn_services: int,
):
    assert client.app
    project = await user_project_with_num_dynamic_services(
        max_amount_of_auto_started_dyn_services or faker.pyint(min_value=3, max_value=50)
    )
    all_service_uuids = list(project["workbench"])
    # start the node, shall work as expected
    url = client.app.router["start_node"].url_for(
        project_id=project["uuid"],
        node_id=choice(all_service_uuids),  # noqa: S311
    )
    response = await client.post(f"{url}")
    _data, error = await assert_status(
        response,
        (status.HTTP_204_NO_CONTENT if user_role == UserRole.GUEST else expected.no_content),
    )
    if error is None:
        mocked_dynamic_services_interface["dynamic_scheduler.api.run_dynamic_service"].assert_called_once()
    else:
        mocked_dynamic_services_interface["dynamic_scheduler.api.run_dynamic_service"].assert_not_called()


@pytest.mark.parametrize(*standard_user_role())
async def test_start_stop_node_sends_node_updated_socketio_event(
    client: TestClient,
    logged_user: dict[str, Any],
    socket_io_node_updated_mock: mock.Mock,
    user_project_with_num_dynamic_services: Callable[[int], Awaitable[ProjectDict]],
    expected: ExpectedResponse,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    mock_catalog_api: dict[str, mock.Mock],
    faker: Faker,
    max_amount_of_auto_started_dyn_services: int,
    mocker: MockerFixture,
):
    assert client.app
    project = await user_project_with_num_dynamic_services(
        max_amount_of_auto_started_dyn_services or faker.pyint(min_value=3, max_value=50)
    )
    all_service_uuids = list(project["workbench"])
    # start the node, shall work as expected
    chosen_node_id = choice(all_service_uuids)  # noqa: S311
    url = client.app.router["start_node"].url_for(project_id=project["uuid"], node_id=chosen_node_id)

    # simulate that the dynamic service is running
    mocked_dynamic_services_interface[
        "dynamic_scheduler.api.get_dynamic_service"
    ].return_value = RunningDynamicServiceDetails.model_validate(
        RunningDynamicServiceDetails.model_json_schema()["examples"][0]
        | {
            "user_id": logged_user["id"],
            "project_id": project["uuid"],
            "node_uuid": chosen_node_id,
        }
    )

    response = await client.post(f"{url}")
    await assert_status(response, expected.no_content)
    mocked_dynamic_services_interface["dynamic_scheduler.api.run_dynamic_service"].assert_called_once()

    socket_io_node_updated_mock.assert_called_once()
    message = socket_io_node_updated_mock.call_args[0][0]
    assert "data" in message
    assert "project_id" in message
    assert "node_id" in message
    assert message["project_id"] == project["uuid"]
    assert message["node_id"] == chosen_node_id
    received_node = Node.model_validate(message["data"])
    assert received_node.state
    assert received_node.state.lock_state
    assert received_node.state.lock_state.locked is True
    assert received_node.state.lock_state.current_user_groupids == [logged_user["primary_gid"]]
    assert received_node.state.lock_state.status is NodeShareStatus.OPENED
    socket_io_node_updated_mock.reset_mock()

    # now stop the node
    url = client.app.router["stop_node"].url_for(project_id=project["uuid"], node_id=chosen_node_id)
    # simulate that the dynamic service is idle
    mocked_dynamic_services_interface[
        "dynamic_scheduler.api.get_dynamic_service"
    ].return_value = NodeGetIdle.model_validate(
        NodeGetIdle.model_json_schema()["examples"][0]
        | {
            "user_id": logged_user["id"],
            "project_id": project["uuid"],
            "node_uuid": chosen_node_id,
        }
    )
    response = await client.post(f"{url}")
    await assert_status(response, expected.accepted)
    async for attempt in AsyncRetrying(
        retry=retry_if_exception_type(AssertionError),
        stop=stop_after_delay(5),
        wait=wait_fixed(0.1),
        reraise=True,
    ):
        with attempt:
            mocked_dynamic_services_interface["dynamic_scheduler.api.stop_dynamic_service"].assert_called_once()
            socket_io_node_updated_mock.assert_called_once()
    message = socket_io_node_updated_mock.call_args[0][0]
    assert "data" in message
    assert "project_id" in message
    assert "node_id" in message
    assert message["project_id"] == project["uuid"]
    assert message["node_id"] == chosen_node_id
    received_node = Node.model_validate(message["data"])
    assert received_node.state
    assert received_node.state.lock_state
    assert received_node.state.lock_state.locked is False
    assert received_node.state.lock_state.current_user_groupids is None
    assert received_node.state.lock_state.status is None


@pytest.mark.parametrize(*standard_user_role())
async def test_start_node_raises_if_dynamic_services_limit_attained(
    client: TestClient,
    user_project_with_num_dynamic_services: Callable[[int], Awaitable[ProjectDict]],
    user_role: UserRole,
    expected: ExpectedResponse,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    mock_catalog_api: dict[str, mock.Mock],
    faker: Faker,
    max_amount_of_auto_started_dyn_services: int,
):
    assert client.app
    project = await user_project_with_num_dynamic_services(max_amount_of_auto_started_dyn_services)
    all_service_uuids = list(project["workbench"])
    mocked_dynamic_services_interface["dynamic_scheduler.api.list_dynamic_services"].return_value = [
        {"service_uuid": service_uuid} for service_uuid in all_service_uuids
    ]
    # start the node, shall work as expected
    url = client.app.router["start_node"].url_for(
        project_id=project["uuid"],
        node_id=choice(all_service_uuids),  # noqa: S311
    )
    response = await client.post(f"{url}")
    data, error = await assert_status(
        response,
        expected.conflict,
    )
    assert not data
    assert error
    mocked_dynamic_services_interface["dynamic_scheduler.api.run_dynamic_service"].assert_not_called()


@pytest.mark.parametrize(*standard_user_role())
async def test_start_node_starts_dynamic_service_if_max_number_of_services_set_to_0(
    disable_max_number_of_running_dynamic_nodes: dict[str, str],
    client: TestClient,
    user_project_with_num_dynamic_services: Callable[[int], Awaitable[ProjectDict]],
    user_role: UserRole,
    expected: ExpectedResponse,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    mock_catalog_api: dict[str, mock.Mock],
    faker: Faker,
):
    assert client.app
    project = await user_project_with_num_dynamic_services(faker.pyint(min_value=3, max_value=50))
    all_service_uuids = list(project["workbench"])
    mocked_dynamic_services_interface["dynamic_scheduler.api.list_dynamic_services"].return_value = [
        {"service_uuid": service_uuid} for service_uuid in all_service_uuids
    ]
    # start the node, shall work as expected
    url = client.app.router["start_node"].url_for(
        project_id=project["uuid"],
        node_id=choice(all_service_uuids),  # noqa: S311
    )
    response = await client.post(f"{url}")
    data, error = await assert_status(
        response,
        expected.no_content,
    )
    assert not data
    assert not error
    mocked_dynamic_services_interface["dynamic_scheduler.api.run_dynamic_service"].assert_called_once()


@pytest.mark.parametrize(*standard_user_role())
async def test_start_node_raises_if_called_with_wrong_data(
    client: TestClient,
    user_project_with_num_dynamic_services: Callable[[int], Awaitable[ProjectDict]],
    user_role: UserRole,
    expected: ExpectedResponse,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    mock_catalog_api: dict[str, mock.Mock],
    faker: Faker,
    max_amount_of_auto_started_dyn_services: int,
):
    assert client.app
    project = await user_project_with_num_dynamic_services(max_amount_of_auto_started_dyn_services)
    all_service_uuids = list(project["workbench"])

    # start the node, with wrong project
    url = client.app.router["start_node"].url_for(
        project_id=faker.uuid4(),
        node_id=choice(all_service_uuids),  # noqa: S311
    )
    response = await client.post(f"{url}")
    data, error = await assert_status(
        response,
        expected.not_found,
    )
    assert not data
    assert error
    mocked_dynamic_services_interface["dynamic_scheduler.api.run_dynamic_service"].assert_not_called()

    # start the node, with wrong node
    url = client.app.router["start_node"].url_for(project_id=project["uuid"], node_id=faker.uuid4())
    response = await client.post(f"{url}")
    data, error = await assert_status(
        response,
        expected.not_found,
    )
    assert not data
    assert error
    mocked_dynamic_services_interface["dynamic_scheduler.api.run_dynamic_service"].assert_not_called()


@pytest.mark.parametrize(*standard_role_response(), ids=str)
async def test_stop_node(
    rabbit_settings: RabbitSettings,
    use_in_memory_redis: RedisSettings,
    client: TestClient,
    user_project_with_num_dynamic_services: Callable[[int], Awaitable[ProjectDict]],
    user_role: UserRole,
    expected: ExpectedResponse,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    mock_catalog_api: dict[str, mock.Mock],
    faker: Faker,
    max_amount_of_auto_started_dyn_services: int,
):
    assert client.app
    project = await user_project_with_num_dynamic_services(
        max_amount_of_auto_started_dyn_services or faker.pyint(min_value=3, max_value=50)
    )
    all_service_uuids = list(project["workbench"])
    # start the node, shall work as expected
    url = client.app.router["stop_node"].url_for(
        project_id=project["uuid"],
        node_id=choice(all_service_uuids),  # noqa: S311
    )
    response = await client.post(f"{url}")
    _, error = await assert_status(
        response,
        status.HTTP_202_ACCEPTED if user_role == UserRole.GUEST else expected.accepted,
    )

    if error is None:
        async for attempt in AsyncRetrying(
            wait=wait_fixed(0.1),
            stop=stop_after_delay(5),
            retry=retry_if_exception_type(AssertionError),
            reraise=True,
        ):
            with attempt:
                mocked_dynamic_services_interface["dynamic_scheduler.api.stop_dynamic_service"].assert_called_once()
                stop_call = mocked_dynamic_services_interface["dynamic_scheduler.api.stop_dynamic_service"].call_args
                assert stop_call.kwargs["dynamic_service_stop"].save_state is (user_role != UserRole.GUEST)
    else:
        with suppress(RetryError):
            async for attempt in AsyncRetrying(
                wait=wait_fixed(0.1),
                stop=stop_after_delay(5),
                retry=retry_unless_exception_type(AssertionError),
                reraise=True,
            ):
                with attempt:
                    mocked_dynamic_services_interface["dynamic_scheduler.api.stop_dynamic_service"].assert_not_called()


@pytest.fixture
def app_environment(app_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    # test_read_project_nodes_previews needs WEBSERVER_DEV_FEATURES_ENABLED=1
    new_envs = setenvs_from_dict(monkeypatch, {"WEBSERVER_DEV_FEATURES_ENABLED": "1"})
    return app_environment | new_envs


@pytest.fixture
def mock_storage_calls(aioresponses_mocker: aioresponses, faker: Faker) -> None:
    _get_files_in_node_folder = re.compile(r"^http://[a-z\-_]*:[0-9]+/v[0-9]/locations/[0-9]+/files/metadata.+$")

    _get_download_link = re.compile(r"^http://[a-z\-_]*:[0-9]+/v[0-9]/locations/[0-9]+/files.+$")

    file_uuid = f"{uuid4()}/{uuid4()}/assets/some_file.png"
    aioresponses_mocker.get(
        _get_files_in_node_folder,
        payload=jsonable_encoder(
            Envelope[list[FileMetaDataGet]](
                data=[
                    FileMetaDataGet.model_validate(
                        {
                            "file_uuid": file_uuid,
                            "location_id": 0,
                            "file_name": Path(file_uuid).name,
                            "file_id": file_uuid,
                            "created_at": "2020-06-17 12:28:55.705340",
                            "last_modified": "2020-06-17 12:28:55.705340",
                        },
                    )
                ]
            )
        ),
        repeat=True,
    )

    aioresponses_mocker.get(
        _get_download_link,
        status=status.HTTP_200_OK,
        payload=jsonable_encoder(
            Envelope[PresignedLink](data=PresignedLink(link=TypeAdapter(AnyUrl).validate_python(faker.image_url())))
        ),
        repeat=True,
    )


@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_read_project_nodes_previews(
    mock_storage_calls: None,
    client: TestClient,
    user_project_with_num_dynamic_services: Callable[[int], Awaitable[ProjectDict]],
    user_role: UserRole,
):
    assert client.app
    project = await user_project_with_num_dynamic_services(3)

    # LIST all node previews
    url = client.app.router["list_project_nodes_previews"].url_for(project_id=project["uuid"])
    response = await client.get(f"{url}")

    data, error = await assert_status(
        response,
        status.HTTP_200_OK,
    )

    assert not error
    assert len(data) == 3

    nodes_previews = TypeAdapter(list[_ProjectNodePreview]).validate_python(data)

    # GET node's preview
    for node_preview in nodes_previews:
        assert f"{node_preview.project_id}" == project["uuid"]

        url = client.app.router["get_project_node_preview"].url_for(
            project_id=project["uuid"], node_id=f"{node_preview.node_id}"
        )

        response = await client.get(f"{url}")
        data, error = await assert_status(
            response,
            status.HTTP_200_OK,
        )

        assert _ProjectNodePreview.model_validate(data) == node_preview


@pytest.mark.parametrize("router_name", ["stop_node", "restart_node", "retrieve_node"])
@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_node_lifecycle_routes_of_foreign_project_are_forbidden(
    router_name: str,
    user_role: UserRole,
    logged_user: UserInfoDict,
    client: TestClient,
    faker: Faker,
    osparc_product_name: str,
    tests_data_dir: Path,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    mocker: MockerFixture,
):
    retrieve_inputs = mocker.patch(
        "simcore_service_webserver.dynamic_scheduler.api.retrieve_inputs", autospec=True, return_value={}
    )
    restart_user_services = mocker.patch(
        "simcore_service_webserver.dynamic_scheduler.api.restart_user_services", autospec=True, return_value=None
    )

    assert client.app
    async with (
        NewUser({}, client.app) as other_user,
        NewProject(
            {"name": "foreign-project"},
            client.app,
            user_id=other_user["id"],
            product_name=osparc_product_name,
            tests_data_dir=tests_data_dir,
        ) as other_project,
    ):
        url = client.app.router[router_name].url_for(project_id=other_project["uuid"], node_id=faker.uuid4())
        response = await client.post(f"{url}", json={})
        await assert_status(response, status.HTTP_403_FORBIDDEN)

    mocked_dynamic_services_interface["dynamic_scheduler.api.stop_dynamic_service"].assert_not_called()
    restart_user_services.assert_not_called()
    retrieve_inputs.assert_not_called()


@pytest.mark.parametrize("router_name", ["stop_node", "restart_node", "retrieve_node"])
@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_node_lifecycle_routes_forbidden_for_read_only_project_member(
    router_name: str,
    user_role: UserRole,
    logged_user: UserInfoDict,
    client: TestClient,
    osparc_product_name: str,
    tests_data_dir: Path,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    mocker: MockerFixture,
):
    retrieve_inputs = mocker.patch(
        "simcore_service_webserver.dynamic_scheduler.api.retrieve_inputs", autospec=True, return_value={}
    )
    restart_user_services = mocker.patch(
        "simcore_service_webserver.dynamic_scheduler.api.restart_user_services", autospec=True, return_value=None
    )

    assert client.app
    async with (
        NewUser({}, client.app) as other_user,
        NewProject(
            {
                "name": "read-only-shared-project",
                "access_rights": {f"{logged_user['primary_gid']}": {"read": True, "write": False, "delete": False}},
            },
            client.app,
            user_id=other_user["id"],
            product_name=osparc_product_name,
            tests_data_dir=tests_data_dir,
        ) as other_project,
    ):
        node_id = next(iter(other_project["workbench"]))
        url = client.app.router[router_name].url_for(project_id=other_project["uuid"], node_id=node_id)
        response = await client.post(f"{url}", json={})
        await assert_status(response, status.HTTP_403_FORBIDDEN)

    mocked_dynamic_services_interface["dynamic_scheduler.api.stop_dynamic_service"].assert_not_called()
    restart_user_services.assert_not_called()
    retrieve_inputs.assert_not_called()


@pytest.mark.parametrize(
    "router_name,expected_status",
    [
        ("stop_node", status.HTTP_202_ACCEPTED),
        ("restart_node", status.HTTP_204_NO_CONTENT),
        ("retrieve_node", status.HTTP_200_OK),
    ],
)
@pytest.mark.parametrize("user_role", [UserRole.GUEST, UserRole.USER])
async def test_node_lifecycle_routes_allowed_for_project_owner(
    router_name: str,
    expected_status: HTTPStatus,
    user_role: UserRole,
    client: TestClient,
    user_project: ProjectDict,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    mocker: MockerFixture,
):
    restart_user_services = mocker.patch(
        "simcore_service_webserver.dynamic_scheduler.api.restart_user_services", autospec=True, return_value=None
    )
    retrieve_inputs = mocker.patch(
        "simcore_service_webserver.dynamic_scheduler.api.retrieve_inputs", autospec=True, return_value={}
    )

    assert client.app
    node_id = next(iter(user_project["workbench"]))
    url = client.app.router[router_name].url_for(project_id=user_project["uuid"], node_id=node_id)
    response = await client.post(f"{url}", json={})
    await assert_status(response, expected_status)

    if router_name == "stop_node":
        async for attempt in AsyncRetrying(
            wait=wait_fixed(0.1),
            stop=stop_after_delay(5),
            retry=retry_if_exception_type(AssertionError),
            reraise=True,
        ):
            with attempt:
                mocked_dynamic_services_interface["dynamic_scheduler.api.stop_dynamic_service"].assert_called_once()
    elif router_name == "restart_node":
        restart_user_services.assert_called_once_with(client.app, node_id=UUID(node_id))
    else:
        retrieve_inputs.assert_called_once_with(client.app, UUID(node_id), [])


@pytest.mark.parametrize("router_name", ["start_node", "stop_node", "restart_node", "retrieve_node"])
@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_node_lifecycle_routes_raise_if_called_with_node_not_in_project(
    router_name: str,
    user_role: UserRole,
    client: TestClient,
    user_project: ProjectDict,
    faker: Faker,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    mocker: MockerFixture,
):
    retrieve_inputs = mocker.patch(
        "simcore_service_webserver.dynamic_scheduler.api.retrieve_inputs", autospec=True, return_value={}
    )
    restart_user_services = mocker.patch(
        "simcore_service_webserver.dynamic_scheduler.api.restart_user_services", autospec=True, return_value=None
    )

    assert client.app
    url = client.app.router[router_name].url_for(project_id=user_project["uuid"], node_id=faker.uuid4())
    response = await client.post(f"{url}", json={})
    await assert_status(response, status.HTTP_404_NOT_FOUND)

    mocked_dynamic_services_interface["dynamic_scheduler.api.run_dynamic_service"].assert_not_called()
    mocked_dynamic_services_interface["dynamic_scheduler.api.stop_dynamic_service"].assert_not_called()
    restart_user_services.assert_not_called()
    retrieve_inputs.assert_not_called()


@pytest.mark.parametrize("router_name", ["start_node", "stop_node", "restart_node", "retrieve_node"])
@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_node_lifecycle_routes_raise_if_called_with_node_from_another_project(
    router_name: str,
    user_role: UserRole,
    client: TestClient,
    user_project: ProjectDict,
    faker: Faker,
    osparc_product_name: str,
    tests_data_dir: Path,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    mocker: MockerFixture,
):
    retrieve_inputs = mocker.patch(
        "simcore_service_webserver.dynamic_scheduler.api.retrieve_inputs", autospec=True, return_value={}
    )
    restart_user_services = mocker.patch(
        "simcore_service_webserver.dynamic_scheduler.api.restart_user_services", autospec=True, return_value=None
    )

    assert client.app
    other_node_id = faker.uuid4()
    async with (
        NewUser({}, client.app) as other_user,
        NewProject(
            {
                "name": "other-project",
                "workbench": {
                    other_node_id: {
                        "key": "simcore/services/dynamic/other-project-service",
                        "version": "1.0.0",
                        "label": "other-project-node",
                    }
                },
            },
            client.app,
            user_id=other_user["id"],
            product_name=osparc_product_name,
            tests_data_dir=tests_data_dir,
        ) as other_project,
    ):
        # the node exists but belongs to another project: a membership check that
        # ignored project_id would let it through and dispatch to that other service
        node_id = next(iter(other_project["workbench"]))
        assert node_id == other_node_id
        url = client.app.router[router_name].url_for(project_id=user_project["uuid"], node_id=node_id)
        response = await client.post(f"{url}", json={})
        await assert_status(response, status.HTTP_404_NOT_FOUND)

    mocked_dynamic_services_interface["dynamic_scheduler.api.run_dynamic_service"].assert_not_called()
    mocked_dynamic_services_interface["dynamic_scheduler.api.stop_dynamic_service"].assert_not_called()
    restart_user_services.assert_not_called()
    retrieve_inputs.assert_not_called()
