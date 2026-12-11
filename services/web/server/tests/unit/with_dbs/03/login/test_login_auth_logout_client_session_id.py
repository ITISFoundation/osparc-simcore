# pylint: disable=unused-argument
# pylint: disable=unused-variable
"""The tab id sent on logout is validated as a UUID: it reaches the socket-observer
cleanup, which interpolates it into Redis session-registry keys."""

import pytest
from aiohttp.test_utils import TestClient
from pytest_simcore.helpers.assert_checks import assert_status
from pytest_simcore.helpers.webserver_users import UserInfoDict
from servicelib.aiohttp import status
from simcore_postgres_database.models.users import UserRole

pytest_simcore_core_services_selection = [
    "postgres",
    "redis",
    "rabbit",
]


@pytest.fixture
def user_role() -> UserRole:
    return UserRole.USER


@pytest.mark.parametrize("invalid_session_id", ["a:b", "a=b", "not-a-uuid"])
async def test_logout_rejects_malformed_client_session_id(
    client: TestClient,
    logged_user: UserInfoDict,
    invalid_session_id: str,
):
    url = client.app.router["auth_logout"].url_for()
    resp = await client.post(f"{url}", json={"client_session_id": invalid_session_id})

    await assert_status(resp, status.HTTP_422_UNPROCESSABLE_CONTENT)


async def test_logout_accepts_uuid_client_session_id(client: TestClient, logged_user: UserInfoDict):
    url = client.app.router["auth_logout"].url_for()
    resp = await client.post(f"{url}", json={"client_session_id": "5ac57685-c40f-448f-8711-70be1936fd63"})

    await assert_status(resp, status.HTTP_200_OK)
