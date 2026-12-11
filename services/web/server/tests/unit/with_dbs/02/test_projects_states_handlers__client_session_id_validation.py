# pylint: disable=unused-argument
# pylint: disable=unused-variable
"""The tab id on project open/close/active endpoints is validated as a UUID at ingress.

Regression: the id was interpolated raw into Redis session-registry keys and a value
containing ``:`` broke every scan-based consumer (garbage collection, project open/close
for all users viewing the poisoned project).
"""

from collections.abc import Awaitable, Callable

import pytest
import socketio
from aiohttp.test_utils import TestClient
from pydantic import ValidationError
from pytest_simcore.helpers.assert_checks import assert_status
from pytest_simcore.helpers.webserver_users import UserInfoDict
from servicelib.aiohttp import status
from simcore_postgres_database.models.users import UserRole
from simcore_service_webserver.projects._controller.projects_rest_schemas import (
    ProjectActiveQueryParams,
)
from simcore_service_webserver.projects.models import ProjectDict
from socketio.exceptions import ConnectionError as SocketConnectionError

pytest_simcore_core_services_selection = ["postgres", "redis", "rabbit"]


@pytest.fixture
def user_role() -> UserRole:
    return UserRole.USER


_INVALID_SESSION_IDS = [
    pytest.param("a:b", id="colon-injected"),
    pytest.param("a=b", id="equals-injected"),
    pytest.param("not-a-uuid", id="arbitrary-string"),
    pytest.param("", id="empty"),
]


@pytest.mark.parametrize("invalid_session_id", _INVALID_SESSION_IDS)
@pytest.mark.parametrize("command", ["open", "close"])
async def test_project_session_commands_reject_malformed_client_session_id(
    client: TestClient,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
    command: str,
    invalid_session_id: str,
):
    assert client.app
    url = client.app.router[f"{command}_project"].url_for(project_id=user_project["uuid"])
    resp = await client.post(f"{url}", json=invalid_session_id)

    await assert_status(resp, status.HTTP_422_UNPROCESSABLE_CONTENT)


async def test_project_session_command_rejects_missing_body(
    client: TestClient,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
):
    """A body-less ``:open`` answers 422; it answered 400 before the body was validated."""
    assert client.app
    url = client.app.router["open_project"].url_for(project_id=user_project["uuid"])
    resp = await client.post(f"{url}")

    await assert_status(resp, status.HTTP_422_UNPROCESSABLE_CONTENT)


@pytest.mark.parametrize("invalid_session_id", _INVALID_SESSION_IDS[:-1])  # empty == missing param
async def test_get_active_project_rejects_malformed_client_session_id(
    client: TestClient,
    logged_user: UserInfoDict,
    invalid_session_id: str,
):
    assert client.app
    url = client.app.router["get_active_project"].url_for().with_query(client_session_id=invalid_session_id)
    resp = await client.get(f"{url}")

    await assert_status(resp, status.HTTP_422_UNPROCESSABLE_CONTENT)


def test_active_project_query_model_binds_session_id():
    with pytest.raises(ValidationError, match="client_session_id"):
        ProjectActiveQueryParams.model_validate({"client_session_id": "a:b"})


async def test_socketio_handshake_with_malformed_session_id_is_unauthorized(
    client: TestClient,
    logged_user: UserInfoDict,
    create_socketio_connection: Callable[[str | None, TestClient | None], Awaitable[tuple[socketio.AsyncClient, str]]],
):
    with pytest.raises(SocketConnectionError):
        await create_socketio_connection("a:b", client)
