# pylint: disable=not-context-manager
# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable

from collections.abc import AsyncIterable, Awaitable, Callable, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from random import choice
from typing import Any

import httpx2
import pytest
import sqlalchemy as sa
from asgi_lifespan import LifespanManager
from faker import Faker
from fastapi import FastAPI
from models_library.rabbitmq_messages import (
    RabbitResourceTrackingHeartbeatMessage,
    RabbitResourceTrackingMessageType,
    RabbitResourceTrackingStartedMessage,
)
from models_library.resource_tracker import (
    CreditTransactionStatus,
    PricingPlanClassification,
    PricingPlanId,
    PricingUnitId,
    UnitExtraInfoTier,
)
from pydantic import TypeAdapter
from pytest_simcore.helpers.monkeypatch_envs import setenvs_from_dict
from pytest_simcore.helpers.typing_env import EnvVarsDict
from servicelib.rabbitmq import RabbitMQRPCClient
from servicelib.tracing import TracingConfig
from settings_library.rabbit import RabbitSettings
from simcore_postgres_database.models.resource_tracker_credit_transactions import (
    CreditTransactionClassification,
    resource_tracker_credit_transactions,
)
from simcore_postgres_database.models.resource_tracker_pricing_plans import (
    resource_tracker_pricing_plans,
)
from simcore_postgres_database.models.resource_tracker_pricing_unit_costs import (
    resource_tracker_pricing_unit_costs,
)
from simcore_postgres_database.models.resource_tracker_pricing_units import (
    resource_tracker_pricing_units,
)
from simcore_postgres_database.models.resource_tracker_service_runs import (
    resource_tracker_service_runs,
)
from simcore_service_resource_usage_tracker.core.application import create_app
from simcore_service_resource_usage_tracker.core.settings import ApplicationSettings
from simcore_service_resource_usage_tracker.models.credit_transactions import (
    CreditTransactionDB,
)
from simcore_service_resource_usage_tracker.models.service_runs import ServiceRunDB
from tenacity.asyncio import AsyncRetrying
from tenacity.retry import retry_if_exception_type
from tenacity.stop import stop_after_delay
from tenacity.wait import wait_fixed


@pytest.fixture()
def mock_env(monkeypatch: pytest.MonkeyPatch) -> EnvVarsDict:
    """This is the base mock envs used to configure the app.

    Do override/extend this fixture to change configurations
    """
    env_vars: EnvVarsDict = {
        "SC_BOOT_MODE": "production",
        "POSTGRES_CLIENT_NAME": "postgres_test_client",
        "RESOURCE_USAGE_TRACKER_MISSED_HEARTBEAT_CHECK_ENABLED": "0",
        "RESOURCE_USAGE_TRACKER_TRACING": "null",
    }
    setenvs_from_dict(monkeypatch, env_vars)
    return env_vars


@pytest.fixture()
async def initialized_app(
    mock_env: EnvVarsDict,
    postgres_db: sa.engine.Engine,
    postgres_host_config: dict[str, str],
) -> AsyncIterable[FastAPI]:
    settings = ApplicationSettings.create_from_envs()
    tracing_config = TracingConfig.create(
        service_name="resource-usage-tracker",
        tracing_settings=None,  # disable tracing in tests
    )
    app = create_app(settings, tracing_config=tracing_config)
    async with LifespanManager(app):
        yield app


@pytest.fixture()
async def async_client(initialized_app: FastAPI) -> AsyncIterable[httpx2.AsyncClient]:
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=initialized_app),
        base_url="http://resource-usage-tracker.testserver.io",
        headers={"Content-Type": "application/json"},
    ) as client:
        yield client


@pytest.fixture
def random_resource_tracker_service_run(faker: Faker) -> Callable[..., dict[str, Any]]:
    def _creator(**overrides) -> dict[str, Any]:
        data = {
            "product_name": "osparc",
            "service_run_id": faker.uuid4(),
            "wallet_id": faker.pyint(),
            "wallet_name": faker.word(),
            "pricing_plan_id": faker.pyint(),
            "pricing_unit_id": faker.pyint(),
            "pricing_unit_cost_id": faker.pyint(),
            "simcore_user_agent": faker.word(),
            "user_id": faker.pyint(),
            "user_email": faker.email(),
            "project_id": faker.uuid4(),
            "project_name": faker.word(),
            "node_id": faker.uuid4(),
            "node_name": faker.word(),
            "parent_project_id": faker.uuid4(),
            "root_parent_project_id": faker.uuid4(),
            "root_parent_project_name": faker.pystr(),
            "parent_node_id": faker.uuid4(),
            "root_parent_node_id": faker.uuid4(),
            "service_key": "simcore/services/dynamic/jupyter-smash",
            "service_version": "3.0.7",
            "service_type": "DYNAMIC_SERVICE",
            "service_resources": {},
            "service_additional_metadata": {},
            "started_at": datetime.now(tz=UTC),
            "stopped_at": None,
            "service_run_status": "RUNNING",
            "modified": datetime.now(tz=UTC),
            "last_heartbeat_at": datetime.now(tz=UTC),
            "pricing_unit_cost": abs(faker.pyfloat()),
        }
        data.update(overrides)
        return data

    return _creator


