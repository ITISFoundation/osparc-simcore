# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable
# pylint: disable=too-many-arguments


from collections.abc import AsyncIterator
from http import HTTPStatus

import pytest
from aiohttp.test_utils import TestClient
from pytest_simcore.helpers.assert_checks import assert_status
from pytest_simcore.helpers.webserver_users import NewUser, UserInfoDict
from servicelib.aiohttp import status
from simcore_service_webserver.db.models import UserRole
from simcore_service_webserver.projects.models import ProjectDict

pytest_simcore_core_services_selection = [
    "postgres",
    "redis",
    "rabbit",
]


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


@pytest.mark.parametrize("user_role,expected", [(UserRole.USER, status.HTTP_409_CONFLICT)])
async def test_workspaces_groups_create_same_group_twice(
    client: TestClient,
    logged_user: UserInfoDict,
    expected: HTTPStatus,
    workspaces_clean_db: AsyncIterator[None],
):
    url = client.app.router["create_workspace"].url_for()
    resp = await client.post(f"{url}", json={"name": "My first workspace"})
    added_workspace, _ = await assert_status(resp, status.HTTP_201_CREATED)

    async with NewUser(app=client.app) as new_user:
        url = client.app.router["create_workspace_group"].url_for(
            workspace_id=f"{added_workspace['workspaceId']}",
            group_id=f"{new_user['primary_gid']}",
        )
        resp = await client.post(f"{url}", json={"read": True, "write": False, "delete": False})
        await assert_status(resp, status.HTTP_201_CREATED)

        resp = await client.post(f"{url}", json={"read": True, "write": True, "delete": True})
        _, errors = await assert_status(resp, expected)
        assert "already has permissions" in errors["message"]

        url = client.app.router["list_workspace_groups"].url_for(workspace_id=f"{added_workspace['workspaceId']}")
        resp = await client.get(f"{url}")
        data, _ = await assert_status(resp, status.HTTP_200_OK)
        shared_groups = [group for group in data if group["gid"] == new_user["primary_gid"]]
        assert len(shared_groups) == 1
        assert shared_groups[0]["read"] is True
        assert shared_groups[0]["write"] is False
        assert shared_groups[0]["delete"] is False
