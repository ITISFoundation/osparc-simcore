# pylint: disable=protected-access
# pylint: disable=redefined-outer-name
# pylint: disable=too-many-arguments
# pylint: disable=too-many-statements
# pylint: disable=unused-argument
# pylint: disable=unused-variable

import asyncio
import uuid as uuidlib
from collections.abc import Awaitable, Callable, Iterator
from http import HTTPStatus
from math import ceil
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
import sqlalchemy as sa
from aiohttp import web
from aiohttp.test_utils import TestClient
from aioresponses import aioresponses
from deepdiff import DeepDiff
from faker import Faker
from models_library.api_schemas_directorv2.dynamic_services import (
    GetProjectInactivityResponse,
)
from models_library.api_schemas_webserver.projects import ProjectStateOutputSchema
from models_library.products import ProductName
from models_library.projects_state import RunningState
from models_library.shared_user_preferences import DefaultStudyTagIdsFrontendUserPreference
from models_library.users import UserID
from pydantic import TypeAdapter
from pytest_mock import MockerFixture
from pytest_simcore.helpers.assert_checks import (
    assert_equal_ignoring_none,
    assert_status,
)
from pytest_simcore.helpers.webserver_parametrizations import (
    ExpectedResponse,
    MockedStorageSubsystem,
    standard_role_response,
    standard_user_role_response,
)
from pytest_simcore.helpers.webserver_projects import NewProject
from pytest_simcore.helpers.webserver_users import NewUser, UserInfoDict
from servicelib.aiohttp import status
from servicelib.rest_constants import X_PRODUCT_NAME_HEADER
from settings_library.rabbit import RabbitSettings
from simcore_postgres_database.models.products import products
from simcore_service_webserver._meta import api_version_prefix
from simcore_service_webserver.db.models import UserRole
from simcore_service_webserver.groups._groups_service import get_product_group_for_user
from simcore_service_webserver.groups.exceptions import GroupNotFoundError
from simcore_service_webserver.groups.groups_service import auto_add_user_to_product_group
from simcore_service_webserver.products.products_service import get_product
from simcore_service_webserver.projects.models import ProjectDict
from simcore_service_webserver.projects.projects_permalink_service import (
    ProjectPermalink,
)
from simcore_service_webserver.tags import tags_service
from simcore_service_webserver.tags.schemas import TagGet
from simcore_service_webserver.user_preferences import user_preferences_service
from simcore_service_webserver.utils import to_datetime
from yarl import URL

pytest_simcore_core_services_selection = [
    "postgres",
    "redis",
    "rabbit",
]

API_PREFIX = "/" + api_version_prefix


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


async def _list_and_assert_projects(
    client: TestClient,
    expected: HTTPStatus,
    query_parameters: dict | None = None,
    headers: dict | None = None,
    expected_error_msg: str | None = None,
    expected_error_code: str | None = None,
) -> tuple[list[ProjectDict], dict[str, Any], dict[str, Any]]:
    if not query_parameters:
        query_parameters = {}

    # GET /v0/projects
    assert client.app
    url = client.app.router["list_projects"].url_for()
    assert str(url) == API_PREFIX + "/projects"
    if query_parameters:
        url = url.with_query(**query_parameters)

    if headers is None:
        headers = {}

    resp = await client.get(f"{url}", headers=headers)
    data, errors, meta, links = await assert_status(
        resp,
        expected,
        expected_msg=expected_error_msg,
        expected_error_code=expected_error_code,
        include_meta=True,
        include_links=True,
    )
    if data is not None:
        assert errors is None
        assert meta is not None
        assert isinstance(data, list)

        # see [api/specs/webserver/openapi-projects.yaml] for defaults
        exp_offset = max(int(query_parameters.get("offset", 0)), 0)
        exp_limit = max(1, min(int(query_parameters.get("limit", 20)), 50))
        assert meta["offset"] == exp_offset
        assert meta["limit"] == exp_limit
        exp_last_page = max(ceil(meta["total"] / meta["limit"] - 1), 0)
        assert links is not None
        complete_url = client.make_url(f"{url}")
        assert links["self"] == str(URL(complete_url).update_query({"offset": exp_offset, "limit": exp_limit}))
        assert links["first"] == str(URL(complete_url).update_query({"offset": 0, "limit": exp_limit}))
        assert links["last"] == str(
            URL(complete_url).update_query({"offset": exp_last_page * exp_limit, "limit": exp_limit})
        )
        if exp_offset <= 0 or meta["total"] == 0:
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
        assert errors is not None

    return data, meta, links