@pytest.fixture
def random_resource_tracker_credit_transactions(
    faker: Faker,
) -> Callable[..., dict[str, Any]]:
    def _creator(**overrides) -> dict[str, Any]:
        data = {
            "product_name": "osparc",
            "wallet_id": faker.pyint(),
            "wallet_name": faker.word(),
            "pricing_plan_id": faker.pyint(),
            "pricing_unit_id": faker.pyint(),
            "pricing_unit_cost_id": faker.pyint(),
            "user_id": faker.pyint(),
            "user_email": faker.email(),
            "osparc_credits": -abs(faker.pyfloat()),
            "transaction_status": choice(  # noqa: S311
                [member.value for member in CreditTransactionStatus]
            ),
            "transaction_classification": CreditTransactionClassification.DEDUCT_SERVICE_RUN.value,
            "service_run_id": faker.uuid4(),
            "payment_transaction_id": faker.uuid4(),
            "created": datetime.now(tz=UTC),
            "last_heartbeat_at": datetime.now(tz=UTC),
            "modified": datetime.now(tz=UTC),
        }
        data.update(overrides)
        return data

    return _creator


@pytest.fixture()
def resource_tracker_service_run_db(postgres_db: sa.engine.Engine):
    with postgres_db.connect() as con:
        # removes all service runs before continuing
        con.execute(resource_tracker_service_runs.delete())
        yield
        con.execute(resource_tracker_service_runs.delete())


async def assert_service_runs_db_row(postgres_db, service_run_id: str, status: str | None = None) -> ServiceRunDB:
    async for attempt in AsyncRetrying(
        wait=wait_fixed(0.2),
        stop=stop_after_delay(10),
        retry=retry_if_exception_type(AssertionError),
        reraise=True,
    ):
        with attempt, postgres_db.connect() as con:
            result = con.execute(
                sa.select(resource_tracker_service_runs).where(
                    resource_tracker_service_runs.c.service_run_id == service_run_id
                )
            )
            row = result.first()
            assert row
            service_run_db = ServiceRunDB.model_validate(row)
            if status:
                assert service_run_db.service_run_status == status
            return service_run_db
    raise ValueError


async def assert_credit_transactions_db_row(
    postgres_db, service_run_id: str, modified_at: datetime | None = None
) -> CreditTransactionDB:
    async for attempt in AsyncRetrying(
        wait=wait_fixed(0.2),
        stop=stop_after_delay(10),
        retry=retry_if_exception_type(AssertionError),
        reraise=True,
    ):
        with attempt, postgres_db.connect() as con:
            result = con.execute(
                sa.select(resource_tracker_credit_transactions).where(
                    resource_tracker_credit_transactions.c.service_run_id == service_run_id
                )
            )
            row = result.first()
            assert row
            credit_transaction_db = CreditTransactionDB.model_validate(row)
            if modified_at:
                assert credit_transaction_db.modified > modified_at
            return credit_transaction_db
    raise ValueError


@pytest.fixture
def random_rabbit_message_heartbeat(
    faker: Faker,
) -> Callable[..., RabbitResourceTrackingHeartbeatMessage]:
    def _creator(**kwargs: dict[str, Any]) -> RabbitResourceTrackingHeartbeatMessage:
        msg_config = {"service_run_id": faker.uuid4(), **kwargs}

        return TypeAdapter(RabbitResourceTrackingHeartbeatMessage).validate_python(msg_config)

    return _creator


@pytest.fixture
def random_rabbit_message_start(
    faker: Faker,
) -> Callable[..., RabbitResourceTrackingStartedMessage]:
    def _creator(**kwargs: dict[str, Any]) -> RabbitResourceTrackingStartedMessage:
        msg_config = {
            "channel_name": "io.simcore.service.tracking",
            "service_run_id": faker.uuid4(),
            "created_at": datetime.now(UTC),
            "message_type": RabbitResourceTrackingMessageType.TRACKING_STARTED,
            "wallet_id": faker.pyint(),
            "wallet_name": faker.pystr(),
            "pricing_plan_id": faker.pyint(),
            "pricing_unit_id": faker.pyint(),
            "pricing_unit_cost_id": faker.pyint(),
            "product_name": "osparc",
            "simcore_user_agent": faker.pystr(),
            "user_id": faker.pyint(),
            "user_email": faker.email(),
            "project_id": faker.uuid4(),
            "project_name": faker.pystr(),
            "node_id": faker.uuid4(),
            "node_name": faker.pystr(),
            "parent_project_id": faker.uuid4(),
            "root_parent_project_id": faker.uuid4(),
            "root_parent_project_name": faker.pystr(),
            "parent_node_id": faker.uuid4(),
            "root_parent_node_id": faker.uuid4(),
            "service_key": "simcore/services/comp/itis/sleeper",
            "service_version": "2.1.6",
            "service_type": "computational",
            "service_resources": {
                "container": {
                    "image": "simcore/services/comp/itis/sleeper:2.1.6",
                    "resources": {
                        "CPU": {"limit": 0.1, "reservation": 0.1},
                        "RAM": {"limit": 134217728, "reservation": 134217728},
                    },
                    "boot_modes": ["CPU"],
                }
            },
            "service_additional_metadata": {},
            **kwargs,
        }

        return TypeAdapter(RabbitResourceTrackingStartedMessage).validate_python(msg_config)

    return _creator


