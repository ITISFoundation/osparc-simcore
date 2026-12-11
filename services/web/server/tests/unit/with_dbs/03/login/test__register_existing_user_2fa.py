# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable
# pylint: disable=protected-access

"""/auth/register must not grant a session from a password check alone on
2FA-required products: an existing account continues through the same second
factor as auth_login.
"""

import contextlib
from collections.abc import AsyncIterator
from unittest import mock

import pytest
import sqlalchemy as sa
from aiohttp import ClientResponse
from aiohttp.test_utils import TestClient
from models_library.authentication import TwoFactorAuthenticationMethod
from models_library.products import ProductName
from models_library.users import UserID
from pytest_mock import MockerFixture, MockType
from pytest_simcore.helpers.assert_checks import assert_status
from pytest_simcore.helpers.webserver_login import NewInvitation, NewUser
from pytest_simcore.helpers.webserver_users import DEFAULT_TEST_PASSWORD, UserInfoDict
from servicelib.aiohttp import status
from simcore_postgres_database.models.wallets import wallets
from simcore_service_webserver.db.models import (
    GroupType,
    UserStatus,
    confirmations,
    groups,
    products,
    user_to_groups,
    users,
)
from simcore_service_webserver.db.plugin import get_asyncpg_engine
from simcore_service_webserver.login import _auth_service, _invitations_service
from simcore_service_webserver.login._controller.rest._rest_dependencies import (
    get_confirmation_service,
)
from simcore_service_webserver.login.constants import (
    CODE_2FA_EMAIL_CODE_REQUIRED,
    CODE_2FA_SMS_CODE_REQUIRED,
    CODE_PHONE_NUMBER_REQUIRED,
    MAX_2FA_CODE_RESEND,
    MSG_2FA_UNAVAILABLE_AFTER_REGISTRATION,
    MSG_LOGGED_IN,
)
from simcore_service_webserver.login.errors import SendingVerificationSmsError
from simcore_service_webserver.login.settings import LOGIN_SETTINGS_PER_PRODUCT_APPKEY
from simcore_service_webserver.user_preferences import user_preferences_service
from simcore_service_webserver.user_preferences.models import (
    TwoFAFrontendUserPreference,
)

pytest_simcore_core_services_selection = ["postgres", "redis", "rabbit"]
pytest_simcore_ops_services_selection = []

pytestmark = pytest.mark.usefixtures("clean_2fa_redis_state")


@pytest.fixture
def postgres_db(postgres_db_with_2fa_enabled_for_osparc: sa.engine.Engine) -> sa.engine.Engine:
    """'osparc' product with LOGIN_2FA_REQUIRED + twilio sid"""
    return postgres_db_with_2fa_enabled_for_osparc


@pytest.fixture
async def victim_outside_product(
    client: TestClient,
    user_email: str,
) -> AsyncIterator[UserInfoDict]:
    """Existing ACTIVE account that is NOT a member of the default product:
    the state where /auth/register reaches the existing-user branch
    """
    assert client.app
    async with NewUser(
        user_data={"email": user_email, "status": UserStatus.ACTIVE.name},
        app=client.app,
    ) as user:
        # NewUser auto-joins the default product: remove that membership (and
        # commit it) so that registration in the default product reaches the
        # existing-user branch instead of raising 409
        async with get_asyncpg_engine(client.app).begin() as conn:
            product_group_ids = (
                (await conn.execute(sa.select(products.c.group_id).where(products.c.group_id.is_not(None))))
                .scalars()
                .all()
            )
            await conn.execute(
                user_to_groups.delete().where(
                    (user_to_groups.c.uid == user["id"]) & (user_to_groups.c.gid.in_(product_group_ids))
                )
            )
        try:
            yield user
        finally:
            # rows referencing the user (directly or via its personal group)
            # must go before the user teardown in NewUser.__aexit__:
            # - invitation confirmations (FK to users)
            # - wallets, created by the product-access grant, whose gid is
            #   RESTRICTed to the user's owner group
            async with get_asyncpg_engine(client.app).begin() as conn:
                primary_gid = (
                    sa.select(user_to_groups.c.gid)
                    .select_from(sa.join(groups, user_to_groups, user_to_groups.c.gid == groups.c.gid))
                    .where((user_to_groups.c.uid == user["id"]) & (groups.c.type == GroupType.PRIMARY))
                )
                await conn.execute(wallets.delete().where(wallets.c.owner.in_(primary_gid)))
                await conn.execute(confirmations.delete().where(confirmations.c.user_id == user["id"]))