async def _assert_get_same_project(
    client: TestClient,
    project: dict,
    expected: HTTPStatus,
) -> None:
    # GET /v0/projects/{project_id}

    # with a project owned by user
    assert client.app
    url = client.app.router["get_project"].url_for(project_id=project["uuid"])
    assert str(url) == f"{API_PREFIX}/projects/{project['uuid']}"
    resp = await client.get(f"{url}")
    data, error = await assert_status(resp, expected)

    if not error:
        # Optional fields are not part of reference 'project'
        project_state = data.pop("state")
        project_permalink = data.pop("permalink", None)
        folder_id = data.pop("folderId", None)

        assert not DeepDiff(data, {k: project[k] for k in data}, exclude_paths="root['lastChangeDate']")

        if project_state:
            assert ProjectStateOutputSchema.model_validate(project_state)

        if project_permalink:
            assert ProjectPermalink.model_validate(project_permalink)

        assert folder_id is None


@pytest.mark.parametrize(
    "user_role,expected",
    [
        (UserRole.ANONYMOUS, status.HTTP_401_UNAUTHORIZED),
        (UserRole.GUEST, status.HTTP_200_OK),
        (UserRole.USER, status.HTTP_200_OK),
        (UserRole.TESTER, status.HTTP_200_OK),
    ],
)
async def test_list_projects(  # noqa: PLR0915
    rabbit_settings: RabbitSettings,
    client: TestClient,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    logged_user: dict[str, Any],
    user_project: dict[str, Any],
    template_project: dict[str, Any],
    user_role: UserRole,
    expected: HTTPStatus,
    director_v2_service_mock: aioresponses,
):
    data, *_ = await _list_and_assert_projects(client, expected)

    if data:
        if user_role == UserRole.GUEST:
            assert len(data) == 1
            # ONLY owned project in this fixture setup
            got = data[0]
            project_state = got.pop("state")
            project_permalink = got.pop("permalink", None)
            folder_id = got.pop("folderId")

            assert not DeepDiff(
                got,
                {k: user_project[k] for k in got},
                exclude_paths="root['lastChangeDate']",
            )

            assert ProjectStateOutputSchema(**project_state)
            assert project_permalink is None
            assert folder_id is None
        else:
            assert len(data) == 2

            # template project
            got = data[0]
            project_state = got.pop("state")
            project_permalink = got.pop("permalink")
            folder_id = got.pop("folderId")

            assert not DeepDiff(
                got,
                {k: template_project[k] for k in got},
                exclude_paths="root['lastChangeDate']",
            )

            assert not ProjectStateOutputSchema(**project_state).share_state.locked, "Templates are not locked"
            assert ProjectPermalink.model_validate(project_permalink)

            # standard project
            got = data[1]
            project_state = got.pop("state")
            project_permalink = got.pop("permalink", None)
            folder_id = got.pop("folderId")

            assert not DeepDiff(
                got,
                {k: user_project[k] for k in got},
                exclude_paths="root['lastChangeDate']",
            )

            assert ProjectStateOutputSchema(**project_state)
            assert project_permalink is None
            assert folder_id is None

    # GET /v0/projects?type=user
    data, *_ = await _list_and_assert_projects(client, expected, {"type": "user"})
    if data:
        assert len(data) == 1

        # standard project
        got = data[0]
        project_state = got.pop("state")
        project_permalink = got.pop("permalink", None)
        folder_id = got.pop("folderId")

        assert not DeepDiff(
            got,
            {k: user_project[k] for k in got},
            exclude_paths="root['lastChangeDate']",
        )

        assert not ProjectStateOutputSchema(**project_state).share_state.locked, "Single user does not lock"
        assert project_permalink is None

    # GET /v0/projects?type=template
    # instead /v0/projects/templates ??
    data, *_ = await _list_and_assert_projects(client, expected, {"type": "template"})
    if user_role == UserRole.GUEST:
        assert data == []

    if data:
        assert len(data) == 1

        # template project
        got = data[0]
        project_state = got.pop("state")
        project_permalink = got.pop("permalink")
        folder_id = got.pop("folderId")

        assert not DeepDiff(
            got,
            {k: template_project[k] for k in got},
            exclude_paths="root['lastChangeDate']",
        )
        assert not ProjectStateOutputSchema(**project_state).share_state.locked, "Templates are not locked"
        assert ProjectPermalink.model_validate(project_permalink)


