# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable
# pylint: disable=too-many-arguments

import logging
from collections.abc import Callable, Coroutine
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp.test_utils import TestClient
from common_library.users_enums import UserStatus
from models_library.products import ProductName
from models_library.users import UserID
from pytest_simcore.helpers.webserver_users import UserInfoDict
from servicelib.aiohttp import status
from simcore_service_webserver.login._confirmation_repository import (
    ConfirmationRepository,
)
from simcore_service_webserver.login._models import ActionLiteralStr, Confirmation
from simcore_service_webserver.users import _users_service
from simcore_service_webserver.wallets import _api as _wallets_service
from simcore_service_webserver.wallets import _db as _wallets_repository

pytest_simcore_core_services_selection = [
    "postgres",
    "redis",
    "rabbit",
]

type CreateTokenCallable = Callable[[UserID, ActionLiteralStr, str | None], Coroutine[Any, Any, Confirmation]]


@pytest.fixture
async def create_valid_confirmation_token(
    confirmation_repository: ConfirmationRepository,
) -> CreateTokenCallable:
    """Fixture to create a valid confirmation token for a given action."""

    async def _create_token(user_id: UserID, action: ActionLiteralStr, data: str | None = None) -> Confirmation:
        return await confirmation_repository.create_confirmation(user_id=user_id, action=action, data=data)

    return _create_token


async def test_confirm_registration(
    client: TestClient,
    create_valid_confirmation_token: CreateTokenCallable,
    unconfirmed_user: UserInfoDict,
    product_name: ProductName,
):
    assert unconfirmed_user["status"] == UserStatus.CONFIRMATION_PENDING
    target_user_id = UserID(unconfirmed_user["id"])
    confirmation = await create_valid_confirmation_token(target_user_id, "REGISTRATION", None)
    code = confirmation.code.get_secret_value()

    # clicks link to confirm registration
    response = await client.get(f"/v0/auth/confirmation/{code}")
    assert response.status == status.HTTP_200_OK

    # checks redirection
    assert len(response.history) == 1
    assert response.history[0].status == status.HTTP_302_FOUND
    assert response.history[0].headers["Location"].endswith("/#?registered=true")

    # checks _handle_confirm_registration updated status
    assert client.app
    user = await _users_service.get_user(client.app, user_id=UserID(unconfirmed_user["id"]))
    assert user["status"] == UserStatus.ACTIVE

    # checks that the user has one wallet created (via SIGNAL_ON_USER_CONFIRMATION)
    wallets = await _wallets_service.list_wallets_for_user(
        client.app, user_id=UserID(unconfirmed_user["id"]), product_name=product_name
    )
    assert len(wallets) == 1

    # delete to allow teardown
    await _wallets_repository.delete_wallet(
        client.app,
        wallet_id=wallets[0].wallet_id,
        product_name=product_name,
    )


async def test_confirm_change_email(
    client: TestClient,
    create_valid_confirmation_token: CreateTokenCallable,
    registered_user: UserInfoDict,
):
    assert registered_user["status"] == UserStatus.ACTIVE

    user_id = UserID(registered_user["id"])
    confirmation = await create_valid_confirmation_token(user_id, "CHANGE_EMAIL", "new_" + registered_user["email"])
    code = confirmation.code.get_secret_value()

    # clicks link to confirm registration
    response = await client.get(f"/v0/auth/confirmation/{code}")
    assert response.status == status.HTTP_200_OK

    # checks _handle_confirm_registration updated status
    assert client.app
    user = await _users_service.get_user(client.app, user_id=UserID(registered_user["id"]))
    assert user["email"] == "new_" + registered_user["email"]


async def test_confirm_reset_password(
    client: TestClient,
    create_valid_confirmation_token: CreateTokenCallable,
    registered_user: UserInfoDict,
):
    user_id = UserID(registered_user["id"])
    confirmation = await create_valid_confirmation_token(user_id, "RESET_PASSWORD", None)
    code = confirmation.code.get_secret_value()

    response = await client.get(f"/v0/auth/confirmation/{code}")
    assert response.status == status.HTTP_200_OK

    # checks redirection
    assert len(response.history) == 1
    assert response.history[0].status == status.HTTP_302_FOUND
    assert response.history[0].headers["Location"].endswith(f"/#reset-password?code={code}")


@pytest.mark.parametrize(
    "action",
    [
        pytest.param("RESET_PASSWORD", id="code-carried-in-redirect-url-fragment"),
        pytest.param("CHANGE_EMAIL", id="confirmation-object-passed-to-logger"),
    ],
)
async def test_confirmation_code_never_logged(
    client: TestClient,
    create_valid_confirmation_token: CreateTokenCallable,
    registered_user: UserInfoDict,
    caplog: pytest.LogCaptureFixture,
    action: ActionLiteralStr,
):
    """The confirmation code is a secret: it must never reach the application logs,
    not even indirectly through the redirect URL (fragment) in the success log line
    """
    caplog.set_level(logging.DEBUG)

    user_id = UserID(registered_user["id"])
    data = f"new_{registered_user['email']}" if action == "CHANGE_EMAIL" else None
    confirmation = await create_valid_confirmation_token(user_id, action, data)
    code = confirmation.code.get_secret_value()

    response = await client.get(f"/v0/auth/confirmation/{code}")
    assert response.status == status.HTTP_200_OK

    logged = "\n".join(
        record.getMessage() for record in caplog.records if record.name.startswith("simcore_service_webserver")
    )
    assert f"Confirms {action} of user {user_id}" in logged, "the confirmation event stopped being logged"
    assert code not in logged, "confirmation code leaked into the logs"


async def test_handler_exception_logging(
    client: TestClient,
    create_valid_confirmation_token: CreateTokenCallable,
    registered_user: UserInfoDict,
):
    user_id = UserID(registered_user["id"])
    confirmation = await create_valid_confirmation_token(user_id, "REGISTRATION", None)
    code = confirmation.code.get_secret_value()

    with (
        patch(
            "simcore_service_webserver.login._controller.rest.confirmation._handle_confirm_registration",
            new_callable=AsyncMock,
            side_effect=Exception("Test exception"),
        ) as mock_handler,
        patch("simcore_service_webserver.login._controller.rest.confirmation._logger.exception") as mock_logger,
    ):
        response = await client.get(f"/v0/auth/confirmation/{code}")
        assert response.status == status.HTTP_200_OK

        # checks redirection
        assert len(response.history) == 1
        assert response.history[0].status == status.HTTP_302_FOUND
        assert "/#/error?message=" in response.history[0].headers["Location"]

        mock_handler.assert_called_once()
        mock_logger.assert_called_once()
