# pylint: disable=no-value-for-parameter
# pylint: disable=protected-access
# pylint: disable=redefined-outer-name
# pylint: disable=too-many-arguments
# pylint: disable=unused-argument
# pylint: disable=unused-variable


from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest import mock

import httpx2
import pytest
import sqlalchemy as sa
from simcore_postgres_database.models.resource_tracker_pricing_plan_to_service import (
    resource_tracker_pricing_plan_to_service,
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
from simcore_postgres_database.models.services import services_meta_data
from starlette import status
from yarl import URL

pytest_simcore_core_services_selection = [
    "postgres",
]
pytest_simcore_ops_services_selection = [
    "adminer",
]

# SEE UnitExtraInfoTier schema example
_UNIT_EXTRA_INFO_TIER: dict[str, Any] = {
    "CPU": 32,
    "RAM": 64,
    "VRAM": 0,
    "SSD": 600,
    "custom key": "custom value",
}

_SERVICE_KEY = "simcore/services/comp/itis/isolve"
_SERVICE_VERSION = "1.0.16"
_PRICING_PLAN_ID = 1

_PRICING_UNIT_ID = 2

_SERVICE_KEY_2 = "simcore/services/comp/itis/sleeper"
_SERVICE_VERSION_2 = "2.10.1"
_PRICING_PLAN_ID_2 = 2


@pytest.fixture()
def resource_tracker_pricing_tables_db(postgres_db: sa.engine.Engine) -> Iterator[None]:
    with postgres_db.connect() as con:
        con.execute(
            resource_tracker_pricing_plans.insert().values(
                product_name="osparc",
                display_name="ISolve Thermal",
                description="",
                classification="TIER",
                is_active=True,
                pricing_plan_key="isolve-thermal",
            )
        )
        con.execute(
            resource_tracker_pricing_plans.insert().values(
                product_name="osparc",
                display_name="Sleeper",
                description="",
                classification="TIER",
                is_active=True,
                pricing_plan_key="sleeper",
            )
        )
        con.execute(
            resource_tracker_pricing_units.insert().values(
                pricing_plan_id=_PRICING_PLAN_ID,
                unit_name="S",
                unit_extra_info=_UNIT_EXTRA_INFO_TIER,
                default=False,
                specific_info={},
                created=datetime.now(tz=UTC),
                modified=datetime.now(tz=UTC),
            ),
        )
        con.execute(
            resource_tracker_pricing_unit_costs.insert().values(
                pricing_plan_id=_PRICING_PLAN_ID,
                pricing_plan_key="isolve-thermal",
                pricing_unit_id=1,
                pricing_unit_name="S",
                cost_per_unit=Decimal(5),
                valid_from=datetime.now(tz=UTC),
                valid_to=None,
                created=datetime.now(tz=UTC),
                comment="",
                modified=datetime.now(tz=UTC),
            )
        )
        con.execute(
            resource_tracker_pricing_units.insert().values(
                pricing_plan_id=_PRICING_PLAN_ID,
                unit_name="M",
                unit_extra_info=_UNIT_EXTRA_INFO_TIER,
                default=True,
                specific_info={},
                created=datetime.now(tz=UTC),
                modified=datetime.now(tz=UTC),
            ),
        )
        con.execute(
            resource_tracker_pricing_unit_costs.insert().values(
                pricing_plan_id=_PRICING_PLAN_ID,
                pricing_plan_key="isolve-thermal",
                pricing_unit_id=2,
                pricing_unit_name="M",
                cost_per_unit=Decimal("15.6"),
                valid_from=datetime.now(tz=UTC),
                valid_to=None,
                created=datetime.now(tz=UTC),
                comment="",
                modified=datetime.now(tz=UTC),
            )
        )
        con.execute(
            resource_tracker_pricing_units.insert().values(
                pricing_plan_id=_PRICING_PLAN_ID,
                unit_name="L",
                unit_extra_info=_UNIT_EXTRA_INFO_TIER,
                default=False,
                specific_info={},
                created=datetime.now(tz=UTC),
                modified=datetime.now(tz=UTC),
            ),
        )
        con.execute(
            resource_tracker_pricing_unit_costs.insert().values(
                pricing_plan_id=_PRICING_PLAN_ID,
                pricing_plan_key="isolve-thermal",
                pricing_unit_id=3,
                pricing_unit_name="L",
                cost_per_unit=Decimal("17.7"),
                valid_from=datetime.now(tz=UTC),
                valid_to=datetime.now(tz=UTC),
                created=datetime.now(tz=UTC),
                comment="",
                modified=datetime.now(tz=UTC),
            )
        )
        con.execute(
            resource_tracker_pricing_unit_costs.insert().values(
                pricing_plan_id=_PRICING_PLAN_ID,
                pricing_plan_key="isolve-thermal",
                pricing_unit_id=3,
                pricing_unit_name="L",
                cost_per_unit=Decimal("28.9"),
                valid_from=datetime.now(tz=UTC),
                valid_to=None,
                created=datetime.now(tz=UTC),
                comment="",
                modified=datetime.now(tz=UTC),
            )
        )
        con.execute(
            resource_tracker_pricing_units.insert().values(
                pricing_plan_id=_PRICING_PLAN_ID_2,
                unit_name="XXL",
                unit_extra_info=_UNIT_EXTRA_INFO_TIER,
                default=True,
                specific_info={},
                created=datetime.now(tz=UTC),
                modified=datetime.now(tz=UTC),
            ),
        )
        con.execute(
            resource_tracker_pricing_unit_costs.insert().values(
                pricing_plan_id=_PRICING_PLAN_ID_2,
                pricing_plan_key="sleeper",
                pricing_unit_id=4,
                pricing_unit_name="XXL",
                cost_per_unit=Decimal(68),
                valid_from=datetime.now(tz=UTC),
                created=datetime.now(tz=UTC),
                comment="",
                modified=datetime.now(tz=UTC),
            )
        )

        con.execute(
            services_meta_data.insert().values(
                key=_SERVICE_KEY,
                version=_SERVICE_VERSION,
                name="name",
                description="description",
            )
        )
        con.execute(
            resource_tracker_pricing_plan_to_service.insert().values(
                pricing_plan_id=_PRICING_PLAN_ID,
                service_key=_SERVICE_KEY,
                service_version=_SERVICE_VERSION,
                service_default_plan=True,
            )
        )

        con.execute(
            services_meta_data.insert().values(
                key=_SERVICE_KEY_2,
                version=_SERVICE_VERSION_2,
                name="name",
                description="description",
            )
        )
        con.execute(
            resource_tracker_pricing_plan_to_service.insert().values(
                pricing_plan_id=_PRICING_PLAN_ID_2,
                service_key=_SERVICE_KEY_2,
                service_version=_SERVICE_VERSION_2,
                service_default_plan=True,
            )
        )

        yield

        con.execute(resource_tracker_pricing_plan_to_service.delete())
        con.execute(resource_tracker_pricing_units.delete())
        con.execute(resource_tracker_pricing_plans.delete())
        con.execute(resource_tracker_pricing_unit_costs.delete())
        con.execute(services_meta_data.delete())


async def test_get_default_pricing_plan_for_service(
    mocked_redis_server: None,
    mocked_setup_rabbitmq: mock.Mock,
    postgres_db: sa.engine.Engine,
    resource_tracker_pricing_tables_db: None,
    async_client: httpx2.AsyncClient,
):
    url = URL(f"/v1/services/{_SERVICE_KEY}/{_SERVICE_VERSION}/pricing-plan")
    response = await async_client.get(f"{url.with_query({'product_name': 'osparc'})}")
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert data
    assert len(data["pricing_units"]) == 3
    assert data["pricing_units"][0]["unit_name"] == "S"
    assert data["pricing_units"][1]["unit_name"] == "M"
    assert data["pricing_units"][2]["unit_name"] == "L"

    url = URL(f"/v1/pricing-plans/{_PRICING_PLAN_ID}/pricing-units/{_PRICING_UNIT_ID}")
    response = await async_client.get(f"{url.with_query({'product_name': 'osparc'})}")
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert data
    assert data["pricing_unit_id"] == _PRICING_UNIT_ID

    url = URL(f"/v1/services/{_SERVICE_KEY_2}/{_SERVICE_VERSION_2}/pricing-plan")
    response = await async_client.get(f"{url.with_query({'product_name': 'osparc'})}")
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert data
    assert len(data["pricing_units"]) == 1
    assert data["pricing_units"][0]["unit_name"] == "XXL"

    bigger_version = "3.10.5"
    url = URL(f"/v1/services/{_SERVICE_KEY_2}/{bigger_version}/pricing-plan")
    response = await async_client.get(f"{url.with_query({'product_name': 'osparc'})}")
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert data
    assert len(data["pricing_units"]) == 1
    assert data["pricing_units"][0]["unit_name"] == "XXL"

    smaller_version = "1.0.0"
    url = URL(f"/v1/services/{_SERVICE_KEY_2}/{smaller_version}/pricing-plan")
    response = await async_client.get(f"{url.with_query({'product_name': 'osparc'})}")
    assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.fixture()
def pricing_unit_lookup_db(postgres_db: sa.engine.Engine) -> Iterator[dict[str, dict[str, int]]]:
    # NOTE: IDs are read back since the sequences are not reset between tests
    now = datetime.now(tz=UTC)
    with postgres_db.connect() as con:
        ids = {}
        for plan_key, is_active in (("active-plan", True), ("deactivated-plan", False)):
            pricing_plan_id = con.execute(
                resource_tracker_pricing_plans.insert()
                .values(
                    product_name="osparc",
                    display_name=plan_key,
                    description="",
                    classification="TIER",
                    is_active=is_active,
                    pricing_plan_key=plan_key,
                )
                .returning(resource_tracker_pricing_plans.c.pricing_plan_id)
            ).scalar_one()
            pricing_unit_id = con.execute(
                resource_tracker_pricing_units.insert()
                .values(
                    pricing_plan_id=pricing_plan_id,
                    unit_name="S",
                    unit_extra_info=_UNIT_EXTRA_INFO_TIER,
                    default=True,
                    specific_info={},
                    created=now,
                    modified=now,
                )
                .returning(resource_tracker_pricing_units.c.pricing_unit_id)
            ).scalar_one()
            con.execute(
                resource_tracker_pricing_unit_costs.insert().values(
                    pricing_plan_id=pricing_plan_id,
                    pricing_plan_key=plan_key,
                    pricing_unit_id=pricing_unit_id,
                    pricing_unit_name="S",
                    cost_per_unit=Decimal(1),
                    valid_from=now,
                    valid_to=None,
                    created=now,
                    comment="",
                    modified=now,
                )
            )
            ids[plan_key] = {
                "pricing_plan_id": pricing_plan_id,
                "pricing_unit_id": pricing_unit_id,
            }
        yield ids
        con.execute(resource_tracker_pricing_unit_costs.delete())
        con.execute(resource_tracker_pricing_units.delete())
        con.execute(resource_tracker_pricing_plans.delete())


async def test_get_pricing_unit_answers_200_for_active_plan(
    mocked_redis_server: None,
    mocked_setup_rabbitmq: mock.Mock,
    postgres_db: sa.engine.Engine,
    pricing_unit_lookup_db: dict[str, dict[str, int]],
    async_client: httpx2.AsyncClient,
):
    ids = pricing_unit_lookup_db["active-plan"]
    url = URL(f"/v1/pricing-plans/{ids['pricing_plan_id']}/pricing-units/{ids['pricing_unit_id']}")
    response = await async_client.get(f"{url.with_query({'product_name': 'osparc'})}")
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert data["pricing_unit_id"] == ids["pricing_unit_id"]


async def test_get_pricing_unit_unknown_combination_answers_404(
    mocked_redis_server: None,
    mocked_setup_rabbitmq: mock.Mock,
    postgres_db: sa.engine.Engine,
    pricing_unit_lookup_db: dict[str, dict[str, int]],
    async_client: httpx2.AsyncClient,
):
    ids = pricing_unit_lookup_db["active-plan"]
    unknown_pricing_unit_id = max(ids["pricing_unit_id"], 1) + 1000
    url = URL(f"/v1/pricing-plans/{ids['pricing_plan_id']}/pricing-units/{unknown_pricing_unit_id}")
    response = await async_client.get(f"{url.with_query({'product_name': 'osparc'})}")
    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_get_pricing_unit_of_deactivated_plan_answers_404(
    mocked_redis_server: None,
    mocked_setup_rabbitmq: mock.Mock,
    postgres_db: sa.engine.Engine,
    pricing_unit_lookup_db: dict[str, dict[str, int]],
    async_client: httpx2.AsyncClient,
):
    ids = pricing_unit_lookup_db["deactivated-plan"]
    url = URL(f"/v1/pricing-plans/{ids['pricing_plan_id']}/pricing-units/{ids['pricing_unit_id']}")
    response = await async_client.get(f"{url.with_query({'product_name': 'osparc'})}")
    assert response.status_code == status.HTTP_404_NOT_FOUND
