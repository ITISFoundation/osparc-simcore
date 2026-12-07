import logging
import re
from collections.abc import Callable
from datetime import timedelta

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from models_library.users import UserID
from pydantic import HttpUrl
from pytest_simcore.helpers.webserver_users import UserInfoDict
from simcore_service_webserver.constants import RQ_PRODUCT_KEY
from simcore_service_webserver.login import _confirmation_web
from simcore_service_webserver.login._confirmation_service import ConfirmationService
from simcore_service_webserver.products import products_web
from simcore_service_webserver.products.models import Product

pytest_simcore_core_services_selection = [
    "postgres",
    "redis",
    "rabbit",
]


async def test_validate_confirmation_code_requires_expected_action(
    confirmation_service: ConfirmationService,
    registered_user: UserInfoDict,
):
    user_id = registered_user["id"]

    invitation_confirmation = await confirmation_service.create_confirmation(
        user_id=UserID(user_id), action="INVITATION", data="{}"
    )

    validated = await confirmation_service.validate_confirmation_code(
        invitation_confirmation.code.get_secret_value(), expected_action="INVITATION"
    )
    assert validated is not None
    assert validated.action == "INVITATION"

    assert (
        await confirmation_service.validate_confirmation_code(
            invitation_confirmation.code.get_secret_value(), expected_action="RESET_PASSWORD"
        )
        is None
    ), "a code created for INVITATION must not authorize RESET_PASSWORD"

    invitation_code = invitation_confirmation.code.get_secret_value()
    assert await confirmation_service.get_confirmation({"code": invitation_code}) is not None

    assert await confirmation_service.validate_confirmation_code(invitation_code, expected_action=None) is not None


async def test_confirmation_token_workflow(
    confirmation_service: ConfirmationService,
    registered_user: UserInfoDict,
):
    # Step 1: Create a new confirmation token
    user_id = UserID(registered_user["id"])
    action = "RESET_PASSWORD"
    confirmation = await confirmation_service.get_or_create_confirmation_without_data(user_id=user_id, action=action)

    assert confirmation is not None
    assert confirmation.user_id == user_id
    assert confirmation.action == action

    # Step 2: Check that the token is not expired
    assert not confirmation_service.is_confirmation_expired(confirmation)

    # Step 3: Validate the confirmation code
    code = confirmation.code.get_secret_value()
    validated_confirmation = await confirmation_service.validate_confirmation_code(code, expected_action=action)

    assert validated_confirmation is not None
    assert validated_confirmation.code.get_secret_value() == code
    assert validated_confirmation.user_id == user_id
    assert validated_confirmation.action == action

    # Step 4: Create confirmation link
    app = web.Application()

    async def mock_handler(request: web.Request):
        assert request.match_info["code"] == code
        return web.Response()

    app.router.add_get("/auth/confirmation/{code}", mock_handler, name="auth_confirmation")
    product = Product(
        name="osparc",
        display_name="OSPARC",
        host_regex=re.compile(r"canonical\.example"),
        base_url=HttpUrl("https://canonical.example"),
        support_email="support@canonical.example",
        login_settings={},
    )
    app[products_web.PRODUCTS_APPKEY] = {product.name: product}

    # Host and X-Forwarded-Proto are attacker-controlled and must NOT reach the link
    request = make_mocked_request(
        "GET",
        "/auth/confirmation/{code}",
        app=app,
        headers={"Host": "evil.example", "X-Forwarded-Proto": "http"},
    )
    request[RQ_PRODUCT_KEY] = product.name

    # Create confirmation link
    confirmation_link = _confirmation_web.make_confirmation_link(request, code)

    # Assertions
    assert confirmation_link.startswith("https://canonical.example/auth/confirmation/")
    assert code in confirmation_link
    assert "evil.example" not in confirmation_link


async def test_expired_confirmation_token(
    confirmation_service: ConfirmationService,
    registered_user: UserInfoDict,
):
    user_id = UserID(registered_user["id"])
    action = "CHANGE_EMAIL"

    # Create a brand new confirmation token
    confirmation_1 = await confirmation_service.get_or_create_confirmation_without_data(user_id=user_id, action=action)

    assert confirmation_1 is not None
    assert confirmation_1.user_id == user_id
    assert confirmation_1.action == action

    # Check that the token is not expired
    assert not confirmation_service.is_confirmation_expired(confirmation_1)
    assert confirmation_service.get_expiration_date(confirmation_1)

    confirmation_2 = await confirmation_service.get_or_create_confirmation_without_data(user_id=user_id, action=action)

    assert confirmation_2 == confirmation_1

    # Enforce ALL EXPIRED
    confirmation_service.options.CHANGE_EMAIL_CONFIRMATION_LIFETIME = 0
    assert confirmation_service.options.get_confirmation_lifetime(action) == timedelta(seconds=0)

    confirmation_3 = await confirmation_service.get_or_create_confirmation_without_data(user_id=user_id, action=action)

    # when expired, it gets renewed
    assert confirmation_3 != confirmation_1

    # now all have expired
    assert (
        await confirmation_service.validate_confirmation_code(
            confirmation_1.code.get_secret_value(), expected_action=action
        )
        is None
    )
    assert (
        await confirmation_service.validate_confirmation_code(
            confirmation_2.code.get_secret_value(), expected_action=action
        )
        is None
    )
    assert (
        await confirmation_service.validate_confirmation_code(
            confirmation_3.code.get_secret_value(), expected_action=action
        )
        is None
    )


async def test_expired_confirmation_code_never_logged(
    confirmation_service: ConfirmationService,
    registered_user: UserInfoDict,
    caplog: pytest.LogCaptureFixture,
    create_webserver_log_text: Callable[[], str],
):
    """The expired-token warning passes the whole Confirmation to the logger: the
    code must stay masked even when the token is rejected as expired
    """
    caplog.set_level(logging.DEBUG)

    confirmation = await confirmation_service.get_or_create_confirmation_without_data(
        user_id=UserID(registered_user["id"]), action="RESET_PASSWORD"
    )
    code = confirmation.code.get_secret_value()

    confirmation_service.options.RESET_PASSWORD_CONFIRMATION_LIFETIME = 0

    assert await confirmation_service.validate_confirmation_code(code, expected_action="RESET_PASSWORD") is None

    logged = create_webserver_log_text()
    assert "Used expired token" in logged, "the expired-token warning stopped being logged"
    assert code not in logged, "confirmation code leaked into the logs"
