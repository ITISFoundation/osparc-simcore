# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable
# pylint: disable=protected-access

"""DB invitation codes stay bound to the email/product they were issued for:
/auth/register refuses an unbound code's mismatches without consuming it, and
unusable codes are dropped instead of retried.
"""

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
from simcore_service_webserver.db.models import UserStatus
from simcore_service_webserver.login import _auth_service, _invitations_service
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


async def _register_victim(client: TestClient, victim: UserInfoDict, invitation: str) -> ClientResponse:
    assert client.app
    url = client.app.router["auth_register"].url_for()
    return await client.post(
        f"{url}",
        json={
            "email": victim["email"],
            "password": DEFAULT_TEST_PASSWORD,
            "invitation": invitation,
        },
    )


async def test_db_invitation_rejects_wrong_email(
    client: TestClient,
    victim_outside_product: UserInfoDict,
    mocked_notifications_service_send_message_from_template: mock.AsyncMock,
):
    """A DB invitation code whose guest tag is another email cannot register"""
    code = await _create_invitation_code(client, victim_outside_product, guest_email="alice@acme.com")
    response = await _register_victim(client, victim_outside_product, code)
    _, error = await assert_status(response, status.HTTP_403_FORBIDDEN)
    assert "different email" in error["message"]


async def test_db_invitation_guest_match_is_case_insensitive(
    client: TestClient,
    victim_outside_product: UserInfoDict,
    mocked_notifications_service_send_message_from_template: mock.AsyncMock,
):
    """A guest tag differing only in case still binds to the account"""
    victim = victim_outside_product
    # deterministic case-mixing so the guest never matches the account exactly
    mixed_case = "".join(c.upper() if i % 2 else c.lower() for i, c in enumerate(victim["email"]))
    assert mixed_case != victim["email"]  # otherwise this test proves nothing
    code = await _create_invitation_code(client, victim, guest_email=mixed_case)
    response = await _register_victim(client, victim, code)
    await assert_status(response, status.HTTP_202_ACCEPTED)


async def test_db_invitation_without_guest_is_unbound(
    client: TestClient,
    victim_outside_product: UserInfoDict,
    mocked_notifications_service_send_message_from_template: mock.AsyncMock,
):
    """A legacy code carrying no guest is accepted at consumption, flow continues with 2FA"""
    code = await _create_invitation_code(client, victim_outside_product, guest_email=None)
    response = await _register_victim(client, victim_outside_product, code)
    await assert_status(response, status.HTTP_202_ACCEPTED)


async def test_db_invitation_free_text_guest_is_not_bound(
    client: TestClient,
    victim_outside_product: UserInfoDict,
    mocked_notifications_service_send_message_from_template: mock.AsyncMock,
):
    """A CLI-style free-text guest tag binds nothing: any email may register"""
    code = await _create_invitation_code(client, victim_outside_product, guest_email="invitation-20260102-3")
    response = await _register_victim(client, victim_outside_product, code)
    await assert_status(response, status.HTTP_202_ACCEPTED)


async def test_db_invitation_pretty_form_guest_binds_to_the_address(
    client: TestClient,
    victim_outside_product: UserInfoDict,
    mocked_notifications_service_send_message_from_template: mock.AsyncMock,
):
    """A guest tag written as 'Name <addr@domain>' binds to addr@domain:
    the account holding that email passes the check and continues with 2FA
    """
    victim = victim_outside_product
    code = await _create_invitation_code(client, victim, guest_email=f"Patient Victim <{victim['email']}>")
    response = await _register_victim(client, victim, code)
    await assert_status(response, status.HTTP_202_ACCEPTED)


async def test_db_invitation_product_binding(
    client: TestClient,
    app_products_names: list[ProductName],
    victim_outside_product: UserInfoDict,
    mocked_notifications_service_send_message_from_template: mock.AsyncMock,
):
    assert client.app
    # the app_products_names fixture pins 'osparc' as the default (first) product
    product_a = app_products_names[0]
    product_b = next(name for name in app_products_names if name != product_a)

    # code bound to another product -> rejected in product_a's deployment
    code = await _create_invitation_code(client, victim_outside_product, product=product_b)
    response = await _register_victim(client, victim_outside_product, code)
    _, error = await assert_status(response, status.HTTP_403_FORBIDDEN)
    assert "not issued for this product" in error["message"]

    # the refused code is NOT consumed: it stays for a submission in its product
    confirmation_service = get_confirmation_service(client.app)
    assert await confirmation_service.get_confirmation(filter_dict={"code": code})

    # a code bound to the current product passes the binding and is consumed
    code = await _create_invitation_code(client, victim_outside_product, product=product_a)
    response = await _register_victim(client, victim_outside_product, code)
    await assert_status(response, status.HTTP_202_ACCEPTED)
    assert await confirmation_service.get_confirmation(filter_dict={"code": code}) is None


async def test_db_invitation_survives_email_mismatch(
    client: TestClient,
    victim_outside_product: UserInfoDict,
    mocked_notifications_service_send_message_from_template: mock.AsyncMock,
    cleanup_db_tables: None,
    user_password: str,
):
    """A code refused for an email mismatch stays usable by its intended guest"""
    assert client.app
    # NOTE: an email distinct from victim_outside_product's (that fixture reuses
    # the 'user_email' value)
    intended_guest_email = "intended-guest@acme.com"
    code = await _create_invitation_code(client, victim_outside_product, guest_email=intended_guest_email)

    url = client.app.router["auth_register"].url_for()
    # submitted under the wrong email: refused, code NOT consumed
    response = await client.post(
        url.path,
        json={
            "email": victim_outside_product["email"],
            "password": DEFAULT_TEST_PASSWORD,
            "invitation": code,
        },
    )
    await assert_status(response, status.HTTP_403_FORBIDDEN)

    # same code, intended guest: consumes and registers
    response = await client.post(
        url.path,
        json={
            "email": intended_guest_email,
            "password": user_password,
            "confirm": user_password,
            "invitation": code,
        },
    )
    await assert_status(response, status.HTTP_200_OK)
    user = await _auth_service.get_user_or_none(client.app, email=intended_guest_email)
    assert user is not None
    assert user["status"] == UserStatus.ACTIVE.name


async def test_db_invitation_with_unreadable_data_is_rejected_and_dropped(
    client: TestClient,
    victim_outside_product: UserInfoDict,
):
    """A confirmation row whose data is not a valid invitation answers the
    'could not be read' 403 and the row is removed, so it cannot be retried
    """
    assert client.app
    confirmation = await get_confirmation_service(client.app).create_confirmation(
        user_id=UserID(victim_outside_product["id"]),
        action=_invitations_service.ConfirmationAction.INVITATION.name,
        # a stored row can predate the schema; trial_account_days must be positive
        data='{"issuer": "ops@example.com", "trial_account_days": -5}',
    )
    code = confirmation.code.get_secret_value()

    response = await _register_victim(client, victim_outside_product, code)
    _, error = await assert_status(response, status.HTTP_403_FORBIDDEN)
    assert "could not be read" in error["message"]

    # the unreadable row is consumed: a retry cannot reuse it
    assert await get_confirmation_service(client.app).get_confirmation(filter_dict={"code": code}) is None
