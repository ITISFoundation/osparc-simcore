# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable
# pylint: disable=too-many-arguments


import logging
from collections.abc import Callable

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from models_library.products import ProductName
from models_library.users import UserID
from pytest_mock import MockType
from pytest_simcore.helpers.assert_checks import assert_status
from pytest_simcore.helpers.webserver_login import NewUser, parse_test_marks
from servicelib.aiohttp import status
from servicelib.rest_constants import X_PRODUCT_NAME_HEADER
from servicelib.rest_responses import unwrap_envelope
from servicelib.utils_secrets import generate_password
from simcore_service_webserver.db.models import UserStatus
from simcore_service_webserver.groups.groups_service import auto_add_user_to_product_group
from simcore_service_webserver.login import _invitations_service
from simcore_service_webserver.login._application_keys import CONFIRMATION_SERVICE_APPKEY
from simcore_service_webserver.login.constants import (
    MSG_ACTIVATION_REQUIRED,
    MSG_EMAIL_SENT,
    MSG_LOGGED_IN,
    MSG_PASSWORD_CHANGED,
    MSG_USER_BANNED,
    MSG_USER_EXPIRED,
    MSG_WEAK_PASSWORD,
)
from simcore_service_webserver.login.settings import LoginOptions, get_plugin_settings
from simcore_service_webserver.products import products_service
from simcore_service_webserver.users import users_service
from yarl import URL

pytest_simcore_core_services_selection = [
    "postgres",
    "redis",
    "rabbit",
]

#
# NOTE: theses tests are hitting a 'global_rate_limit_route' decorated entrypoint: 'auth_reset_password'
#       and might fail with 'HTTPTooManyRequests' error.
#       At this point we did not find a clean solution to mock 'global_rate_limit_route'
#       and therefore disable the rate-limiting for tests. We ended up raising a bit the
#       request rate threshold.
#       SEE 'simcore_service_webserver.logging.handlers.py:reset_password'
#


@pytest.fixture
async def client(
    aiohttp_client: Callable,
    app_products_names: list[ProductName],
    disabled_setup_garbage_collector: MockType,
    mocked_notifications_service_send_message_from_template: MockType,
    # fixtures above must run before `web_server`
    web_server: TestServer,
) -> TestClient:
    assert app_products_names
    return await aiohttp_client(web_server)


async def test_invitation_code_does_not_complete_password_reset(
    client: TestClient,
    default_product_name: ProductName,
):
    assert client.app

    async with NewUser(app=client.app) as issuer:
        invitation = await _invitations_service.create_invitation_token(
            client.app, user_id=UserID(issuer["id"]), user_email=issuer["email"]
        )
        complete_reset_password_url = client.app.router["complete_reset_password"].url_for(code=invitation["code"])
        new_password = generate_password()

        response = await client.post(
            f"{complete_reset_password_url}",
            json={"password": new_password, "confirm": new_password},
        )
        assert response.status == status.HTTP_401_UNAUTHORIZED, (
            "an INVITATION code must not reset the issuer's password"
        )

        login_url = client.app.router["auth_login"].url_for()
        response = await client.post(
            f"{login_url}",
            json={"email": issuer["email"], "password": issuer["raw_password"]},
        )
        await assert_status(response, status.HTTP_200_OK)
        assert response.url.path == login_url.path

        products = {p.name: p for p in products_service.list_products(client.app)}
        product = products[default_product_name]
        invitation_data = await _invitations_service.check_and_consume_invitation(
            invitation_code=invitation["code"],
            guest_email="guest@example.com",
            product=product,
            app=client.app,
        )
        assert invitation_data.issuer == issuer["email"]


async def test_reset_password_code_is_not_an_invitation_code(
    client: TestClient,
    default_product_name: ProductName,
):
    assert client.app

    async with NewUser(app=client.app) as user:
        confirmation_service = client.app[CONFIRMATION_SERVICE_APPKEY]
        confirmation = await confirmation_service.get_or_create_confirmation_without_data(
            user_id=UserID(user["id"]), action="RESET_PASSWORD"
        )
        products = {p.name: p for p in products_service.list_products(client.app)}

        with pytest.raises(web.HTTPForbidden):
            await _invitations_service.check_and_consume_invitation(
                invitation_code=confirmation.code.get_secret_value(),
                guest_email="guest@example.com",
                product=products[default_product_name],
                app=client.app,
            )


