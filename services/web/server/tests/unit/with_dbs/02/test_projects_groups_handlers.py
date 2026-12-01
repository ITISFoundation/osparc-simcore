# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable
# pylint: disable=too-many-arguments
# pylint: disable=too-many-statements


from contextlib import AsyncExitStack
from http import HTTPStatus
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from aiohttp.test_utils import TestClient
from models_library.api_schemas_webserver.projects_access_rights import (
    ProjectShareAccepted,
)
from models_library.products import ProductName
from models_library.users import UserID
from pytest_simcore.helpers.assert_checks import assert_status
from pytest_simcore.helpers.postgres_tools import insert_and_get_row_lifespan
from pytest_simcore.helpers.webserver_login import switch_client_session_to
from pytest_simcore.helpers.webserver_projects import NewProject
from pytest_simcore.helpers.webserver_users import NewUser, UserInfoDict
from servicelib.aiohttp import status
from simcore_postgres_database.models.groups import groups, user_to_groups
from simcore_service_webserver.db.models import UserRole
from simcore_service_webserver.groups.groups_service import (
    auto_add_user_to_product_group,
)
from simcore_service_webserver.products.products_service import get_product
from simcore_service_webserver.projects.models import ProjectDict
from sqlalchemy.ext.asyncio import AsyncEngine

pytest_simcore_core_services_selection = [
    "postgres",
    "redis",
    "rabbit",
]


@pytest.fixture
async def pre_app_init(
    s4l_products_db: ProductName,
    product_support_group_before_app_starts: dict[str, Any],
) -> None:
    """A product's group ids and its support group reach the app through the products
    cache built on startup, so both fixtures have to be in place before it starts
    """