@pytest.fixture(scope="session")
def s4l_product_name() -> ProductName:
    return "s4l"


@pytest.fixture
def s4l_products_db_name(postgres_db: sa.engine.Engine, s4l_product_name: ProductName) -> Iterator[str]:
    with postgres_db.connect() as conn:
        conn.execute(
            products.insert().values(
                name=s4l_product_name,
                host_regex="pytest",
                base_url="https://pytest.com",
                display_name="pytest",
            )
        )

    yield s4l_product_name

    with postgres_db.connect() as conn:
        conn.execute(products.delete().where(products.c.name == s4l_product_name))


@pytest.fixture
def s4l_product_headers(s4l_products_db_name: ProductName) -> dict[str, str]:
    return {X_PRODUCT_NAME_HEADER: s4l_products_db_name}


@pytest.fixture
async def logged_user_registered_in_two_products(
    client: TestClient, logged_user: UserInfoDict, s4l_products_db_name: ProductName
):
    assert client.app
    # registered to osparc
    osparc_product = get_product(client.app, "osparc")
    assert osparc_product.group_id

    group, _ = await get_product_group_for_user(
        # should not raise
        client.app,
        user_id=UserID(logged_user["id"]),
        product_gid=osparc_product.group_id,
    )
    assert group.gid == osparc_product.group_id

    # not registered to s4l
    s4l_product = get_product(client.app, s4l_products_db_name)
    assert s4l_product.group_id

    with pytest.raises(GroupNotFoundError):
        await get_product_group_for_user(
            client.app, user_id=UserID(logged_user["id"]), product_gid=s4l_product.group_id
        )

    # register
    await auto_add_user_to_product_group(
        client.app, user_id=UserID(logged_user["id"]), product_name=s4l_products_db_name
    )

    group, _ = await get_product_group_for_user(
        # should not raise
        client.app,
        user_id=UserID(logged_user["id"]),
        product_gid=s4l_product.group_id,
    )
    assert group.gid == s4l_product.group_id


@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_list_projects_reports_unknown_when_computation_states_are_unavailable(
    client: TestClient,
    logged_user: dict[str, Any],
    mocked_director_v2: mock.AsyncMock,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    user_project: dict[str, Any],
):
    mocked_director_v2.return_value = None

    data, *_ = await _list_and_assert_projects(client, HTTPStatus(status.HTTP_200_OK), {"type": "user"})

    assert len(data) == 1
    assert data[0]["uuid"] == user_project["uuid"]
    assert data[0]["state"]["state"]["value"] == RunningState.UNKNOWN


@pytest.mark.parametrize(
    "user_role,expected",
    [
        (UserRole.USER, status.HTTP_200_OK),
    ],
)
async def test_list_projects_with_inaccessible_services(
    s4l_products_db_name: ProductName,
    client: TestClient,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    logged_user_registered_in_two_products: UserInfoDict,
    user_project: dict[str, Any],
    template_project: dict[str, Any],
    expected: HTTPStatus,
    director_v2_service_mock: aioresponses,
    postgres_db: sa.engine.Engine,
    s4l_product_headers: dict[str, Any],
):
    # use-case 1: calling with correct product name returns 2 projects
    # projects are linked to osparc
    data, *_ = await _list_and_assert_projects(client, expected)
    assert len(data) == 2

    # use-case 2: calling with another product name returns 0 projects
    data, *_ = await _list_and_assert_projects(client, expected, headers=s4l_product_headers)
    assert len(data) == 0


@pytest.mark.parametrize(
    "user_role,expected",
    [
        (UserRole.ANONYMOUS, status.HTTP_401_UNAUTHORIZED),
        (UserRole.GUEST, status.HTTP_200_OK),
        (UserRole.USER, status.HTTP_200_OK),
        (UserRole.TESTER, status.HTTP_200_OK),
    ],
)
async def test_get_project(
    client: TestClient,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    logged_user: UserInfoDict,
    user_project: ProjectDict,
    template_project: ProjectDict,
    user_role: UserRole,
    expected,
):
    # standard project
    await _assert_get_same_project(client, user_project, expected)

    # with a template
    template_expected = HTTPStatus(status.HTTP_403_FORBIDDEN if user_role == UserRole.GUEST else expected)
    await _assert_get_same_project(client, template_project, template_expected)


