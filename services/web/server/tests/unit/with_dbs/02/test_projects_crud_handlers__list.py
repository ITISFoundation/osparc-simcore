# pylint: disable=redefined-outer-name
# pylint: disable=too-many-arguments
# pylint: disable=unused-argument
# pylint: disable=unused-variable

import asyncio
from collections.abc import Awaitable, Callable
from http import HTTPStatus
from math import ceil
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient
from aioresponses import aioresponses
from models_library.api_schemas_directorv2.comp_runs import (
    ComputationRunStateRpcGet,
)
from models_library.products import ProductName
from models_library.projects import ProjectID
from models_library.projects_state import RunningState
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
from simcore_service_webserver._meta import api_version_prefix
from simcore_service_webserver.db.models import UserRole
from simcore_service_webserver.projects.models import ProjectDict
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
    expected: HTTPStatus,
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
    if data:
        assert meta is not None
        # see [api/specs/webserver/openapi-projects.yaml] for defaults
        exp_offset = max(int(query_parameters.get("offset", 0)), 0)
        exp_limit = max(1, min(int(query_parameters.get("limit", 20)), 50))
        assert meta["offset"] == exp_offset
        assert meta["limit"] == exp_limit
        exp_last_page = ceil(meta["total"] / meta["limit"] - 1)
        assert links is not None
        complete_url = client.make_url(url)
        assert links["self"] == str(URL(complete_url).update_query({"offset": exp_offset, "limit": exp_limit}))
        assert links["first"] == str(URL(complete_url).update_query({"offset": 0, "limit": exp_limit}))
        assert links["last"] == str(
            URL(complete_url).update_query({"offset": exp_last_page * exp_limit, "limit": exp_limit})
        )
        if exp_offset <= 0:
            assert links["prev"] is None
        else:
            assert links["prev"] == str(
                URL(complete_url).update_query({"offset": max(exp_offset - exp_limit, 0), "limit": exp_limit})
            )
        if exp_offset >= (exp_last_page * exp_limit):
            assert links["next"] is None
        else:
            assert links["next"] == str(
                URL(complete_url).update_query(
                    {
                        "offset": min(exp_offset + exp_limit, exp_last_page * exp_limit),
                        "limit": exp_limit,
                    }
                )
            )
    else:
        assert meta is None
        assert links is None
    return data, meta, links


def standard_user_role() -> tuple[str, tuple[UserRole, ExpectedResponse]]:
    all_roles = standard_role_response()

    return (all_roles[0], [pytest.param(*all_roles[1][2], id="standard user role")])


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
    """Paging past the last page returns an empty page

    Regression: with offset >= total the response builder raised a ValidationError
    in PageMetaInfoLimitOffset and the middleware logged HTTP 500.
    """
    assert client.app
    async with NewProject(
        {"name": "offset-past-total"},
        client.app,
        user_id=logged_user["id"],
        product_name=osparc_product_name,
        tests_data_dir=tests_data_dir,
    ):
        url = client.app.router["list_projects"].url_for().with_query({"limit": 10, "offset": 1})
        resp = await client.get(f"{url}")
        data, _, meta, links = await assert_status(resp, expected.ok, include_meta=True, include_links=True)

    assert data == []
    assert meta == {"total": 1, "count": 0, "limit": 10, "offset": 1}
    complete_url = client.make_url(url)
    assert links["self"] == f"{URL(complete_url).update_query({'offset': 1, 'limit': 10})}"
    assert links["first"] == f"{URL(complete_url).update_query({'offset': 0, 'limit': 10})}"
    assert links["prev"] == f"{URL(complete_url).update_query({'offset': 0, 'limit': 10})}"
    assert links["next"] is None
    assert links["last"] == f"{URL(complete_url).update_query({'offset': 0, 'limit': 10})}"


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
                query_parameters=(next_link.query if next_link else default_query_parameter),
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