@pytest.mark.acceptance_test("Driving test for https://github.com/ITISFoundation/osparc-issues/issues/1547")
@pytest.mark.parametrize("user_role,expected", [(UserRole.USER, status.HTTP_200_OK)])
async def test_projects_groups_full_workflow(  # noqa: PLR0915
    mocked_dynamic_services_interface: dict[str, mock.MagicMock],
    client: TestClient,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
    expected: HTTPStatus,
):
    assert client.app
    # check the default project permissions
    url = client.app.router["list_project_groups"].url_for(project_id=f"{user_project['uuid']}")
    resp = await client.get(f"{url}")
    data, _ = await assert_status(resp, status.HTTP_200_OK)
    assert len(data) == 1
    assert data[0]["gid"] == logged_user["primary_gid"]
    assert data[0]["read"] is True
    assert data[0]["write"] is True
    assert data[0]["delete"] is True

    # Get project endpoint and check permissions
    url = client.app.router["get_project"].url_for(
        project_id=f"{user_project['uuid']}",
    )
    resp = await client.get(f"{url}")
    data, _ = await assert_status(resp, status.HTTP_200_OK)
    assert len(data["accessRights"]) == 1
    assert data["accessRights"] == {f"{logged_user['primary_gid']}": {"read": True, "write": True, "delete": True}}

    # List project endpoint and check permissions
    url = client.app.router["list_projects"].url_for()
    resp = await client.get(f"{url}")
    data, _ = await assert_status(resp, status.HTTP_200_OK)
    assert len(data[0]["accessRights"]) == 1
    assert data[0]["accessRights"] == {f"{logged_user['primary_gid']}": {"read": True, "write": True, "delete": True}}

    async with NewUser(
        app=client.app,
    ) as new_user:
        # We add new user to the project
        url = client.app.router["create_project_group"].url_for(
            project_id=f"{user_project['uuid']}",
            group_id=f"{new_user['primary_gid']}",
        )
        resp = await client.post(f"{url}", json={"read": True, "write": False, "delete": False})
        data, _ = await assert_status(resp, status.HTTP_201_CREATED)

        # Check the project permissions of added user
        url = client.app.router["list_project_groups"].url_for(project_id=f"{user_project['uuid']}")
        resp = await client.get(f"{url}")
        data, _ = await assert_status(resp, status.HTTP_200_OK)
        assert len(data) == 2
        assert data[1]["gid"] == new_user["primary_gid"]
        assert data[1]["read"] is True
        assert data[1]["write"] is False
        assert data[1]["delete"] is False

        # Get the project endpoint and check the permissions
        url = client.app.router["get_project"].url_for(
            project_id=f"{user_project['uuid']}",
        )
        resp = await client.get(f"{url}")
        data, _ = await assert_status(resp, status.HTTP_200_OK)
        assert len(data["accessRights"]) == 2
        assert data["accessRights"] == {
            f"{logged_user['primary_gid']}": {
                "read": True,
                "write": True,
                "delete": True,
            },
            f"{new_user['primary_gid']}": {
                "read": True,
                "write": False,
                "delete": False,
            },
        }

        # List project endpoint and check permissions
        url = client.app.router["list_projects"].url_for()
        resp = await client.get(f"{url}")
        data, _ = await assert_status(resp, status.HTTP_200_OK)
        assert len(data[0]["accessRights"]) == 2
        assert data[0]["accessRights"] == {
            f"{logged_user['primary_gid']}": {
                "read": True,
                "write": True,
                "delete": True,
            },
            f"{new_user['primary_gid']}": {
                "read": True,
                "write": False,
                "delete": False,
            },
        }

        # Update the project permissions of the added user
        url = client.app.router["replace_project_group"].url_for(
            project_id=f"{user_project['uuid']}",
            group_id=f"{new_user['primary_gid']}",
        )
        resp = await client.put(f"{url}", json={"read": True, "write": True, "delete": False})
        data, _ = await assert_status(resp, status.HTTP_200_OK)
        assert data["gid"] == new_user["primary_gid"]
        assert data["read"] is True
        assert data["write"] is True
        assert data["delete"] is False

        # List the project groups
        url = client.app.router["list_project_groups"].url_for(project_id=f"{user_project['uuid']}")
        resp = await client.get(f"{url}")
        data, _ = await assert_status(resp, status.HTTP_200_OK)
        assert len(data) == 2
        assert data[1]["gid"] == new_user["primary_gid"]
        assert data[1]["read"] is True
        assert data[1]["write"] is True
        assert data[1]["delete"] is False

        # Get the project endpoint and check the permissions
        url = client.app.router["get_project"].url_for(
            project_id=f"{user_project['uuid']}",
        )
        resp = await client.get(f"{url}")
        data, _ = await assert_status(resp, status.HTTP_200_OK)
        assert len(data["accessRights"]) == 2
        assert data["accessRights"] == {
            f"{logged_user['primary_gid']}": {
                "read": True,
                "write": True,
                "delete": True,
            },
            f"{new_user['primary_gid']}": {
                "read": True,
                "write": True,
                "delete": False,
            },
        }

        # List project endpoint and check permissions
        url = client.app.router["list_projects"].url_for()
        resp = await client.get(f"{url}")
        data, _ = await assert_status(resp, status.HTTP_200_OK)
        assert len(data[0]["accessRights"]) == 2
        assert data[0]["accessRights"] == {
            f"{logged_user['primary_gid']}": {
                "read": True,
                "write": True,
                "delete": True,
            },
            f"{new_user['primary_gid']}": {
                "read": True,
                "write": True,
                "delete": False,
            },
        }

        # Delete the project group
        url = client.app.router["delete_project_group"].url_for(
            project_id=f"{user_project['uuid']}",
            group_id=f"{new_user['primary_gid']}",
        )
        resp = await client.delete(f"{url}")
        await assert_status(resp, status.HTTP_204_NO_CONTENT)

        # List the project groups
        url = client.app.router["list_project_groups"].url_for(project_id=f"{user_project['uuid']}")
        resp = await client.get(f"{url}")
        data, _ = await assert_status(resp, status.HTTP_200_OK)
        assert len(data) == 1
        assert data[0]["gid"] == logged_user["primary_gid"]

        # List the projects endpoint and check the permissions
        url = client.app.router["get_project"].url_for(
            project_id=f"{user_project['uuid']}",
        )
        resp = await client.get(f"{url}")
        data, _ = await assert_status(resp, status.HTTP_200_OK)
        assert len(data["accessRights"]) == 1
        assert data["accessRights"] == {
            f"{logged_user['primary_gid']}": {
                "read": True,
                "write": True,
                "delete": True,
            },
        }

        # List project endpoint and check permissions
        url = client.app.router["list_projects"].url_for()
        resp = await client.get(f"{url}")
        data, _ = await assert_status(resp, status.HTTP_200_OK)
        assert len(data[0]["accessRights"]) == 1
        assert data[0]["accessRights"] == {
            f"{logged_user['primary_gid']}": {
                "read": True,
                "write": True,
                "delete": True,
            },
        }