# POST --------


@pytest.mark.parametrize(*standard_role_response())
async def test_new_project(
    mock_dynamic_scheduler: None,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    client: TestClient,
    logged_user: UserInfoDict,
    primary_group,
    expected: ExpectedResponse,
    request_create_project: Callable[..., Awaitable[ProjectDict]],
    storage_subsystem_mock,
    project_db_cleaner,
):
    await request_create_project(client, expected.accepted, expected.created, logged_user, primary_group)


@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_new_project_merges_accessible_default_tags_and_discards_stale_defaults(
    mock_dynamic_scheduler: None,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    client: TestClient,
    logged_user: UserInfoDict,
    primary_group: dict[str, str],
    user_project: ProjectDict,
    request_create_project: Callable[..., Awaitable[ProjectDict]],
    storage_subsystem_mock,
    project_db_cleaner,
    osparc_product_name: str,
):
    assert client.app

    tag_ids = []
    for name in ("explicit tag", "default tag", "source tag"):
        response = await client.post(
            client.app.router["create_tag"].url_for(),
            json={"name": name, "color": "#336699"},
        )
        tag, _ = await assert_status(response, status.HTTP_201_CREATED)
        tag_ids.append(tag["id"])

    accessible_default_tag_id = tag_ids[1]
    stale_tag_id = 2_147_483_647
    preference_url = client.app.router["set_frontend_preference"].url_for(preference_id="defaultStudyTagIds")
    response = await client.patch(
        preference_url,
        json={"value": [accessible_default_tag_id, stale_tag_id]},
    )
    await assert_status(response, status.HTTP_204_NO_CONTENT)

    explicit_tag_id = tag_ids[0]
    project = await request_create_project(
        client,
        status.HTTP_202_ACCEPTED,
        status.HTTP_201_CREATED,
        logged_user,
        primary_group,
        project={"tags": [explicit_tag_id]},
        expected_tags=[explicit_tag_id, accessible_default_tag_id],
    )
    assert project["tags"] == [explicit_tag_id, accessible_default_tag_id]

    saved_preference = await user_preferences_service.get_frontend_user_preference(
        client.app,
        UserID(logged_user["id"]),
        ProductName(osparc_product_name),
        DefaultStudyTagIdsFrontendUserPreference,
    )
    assert saved_preference is not None
    assert saved_preference.value == [accessible_default_tag_id]

    source_tag_id = tag_ids[2]
    response = await client.post(
        client.app.router["add_project_tag"].url_for(project_uuid=user_project["uuid"], tag_id=f"{source_tag_id}")
    )
    await assert_status(response, status.HTTP_200_OK)

    copied_project = await request_create_project(
        client,
        status.HTTP_202_ACCEPTED,
        status.HTTP_201_CREATED,
        logged_user,
        primary_group,
        from_study=user_project,
        expected_tags=[source_tag_id, accessible_default_tag_id],
    )
    assert copied_project["tags"] == [source_tag_id, accessible_default_tag_id]