async def test_invalid_invitation_code_never_logged(
    client: TestClient,
    default_product_name: ProductName,
    caplog: pytest.LogCaptureFixture,
    create_webserver_log_text: Callable[[], str],
):
    assert client.app
    caplog.set_level(logging.DEBUG)

    async with NewUser(app=client.app) as user:
        confirmation_service = client.app[CONFIRMATION_SERVICE_APPKEY]
        confirmation = await confirmation_service.create_confirmation(
            user_id=UserID(user["id"]), action="INVITATION", data="not-json"
        )
        code = confirmation.code.get_secret_value()
        products = {p.name: p for p in products_service.list_products(client.app)}

        with pytest.raises(web.HTTPForbidden):
            await _invitations_service.check_and_consume_invitation(
                invitation_code=code,
                guest_email="guest@example.com",
                product=products[default_product_name],
                app=client.app,
            )

        logged = create_webserver_log_text()
        assert "associated with an invalid" in logged, "the invalid-code warning stopped being logged"
        assert code not in logged, "invitation code leaked into the logs"


async def test_two_steps_action_confirmation_workflow(
    client: TestClient,
    login_options: LoginOptions,
    mocked_notifications_service_send_message_from_template: MockType,
    caplog: pytest.LogCaptureFixture,
):
    assert client.app

    async with NewUser(app=client.app) as user:
        reset_url = client.app.router["initiate_reset_password"].url_for()
        response = await client.post(
            f"{reset_url}",
            json={
                "email": user["email"],
            },
        )
        assert response.url.path == reset_url.path
        await assert_status(response, status.HTTP_200_OK, MSG_EMAIL_SENT.format(**user))

        # Extract confirmation link from notification service mock call
        mocked_notifications_service_send_message_from_template.assert_called_once()
        notification_context = mocked_notifications_service_send_message_from_template.call_args.kwargs["context"]
        assert notification_context["success"] is True
        assert notification_context["link"] is not None
        confirmation_url = URL(notification_context["link"]).path
        code = URL(confirmation_url).parts[-1]

        # Emulates USER clicks on email's link
        response = await client.get(confirmation_url)
        assert response.status == 200
        assert (
            response.url.path_qs
            == URL(login_options.LOGIN_REDIRECT).with_fragment(f"reset-password?code={code}").path_qs
        ), "Should redirect to front-end with special fragment"

        # Emulates FRONT-END:
        # SEE api/specs/webserver/v0/components/schemas/auth.yaml#/ResetPasswordForm
        complete_reset_password_url = client.app.router["complete_reset_password"].url_for(code=code)
        new_password = generate_password(12)  # above LoginSettings.LOGIN_PASSWORD_MIN_LENGTH
        response = await client.post(
            f"{complete_reset_password_url}",
            json={
                "password": new_password,
                "confirm": new_password,
            },
        )
        await assert_status(response, status.HTTP_200_OK, MSG_PASSWORD_CHANGED)
        assert response.url.path == complete_reset_password_url.path

        # Try NEW password
        logout_url = client.app.router["auth_logout"].url_for()
        response = await client.post(f"{logout_url}")
        assert response.url.path == logout_url.path
        await assert_status(response, status.HTTP_401_UNAUTHORIZED, "Unauthorized")

        login_url = client.app.router["auth_login"].url_for()
        response = await client.post(
            f"{login_url}",
            json={
                "email": user["email"],
                "password": new_password,
            },
        )
        await assert_status(response, status.HTTP_200_OK, MSG_LOGGED_IN)
        assert response.url.path == login_url.path

        # Ensure there are no warnings
        assert not any(record.levelname == "WARNING" for record in caplog.records), "Unexpected warnings found"


