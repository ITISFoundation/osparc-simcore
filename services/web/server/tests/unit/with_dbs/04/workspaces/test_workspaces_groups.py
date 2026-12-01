# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable
# pylint: disable=too-many-arguments


from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from http import HTTPStatus
from typing import Any

import pytest
from aiohttp.test_utils import TestClient
from models_library.products import ProductName
from models_library.users import UserID
from pytest_simcore.helpers.assert_checks import assert_status
from pytest_simcore.helpers.postgres_tools import insert_and_get_row_lifespan
from pytest_simcore.helpers.webserver_login import switch_client_session_to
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


@pytest.mark.parametrize("user_role,expected", [(UserRole.USER, status.HTTP_200_OK)])
async def test_workspaces_groups_full_workflow(
    client: TestClient,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
    expected: HTTPStatus,
    workspaces_clean_db: AsyncIterator[None],
):
    # create a new workspace
    url = client.app.router["create_workspace"].url_for()
    resp = await client.post(
        f"{url}",
        json={"name": "My first workspace", "description": "Custom description"},
    )
    added_workspace, _ = await assert_status(resp, status.HTTP_201_CREATED)

    # check the default workspace permissions
    url = client.app.router["list_workspace_groups"].url_for(workspace_id=f"{added_workspace['workspaceId']}")
    resp = await client.get(f"{url}")
    data, _ = await assert_status(resp, status.HTTP_200_OK)
    assert len(data) == 1
    assert data[0]["gid"] == logged_user["primary_gid"]
    assert data[0]["read"] is True
    assert data[0]["write"] is True
    assert data[0]["delete"] is True

    async with NewUser(
        app=client.app,
    ) as new_user:
        # We add new user to the workspace
        url = client.app.router["create_workspace_group"].url_for(
            workspace_id=f"{added_workspace['workspaceId']}",
            group_id=f"{new_user['primary_gid']}",
        )
        resp = await client.post(f"{url}", json={"read": True, "write": False, "delete": False})
        data, _ = await assert_status(resp, status.HTTP_201_CREATED)

        # Check the workspace permissions of added user
        url = client.app.router["list_workspace_groups"].url_for(workspace_id=f"{added_workspace['workspaceId']}")
        resp = await client.get(f"{url}")
        data, _ = await assert_status(resp, status.HTTP_200_OK)
        assert len(data) == 2
        assert data[1]["gid"] == new_user["primary_gid"]
        assert data[1]["read"] is True
        assert data[1]["write"] is False
        assert data[1]["delete"] is False

        # Update the workspace permissions of the added user
        url = client.app.router["replace_workspace_group"].url_for(
            workspace_id=f"{added_workspace['workspaceId']}",
            group_id=f"{new_user['primary_gid']}",
        )
        resp = await client.put(f"{url}", json={"read": True, "write": True, "delete": False})
        data, _ = await assert_status(resp, status.HTTP_200_OK)
        assert data["gid"] == new_user["primary_gid"]
        assert data["read"] is True
        assert data["write"] is True
        assert data["delete"] is False

        # List the workspace groups
        url = client.app.router["list_workspace_groups"].url_for(workspace_id=f"{added_workspace['workspaceId']}")
        resp = await client.get(f"{url}")
        data, _ = await assert_status(resp, status.HTTP_200_OK)
        assert len(data) == 2
        assert data[1]["gid"] == new_user["primary_gid"]
        assert data[1]["read"] is True
        assert data[1]["write"] is True
        assert data[1]["delete"] is False

        # Delete the workspace group
        url = client.app.router["delete_workspace_group"].url_for(
            workspace_id=f"{added_workspace['workspaceId']}",
            group_id=f"{new_user['primary_gid']}",
        )
        resp = await client.delete(f"{url}")
        await assert_status(resp, status.HTTP_204_NO_CONTENT)

        # List the workspace groups
        url = client.app.router["list_workspace_groups"].url_for(workspace_id=f"{added_workspace['workspaceId']}")
        resp = await client.get(f"{url}")
        data, _ = await assert_status(resp, status.HTTP_200_OK)
        assert len(data) == 1
        assert data[0]["gid"] == logged_user["primary_gid"]


@pytest.mark.acceptance_test("regression: write-only workspace member must not self-grant DELETE")
@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_write_only_member_cannot_self_grant_delete(
    client: TestClient,
    logged_user: UserInfoDict,
    workspaces_clean_db: AsyncIterator[None],
):
    assert client.app

    url = client.app.router["create_workspace"].url_for()
    resp = await client.post(f"{url}", json={"name": "Shared workspace", "description": ""})
    added_workspace, _ = await assert_status(resp, status.HTTP_201_CREATED)

    async with NewUser(app=client.app) as member:
        url = client.app.router["create_workspace_group"].url_for(
            workspace_id=f"{added_workspace['workspaceId']}",
            group_id=f"{member['primary_gid']}",
        )
        resp = await client.post(f"{url}", json={"read": True, "write": True, "delete": False})
        await assert_status(resp, status.HTTP_201_CREATED)

        async with switch_client_session_to(client, member):
            url = client.app.router["replace_workspace_group"].url_for(
                workspace_id=f"{added_workspace['workspaceId']}",
                group_id=f"{member['primary_gid']}",
            )
            resp = await client.put(f"{url}", json={"read": True, "write": True, "delete": True})
            await assert_status(resp, status.HTTP_403_FORBIDDEN)


