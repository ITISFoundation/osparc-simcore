# pylint: disable=redefined-outer-name
# pylint: disable=too-many-arguments
# pylint: disable=unused-argument
# pylint: disable=unused-variable

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from http import HTTPStatus
from math import ceil
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
import sqlalchemy.event as sa_event
from _projects_list_common import assert_page_meta_and_links
from aiohttp import web
from aiohttp.test_utils import TestClient
from aioresponses import aioresponses
from models_library.api_schemas_directorv2.comp_runs import (
    ComputationRunStateRpcGet,
)
from models_library.products import ProductName
from models_library.projects import ProjectID
from models_library.projects_state import RunningState
from models_library.users import UserID
from pytest_simcore.helpers.assert_checks import assert_status
from pytest_simcore.helpers.webserver_parametrizations import (
    ExpectedResponse,
    MockedStorageSubsystem,
    standard_role_response,
)
from pytest_simcore.helpers.webserver_projects import NewProject
from pytest_simcore.helpers.webserver_users import NewUser, UserInfoDict
from servicelib.aiohttp import status
from servicelib.rabbitmq import RabbitMQRPCClient
from settings_library.redis import RedisSettings
from simcore_postgres_database.models.projects import projects
from simcore_service_webserver._meta import api_version_prefix
from simcore_service_webserver.db.models import UserRole
from simcore_service_webserver.db.plugin import get_asyncpg_engine
from simcore_service_webserver.projects.models import ProjectDict
from simcore_service_webserver.users import users_service
from simcore_service_webserver.utils import to_datetime
from yarl import URL

pytest_simcore_core_services_selection = [
    "postgres",
    "redis",
    "rabbit",
]


@pytest.fixture
def mock_batch_get_computations_latest_states(
    mocked_director_v2: AsyncMock,
) -> AsyncMock:
    async def _list_latest_states(
        _rabbitmq_rpc_client: RabbitMQRPCClient,
        *,
        project_ids: list[ProjectID],
    ) -> list[ComputationRunStateRpcGet]:
        return (
            [
                ComputationRunStateRpcGet(
                    project_uuid=project_ids[0],
                    state=RunningState.SUCCESS,
                )
            ]
            if project_ids
            else []
        )

    mocked_director_v2.side_effect = _list_latest_states
    return mocked_director_v2


def assert_replaced(current_project, update_data):
    def _extract(dikt, keys):
        return {k: dikt[k] for k in keys}

    modified = [
        "lastChangeDate",
    ]
    keep = [k for k in update_data if k not in modified]

    assert _extract(current_project, keep) == _extract(update_data, keep)

    k = "lastChangeDate"
    assert to_datetime(update_data[k]) < to_datetime(current_project[k])


async def _list_projects(
    client,
    expected: int,
    query_parameters: dict | None = None,
    expected_error_msg: str | None = None,
    expected_error_code: str | None = None,
) -> tuple[list[dict], dict[str, Any], dict[str, Any]]:
    if not query_parameters:
        query_parameters = {}
    # GET /v0/projects
    url = client.app.router["list_projects"].url_for()
    assert f"{url}" == f"/{api_version_prefix}/projects"
    if query_parameters:
        url = url.with_query(**query_parameters)

    resp = await client.get(f"{url}")
    data, _errors, meta, links = await assert_status(
        resp,
        expected,
        expected_msg=expected_error_msg,
        expected_error_code=expected_error_code,
        include_meta=True,
        include_links=True,
    )
    if data is not None:
        assert meta is not None
        assert links is not None
        assert_page_meta_and_links(meta, links, client.make_url(url), query_parameters)
    else:
        assert meta is None
        assert links is None
    return cast("list[dict]", data), meta, links


def standard_user_role() -> tuple[str, list[pytest.ParameterSet]]:
    all_roles = standard_role_response()

    return (all_roles[0], [pytest.param(*all_roles[1][2], id="standard user role")])