@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_share_project(
    with_dev_features_enabled: None,
    client: TestClient,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
):
    assert client.app

    # Share the project with a fake email
    url = client.app.router["share_project"].url_for(project_id=f"{user_project['uuid']}")
    resp = await client.post(
        f"{url}",
        json={
            "shareeEmail": "sharee@email.com",
            "sharerMessage": "hi there, this is the project we talked about",
            "read": True,
            "write": False,
            "delete": False,
        },
    )
    data, error = await assert_status(resp, status.HTTP_202_ACCEPTED)
    shared = ProjectShareAccepted.model_validate(data)
    assert shared.sharee_email == "sharee@email.com"
    assert shared.confirmation_link
    assert not error

    # Verify that only logged_user["primary_gid"] has access to the project
    url = client.app.router["list_project_groups"].url_for(project_id=f"{user_project['uuid']}")
    resp = await client.get(f"{url}")
    data, _ = await assert_status(resp, status.HTTP_200_OK)
    assert len(data) == 1
    assert data[0]["gid"] == logged_user["primary_gid"]
    assert data[0]["read"] is True
    assert data[0]["write"] is True
    assert data[0]["delete"] is True

    # check an invalid
    url = client.app.router["share_project"].url_for(project_id=f"{user_project['uuid']}")
    resp = await client.post(
        f"{url}",
        json={
            "shareeEmail": "sharee@email.com",
            # invalid access rights combination
            "read": True,
            "write": False,
            "delete": True,
        },
    )
    await assert_status(resp, status.HTTP_422_UNPROCESSABLE_CONTENT)


@pytest.mark.parametrize(
    "user_role,expected_status",
    [
        (UserRole.ANONYMOUS, status.HTTP_401_UNAUTHORIZED),
        (UserRole.GUEST, status.HTTP_403_FORBIDDEN),
        (UserRole.USER, status.HTTP_202_ACCEPTED),
        (UserRole.TESTER, status.HTTP_202_ACCEPTED),
        (UserRole.ADMIN, status.HTTP_202_ACCEPTED),
    ],
)
async def test_share_project_with_roles(
    with_dev_features_enabled: None,
    client: TestClient,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
    user_role: UserRole,
    expected_status: HTTPStatus,
):
    assert client.app

    assert logged_user["role"] == user_role

    # Attempt to share the project
    url = client.app.router["share_project"].url_for(project_id=f"{user_project['uuid']}")
    resp = await client.post(
        f"{url}",
        json={
            "shareeEmail": "sharee@email.com",
            "sharerMessage": "Sharing project with role test",
            "read": True,
            "write": False,
            "delete": False,
        },
    )
    await assert_status(resp, expected_status)


@pytest.mark.acceptance_test("regression: write-only sharee must not self-grant DELETE")
@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_write_only_sharee_cannot_self_grant_delete(
    client: TestClient,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
):
    assert client.app

    async with NewUser(app=client.app) as sharee:
        # owner shares as read+write only
        url = client.app.router["create_project_group"].url_for(
            project_id=f"{user_project['uuid']}",
            group_id=f"{sharee['primary_gid']}",
        )
        resp = await client.post(f"{url}", json={"read": True, "write": True, "delete": False})
        await assert_status(resp, status.HTTP_201_CREATED)

        async with switch_client_session_to(client, sharee):
            # sharee raises their OWN row to delete -> forbidden (self-escalation)
            url = client.app.router["replace_project_group"].url_for(
                project_id=f"{user_project['uuid']}",
                group_id=f"{sharee['primary_gid']}",
            )
            resp = await client.put(f"{url}", json={"read": True, "write": True, "delete": True})
            await assert_status(resp, status.HTTP_403_FORBIDDEN)

            # sharee downgrades their own row -> allowed (subset of their rights)
            resp = await client.put(f"{url}", json={"read": True, "write": False, "delete": False})
            await assert_status(resp, status.HTTP_200_OK)


