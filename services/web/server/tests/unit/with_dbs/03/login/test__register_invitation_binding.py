# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable
# pylint: disable=protected-access

"""DB invitation codes are bound to the product they carry: foreign-product codes
are refused unconsumed, the guest tag binds no email, unreadable rows are dropped.
"""

import logging
from unittest import mock

import pytest
import sqlalchemy as sa
from aiohttp import ClientResponse
from aiohttp.test_utils import TestClient
from models_library.products import ProductName
from models_library.users import UserID
from pytest_simcore.helpers.assert_checks import assert_status
from pytest_simcore.helpers.webserver_users import DEFAULT_TEST_PASSWORD, UserInfoDict
from servicelib.aiohttp import status
from simcore_service_webserver.login import _invitations_service
from simcore_service_webserver.login._controller.rest._rest_dependencies import (
    get_confirmation_service,
)

pytest_simcore_core_services_selection = ["postgres", "redis", "rabbit"]
pytest_simcore_ops_services_selection = []

pytestmark = pytest.mark.usefixtures("clean_2fa_redis_state")


@pytest.fixture
def postgres_db(postgres_db_with_2fa_enabled_for_osparc: sa.engine.Engine) -> sa.engine.Engine:
    """'osparc' product with LOGIN_2FA_REQUIRED + twilio sid"""
    return postgres_db_with_2fa_enabled_for_osparc


async def _create_invitation_code(
    client: TestClient,
    issuer: UserInfoDict,
    *,
    guest_email: str | None = None,
    product: ProductName | None = None,
) -> str:
    assert client.app
    data = _invitations_service.ConfirmedInvitationData(
        issuer="ops@example.com",
        guest=guest_email,
        trial_account_days=None,
        product=product,
    )
    confirmation = await get_confirmation_service(client.app).create_confirmation(
        user_id=UserID(issuer["id"]),
        action=_invitations_service.ConfirmationAction.INVITATION.name,
        data=data.model_dump_json(),
    )
    return confirmation.code.get_secret_value()


async def _register_user(client: TestClient, user: UserInfoDict, invitation: str) -> ClientResponse:
    assert client.app
    url = client.app.router["auth_register"].url_for()
    return await client.post(
        f"{url}",
        json={
            "email": user["email"],
            "password": DEFAULT_TEST_PASSWORD,
            "invitation": invitation,
        },
    )


@pytest.mark.parametrize(
    "guest_email,product",
    [
        pytest.param("someone-else@acme.com", None, id="guest_is_reference_tag"),
        pytest.param(None, None, id="legacy_code_without_product"),
    ],
)
async def test_unbound_db_invitation_is_accepted(
    client: TestClient,
    guest_email: str | None,
    product: ProductName | None,
    active_user_outside_product: UserInfoDict,
    mocked_notifications_service_send_message_from_template: mock.AsyncMock,
):
    """A code carrying no email or product claim is accepted, and the flow
    continues with 2FA: `guest` is only a reference tag (service-type codes bind
    emails) and a legacy code has no product to guard against
    """
    code = await _create_invitation_code(client, active_user_outside_product, guest_email=guest_email, product=product)
    response = await _register_user(client, active_user_outside_product, code)
    await assert_status(response, status.HTTP_202_ACCEPTED)


async def test_db_invitation_product_binding(
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
    app_products_names: list[ProductName],
    active_user_outside_product: UserInfoDict,
    mocked_notifications_service_send_message_from_template: mock.AsyncMock,
):
    assert client.app
    caplog.set_level(logging.WARNING)
    product_a = app_products_names[0]  # the product the client app serves
    product_b = next(name for name in app_products_names if name != product_a)

    code = await _create_invitation_code(client, active_user_outside_product, product=product_b)
    response = await _register_user(client, active_user_outside_product, code)
    _, error = await assert_status(response, status.HTTP_403_FORBIDDEN)
    assert "not issued for this product" in error["message"]

    assert code not in caplog.text
    assert active_user_outside_product["email"] in caplog.text
    assert '"issuer_user_id"' in caplog.text

    # refused, and NOT consumed: it stays for a submission in its product
    confirmation_service = get_confirmation_service(client.app)
    assert await confirmation_service.get_confirmation(filter_dict={"code": code})

    code = await _create_invitation_code(client, active_user_outside_product, product=product_a)
    response = await _register_user(client, active_user_outside_product, code)
    await assert_status(response, status.HTTP_202_ACCEPTED)
    assert await confirmation_service.get_confirmation(filter_dict={"code": code}) is None


async def test_db_invitation_with_unreadable_data_is_rejected_and_dropped(
    client: TestClient,
    active_user_outside_product: UserInfoDict,
):
    """A row whose data does not validate answers 'could not be read' and is dropped"""
    assert client.app
    confirmation = await get_confirmation_service(client.app).create_confirmation(
        user_id=UserID(active_user_outside_product["id"]),
        action=_invitations_service.ConfirmationAction.INVITATION.name,
        data='{"issuer": "ops@example.com", "trial_account_days": -5}',  # must be positive
    )
    code = confirmation.code.get_secret_value()

    response = await _register_user(client, active_user_outside_product, code)
    _, error = await assert_status(response, status.HTTP_403_FORBIDDEN)
    assert "could not be read" in error["message"]
    assert await get_confirmation_service(client.app).get_confirmation(filter_dict={"code": code}) is None
