# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable


import json
import uuid
from collections.abc import AsyncIterable, AsyncIterator, Iterator
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from aiohttp.test_utils import TestClient
from common_library.users_enums import UserStatus
from faker import Faker
from models_library.basic_types import IDStr
from pytest_mock import MockerFixture, MockType
from pytest_simcore.helpers.monkeypatch_envs import EnvVarsDict, setenvs_from_dict
from pytest_simcore.helpers.webserver_users import NewUser, UserInfoDict
from simcore_postgres_database.models.products import ProductLoginSettingsDict, products
from simcore_postgres_database.models.users import users
from simcore_postgres_database.models.wallets import wallets
from simcore_service_webserver.db.models import GroupType, confirmations, groups, user_to_groups
from simcore_service_webserver.db.plugin import get_asyncpg_engine
from simcore_service_webserver.login._confirmation_repository import (
    ConfirmationRepository,
)
from simcore_service_webserver.login._confirmation_service import ConfirmationService
from simcore_service_webserver.login.settings import LoginOptions, get_plugin_options
from simcore_service_webserver.notifications import notifications_service
from simcore_service_webserver.redis import get_redis_validation_code_client


@pytest.fixture
def app_environment(app_environment: EnvVarsDict, monkeypatch: pytest.MonkeyPatch, faker: Faker):
    envs_plugins = setenvs_from_dict(
        monkeypatch,
        {
            "WEBSERVER_ACTIVITY": "null",
            "WEBSERVER_DB_LISTENER": "0",
            "WEBSERVER_DIAGNOSTICS": "null",
            "WEBSERVER_EXPORTER": "null",
            "WEBSERVER_GARBAGE_COLLECTOR": "null",
            "WEBSERVER_GROUPS": "1",
            "WEBSERVER_NOTIFICATIONS": "0",
            "WEBSERVER_PRODUCTS": "1",
            "WEBSERVER_REMOTE_DEBUG": "0",
            "WEBSERVER_SOCKETIO": "1",  # for login notifications
            "WEBSERVER_STUDIES_DISPATCHER": "null",
            "WEBSERVER_TAGS": "1",
            "WEBSERVER_WALLETS": "1",
            "WEBSERVER_TRACING": "null",
        },
    )

    monkeypatch.delenv("WEBSERVER_LOGIN", raising=False)
    app_environment.pop("WEBSERVER_LOGIN", None)

    envs_login = setenvs_from_dict(
        monkeypatch,
        {
            "LOGIN_REGISTRATION_INVITATION_REQUIRED": "1",
            "LOGIN_2FA_CODE_EXPIRATION_SEC": "60",
        },
    )

    monkeypatch.delenv("LOGIN_TWILIO", raising=False)
    app_environment.pop("LOGIN_TWILIO", None)

    envs_twilio = setenvs_from_dict(
        monkeypatch,
        {
            "TWILIO_ACCOUNT_SID": "fake-twilio-account",
            "TWILIO_AUTH_TOKEN": "fake-twilio-token",
            "TWILIO_COUNTRY_CODES_W_ALPHANUMERIC_SID_SUPPORT": json.dumps(["41"]),
        },
    )

    return {**app_environment, **envs_plugins, **envs_login, **envs_twilio}


@pytest.fixture
def fake_weak_password(faker: Faker) -> str:
    return faker.password(length=8, special_chars=True, digits=True, upper_case=True, lower_case=True)


@pytest.fixture
def confirmation_repository(client: TestClient) -> ConfirmationRepository:
    """Modern confirmation repository instance"""
    assert client.app
    # Get the async engine from the application
    engine = get_asyncpg_engine(client.app)
    return ConfirmationRepository(engine)


@pytest.fixture
def confirmation_service(
    confirmation_repository: ConfirmationRepository, login_options: LoginOptions
) -> ConfirmationService:
    """Confirmation service instance"""
    return ConfirmationService(confirmation_repository, login_options)


@pytest.fixture
def login_options(client: TestClient) -> LoginOptions:
    """app's login options"""
    assert client.app
    cfg: LoginOptions = get_plugin_options(client.app)
    assert cfg
    return cfg


@pytest.fixture
async def clean_2fa_redis_state(client: TestClient) -> AsyncIterator[None]:
    """2FA codes, trial counters and resend cooldowns are keyed by email and
    tests reuse the deterministic faker emails, so this state must not
    outlive the test that created it
    """
    assert client.app
    yield
    await get_redis_validation_code_client(client.app).flushdb()


@pytest.fixture
async def registered_user(
    user_name: IDStr,
    user_email: str,
    user_password: str,
    user_phone_number: str,
    client: TestClient,
) -> AsyncIterable[UserInfoDict]:
    async with NewUser(
        user_data={
            "name": user_name,
            "email": user_email,
            "password": user_password,
            "phone": user_phone_number,
            "status": UserStatus.ACTIVE,
        },
        app=client.app,
    ) as user:
        yield user


@pytest.fixture
async def unconfirmed_user(
    user_name: str,
    user_email: str,
    user_password: str,
    user_phone_number: str,
    client: TestClient,
) -> AsyncIterable[UserInfoDict]:
    async with NewUser(
        user_data={
            "name": user_name,
            "email": user_email,
            "password": user_password,
            "phone": user_phone_number,
            "status": UserStatus.CONFIRMATION_PENDING,
        },
        app=client.app,
    ) as user:
        yield user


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


@pytest.fixture
def mocked_notifications_service_send_message_from_template(
    mocker: MockerFixture,
) -> AsyncMock:
    return mocker.patch(
        f"{notifications_service.__name__}.send_message_from_template",
        autospec=True,
        return_value=(uuid.uuid4(), "send_message_from_template"),
    )


@pytest.fixture
def cleanup_db_tables(postgres_db: sa.engine.Engine) -> Iterator[None]:
    yield
    with postgres_db.connect() as conn:
        conn.execute(wallets.delete())
        conn.execute(users.delete())


@pytest.fixture
def mocked_twilio_service(mocker: MockerFixture) -> dict[str, MockType]:
    """Mocks SMS delivery in the login and registration flows

    Every call site resolves send_sms_code on the shared _twofa_service module
    object at call time, so patching it there covers all of them
    """
    mock = mocker.patch("simcore_service_webserver.login._twofa_service.send_sms_code", autospec=True)
    return {"send_sms_code": mock}


@pytest.fixture
def postgres_db_with_2fa_enabled_for_osparc(postgres_db: sa.engine.Engine) -> sa.engine.Engine:
    """Adds a fake twilio_messaging_sid and enables 2FA for the 'osparc' product (pre-initialized).

    NOTE: LOGIN_2FA_REQUIRED requires LOGIN_REGISTRATION_INVITATION_REQUIRED=1 (see
    LoginSettings._login_2fa_needs_confirmed_email), so callers must also set that env var.
    """
    stmt = (
        products.update()
        .values(
            twilio_messaging_sid="x" * 34,
            login_settings=ProductLoginSettingsDict(LOGIN_2FA_REQUIRED=True),
        )
        .where(products.c.name == "osparc")
    )
    with postgres_db.connect() as conn:
        conn.execute(stmt)
    return postgres_db