@pytest.mark.acceptance_test("regression: collaborator must not grant rights they do not hold")
@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_sharee_cannot_grant_delete_to_third_party(
    client: TestClient,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
):
    assert client.app

    async with (
        NewUser(app=client.app) as sharee,
        NewUser(app=client.app) as third_user,
    ):
        url = client.app.router["create_project_group"].url_for(
            project_id=f"{user_project['uuid']}",
            group_id=f"{sharee['primary_gid']}",
        )
        resp = await client.post(f"{url}", json={"read": True, "write": True, "delete": False})
        await assert_status(resp, status.HTTP_201_CREATED)

        async with switch_client_session_to(client, sharee):
            # sharee attempts to grant delete (which they lack) to a third party
            url = client.app.router["create_project_group"].url_for(
                project_id=f"{user_project['uuid']}",
                group_id=f"{third_user['primary_gid']}",
            )
            resp = await client.post(f"{url}", json={"read": True, "write": True, "delete": True})
            await assert_status(resp, status.HTTP_403_FORBIDDEN)

            # sharee CAN forward rights they hold
            resp = await client.post(f"{url}", json={"read": True, "write": True, "delete": False})
            await assert_status(resp, status.HTTP_201_CREATED)


@pytest.mark.acceptance_test("regression: resources must not be shareable with the Everyone group")
@pytest.mark.parametrize("user_role", [UserRole.USER, UserRole.TESTER, UserRole.ADMIN])
async def test_cannot_share_with_everyone_group(
    client: TestClient,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
):
    assert client.app

    url = client.app.router["create_project_group"].url_for(
        project_id=f"{user_project['uuid']}",
        group_id="1",  # EVERYONE group
    )
    resp = await client.post(f"{url}", json={"read": True, "write": True, "delete": True})
    await assert_status(resp, status.HTTP_403_FORBIDDEN)

    # a non-existent group must be a clear 404, not a 500
    url = client.app.router["create_project_group"].url_for(
        project_id=f"{user_project['uuid']}",
        group_id="9999999",
    )
    resp = await client.post(f"{url}", json={"read": True, "write": False, "delete": False})
    await assert_status(resp, status.HTTP_404_NOT_FOUND)


@pytest.mark.acceptance_test("the product Everyone group is shareable only as a template by TESTER+")
@pytest.mark.parametrize(
    "user_role,as_template,expected_status",
    [
        pytest.param(UserRole.USER, True, status.HTTP_403_FORBIDDEN, id="user_on_template"),
        pytest.param(UserRole.TESTER, True, status.HTTP_201_CREATED, id="tester_on_template"),
        pytest.param(UserRole.USER, False, status.HTTP_403_FORBIDDEN, id="user_on_study"),
        pytest.param(UserRole.TESTER, False, status.HTTP_403_FORBIDDEN, id="tester_on_study"),
    ],
)
async def test_share_with_product_group(
    client: TestClient,
    logged_user: UserInfoDict,
    fake_project: ProjectDict,
    tests_data_dir: Path,
    osparc_product_name: ProductName,
    user_role: UserRole,
    as_template: bool,
    expected_status: HTTPStatus,
):
    assert client.app
    assert logged_user["role"] == user_role

    product_group_id = get_product(client.app, product_name=osparc_product_name).group_id
    assert product_group_id is not None

    async with NewProject(
        fake_project,
        client.app,
        user_id=logged_user["id"],
        product_name=osparc_product_name,
        tests_data_dir=tests_data_dir,
        as_template=as_template,
    ) as project:
        url = client.app.router["create_project_group"].url_for(
            project_id=f"{project['uuid']}",
            group_id=f"{product_group_id}",
        )
        resp = await client.post(f"{url}", json={"read": True, "write": False, "delete": False})
        await assert_status(resp, expected_status)

        # the same grant through the replace route
        resp = await client.put(f"{url}", json={"read": True, "write": False, "delete": False})
        await assert_status(
            resp,
            status.HTTP_200_OK if expected_status == status.HTTP_201_CREATED else status.HTTP_403_FORBIDDEN,
        )