async def _create_invitation_code(
    client: TestClient,
    issuer: UserInfoDict,
    *,
    guest_email: str | None = None,
    product: ProductName | None = None,
    trial_days: int | None = None,
) -> str:
    assert client.app
    data = _invitations_service.ConfirmedInvitationData(
        issuer="ops@example.com",
        guest=guest_email,
        trial_account_days=trial_days,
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


async def _register(client: TestClient, *, email: str, password: str, invitation: str) -> ClientResponse:
    assert client.app
    url = client.app.router["auth_register"].url_for()
    return await client.post(
        url.path,
        json={
            "email": email,
            "password": password,
            "confirm": password,
            "invitation": invitation,
        },
    )


async def test_register_existing_sms_account_continues_over_registered_phone(
    client: TestClient,
    victim_outside_product: UserInfoDict,
    user_phone_number: str,
    mocked_twilio_service: dict[str, MockType],
    mocked_notifications_service_send_message_from_template: mock.AsyncMock,
):
    """An existing account with a confirmed phone gets 202 SMS_CODE_REQUIRED:
    the code goes to that phone, no identity is granted before verification,
    and the half-open session may resend and then complete via auth_login_2fa
    """
    assert client.app
    victim = victim_outside_product
    async with get_asyncpg_engine(client.app).begin() as conn:
        await conn.execute(users.update().values(phone=user_phone_number).where(users.c.id == victim["id"]))
    await user_preferences_service.set_frontend_user_preference(
        client.app,
        user_id=UserID(victim["id"]),
        product_name="osparc",
        frontend_preference_identifier=TwoFAFrontendUserPreference().preference_identifier,
        value=TwoFactorAuthenticationMethod.SMS,
    )

    invitation = await _create_invitation_code(client, victim)
    response = await _register_victim(client, victim, invitation)
    data, _ = await assert_status(response, status.HTTP_202_ACCEPTED)
    assert data["name"] == CODE_2FA_SMS_CODE_REQUIRED

    # delivered to the account's already-registered phone
    sms_kwargs = mocked_twilio_service["send_sms_code"].call_args.kwargs
    assert sms_kwargs["phone_number"] == user_phone_number

    # no session identity yet
    logout_url = client.app.router["auth_logout"].url_for()
    response = await client.post(f"{logout_url}", json={})
    assert response.status == status.HTTP_401_UNAUTHORIZED

    # the continuation access grants cover resend: a second code goes to the
    # same phone; the login below proves the delivered value is the valid one
    url = client.app.router["auth_resend_2fa_code"].url_for()
    response = await client.post(f"{url}", json={"email": victim["email"], "via": "SMS"})
    await assert_status(response, status.HTTP_200_OK)
    assert mocked_twilio_service["send_sms_code"].call_count == 2
    assert mocked_twilio_service["send_sms_code"].call_args.kwargs["phone_number"] == user_phone_number
    resent_code = mocked_twilio_service["send_sms_code"].call_args.kwargs["code"]

    url = client.app.router["auth_login_2fa"].url_for()
    response = await client.post(f"{url}", json={"email": victim["email"], "code": resent_code})
    data, _ = await assert_status(response, status.HTTP_200_OK)
    assert MSG_LOGGED_IN in data["message"]

    # the identity is now usable
    response = await client.post(f"{logout_url}", json={})
    assert response.status == status.HTTP_200_OK


async def test_register_existing_email_2fa_account_resends_and_completes(
    client: TestClient,
    victim_outside_product: UserInfoDict,
    mocked_notifications_service_send_message_from_template: mock.AsyncMock,
):
    """An existing account with the EMAIL preference gets 202 EMAIL_CODE_REQUIRED
    and completes through auth_resend_2fa_code + auth_login_2fa
    """
    assert client.app
    victim = victim_outside_product
    await user_preferences_service.set_frontend_user_preference(
        client.app,
        user_id=UserID(victim["id"]),
        product_name="osparc",
        frontend_preference_identifier=TwoFAFrontendUserPreference().preference_identifier,
        value=TwoFactorAuthenticationMethod.EMAIL,
    )

    invitation = await _create_invitation_code(client, victim)
    response = await _register_victim(client, victim, invitation)
    data, _ = await assert_status(response, status.HTTP_202_ACCEPTED)
    assert data["name"] == CODE_2FA_EMAIL_CODE_REQUIRED

    def _email_codes() -> list[str]:
        return [
            call.kwargs["context"]["code"]
            for call in mocked_notifications_service_send_message_from_template.call_args_list
            if call.kwargs["template_name"] == "new_2fa_code"
        ]

    assert _email_codes()  # the 202 response delivered the first code

    # no session identity yet
    logout_url = client.app.router["auth_logout"].url_for()
    response = await client.post(f"{logout_url}", json={})
    assert response.status == status.HTTP_401_UNAUTHORIZED

    # a second code goes to the same address; the login below proves the
    # delivered value is the valid one
    url = client.app.router["auth_resend_2fa_code"].url_for()
    response = await client.post(f"{url}", json={"email": victim["email"], "via": "Email"})
    await assert_status(response, status.HTTP_200_OK)
    assert len(_email_codes()) == 2
    resent_code = _email_codes()[-1]

    url = client.app.router["auth_login_2fa"].url_for()
    response = await client.post(f"{url}", json={"email": victim["email"], "code": resent_code})
    data, _ = await assert_status(response, status.HTTP_200_OK)
    assert MSG_LOGGED_IN in data["message"]

    response = await client.post(f"{logout_url}", json={})
    assert response.status == status.HTTP_200_OK


async def test_register_existing_account_delivery_failure_falls_back_to_login(
    client: TestClient,
    victim_outside_product: UserInfoDict,
    user_phone_number: str,
    mocked_twilio_service: dict[str, MockType],
):
    """The code delivery failing after the account is enrolled answers 503 with
    a sign-in hint; registering again is a 409, and auth_login delivers the code
    """
    assert client.app
    victim = victim_outside_product
    async with get_asyncpg_engine(client.app).begin() as conn:
        await conn.execute(users.update().values(phone=user_phone_number).where(users.c.id == victim["id"]))
    await user_preferences_service.set_frontend_user_preference(
        client.app,
        user_id=UserID(victim["id"]),
        product_name="osparc",
        frontend_preference_identifier=TwoFAFrontendUserPreference().preference_identifier,
        value=TwoFactorAuthenticationMethod.SMS,
    )

    mocked_twilio_service["send_sms_code"].side_effect = SendingVerificationSmsError(
        details="twilio down", user_id=victim["id"], twilio_error=Exception()
    )
    invitation = await _create_invitation_code(client, victim)
    response = await _register_victim(client, victim, invitation)
    _, error = await assert_status(response, status.HTTP_503_SERVICE_UNAVAILABLE)
    assert MSG_2FA_UNAVAILABLE_AFTER_REGISTRATION in error["message"]

    # the account is enrolled: registering again is no way forward
    response = await _register_victim(client, victim, await _create_invitation_code(client, victim))
    await assert_status(response, status.HTTP_409_CONFLICT)

    # signing in is
    mocked_twilio_service["send_sms_code"].side_effect = None
    url = client.app.router["auth_login"].url_for()
    response = await client.post(f"{url}", json={"email": victim["email"], "password": DEFAULT_TEST_PASSWORD})
    data, _ = await assert_status(response, status.HTTP_202_ACCEPTED)
    assert data["name"] == CODE_2FA_SMS_CODE_REQUIRED


async def test_register_existing_user_password_alone_gets_no_session(
    client: TestClient,
    victim_outside_product: UserInfoDict,
    clean_login_throttle_state: None,
):
    """Wrong password through /auth/register is a failed login, never a
    session grant on the victim's account, and it leaves the code usable
    """
    assert client.app
    code = await _create_invitation_code(client, victim_outside_product)

    url = client.app.router["auth_register"].url_for()
    response = await client.post(
        url.path,
        json={
            "email": victim_outside_product["email"],
            "password": "wrong-password-9f3k",
            "invitation": code,
        },
    )
    await assert_status(response, status.HTTP_401_UNAUTHORIZED)

    # the code survives the failed authentication: the retry can still use it
    assert await get_confirmation_service(client.app).get_confirmation(filter_dict={"code": code})


async def test_register_existing_account_keeps_its_expiry_with_trial_invitation(
    client: TestClient,
    victim_outside_product: UserInfoDict,
    mocked_notifications_service_send_message_from_template: mock.AsyncMock,
):
    """A trial invitation cannot impose an expiry on an account that already exists"""
    assert client.app
    victim = victim_outside_product

    async def _expires_at() -> object:
        async with get_asyncpg_engine(client.app).connect() as conn:
            return (await conn.execute(sa.select(users.c.expires_at).where(users.c.id == victim["id"]))).scalar()

    assert await _expires_at() is None

    code = await _create_invitation_code(client, victim, trial_days=30)
    response = await _register_victim(client, victim, code)
    await assert_status(response, status.HTTP_202_ACCEPTED)

    assert await _expires_at() is None


async def test_register_existing_user_granted_when_product_has_no_2fa(
    client: TestClient,
    victim_outside_product: UserInfoDict,
    mocked_notifications_service_send_message_from_template: mock.AsyncMock,
):
    """An existing account on a product without LOGIN_2FA_REQUIRED gets its
    session from the password check alone, as in auth_login
    """
    assert client.app
    product_settings = client.app[LOGIN_SETTINGS_PER_PRODUCT_APPKEY]["osparc"]
    client.app[LOGIN_SETTINGS_PER_PRODUCT_APPKEY]["osparc"] = product_settings.model_copy(
        update={"LOGIN_2FA_REQUIRED": False}
    )

    code = await _create_invitation_code(client, victim_outside_product)
    response = await _register_victim(client, victim_outside_product, code)
    data, _ = await assert_status(response, status.HTTP_200_OK)
    assert MSG_LOGGED_IN in data["message"]

    # the account was not registered by this request: no welcome email
    assert not mocked_notifications_service_send_message_from_template.called


async def test_register_existing_tester_is_granted_without_second_factor(
    client: TestClient,
    victim_outside_product: UserInfoDict,
    mocked_notifications_service_send_message_from_template: mock.AsyncMock,
):
    """TESTER accounts skip the second factor, also entering through /auth/register"""
    assert client.app
    async with get_asyncpg_engine(client.app).begin() as conn:
        await conn.execute(users.update().values(role="TESTER").where(users.c.id == victim_outside_product["id"]))

    code = await _create_invitation_code(client, victim_outside_product)
    response = await _register_victim(client, victim_outside_product, code)
    data, _ = await assert_status(response, status.HTTP_200_OK)
    assert MSG_LOGGED_IN in data["message"]


async def test_register_granted_session_caps_code_resends(
    client: TestClient,
    victim_outside_product: UserInfoDict,
    mocked_notifications_service_send_message_from_template: mock.AsyncMock,
    mocker: MockerFixture,
):
    """The half-open session granted by /auth/register opens auth_resend_2fa_code
    at most MAX_2FA_CODE_RESEND times
    """
    assert client.app
    # the per-account resend cooldown is orthogonal to the access-count cap
    mocker.patch(
        "simcore_service_webserver.login._twofa_service.resend_cooldown",
        autospec=True,
        return_value=contextlib.nullcontext(mock.MagicMock(retry_after_s=None)),
    )
    await user_preferences_service.set_frontend_user_preference(
        client.app,
        user_id=UserID(victim_outside_product["id"]),
        product_name="osparc",
        frontend_preference_identifier=TwoFAFrontendUserPreference().preference_identifier,
        value=TwoFactorAuthenticationMethod.EMAIL,
    )

    code = await _create_invitation_code(client, victim_outside_product)
    response = await _register_victim(client, victim_outside_product, code)
    await assert_status(response, status.HTTP_202_ACCEPTED)

    url = client.app.router["auth_resend_2fa_code"].url_for()
    for _ in range(MAX_2FA_CODE_RESEND):
        response = await client.post(f"{url}", json={"email": victim_outside_product["email"], "via": "Email"})
        await assert_status(response, status.HTTP_200_OK)

    response = await client.post(f"{url}", json={"email": victim_outside_product["email"], "via": "Email"})
    assert response.status == status.HTTP_401_UNAUTHORIZED


async def test_register_existing_user_continues_with_second_factor(
    client: TestClient,
    user_phone_number: str,
    victim_outside_product: UserInfoDict,
    mocked_twilio_service: dict[str, MockType],
    mocked_notifications_service_send_message_from_template: mock.AsyncMock,
):
    assert client.app
    assert victim_outside_product["raw_password"] == DEFAULT_TEST_PASSWORD
    code = await _create_invitation_code(client, victim_outside_product)

    # 1. password check -> second factor required, no identity granted
    url = client.app.router["auth_register"].url_for()
    response = await client.post(
        url.path,
        json={
            "email": victim_outside_product["email"],
            "password": DEFAULT_TEST_PASSWORD,
            "invitation": code,
        },
    )
    data, _ = await assert_status(response, status.HTTP_202_ACCEPTED)
    assert data["name"] == CODE_PHONE_NUMBER_REQUIRED

    # the half-open session has no identity: a login-required route rejects it
    logout_url = client.app.router["auth_logout"].url_for()
    response = await client.post(logout_url.path, json={})
    assert response.status == status.HTTP_401_UNAUTHORIZED

    # a bogus 2FA code must not complete the login
    url = client.app.router["auth_login_2fa"].url_for()
    response = await client.post(
        url.path,
        json={"email": victim_outside_product["email"], "code": "000000"},
    )
    await assert_status(response, status.HTTP_401_UNAUTHORIZED)

    # 2. completing over the SMS channel yields the identity
    phone = user_phone_number
    url = client.app.router["auth_register_phone"].url_for()
    response = await client.post(
        url.path,
        json={"email": victim_outside_product["email"], "phone": phone},
    )
    await assert_status(response, status.HTTP_202_ACCEPTED)
    kwargs = mocked_twilio_service["send_sms_code"].call_args.kwargs
    received_code = kwargs["code"]

    url = client.app.router["auth_phone_confirmation"].url_for()
    response = await client.post(
        url.path,
        json={
            "email": victim_outside_product["email"],
            "phone": phone,
            "code": received_code,
        },
    )
    await assert_status(response, status.HTTP_200_OK)

    # the identity is now usable
    response = await client.post(logout_url.path, json={})
    assert response.status == status.HTTP_200_OK


@pytest.mark.parametrize(
    "guest_bound",
    [
        pytest.param(True, id="guest-bound code"),
        pytest.param(False, id="legacy unbound code"),
    ],
)
async def test_register_new_user_still_granted_on_2fa_product(
    client: TestClient,
    guest_bound: bool,
    mocked_notifications_service_send_message_from_template: mock.AsyncMock,
    cleanup_db_tables: None,
    user_email: str,
    user_password: str,
):
    """Self-registration (attacker-owned email) keeps granting login, with
    a code carrying an email guest tag or a free-text one
    """
    assert client.app
    if guest_bound:
        # an email-shaped guest tag
        async with NewUser(app=client.app) as issuer:
            token = await _invitations_service.create_invitation_token(
                client.app, user_id=UserID(issuer["id"]), user_email=issuer["email"], tag=user_email
            )
            response = await _register(client, email=user_email, password=user_password, invitation=token["code"])
    else:
        # NewInvitation stores the guest as free text ("Created by ...")
        async with NewInvitation(client, guest_email=user_email) as invitation:
            assert invitation.confirmation
            response = await _register(
                client, email=user_email, password=user_password, invitation=invitation.confirmation["code"]
            )
    await assert_status(response, status.HTTP_200_OK)
    user = await _auth_service.get_user_or_none(client.app, email=user_email)
    assert user is not None
    assert user["status"] == UserStatus.ACTIVE.name