@pytest.mark.parametrize("user_role", [UserRole.USER])
@pytest.mark.parametrize("copy_project", [False, True], ids=["new", "copy-with-selection"])
async def test_new_project_preserves_concurrent_default_tag_preference_update(
    mock_dynamic_scheduler: None,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    client: TestClient,
    logged_user: UserInfoDict,
    primary_group: dict[str, str],
    user_project: ProjectDict,
    request_create_project: Callable[..., Awaitable[ProjectDict]],
    storage_subsystem_mock: MockedStorageSubsystem,
    project_db_cleaner: None,
    osparc_product_name: str,
    monkeypatch: pytest.MonkeyPatch,
    copy_project: bool,
):
    assert client.app

    tag_ids: list[int] = []
    for name in ("original default", "new default", "selected"):
        response = await client.post(
            client.app.router["create_tag"].url_for(),
            json={"name": name, "color": "#336699"},
        )
        tag, _ = await assert_status(response, status.HTTP_201_CREATED)
        tag_ids.append(tag["id"])

    original_tag_id = tag_ids[0]
    new_tag_id = tag_ids[1]
    selected_tag_id = tag_ids[2]
    stale_tag_id = 2_147_483_647
    preference_url = client.app.router["set_frontend_preference"].url_for(preference_id="defaultStudyTagIds")
    response = await client.patch(preference_url, json={"value": [original_tag_id, stale_tag_id]})
    await assert_status(response, status.HTTP_204_NO_CONTENT)

    list_tags_entered = asyncio.Event()
    release_list_tags = asyncio.Event()
    original_list_tags = tags_service.list_tags
    list_tags_calls = 0

    async def delayed_list_tags(app: web.Application, user_id: UserID) -> list[TagGet]:
        nonlocal list_tags_calls
        list_tags_calls += 1
        if copy_project and list_tags_calls == 1:
            return await original_list_tags(app, user_id)
        list_tags_entered.set()
        await release_list_tags.wait()
        return await original_list_tags(app, user_id)

    async def create_project() -> ProjectDict:
        return await request_create_project(
            client,
            status.HTTP_202_ACCEPTED,
            status.HTTP_201_CREATED,
            logged_user,
            primary_group,
            from_study=user_project if copy_project else None,
            project={"tags": [selected_tag_id]} if copy_project else None,
            expected_tags=[selected_tag_id, original_tag_id] if copy_project else [original_tag_id],
        )

    monkeypatch.setattr(tags_service, "list_tags", delayed_list_tags)
    creation_task = asyncio.create_task(create_project())
    try:
        await asyncio.wait_for(list_tags_entered.wait(), timeout=30)
        response = await asyncio.wait_for(
            client.patch(preference_url, json={"value": [original_tag_id, new_tag_id]}),
            timeout=30,
        )
        await assert_status(response, status.HTTP_204_NO_CONTENT)
    finally:
        release_list_tags.set()
        await asyncio.wait_for(asyncio.gather(creation_task, return_exceptions=True), timeout=75)

    project = creation_task.result()
    assert project["tags"] == ([selected_tag_id, original_tag_id] if copy_project else [original_tag_id])
    saved_preference = await user_preferences_service.get_frontend_user_preference(
        client.app,
        UserID(logged_user["id"]),
        ProductName(osparc_product_name),
        DefaultStudyTagIdsFrontendUserPreference,
    )
    assert saved_preference is not None
    assert saved_preference.value == [original_tag_id, new_tag_id]


@pytest.mark.parametrize(
    "user_role",
    [UserRole.USER],
)
async def test_create_get_and_patch_project_ui_field(
    mock_dynamic_scheduler: None,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    storage_subsystem_mock,
    client: TestClient,
    logged_user: UserInfoDict,
    primary_group: dict[str, str],
    request_create_project: Callable[..., Awaitable[ProjectDict]],
    project_db_cleaner,
):
    assert client.app

    gid = logged_user["primary_gid"]
    assert primary_group["gid"] == gid

    # Step 1: Create project (long running task)
    new_project = await request_create_project(
        client,
        status.HTTP_202_ACCEPTED,
        status.HTTP_201_CREATED,
        logged_user,
        primary_group,
    )
    project_id = new_project["uuid"]

    # Step 2: Get the project and check the ui is empty
    url = client.app.router["get_project"].url_for(project_id=project_id)
    resp = await client.get(f"{url}")
    got_project, _ = await assert_status(resp, status.HTTP_200_OK)
    assert got_project["ui"] == {}

    # Step 3: Patch the project to set ui.mode
    patch_data = {"ui": {"mode": "app"}}
    url = client.app.router["patch_project"].url_for(project_id=project_id)
    resp = await client.patch(f"{url}", json=patch_data)
    await assert_status(resp, status.HTTP_204_NO_CONTENT)

    # Step 4: Get the project again and check the ui.mode was persisted
    resp = await client.get(f"{url}")
    got_project, _ = await assert_status(resp, status.HTTP_200_OK)
    assert got_project["ui"]["mode"] == "app"

    # Step 5: Delete project
    resp = await client.delete(f"{url}")
    await assert_status(resp, status.HTTP_204_NO_CONTENT)


@pytest.mark.parametrize(*standard_user_role_response())
async def test_new_project_from_template(
    mock_dynamic_scheduler: None,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    client: TestClient,
    logged_user: UserInfoDict,
    primary_group: dict[str, str],
    template_project,
    expected: ExpectedResponse,
    storage_subsystem_mock,
    project_db_cleaner,
    request_create_project: Callable[..., Awaitable[ProjectDict]],
):
    new_project = await request_create_project(
        client,
        expected.accepted,
        expected.created,
        logged_user,
        primary_group,
        from_study=template_project,
    )

    if new_project:
        # check uuid replacement
        for node_name in new_project["workbench"]:
            TypeAdapter(uuidlib.UUID).validate_python(node_name)