@pytest.fixture
async def rpc_client(
    rabbit_service: RabbitSettings,
    initialized_app: FastAPI,
    rabbitmq_rpc_client: Callable[[str], Awaitable[RabbitMQRPCClient]],
) -> RabbitMQRPCClient:
    return await rabbitmq_rpc_client("client")


# Explicit ids: postgres_db is module scoped and the other fixtures in these modules
# insert without ids and then reference the ids they got, so consuming sequence values
# here would break them
_ACTIVE_PRICING_PLAN_ID = 500
_ACTIVE_PRICING_UNIT_ID = 500
_DEACTIVATED_PRICING_PLAN_ID = 501
_DEACTIVATED_PRICING_UNIT_ID = 501


def _insert_pricing_plan_with_unit(
    con: sa.Connection,
    *,
    pricing_plan_id: int,
    pricing_unit_id: int,
    is_active: bool,
    cost_per_unit: Decimal,
) -> None:
    _pricing_plan_key = f"plan-{pricing_plan_id}"
    _unit_name = "UNIT"
    con.execute(
        resource_tracker_pricing_plans.insert().values(
            pricing_plan_id=pricing_plan_id,
            product_name="osparc",
            display_name="Plan under test",
            description="",
            classification=PricingPlanClassification.TIER.value,
            is_active=is_active,
            pricing_plan_key=_pricing_plan_key,
        )
    )
    con.execute(
        resource_tracker_pricing_units.insert().values(
            pricing_unit_id=pricing_unit_id,
            pricing_plan_id=pricing_plan_id,
            unit_name=_unit_name,
            unit_extra_info=UnitExtraInfoTier.model_config["json_schema_extra"]["examples"][0],
            default=True,
            specific_info={},
            created=datetime.now(tz=UTC),
            modified=datetime.now(tz=UTC),
        )
    )
    con.execute(
        resource_tracker_pricing_unit_costs.insert().values(
            pricing_plan_id=pricing_plan_id,
            pricing_plan_key=_pricing_plan_key,
            pricing_unit_id=pricing_unit_id,
            pricing_unit_name=_unit_name,
            cost_per_unit=cost_per_unit,
            valid_from=datetime.now(tz=UTC),
            valid_to=None,
            created=datetime.now(tz=UTC),
            comment="",
            modified=datetime.now(tz=UTC),
        )
    )


def _delete_pricing_plan_with_unit(con: sa.Connection, *, pricing_plan_id: int) -> None:
    con.execute(
        sa.delete(resource_tracker_pricing_unit_costs).where(
            resource_tracker_pricing_unit_costs.c.pricing_plan_id == pricing_plan_id
        )
    )
    # units and plans cascade
    con.execute(
        sa.delete(resource_tracker_pricing_plans).where(
            resource_tracker_pricing_plans.c.pricing_plan_id == pricing_plan_id
        )
    )


@pytest.fixture
def active_pricing_plan_with_unit(
    postgres_db: sa.engine.Engine,
) -> Iterator[tuple[PricingPlanId, PricingUnitId]]:
    """Pricing plan with ``is_active=True``, one pricing unit and its current cost"""
    with postgres_db.connect() as con:
        _insert_pricing_plan_with_unit(
            con,
            pricing_plan_id=_ACTIVE_PRICING_PLAN_ID,
            pricing_unit_id=_ACTIVE_PRICING_UNIT_ID,
            is_active=True,
            cost_per_unit=Decimal(5),
        )

        yield (
            PricingPlanId(_ACTIVE_PRICING_PLAN_ID),
            PricingUnitId(_ACTIVE_PRICING_UNIT_ID),
        )

        _delete_pricing_plan_with_unit(con, pricing_plan_id=_ACTIVE_PRICING_PLAN_ID)


@pytest.fixture
def deactivated_pricing_plan_with_unit(
    postgres_db: sa.engine.Engine,
) -> Iterator[tuple[PricingPlanId, PricingUnitId]]:
    """Pricing plan with ``is_active=False``, one pricing unit and its current cost"""
    with postgres_db.connect() as con:
        _insert_pricing_plan_with_unit(
            con,
            pricing_plan_id=_DEACTIVATED_PRICING_PLAN_ID,
            pricing_unit_id=_DEACTIVATED_PRICING_UNIT_ID,
            is_active=False,
            cost_per_unit=Decimal(7),
        )

        yield (
            PricingPlanId(_DEACTIVATED_PRICING_PLAN_ID),
            PricingUnitId(_DEACTIVATED_PRICING_UNIT_ID),
        )

        _delete_pricing_plan_with_unit(con, pricing_plan_id=_DEACTIVATED_PRICING_PLAN_ID)