@pytest.mark.acceptance_test("regression: workspaces must not be shareable with the Everyone group")
@pytest.mark.parametrize("user_role", [UserRole.USER, UserRole.ADMIN])
async def test_cannot_share_workspace_with_everyone_group(
    client: TestClient,
    logged_user: UserInfoDict,
    workspaces_clean_db: AsyncIterator[None],
):
    assert client.app

    url = client.app.router["create_workspace"].url_for()
    resp = await client.post(f"{url}", json={"name": "My workspace", "description": ""})
    added_workspace, _ = await assert_status(resp, status.HTTP_201_CREATED)

    url = client.app.router["create_workspace_group"].url_for(
        workspace_id=f"{added_workspace['workspaceId']}",
        group_id="1",  # EVERYONE group
    )
    resp = await client.post(f"{url}", json={"read": True, "write": True, "delete": True})
    await assert_status(resp, status.HTTP_403_FORBIDDEN)


@pytest.fixture
async def user_workspace(
    client: TestClient,
    workspaces_clean_db: AsyncIterator[None],
) -> dict[str, Any]:
    assert client.app

    url = client.app.router["create_workspace"].url_for()
    resp = await client.post(f"{url}", json={"name": "My workspace", "description": ""})
    workspace, _ = await assert_status(resp, status.HTTP_201_CREATED)
    return workspace


@pytest.mark.acceptance_test("a workspace is never a template, so no role may share one with the product group")
@pytest.mark.parametrize("user_role", [UserRole.USER, UserRole.TESTER])
async def test_cannot_share_workspace_with_product_group(
    client: TestClient,
    logged_user: UserInfoDict,
    user_workspace: dict[str, Any],
    osparc_product_name: ProductName,
):
    assert client.app

    product_group_id = get_product(client.app, product_name=osparc_product_name).group_id
    assert product_group_id is not None

    url = client.app.router["create_workspace_group"].url_for(
        workspace_id=f"{user_workspace['workspaceId']}",
        group_id=f"{product_group_id}",
    )
    resp = await client.post(f"{url}", json={"read": True, "write": True, "delete": False})
    await assert_status(resp, status.HTTP_403_FORBIDDEN)

    resp = await client.put(f"{url}", json={"read": True, "write": True, "delete": False})
    await assert_status(resp, status.HTTP_403_FORBIDDEN)


@pytest.mark.acceptance_test("regression: another product's Everyone group must not be a sharing target")
@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_cannot_share_workspace_with_another_product_group(
    client: TestClient,
    logged_user: UserInfoDict,
    user_workspace: dict[str, Any],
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

    url = client.app.router["create_workspace_group"].url_for(
        workspace_id=f"{user_workspace['workspaceId']}",
        group_id=f"{other_product_group_id}",
    )
    resp = await client.post(f"{url}", json={"read": True, "write": True, "delete": False})
    await assert_status(resp, status.HTTP_403_FORBIDDEN)

    resp = await client.put(f"{url}", json={"read": True, "write": True, "delete": False})
    await assert_status(resp, status.HTTP_403_FORBIDDEN)


@pytest.mark.acceptance_test("the product support group is shareable without being a member of it")
@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_share_workspace_with_support_group(
    client: TestClient,
    logged_user: UserInfoDict,
    user_workspace: dict[str, Any],
    product_support_group_before_app_starts: dict[str, Any],
):
    assert client.app

    # NOTE: the support group has no members, so sharing with it cannot rely on membership
    support_gid = product_support_group_before_app_starts["gid"]

    url = client.app.router["create_workspace_group"].url_for(
        workspace_id=f"{user_workspace['workspaceId']}",
        group_id=f"{support_gid}",
    )
    resp = await client.post(f"{url}", json={"read": True, "write": True, "delete": False})
    data, _ = await assert_status(resp, status.HTTP_201_CREATED)
    assert data["gid"] == support_gid

    resp = await client.put(f"{url}", json={"read": True, "write": False, "delete": False})
    await assert_status(resp, status.HTTP_200_OK)


@pytest.mark.acceptance_test("an organization can be added to a workspace only by its members")
@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_share_workspace_with_organization_requires_membership(
    client: TestClient,
    logged_user: UserInfoDict,
    user_workspace: dict[str, Any],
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
            url = client.app.router["create_workspace_group"].url_for(
                workspace_id=f"{user_workspace['workspaceId']}",
                group_id=f"{group_id}",
            )
            resp = await client.post(f"{url}", json={"read": True, "write": False, "delete": False})
            await assert_status(resp, expected_status)

            resp = await client.put(f"{url}", json={"read": True, "write": False, "delete": False})
            await assert_status(
                resp,
                status.HTTP_200_OK if expected_status == status.HTTP_201_CREATED else status.HTTP_404_NOT_FOUND,
            )
