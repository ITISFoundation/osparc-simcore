# pylint: disable=redefined-outer-name
# pylint: disable=too-many-arguments
# pylint: disable=unused-argument
# pylint: disable=unused-variable

import asyncio
import contextlib
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack
from copy import deepcopy
from http import HTTPStatus
from pathlib import Path
from typing import Any, Final
from unittest import mock

import pytest
import socketio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from aioresponses import aioresponses
from celery_library.async_jobs import AsyncJobResultUpdate
from common_library.json_serialization import json_dumps
from faker import Faker
from models_library.api_schemas_async_jobs.async_jobs import AsyncJobStatus
from models_library.api_schemas_directorv2.dynamic_services import DynamicServiceGet
from models_library.api_schemas_long_running_tasks.base import TaskProgress
from models_library.progress_bar import ProgressReport
from models_library.projects_nodes import Node
from models_library.projects_nodes_io import NodeID
from models_library.projects_state import ProjectState
from models_library.services_resources import (
    SERVICE_RESOURCES_DICT_EXAMPLES,
    ServiceResourcesDict,
)
from models_library.users import UserID
from pydantic import TypeAdapter
from pytest_mock import MockerFixture
from pytest_simcore.helpers.assert_checks import assert_status
from pytest_simcore.helpers.monkeypatch_envs import setenvs_from_dict
from pytest_simcore.helpers.typing_env import EnvVarsDict
from pytest_simcore.helpers.webserver_parametrizations import SocketHandlers
from pytest_simcore.helpers.webserver_projects import NewProject, delete_all_projects
from pytest_simcore.helpers.webserver_users import UserInfoDict
from settings_library.catalog import CatalogSettings
from simcore_service_webserver.application_settings import get_application_settings
from simcore_service_webserver.catalog.settings import get_plugin_settings
from simcore_service_webserver.db.models import UserRole
from simcore_service_webserver.director_v2 import _director_v2_service
from simcore_service_webserver.projects.models import ProjectDict
from simcore_service_webserver.projects.utils import NodesMap
from simcore_service_webserver.socketio.constants import SOCKET_IO_PROJECT_UPDATED_EVENT


@pytest.fixture
def user_role() -> UserRole:
    """Default for tests that use `logged_user` without parametrizing the role;
    role-parametrized tests override it with their own fixture or mark
    """
    return UserRole.USER


# used by `test_projects_service__copy.py` and `test_projects_service__copy_pricing.py`


@pytest.fixture
def task_progress() -> TaskProgress:
    return TaskProgress.create()


@pytest.fixture
async def storage_subsystem_mock_override(mocker: MockerFixture, faker: Faker) -> None:
    """Mocks `storage_service.copy_data_folders_from_project` used by `clone_project_data`.

    NOTE: this is a DIFFERENT patch target than the `storage_subsystem_mock` fixture
    (which patches `_crud_api_create.copy_data_folders_from_project`, used by `create_project`).
    """
    mock_fn = mocker.patch(
        "simcore_service_webserver.projects._projects_service.storage_service.copy_data_folders_from_project",
        autospec=True,
    )

    async def _mock_copy(
        app: web.Application,
        *,
        source_project: ProjectDict,
        destination_project: ProjectDict,
        nodes_map: NodesMap,
        user_id: UserID,
        product_name: str,
    ):
        yield AsyncJobResultUpdate(
            AsyncJobStatus(
                job_id=faker.uuid4(cast_to=None),
                progress=ProgressReport(actual_value=0),
                done=False,
            )
        )

        async def _mock_result() -> None:
            return None

        yield AsyncJobResultUpdate(
            AsyncJobStatus(
                job_id=faker.uuid4(cast_to=None),
                progress=ProgressReport(actual_value=1),
                done=True,
            ),
            _mock_result(),
        )

    mock_fn.side_effect = _mock_copy