async def test_reset_password_link_uses_product_base_url_not_request_host(
    client: TestClient,
    default_product_name: ProductName,
    mocked_notifications_service_send_message_from_template: MockType,
):
    """The emailed confirmation link carries a one-time credential: its origin must come from
    the product's canonical base_url, never from the request's Host/X-Forwarded-Proto.
    """
    assert client.app

    async with NewUser(app=client.app) as user:
        reset_url = client.app.router["initiate_reset_password"].url_for()
        response = await client.post(
            f"{reset_url}",
            json={"email": user["email"]},
            headers={
                X_PRODUCT_NAME_HEADER: default_product_name,
                "Host": "evil.example",
                "X-Forwarded-Proto": "http",
            },
        )
        await assert_status(response, status.HTTP_200_OK, MSG_EMAIL_SENT.format(**user))

        notification_context = mocked_notifications_service_send_message_from_template.call_args.kwargs["context"]
        assert notification_context["success"] is True
        link = notification_context["link"]
        assert link is not None

        products = {p.name: p for p in products_service.list_products(client.app)}
        base_url = URL(f"{products[default_product_name].base_url}")
        link_url = URL(link)
        assert link_url.host == base_url.host, "confirmation link must carry the product canonical host"
        assert link_url.scheme == base_url.scheme
        assert "evil.example" not in link, "forged Host must not reach the emailed link"
        assert notification_context["host"] == base_url.host


async def test_weak_new_password_does_not_consume_confirmation_code(
    client: TestClient,
    default_product_name: ProductName,
    fake_weak_password: str,
    mocked_notifications_service_send_message_from_template: MockType,
):
    assert client.app

    async with NewUser(app=client.app) as user:
        reset_url = client.app.router["initiate_reset_password"].url_for()
        response = await client.post(
            f"{reset_url}",
            json={
                "email": user["email"],
            },
        )
        await assert_status(response, status.HTTP_200_OK, MSG_EMAIL_SENT.format(**user))

        notification_context = mocked_notifications_service_send_message_from_template.call_args.kwargs["context"]
        code = URL(notification_context["link"]).parts[-1]

        complete_reset_password_url = client.app.router["complete_reset_password"].url_for(code=code)
        min_length = get_plugin_settings(client.app, product_name=default_product_name).LOGIN_PASSWORD_MIN_LENGTH
        response = await client.post(
            f"{complete_reset_password_url}",
            json={
                "password": fake_weak_password,
                "confirm": fake_weak_password,
            },
        )
        assert response.status == status.HTTP_422_UNPROCESSABLE_CONTENT
        _, error = unwrap_envelope(await response.json())
        assert error["message"] == MSG_WEAK_PASSWORD.format(LOGIN_PASSWORD_MIN_LENGTH=min_length)

        # the same code can still complete the reset with a long-enough password
        new_password = generate_password(min_length)
        response = await client.post(
            f"{complete_reset_password_url}",
            json={
                "password": new_password,
                "confirm": new_password,
            },
        )
        await assert_status(response, status.HTTP_200_OK, MSG_PASSWORD_CHANGED)

        login_url = client.app.router["auth_login"].url_for()
        response = await client.post(
            f"{login_url}",
            json={
                "email": user["email"],
                "password": new_password,
            },
        )
        await assert_status(response, status.HTTP_200_OK, MSG_LOGGED_IN)


async def test_unknown_email(
    client: TestClient,
    capsys: pytest.CaptureFixture,
    caplog: pytest.LogCaptureFixture,
    user_email: str,
):
    assert client.app
    reset_url = client.app.router["initiate_reset_password"].url_for()

    response = await client.post(
        f"{reset_url}",
        json={
            "email": user_email,
        },
    )
    assert response.url.path == reset_url.path
    await assert_status(response, status.HTTP_200_OK, MSG_EMAIL_SENT.format(email=user_email))

    # email is not sent
    out, _ = capsys.readouterr()
    assert not parse_test_marks(out), "Expected no email to be sent"

    # Check logger warning
    logged_warnings = [record.message for record in caplog.records if record.levelname == "WARNING"]

    assert any(message.startswith("Password reset initiated") for message in logged_warnings), (
        f"Missing warning in {logged_warnings}"
    )