@pytest.mark.parametrize(*standard_user_role_response())
async def test_new_project_from_other_study(
    mock_dynamic_scheduler: None,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    client: TestClient,
    logged_user: UserInfoDict,
    primary_group: dict[str, str],
    user_project: ProjectDict,
    expected: ExpectedResponse,
    storage_subsystem_mock,
    project_db_cleaner,
    request_create_project: Callable[..., Awaitable[ProjectDict]],
):
    new_project = await request_create_project(
        client,
        expected.accepted,
        expected.created,
        logged_user,
        primary_group,
        from_study=user_project,
    )

    if new_project:
        # check uuid replacement
        assert new_project["name"].endswith("(Copy)")
        for node_name in new_project["workbench"]:
            TypeAdapter(uuidlib.UUID).validate_python(node_name)


@pytest.mark.parametrize(*standard_user_role_response())
async def test_new_project_from_template_with_body(
    mock_dynamic_scheduler: None,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    client: TestClient,
    logged_user: UserInfoDict,
    primary_group: dict[str, str],
    standard_groups: list[dict[str, str]],
    template_project,
    expected: ExpectedResponse,
    storage_subsystem_mock,
    project_db_cleaner,
    request_create_project: Callable[..., Awaitable[ProjectDict]],
):
    predefined = {
        "uuid": "",
        "name": "Sleepers8",
        "description": "Some lines from user",
        "thumbnail": "",
        "prjOwner": "",
        "creationDate": "2019-06-03T09:59:31.987Z",
        "lastChangeDate": "2019-06-03T09:59:31.987Z",
        "accessRights": {
            str(standard_groups[0]["gid"]): {
                "read": True,
                "write": True,
                "delete": False,
            }
        },
        "workbench": {},
        "tags": [],
        "classifiers": [],
    }
    project = await request_create_project(
        client,
        expected.accepted,
        expected.created,
        logged_user,
        primary_group,
        project=predefined,
        from_study=template_project,
    )

    if project:
        # uses predefined
        assert project["name"] == predefined["name"]
        assert project["description"] == predefined["description"]

        # different uuids for project and nodes!?
        assert project["uuid"] != template_project["uuid"]

        # check uuid replacement
        for node_name in project["workbench"]:
            TypeAdapter(uuidlib.UUID).validate_python(node_name)


@pytest.mark.parametrize(*standard_user_role_response())
async def test_new_template_from_project(
    mock_dynamic_scheduler: None,
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    mocked_director_v2: mock.AsyncMock,
    client: TestClient,
    logged_user: dict[str, Any],
    primary_group: dict[str, str],
    all_group: dict[str, str],
    user_project: dict[str, Any],
    expected: ExpectedResponse,
    storage_subsystem_mock: MockedStorageSubsystem,
    project_db_cleaner: None,
    request_create_project: Callable[..., Awaitable[ProjectDict]],
):
    assert client.app
    new_template_prj = await request_create_project(
        client,
        expected.accepted,
        expected.created,
        logged_user,
        primary_group,
        from_study=user_project,
        as_template=True,
    )

    if new_template_prj:
        template_project = new_template_prj

        templates, *_ = await _list_and_assert_projects(client, HTTPStatus(status.HTTP_200_OK), {"type": "template"})

        assert len(templates) == 1
        assert_equal_ignoring_none(template_project, templates[0])

        assert template_project["name"] == user_project["name"]
        assert template_project["description"] == user_project["description"]
        assert template_project["prjOwner"] == logged_user["email"]
        assert template_project["accessRights"] == user_project["accessRights"]

        # different timestamps
        assert to_datetime(user_project["creationDate"]) < to_datetime(template_project["creationDate"])
        assert to_datetime(user_project["lastChangeDate"]) < to_datetime(template_project["lastChangeDate"])

        # different uuids for project and nodes!?
        assert template_project["uuid"] != user_project["uuid"]

        # check uuid replacement
        for node_name in template_project["workbench"]:
            TypeAdapter(uuidlib.UUID).validate_python(node_name)

    # do the same with a body
    predefined = {
        "uuid": "",
        "name": "My super duper new template",
        "description": "Some lines from user",
        "thumbnail": "",
        "prjOwner": "",
        "creationDate": "2019-06-03T09:59:31.987Z",
        "lastChangeDate": "2019-06-03T09:59:31.987Z",
        "workbench": {},
        "accessRights": {
            str(all_group["gid"]): {"read": True, "write": False, "delete": False},
        },
        "tags": [],
        "classifiers": [],
        "workspaceId": None,
    }
    new_template_prj = await request_create_project(
        client,
        expected.accepted,
        expected.created,
        logged_user,
        primary_group,
        project=predefined,
        from_study=user_project,
        as_template=True,
    )

    if new_template_prj:
        template_project = new_template_prj

        # uses predefined
        assert template_project["name"] == predefined["name"]
        assert template_project["description"] == predefined["description"]
        assert template_project["prjOwner"] == logged_user["email"]
        # the logged in user access rights are added by default
        predefined["accessRights"].update({str(primary_group["gid"]): {"read": True, "write": True, "delete": True}})
        assert template_project["accessRights"] == predefined["accessRights"]

        # different ownership
        assert template_project["prjOwner"] == logged_user["email"]
        assert template_project["prjOwner"] == user_project["prjOwner"]

        # different timestamps
        assert to_datetime(user_project["creationDate"]) < to_datetime(template_project["creationDate"])
        assert to_datetime(user_project["lastChangeDate"]) < to_datetime(template_project["lastChangeDate"])

        # different uuids for project and nodes!?
        assert template_project["uuid"] != user_project["uuid"]

        # check uuid replacement
        for node_name in template_project["workbench"]:
            TypeAdapter(uuidlib.UUID).validate_python(node_name)