@pytest.fixture
def app_environment(app_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    # NOTE: overrides app_environment
    monkeypatch.setenv("WEBSERVER_GARBAGE_COLLECTOR", "null")
    # with the `with_billed_product` fixture, this decides whether the web-server takes
    # ownership of a node's pricing state
    monkeypatch.setenv("WEBSERVER_CREDIT_COMPUTATION_ENABLED", "1")
    return app_environment | {
        "WEBSERVER_GARBAGE_COLLECTOR": "null",
        "WEBSERVER_CREDIT_COMPUTATION_ENABLED": "1",
    }


@pytest.fixture
def mock_service_resources() -> ServiceResourcesDict:
    return TypeAdapter[ServiceResourcesDict](ServiceResourcesDict).validate_python(
        SERVICE_RESOURCES_DICT_EXAMPLES[0],
    )


@pytest.fixture
def mock_service() -> dict[str, Any]:
    return {
        "name": "File Picker",
        "thumbnail": None,
        "description": "File Picker",
        "classifiers": [],
        "quality": {},
        "access_rights": {
            "1": {"execute_access": True, "write_access": False},
            "4": {"execute_access": True, "write_access": True},
        },
        "key": "simcore/services/frontend/file-picker",
        "version": "1.0.0",
        "integration-version": None,
        "type": "dynamic",
        "badges": None,
        "authors": [
            {
                "name": "Red Pandas",
                "email": "redpandas@wonderland.com",
                "affiliation": None,
            }
        ],
        "contact": "redpandas@wonderland.com",
        "inputs": {},
        "outputs": {
            "outFile": {
                "displayOrder": 0,
                "label": "File",
                "description": "Chosen File",
                "type": "data:*/*",
                "fileToKeyMap": None,
                "widget": None,
            }
        },
        "owner": "redpandas@wonderland.com",
    }


@pytest.fixture
def mock_catalog_api(
    mocker: MockerFixture,
    mock_service_resources: ServiceResourcesDict,
    mock_service: dict[str, Any],
) -> dict[str, mock.Mock]:
    return {
        "get_service_resources": mocker.patch(
            "simcore_service_webserver.projects._projects_service.catalog_service.get_service_resources",
            return_value=mock_service_resources,
            autospec=True,
        ),
        "get_service": mocker.patch(
            "simcore_service_webserver.projects._projects_service.catalog_service.get_service",
            return_value=mock_service,
            autospec=True,
        ),
    }


@pytest.fixture
async def shared_project(
    client,
    fake_project,
    logged_user,
    all_group,
    tests_data_dir: Path,
    osparc_product_name: str,
) -> AsyncIterator[ProjectDict]:
    fake_project.update(
        {
            "accessRights": {f"{all_group['gid']}": {"read": True, "write": False, "delete": False}},
        },
    )
    async with NewProject(
        fake_project,
        client.app,
        user_id=logged_user["id"],
        product_name=osparc_product_name,
        tests_data_dir=tests_data_dir,
    ) as project:
        print("-----> added project", project["name"])
        yield project
        print("<----- removed project", project["name"])


@pytest.fixture
async def template_project(
    client,
    fake_project,
    logged_user,
    all_group: dict[str, str],
    tests_data_dir: Path,
    osparc_product_name: str,
    user: UserInfoDict,
) -> AsyncIterator[ProjectDict]:
    project_data = deepcopy(fake_project)
    project_data["name"] = "Fake template"
    project_data["uuid"] = "d4d0eca3-d210-4db6-84f9-63670b07176b"
    project_data["accessRights"] = {str(all_group["gid"]): {"read": True, "write": False, "delete": False}}

    async with NewProject(
        project_data,
        client.app,
        user_id=user["id"],
        product_name=osparc_product_name,
        tests_data_dir=tests_data_dir,
        as_template=True,
    ) as template_project:
        print("-----> added template project", template_project["name"])
        yield template_project
        print("<----- removed template project", template_project["name"])


@pytest.fixture
async def create_template_project(
    client,
    fake_project,
    logged_user,
    all_group: dict[str, str],
    tests_data_dir: Path,
    osparc_product_name: str,
    user: UserInfoDict,
) -> AsyncIterator[Callable[..., Awaitable[ProjectDict]]]:
    created_projects_exit_stack = contextlib.AsyncExitStack()

    async def _creator(**prj_kwargs) -> ProjectDict:
        project_data = deepcopy(fake_project)
        project_data["name"] = "Fake template"
        project_data["uuid"] = "d4d0eca3-d210-4db6-84f9-63670b07176b"
        project_data["accessRights"] = {str(all_group["gid"]): {"read": True, "write": False, "delete": False}}
        project_data |= prj_kwargs

        new_template_project = await created_projects_exit_stack.enter_async_context(
            NewProject(
                project_data,
                client.app,
                user_id=user["id"],
                product_name=osparc_product_name,
                tests_data_dir=tests_data_dir,
                as_template=True,
            )
        )
        print("-----> added template project", new_template_project["name"])
        return new_template_project

    yield _creator
    await created_projects_exit_stack.aclose()
    print("<---- removed all created template projects")


@pytest.fixture
def fake_services(
    create_dynamic_service_mock: Callable[..., Awaitable[DynamicServiceGet]],
) -> Callable[..., Awaitable[list[DynamicServiceGet]]]:
    async def create_fakes(number_services: int) -> list[DynamicServiceGet]:
        return [await create_dynamic_service_mock() for _ in range(number_services)]

    return create_fakes


@pytest.fixture
async def project_db_cleaner(client: TestClient):
    assert client.app
    yield
    await delete_all_projects(client.app)


@pytest.fixture
async def mocked_director_v2(
    director_v2_service_mock: aioresponses,
    mocker: MockerFixture,
) -> mock.AsyncMock:
    return mocker.patch(
        f"{_director_v2_service.__name__}.computations.batch_get_computations_latest_states",
        spec=True,
        return_value=[],
    )


@pytest.fixture()
def assert_get_same_project_caller() -> Callable:
    async def _assert_it(
        client,
        project: dict,
        expected: HTTPStatus,
    ) -> dict:
        # GET /v0/projects/{project_id} with a project owned by user
        url = client.app.router["get_project"].url_for(project_id=project["uuid"])
        resp = await client.get(f"{url}")
        data, error = await assert_status(resp, expected)

        if not error:
            project_state = data.pop("state")
            assert data == project
            assert ProjectState(**project_state)
        return data

    return _assert_it


@pytest.fixture
def disable_max_number_of_running_dynamic_nodes(
    app_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> dict[str, str]:
    monkeypatch.setenv("PROJECTS_MAX_NUM_RUNNING_DYNAMIC_NODES", "0")
    return app_environment | {"PROJECTS_MAX_NUM_RUNNING_DYNAMIC_NODES": "0"}


@pytest.fixture
def max_amount_of_auto_started_dyn_services(client: TestClient) -> int:
    assert client.app
    projects_settings = get_application_settings(client.app).WEBSERVER_PROJECTS
    assert projects_settings
    return projects_settings.PROJECTS_MAX_NUM_RUNNING_DYNAMIC_NODES


@pytest.fixture
async def user_project_with_num_dynamic_services(
    client: TestClient,
    logged_user: UserInfoDict,
    tests_data_dir: Path,
    osparc_product_name: str,
    faker: Faker,
) -> AsyncIterator[Callable[[int], Awaitable[ProjectDict]]]:
    async with AsyncExitStack() as stack:

        async def _creator(num_dyn_services: int) -> ProjectDict:
            assert num_dyn_services <= 50, "to avoid too long test execution time"

            project_data = {
                "workbench": {
                    faker.uuid4(): {
                        "key": f"simcore/services/dynamic/{faker.pystr().lower()}",
                        "version": faker.numerify("#.#.#"),
                        "label": faker.name(),
                    }
                    for _ in range(num_dyn_services)
                }
            }

            project = await stack.enter_async_context(
                NewProject(
                    project_data,
                    client.app,
                    user_id=logged_user["id"],
                    product_name=osparc_product_name,
                    tests_data_dir=tests_data_dir,
                ),
            )
            print("-----> added project", project["name"])
            assert "workbench" in project
            dynamic_services = list(
                filter(
                    lambda service: "/dynamic/" in service["key"],
                    project["workbench"].values(),
                )
            )
            assert len(dynamic_services) == num_dyn_services

            return project

        yield _creator
    print("<----- cleaned up projects")


@pytest.fixture
def mock_catalog_service_api_responses(client, aioresponses_mocker):
    settings: CatalogSettings = get_plugin_settings(client.app)
    url_pattern = re.compile(f"^{settings.base_url}+/.*$")

    aioresponses_mocker.get(
        url_pattern,
        payload={},
        repeat=True,
    )
    aioresponses_mocker.post(
        url_pattern,
        payload={"data": {}},
        repeat=True,
    )
    aioresponses_mocker.put(
        url_pattern,
        payload={"data": {}},
        repeat=True,
    )
    aioresponses_mocker.patch(
        url_pattern,
        payload={"data": {}},
        repeat=True,
    )
    aioresponses_mocker.delete(
        url_pattern,
        repeat=True,
    )


@pytest.fixture
def mock_get_total_project_dynamic_nodes_creation_interval(
    mocker: MockerFixture,
) -> None:
    _VERY_LONG_LOCK_TIMEOUT_S: Final[float] = 300
    mocker.patch(
        "simcore_service_webserver.projects._projects_service._nodes_service"
        ".get_total_project_dynamic_nodes_creation_interval",
        return_value=_VERY_LONG_LOCK_TIMEOUT_S,
    )


@pytest.fixture
def workbench_db_column() -> dict[str, Any]:
    return {
        "13220a1d-a569-49de-b375-904301af9295": {
            "key": "simcore/services/comp/itis/sleeper",
            "version": "2.1.4",
            "label": "sleeper",
            "inputs": {
                "input_2": {
                    "nodeUuid": "38a0d401-af4b-4ea7-ab4c-5005c712a546",
                    "output": "out_1",
                },
                "input_3": False,
                "input_4": 0,
            },
            "inputsUnits": {},
            "inputNodes": ["38a0d401-af4b-4ea7-ab4c-5005c712a546"],
            "parent": None,
            "thumbnail": "",
        },
        "38a0d401-af4b-4ea7-ab4c-5005c712a546": {
            "key": "simcore/services/frontend/parameter/integer",
            "version": "1.0.0",
            "label": "X",
            "inputs": {},
            "inputsUnits": {},
            "inputNodes": [],
            "parent": None,
            "thumbnail": "",
            "outputs": {"out_1": 43},
            "runHash": None,
        },
        "08d15a6c-ae7b-4ea1-938e-4ce81a360ffa": {
            "key": "simcore/services/comp/itis/sleeper",
            "version": "2.1.4",
            "label": "sleeper_2",
            "inputs": {
                "input_2": 2,
                "input_3": {
                    "nodeUuid": "7bf0741f-bae4-410b-b662-fc34b47c27c9",
                    "output": "out_1",
                },
                "input_4": {
                    "nodeUuid": "fc48252a-9dbb-4e07-bf9a-7af65a18f612",
                    "output": "out_1",
                },
            },
            "inputsUnits": {},
            "inputNodes": [
                "fc48252a-9dbb-4e07-bf9a-7af65a18f612",
                "7bf0741f-bae4-410b-b662-fc34b47c27c9",
            ],
            "parent": None,
            "thumbnail": "",
            "state": {"currentStatus": "SUCCESS"},
            "progress": 100,
            "outputs": {
                "output_1": {
                    "store": 0,
                    "path": "e08316a8-5afc-11ed-bab7-02420a00002b/"
                    "08d15a6c-ae7b-4ea1-938e-4ce81a360ffa/single_number.txt",
                    "eTag": "1679091c5a880faf6fb5e6087eb1b2dc",
                },
                "output_2": 6,
            },
            "runHash": "5d55ebe569aa0abeb5287104dc5989eabc755f160c9a5c9a1cc783fe1e058b66",
        },
        "fc48252a-9dbb-4e07-bf9a-7af65a18f612": {
            "key": "simcore/services/frontend/parameter/integer",
            "version": "1.0.0",
            "label": "Z",
            "inputs": {},
            "inputsUnits": {},
            "inputNodes": [],
            "parent": None,
            "thumbnail": "",
            "outputs": {"out_1": 1},
            "runHash": None,
        },
        "7bf0741f-bae4-410b-b662-fc34b47c27c9": {
            "key": "simcore/services/frontend/parameter/boolean",
            "version": "1.0.0",
            "label": "on",
            "inputs": {},
            "inputsUnits": {},
            "inputNodes": [],
            "parent": None,
            "thumbnail": "",
            "outputs": {"out_1": False},
            "runHash": None,
        },
        "09fd512e-0768-44ca-81fa-0cecab74ec1a": {
            "key": "simcore/services/frontend/iterator-consumer/probe/integer",
            "version": "1.0.0",
            "label": "Random sleep interval_2",
            "inputs": {
                "in_1": {
                    "nodeUuid": "13220a1d-a569-49de-b375-904301af9295",
                    "output": "output_2",
                }
            },
            "inputsUnits": {},
            "inputNodes": ["13220a1d-a569-49de-b375-904301af9295"],
            "parent": None,
            "thumbnail": "",
        },
        "76f607b4-8761-4f96-824d-cab670bc45f5": {
            "key": "simcore/services/frontend/iterator-consumer/probe/integer",
            "version": "1.0.0",
            "label": "Random sleep interval",
            "inputs": {
                "in_1": {
                    "nodeUuid": "08d15a6c-ae7b-4ea1-938e-4ce81a360ffa",
                    "output": "output_2",
                }
            },
            "inputsUnits": {},
            "inputNodes": ["08d15a6c-ae7b-4ea1-938e-4ce81a360ffa"],
            "parent": None,
            "thumbnail": "",
        },
    }


@pytest.fixture
def workbench(workbench_db_column: dict[str, Any]) -> dict[NodeID, Node]:
    # convert to  model
    return TypeAdapter(dict[NodeID, Node]).validate_python(workbench_db_column)


@pytest.fixture
def max_number_of_user_sessions(faker: Faker) -> int:
    """Number of users that may open a project concurrently.

    A project locks once RTC_MAX_NUMBER_OF_USERS sessions have it open, so the
    tests using this fixture assume at least two: the first user to open it
    expects it unlocked. with_enabled_rtc_collaboration_limited_to_1_user covers
    the single-user case.
    """
    return faker.pyint(min_value=2, max_value=5)


@pytest.fixture
def with_disabled_rtc_collaboration(
    app_environment: EnvVarsDict,  # ensure pre-app startup envs
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setenvs_from_dict(
        monkeypatch,
        {"WEBSERVER_REALTIME_COLLABORATION": "null"},
    )


@pytest.fixture
def with_enabled_rtc_collaboration(
    app_environment: EnvVarsDict,  # ensure pre-app startup envs
    monkeypatch: pytest.MonkeyPatch,
    max_number_of_user_sessions: int,
) -> None:
    setenvs_from_dict(
        monkeypatch,
        {"WEBSERVER_REALTIME_COLLABORATION": json_dumps({"RTC_MAX_NUMBER_OF_USERS": max_number_of_user_sessions})},
    )


@pytest.fixture
def with_enabled_rtc_collaboration_limited_to_1_user(
    app_environment: EnvVarsDict,  # ensure pre-app startup envs
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setenvs_from_dict(
        monkeypatch,
        {"WEBSERVER_REALTIME_COLLABORATION": json_dumps({"RTC_MAX_NUMBER_OF_USERS": 1})},
    )


@pytest.fixture
async def client_on_running_server_factory(
    client: TestClient,
) -> AsyncIterator[Callable[[], TestClient]]:
    # Creates clients connected to the same server as the reference client
    #
    # Implemented as aihttp_client but creates a client using a running server,
    #  i.e. avoid client.start_server

    assert isinstance(client.server, TestServer)

    clients = []

    def go() -> TestClient:
        cli = TestClient(client.server, loop=asyncio.get_event_loop())
        assert client.server.started
        # AVOIDS client.start_server
        clients.append(cli)
        return cli

    yield go

    async def close_client_but_not_server(cli: TestClient) -> None:
        # pylint: disable=protected-access
        if not cli._closed:  # noqa: SLF001
            for resp in cli._responses:  # noqa: SLF001
                resp.close()
            for ws in cli._websockets:  # noqa: SLF001
                await ws.close()
            await cli._session.close()  # noqa: SLF001
            cli._closed = True  # noqa: SLF001

    async def finalize():
        while clients:
            await close_client_but_not_server(clients.pop())

    await finalize()


@pytest.fixture
async def create_socketio_connection_with_handlers(
    create_socketio_connection: Callable[[str | None, TestClient | None], Awaitable[tuple[socketio.AsyncClient, str]]],
    mocker: MockerFixture,
) -> Callable[
    [str | None, TestClient],
    Awaitable[tuple[socketio.AsyncClient, str, SocketHandlers]],
]:
    async def _(client_session_id: str | None, client: TestClient) -> tuple[socketio.AsyncClient, str, SocketHandlers]:
        sio, received_client_id = await create_socketio_connection(client_session_id, client)
        assert sio.sid

        event_handlers = SocketHandlers(**{SOCKET_IO_PROJECT_UPDATED_EVENT: mocker.Mock()})

        for event, handler in event_handlers.items():
            sio.on(event, handler=handler)
        return sio, received_client_id, event_handlers

    return _