@pytest.mark.parametrize(
    "user_status,expected_msg",
    [
        (UserStatus.BANNED, MSG_USER_BANNED),
        (UserStatus.EXPIRED, MSG_USER_EXPIRED),
    ],
)
async def test_blocked_user(
    client: TestClient,
    capsys: pytest.CaptureFixture,
    caplog: pytest.LogCaptureFixture,
    user_status: UserStatus,
    expected_msg: str,
):
    assert client.app
    reset_url = client.app.router["initiate_reset_password"].url_for()

    async with NewUser({"status": user_status.name}, app=client.app) as user:
        response = await client.post(
            f"{reset_url}",
            json={
                "email": user["email"],
            },
        )

    assert response.url.path == reset_url.path
    await assert_status(response, status.HTTP_200_OK, MSG_EMAIL_SENT.format(**user))

    # email is not sent
    out, _ = capsys.readouterr()
    assert not parse_test_marks(out), "Expected no email to be sent"

    # expected_msg contains {support_email} at the end of the string
    logged_warnings = [record.message for record in caplog.records if record.levelname == "WARNING"]

    assert any(
        message.startswith("Password reset initiated") and expected_msg[:10] in message for message in logged_warnings
    ), f"Missing warning in {logged_warnings}"


async def test_inactive_user(client: TestClient, capsys: pytest.CaptureFixture, caplog: pytest.LogCaptureFixture):
    assert client.app
    reset_url = client.app.router["initiate_reset_password"].url_for()

    async with NewUser({"status": UserStatus.CONFIRMATION_PENDING.name}, app=client.app) as user:
        response = await client.post(
            f"{reset_url}",
            json={
                "email": user["email"],
            },
        )

    assert response.url.path == reset_url.path
    await assert_status(response, status.HTTP_200_OK, MSG_EMAIL_SENT.format(**user))

    # email is not sent
    out, _ = capsys.readouterr()
    assert not parse_test_marks(out), "Expected no email to be sent"

    logged_warnings = [record.message for record in caplog.records if record.levelname == "WARNING"]

    assert any(
        message.startswith("Password reset initiated") and MSG_ACTIVATION_REQUIRED[:20] in message
        for message in logged_warnings
    ), f"Missing warning in {logged_warnings}"


@pytest.fixture
def other_product_name(
    app_products_names: list[ProductName],
    default_product_name: ProductName,
) -> ProductName:
    return next(name for name in app_products_names if name != default_product_name)


async def test_unregistered_product(
    default_product_name: ProductName,
    other_product_name: ProductName,
    client: TestClient,
    capsys: pytest.CaptureFixture,
    caplog: pytest.LogCaptureFixture,
):
    assert client.app

    async with NewUser(app=client.app) as user:
        # allow in
        await auto_add_user_to_product_group(client.app, user_id=UserID(user["id"]), product_name=default_product_name)
        assert await users_service.is_user_in_product(
            client.app, user_id=UserID(user["id"]), product_name=default_product_name
        )
        assert not await users_service.is_user_in_product(
            client.app, user_id=UserID(user["id"]), product_name=other_product_name
        )

        # Simulate user registered in a different product
        reset_url = client.app.router["initiate_reset_password"].url_for()
        response = await client.post(
            f"{reset_url}",
            json={
                "email": user["email"],
            },
            headers={X_PRODUCT_NAME_HEADER: other_product_name},
        )
        assert response.url.path == reset_url.path
        await assert_status(response, status.HTTP_200_OK, MSG_EMAIL_SENT.format(**user))

        # Email is printed in the out
        out, _ = capsys.readouterr()
        assert not parse_test_marks(out), "Expected no email to be sent"

        # expected_msg contains {support_email} at the end of the string
        logged_warnings = [record.message for record in caplog.records if record.levelname == "WARNING"]

        assert any(message.startswith("Password reset initiated") for message in logged_warnings), (
            f"Missing warning in {logged_warnings}"
        )