@pytest.fixture
def mock_dynamic_scheduler_inactivity(mocker: MockerFixture, is_inactive: bool) -> mock.AsyncMock:
    return mocker.patch(
        "simcore_service_webserver.dynamic_scheduler.api.get_project_inactivity",
        autospec=True,
        return_value=GetProjectInactivityResponse(is_inactive=is_inactive),
    )


@pytest.mark.parametrize(
    "user_role,expected",
    [
        (UserRole.ANONYMOUS, status.HTTP_401_UNAUTHORIZED),
        *((role, status.HTTP_200_OK) for role in UserRole if role > UserRole.ANONYMOUS),
    ],
)
@pytest.mark.parametrize("is_inactive", [True, False])
async def test_get_project_inactivity(
    mock_dynamic_scheduler_inactivity: mock.AsyncMock,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
    client: TestClient,
    user_role: UserRole,
    expected: HTTPStatus,
    is_inactive: bool,
):
    assert client.app
    url = client.app.router["get_project_inactivity"].url_for(project_id=user_project["uuid"])
    assert f"/v0/projects/{user_project['uuid']}/inactivity" == url.path
    response = await client.get(f"{url}")
    data, error = await assert_status(response, expected)
    if user_role == UserRole.ANONYMOUS:
        return

    assert data
    assert error is None
    assert data["is_inactive"] is is_inactive


@pytest.fixture
def user_role() -> UserRole:
    return UserRole.USER


@pytest.mark.parametrize("is_inactive", [False])
async def test_get_project_inactivity_of_foreign_project_is_forbidden(
    mock_dynamic_scheduler_inactivity: mock.AsyncMock,
    logged_user: UserInfoDict,
    client: TestClient,
    osparc_product_name: ProductName,
    tests_data_dir: Path,
):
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
        url = client.app.router["get_project_inactivity"].url_for(project_id=other_project["uuid"])
        response = await client.get(f"{url}")

        await assert_status(response, status.HTTP_403_FORBIDDEN)
        mock_dynamic_scheduler_inactivity.assert_not_called()


@pytest.mark.parametrize("is_inactive", [False])
async def test_get_project_inactivity_of_nonexistent_project_is_not_found(
    mock_dynamic_scheduler_inactivity: mock.AsyncMock,
    logged_user: UserInfoDict,
    client: TestClient,
    faker: Faker,
):
    assert client.app
    url = client.app.router["get_project_inactivity"].url_for(project_id=faker.uuid4())
    response = await client.get(f"{url}")

    await assert_status(response, status.HTTP_404_NOT_FOUND)
    mock_dynamic_scheduler_inactivity.assert_not_called()