@asynccontextmanager
async def _captured_statements(app: web.Application) -> AsyncIterator[list[str]]:
    """Spies on the SQL statements really executed by the web-server engine in the block"""
    statements: list[str] = []

    def _capture(
        conn: object,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        statements.append(statement)

    engine = get_asyncpg_engine(app)
    sa_event.listen(engine.sync_engine, "before_cursor_execute", _capture)
    try:
        yield statements
    finally:
        sa_event.remove(engine.sync_engine, "before_cursor_execute", _capture)


async def _create_tag(client: TestClient, name: str) -> int:
    response = await client.post(
        client.app.router["create_tag"].url_for(),
        json={"name": name, "color": "#336699"},
    )
    assert response.status == status.HTTP_201_CREATED, await response.text()
    body = await response.json()
    return body["data"]["id"]


@pytest.mark.parametrize(*standard_user_role())
async def test_list_projects_fetches_tags_and_owner_emails_as_batch_queries(
    use_in_memory_redis: RedisSettings,
    mock_dynamic_scheduler: None,
    client: TestClient,
    logged_user: dict[str, Any],
    primary_group: dict[str, str],
    expected: ExpectedResponse,
    osparc_product_name: ProductName,
    storage_subsystem_mock: MockedStorageSubsystem,
    director_v2_service_mock: aioresponses,
    project_db_cleaner: None,
    mock_batch_get_computations_latest_states: AsyncMock,
    tests_data_dir: Path,
):
    assert client.app

    red_tag_id = await _create_tag(client, "red tag")
    blue_tag_id = await _create_tag(client, "blue tag")

    async with AsyncExitStack() as stack:
        tags_by_project: dict[ProjectID, list[int]] = {}
        for index, tag_ids_of_project in enumerate([(red_tag_id, blue_tag_id), (blue_tag_id,), []]):
            project = await stack.enter_async_context(
                NewProject(
                    {"name": f"tagged-{index}"},
                    client.app,
                    user_id=logged_user["id"],
                    product_name=osparc_product_name,
                    tests_data_dir=tests_data_dir,
                )
            )
            for tag_id in tag_ids_of_project:
                response = await client.post(
                    client.app.router["add_project_tag"].url_for(project_uuid=project["uuid"], tag_id=f"{tag_id}")
                )
                await assert_status(response, status.HTTP_200_OK)
            tags_by_project[ProjectID(project["uuid"])] = list(tag_ids_of_project)

        async with _captured_statements(client.app) as statements:
            data, _, _ = await _list_projects(client, expected.ok)

    # regression guard for the N+1 removal: one tags query and one owner-email
    # query per page, whatever the page size; the statements are spied on the
    # real engine (no mocking) and the payload correctness is asserted below
    assert len([s for s in statements if "projects_tags" in s]) == 1
    assert len([s for s in statements if "users.email" in s]) == 1

    assert {ProjectID(p["uuid"]) for p in data} == set(tags_by_project)
    for project in data:
        assert sorted(tags_by_project[ProjectID(project["uuid"])]) == sorted(project["tags"])
        assert project["prjOwner"] == logged_user["email"]


@pytest.mark.parametrize(*standard_user_role())
async def test_list_projects_uses_legacy_placeholder_for_missing_owner(
    use_in_memory_redis: RedisSettings,
    mock_dynamic_scheduler: None,
    client: TestClient,
    logged_user: dict[str, Any],
    primary_group: dict[str, str],
    expected: ExpectedResponse,
    osparc_product_name: ProductName,
    storage_subsystem_mock: MockedStorageSubsystem,
    director_v2_service_mock: aioresponses,
    project_db_cleaner: None,
    mock_batch_get_computations_latest_states: AsyncMock,
    tests_data_dir: Path,
):
    assert client.app

    async with NewProject(
        {"name": "orphaned-null-owner"},
        client.app,
        user_id=logged_user["id"],
        product_name=osparc_product_name,
        tests_data_dir=tests_data_dir,
    ) as project_null_owner:
        # simulate an owner-less project (prj_owner is nullable, FK to users.id)
        engine = get_asyncpg_engine(client.app)
        async with engine.begin() as conn:
            await conn.execute(
                projects.update().where(projects.c.uuid == f"{project_null_owner['uuid']}").values(prj_owner=None)
            )

        data, _, _ = await _list_projects(client, expected.ok)

    emails_by_uuid = {ProjectID(p["uuid"]): p["prjOwner"] for p in data}
    assert emails_by_uuid[ProjectID(project_null_owner["uuid"])] == "not_a_user@unknown.com"


async def test_get_users_emails_legacy_maps_unknown_and_missing_users(
    client: TestClient,
    logged_user: dict[str, Any],
):
    assert client.app
    real_user_id = UserID(logged_user["id"])

    emails = await users_service.get_users_emails_legacy(client.app, [None, real_user_id, UserID(999_999)])

    assert emails[None] == "not_a_user@unknown.com"
    assert emails[real_user_id] == logged_user["email"]
    assert emails[UserID(999_999)] == "Unknown"


@pytest.mark.parametrize(
    "limit, offset, expected_error_msg",
    [
        (-7, 0, "Input should be greater than or equal to 1"),
        (0, 0, "Input should be greater than or equal to 1"),
        (43, -2, "Input should be greater than or equal to 0"),
    ],
)
@pytest.mark.parametrize(*standard_user_role())
async def test_list_projects_with_invalid_pagination_parameters(
    client: TestClient,
    logged_user: dict[str, Any],
    primary_group: dict[str, str],
    expected: ExpectedResponse,
    storage_subsystem_mock,
    director_v2_service_mock: aioresponses,
    project_db_cleaner,
    limit: int,
    offset: int,
    expected_error_msg: str,
):
    await _list_projects(
        client,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        query_parameters={"limit": limit, "offset": offset},
        expected_error_msg=expected_error_msg,
        expected_error_code="greater_than_equal",
    )


@pytest.mark.parametrize(*standard_user_role())
async def test_list_projects_offset_past_total_returns_empty_page(
    use_in_memory_redis: RedisSettings,
    mock_dynamic_scheduler: None,
    client: TestClient,
    logged_user: dict[str, Any],
    primary_group: dict[str, str],
    osparc_product_name: ProductName,
    expected: ExpectedResponse,
    storage_subsystem_mock: MockedStorageSubsystem,
    director_v2_service_mock: aioresponses,
    project_db_cleaner: None,
    mock_batch_get_computations_latest_states: AsyncMock,
    tests_data_dir: Path,
):
    """An offset at or beyond total is a valid empty page, not an error

    Totals change between requests, so a client can page past the end.
    """
    assert client.app
    async with NewProject(
        {"name": "offset-past-total"},
        client.app,
        user_id=logged_user["id"],
        product_name=osparc_product_name,
        tests_data_dir=tests_data_dir,
    ):
        data, meta, _ = await _list_projects(
            client,
            expected.ok,
            query_parameters={"limit": 10, "offset": 1},
        )

    assert data == []
    assert meta == {"total": 1, "count": 0, "limit": 10, "offset": 1}


@pytest.mark.parametrize("limit", [7, 20, 43])
@pytest.mark.parametrize(*standard_user_role())
async def test_list_projects_with_pagination(
    use_in_memory_redis: RedisSettings,
    mock_dynamic_scheduler: None,
    client: TestClient,
    logged_user: dict[str, Any],
    primary_group: dict[str, str],
    expected: ExpectedResponse,
    storage_subsystem_mock,
    director_v2_service_mock: aioresponses,
    project_db_cleaner,
    limit: int,
    mock_batch_get_computations_latest_states: AsyncMock,
    request_create_project: Callable[..., Awaitable[ProjectDict]],
):
    NUM_PROJECTS = 60
    # let's create a few projects here
    created_projects = await asyncio.gather(
        *[
            request_create_project(client, expected.accepted, expected.created, logged_user, primary_group)
            for i in range(NUM_PROJECTS)
        ]
    )
    if expected.created == status.HTTP_201_CREATED:
        assert len(created_projects) == NUM_PROJECTS
        NUMBER_OF_CALLS = ceil(NUM_PROJECTS / limit)
        next_link = None
        default_query_parameter = {"limit": limit}
        projects = []
        for _ in range(NUMBER_OF_CALLS):
            print(
                "calling in with query",
                next_link.query if next_link else default_query_parameter,
            )
            data, meta, links = await _list_projects(
                client,
                expected.ok,
                query_parameters=(dict(next_link.query) if next_link else default_query_parameter),
            )
            print("...received [", meta, "]")
            assert len(data) == meta["count"]
            assert meta["count"] == min(limit, NUM_PROJECTS - len(projects))
            assert meta["limit"] == limit
            rpc_call = mock_batch_get_computations_latest_states.await_args_list[-1]
            assert {f"{project_id}" for project_id in rpc_call.kwargs["project_ids"]} == {
                project["uuid"] for project in data
            }
            state_by_project = {project["uuid"]: project["state"]["state"]["value"] for project in data}
            assert state_by_project[f"{rpc_call.kwargs['project_ids'][0]}"] == RunningState.SUCCESS
            assert set(state_by_project.values()) <= {
                RunningState.NOT_STARTED,
                RunningState.SUCCESS,
            }
            projects.extend(data)
            next_link = URL(links["next"]) if links["next"] is not None else None

        assert len(projects) == len(created_projects)
        assert mock_batch_get_computations_latest_states.await_count == NUMBER_OF_CALLS
        assert {prj["uuid"] for prj in projects} == {prj["uuid"] for prj in created_projects}


@pytest.mark.parametrize("user_role", [UserRole.GUEST])
async def test_guest_user_lists_and_accesses_owned_or_published_projects(
    client: TestClient,
    logged_user: UserInfoDict,
    osparc_product_name: ProductName,
    tests_data_dir,
    director_v2_service_mock: aioresponses,
    mocked_dynamic_services_interface,
):
    """GUEST users can access owned projects or published templates, but not non-published shared projects."""
    assert client.app

    async with (
        # Create a project owned by the GUEST user
        NewProject(
            {"name": "guest-owned-project"},
            client.app,
            user_id=logged_user["id"],
            product_name=osparc_product_name,
            tests_data_dir=tests_data_dir,
        ) as guest_project,
        # Create another (regular) user and their project, shared with the GUEST's primary group
        NewUser(
            {"role": UserRole.USER.name},
            client.app,
        ) as other_user,
        NewProject(
            {
                "name": "other-user-project",
                "access_rights": {
                    str(logged_user["primary_gid"]): {
                        "read": True,
                        "write": True,
                        "delete": False,
                    }
                },
            },
            client.app,
            user_id=other_user["id"],
            product_name=osparc_product_name,
            tests_data_dir=tests_data_dir,
        ) as other_project,
        NewProject(
            {
                "name": "published-template-project",
                "published": True,
                "access_rights": {
                    "1": {
                        "read": True,
                        "write": False,
                        "delete": False,
                    }
                },
            },
            client.app,
            user_id=other_user["id"],
            product_name=osparc_product_name,
            tests_data_dir=tests_data_dir,
            as_template=True,
        ) as published_template_project,
    ):
        # GUEST listing should include owned and published-template projects
        data, _, _ = await _list_projects(client, HTTPStatus(status.HTTP_200_OK))
        project_uuids = {p["uuid"] for p in data}
        assert guest_project["uuid"] in project_uuids
        assert published_template_project["uuid"] in project_uuids
        assert other_project["uuid"] not in project_uuids, (
            "GUEST must not see non-published projects they don't own, even if shared"
        )

        # GUEST can GET their own project
        url = client.app.router["get_project"].url_for(project_id=guest_project["uuid"])
        resp = await client.get(f"{url}")
        await assert_status(resp, status.HTTP_200_OK)

        # GUEST can GET a published template project
        url = client.app.router["get_project"].url_for(project_id=published_template_project["uuid"])
        resp = await client.get(f"{url}")
        await assert_status(resp, status.HTTP_200_OK)

        # GUEST cannot GET a non-published project owned by another user even if shared with them
        url = client.app.router["get_project"].url_for(project_id=other_project["uuid"])
        resp = await client.get(f"{url}")
        await assert_status(resp, status.HTTP_403_FORBIDDEN)