@pytest.mark.acceptance_test("regression: another product's Everyone group must not bypass the template gate")
@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_cannot_share_with_another_product_group(
    client: TestClient,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
    osparc_product_name: ProductName,
    s4l_products_db: ProductName,
):
    assert client.app

    # the caller is a member of the other product, which is what a membership check alone
    # would accept
    other_product_group_id = await auto_add_user_to_product_group(
        client.app,
        user_id=UserID(logged_user["id"]),
        product_name=s4l_products_db,
    )
    assert other_product_group_id != get_product(client.app, product_name=osparc_product_name).group_id

    url = client.app.router["create_project_group"].url_for(
        project_id=f"{user_project['uuid']}",
        group_id=f"{other_product_group_id}",
    )
    resp = await client.post(f"{url}", json={"read": True, "write": True, "delete": False})
    await assert_status(resp, status.HTTP_403_FORBIDDEN)

    resp = await client.put(f"{url}", json={"read": True, "write": True, "delete": False})
    await assert_status(resp, status.HTTP_403_FORBIDDEN)


@pytest.mark.acceptance_test("the product support group is shareable without being a member of it")
@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_share_with_support_group(
    client: TestClient,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
    product_support_group_before_app_starts: dict[str, Any],
):
    assert client.app
    assert logged_user["role"] == UserRole.USER

    # NOTE: the support group has no members, so sharing with it cannot rely on membership
    support_gid = product_support_group_before_app_starts["gid"]

    url = client.app.router["create_project_group"].url_for(
        project_id=f"{user_project['uuid']}",
        group_id=f"{support_gid}",
    )
    resp = await client.post(f"{url}", json={"read": True, "write": True, "delete": False})
    data, _ = await assert_status(resp, status.HTTP_201_CREATED)
    assert data["gid"] == support_gid

    resp = await client.put(f"{url}", json={"read": True, "write": False, "delete": False})
    await assert_status(resp, status.HTTP_200_OK)


@pytest.mark.acceptance_test("an organization can be added as collaborator only by its members")
@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_share_with_organization_requires_membership(
    client: TestClient,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
    sqlalchemy_async_engine: AsyncEngine,
):
    assert client.app

    async with AsyncExitStack() as stack:
        member_group = await stack.enter_async_context(
            insert_and_get_row_lifespan(
                sqlalchemy_async_engine,
                table=groups,
                values={
                    "name": "organization the caller belongs to",
                    "description": "member organization",
                    "type": "STANDARD",
                },
                pk_col=groups.c.gid,
            )
        )
        await stack.enter_async_context(
            insert_and_get_row_lifespan(
                sqlalchemy_async_engine,
                table=user_to_groups,
                values={
                    "uid": logged_user["id"],
                    "gid": member_group["gid"],
                    "access_rights": {"read": True, "write": True, "delete": True},
                },
                pk_cols=[user_to_groups.c.uid, user_to_groups.c.gid],
            )
        )
        outsider_group = await stack.enter_async_context(
            insert_and_get_row_lifespan(
                sqlalchemy_async_engine,
                table=groups,
                values={
                    "name": "organization the caller does not belong to",
                    "description": "outsider organization",
                    "type": "STANDARD",
                },
                pk_col=groups.c.gid,
            )
        )

        for group_id, expected_status in (
            (member_group["gid"], status.HTTP_201_CREATED),
            (outsider_group["gid"], status.HTTP_404_NOT_FOUND),
        ):
            url = client.app.router["create_project_group"].url_for(
                project_id=f"{user_project['uuid']}",
                group_id=f"{group_id}",
            )
            resp = await client.post(f"{url}", json={"read": True, "write": False, "delete": False})
            await assert_status(resp, expected_status)

            resp = await client.put(f"{url}", json={"read": True, "write": False, "delete": False})
            await assert_status(
                resp,
                status.HTTP_200_OK if expected_status == status.HTTP_201_CREATED else status.HTTP_404_NOT_FOUND,
            )
