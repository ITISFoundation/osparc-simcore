# pylint: disable=redefined-outer-name
# pylint: disable=too-many-arguments
# pylint: disable=unused-argument
# pylint: disable=unused-variable

"""Lookups of a pricing plan/pricing unit combination.

SEE https://github.com/ITISFoundation/osparc-simcore/issues/10174
"""

from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from unittest import mock

import httpx2
import pytest
import sqlalchemy as sa
from models_library.api_schemas_resource_usage_tracker.pricing_plans import (
    RutPricingUnitGet,
)
from models_library.resource_tracker import (
    PricingPlanClassification,
    PricingUnitCostUpdate,
    PricingUnitWithCostUpdate,
    SpecificInfo,
    UnitExtraInfoTier,
)
from pydantic import ByteSize, TypeAdapter
from servicelib.rabbitmq import RabbitMQRPCClient
from servicelib.rabbitmq.rpc_interfaces.resource_usage_tracker import pricing_units
from simcore_postgres_database.models.resource_tracker_pricing_plans import (
    resource_tracker_pricing_plans,
)
from simcore_postgres_database.models.resource_tracker_pricing_unit_costs import (
    resource_tracker_pricing_unit_costs,
)
from simcore_postgres_database.models.resource_tracker_pricing_units import (
    resource_tracker_pricing_units,
)
from starlette import status
from yarl import URL

pytest_simcore_core_services_selection = ["postgres", "rabbit"]
pytest_simcore_ops_services_selection = [
    "adminer",
]

_PRODUCT_NAME = "osparc"
_OTHER_PRODUCT_NAME = "osparc-other"

_UNIT_EXTRA_INFO = UnitExtraInfoTier(CPU=32, RAM=TypeAdapter(ByteSize).validate_python("64GiB"), VRAM=ByteSize(0))
_SPECIFIC_INFO = SpecificInfo(aws_ec2_instances=[])


# pricing plan/unit identifiers assigned by the database, keyed by "<state>_plan_id"/"<state>_unit_id"
_SeededPricing = dict[str, int]


@pytest.fixture()
def seeded_pricing(postgres_db: sa.engine.Engine) -> Iterator[_SeededPricing]:
    """An active and a deactivated pricing plan, each with one pricing unit and its current cost"""
    seeded: _SeededPricing = {}
    with postgres_db.connect() as con:
        for pricing_plan_key, is_active in (("active-plan", True), ("deactivated-plan", False)):
            pricing_plan_id = con.execute(
                resource_tracker_pricing_plans.insert()
                .values(
                    product_name=_PRODUCT_NAME,
                    display_name=pricing_plan_key,
                    description="",
                    classification=PricingPlanClassification.TIER,
                    is_active=is_active,
                    pricing_plan_key=pricing_plan_key,
                    created=datetime.now(tz=UTC),
                    modified=datetime.now(tz=UTC),
                )
                .returning(resource_tracker_pricing_plans.c.pricing_plan_id)
            ).scalar_one()

            pricing_unit_id = con.execute(
                resource_tracker_pricing_units.insert()
                .values(
                    pricing_plan_id=pricing_plan_id,
                    unit_name=f"unit-of-{pricing_plan_key}",
                    unit_extra_info=_UNIT_EXTRA_INFO.model_dump(),
                    default=True,
                    specific_info=_SPECIFIC_INFO.model_dump(),
                    created=datetime.now(tz=UTC),
                    modified=datetime.now(tz=UTC),
                )
                .returning(resource_tracker_pricing_units.c.pricing_unit_id)
            ).scalar_one()

            con.execute(
                resource_tracker_pricing_unit_costs.insert().values(
                    pricing_plan_id=pricing_plan_id,
                    pricing_plan_key=pricing_plan_key,
                    pricing_unit_id=pricing_unit_id,
                    pricing_unit_name=f"unit-of-{pricing_plan_key}",
                    cost_per_unit=Decimal("10"),
                    valid_from=datetime.now(tz=UTC),
                    valid_to=None,
                    created=datetime.now(tz=UTC),
                    comment="",
                    modified=datetime.now(tz=UTC),
                )
            )

            if is_active:
                seeded["active_plan_id"] = pricing_plan_id
                seeded["active_unit_id"] = pricing_unit_id
            else:
                seeded["deactivated_plan_id"] = pricing_plan_id
                seeded["deactivated_unit_id"] = pricing_unit_id

        yield seeded

        con.execute(resource_tracker_pricing_unit_costs.delete())
        con.execute(resource_tracker_pricing_units.delete())
        con.execute(resource_tracker_pricing_plans.delete())


async def test_get_pricing_plan_unit_unknown_combination_answers_404(
    mocked_redis_server: None,
    mocked_setup_rabbitmq: mock.Mock,
    seeded_pricing: _SeededPricing,
    async_client: httpx2.AsyncClient,
):
    # NOTE: a combination the tracker does not know must answer 404 so that clients can tell an
    # unknown pricing link apart from a failing tracker
    unknown_combinations = [
        (seeded_pricing["active_plan_id"], 99),  # pricing unit does not exist
        (99, seeded_pricing["active_unit_id"]),  # pricing plan does not exist
        (seeded_pricing["deactivated_plan_id"], seeded_pricing["active_unit_id"]),  # unit of another plan
    ]
    for pricing_plan_id, pricing_unit_id in unknown_combinations:
        url = URL(f"/v1/pricing-plans/{pricing_plan_id}/pricing-units/{pricing_unit_id}")
        response = await async_client.get(f"{url.with_query({'product_name': _PRODUCT_NAME})}")
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.text


async def test_get_pricing_plan_unit_of_other_product_answers_404(
    mocked_redis_server: None,
    mocked_setup_rabbitmq: mock.Mock,
    seeded_pricing: _SeededPricing,
    async_client: httpx2.AsyncClient,
):
    url = URL(f"/v1/pricing-plans/{seeded_pricing['active_plan_id']}/pricing-units/{seeded_pricing['active_unit_id']}")
    response = await async_client.get(f"{url.with_query({'product_name': _OTHER_PRODUCT_NAME})}")
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.text


async def test_get_pricing_plan_unit_of_deactivated_pricing_plan_answers_404(
    mocked_redis_server: None,
    mocked_setup_rabbitmq: mock.Mock,
    seeded_pricing: _SeededPricing,
    async_client: httpx2.AsyncClient,
):
    # the unit of the active pricing plan answers
    url = URL(f"/v1/pricing-plans/{seeded_pricing['active_plan_id']}/pricing-units/{seeded_pricing['active_unit_id']}")
    response = await async_client.get(f"{url.with_query({'product_name': _PRODUCT_NAME})}")
    assert response.status_code == status.HTTP_200_OK, response.text

    # the unit of the deactivated pricing plan does not, so that a node linked to it falls back
    # to the default pricing unit of the product
    url = URL(
        f"/v1/pricing-plans/{seeded_pricing['deactivated_plan_id']}"
        f"/pricing-units/{seeded_pricing['deactivated_unit_id']}"
    )
    response = await async_client.get(f"{url.with_query({'product_name': _PRODUCT_NAME})}")
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.text


async def test_pricing_unit_of_deactivated_pricing_plan_stays_editable_for_the_admin(
    mocked_redis_server: None,
    seeded_pricing: _SeededPricing,
    rpc_client: RabbitMQRPCClient,
):
    """The admin keeps reading and editing the pricing units of a deactivated pricing plan.

    Only the consumer facing REST lookup reports them as not found, see
    `test_get_pricing_plan_unit_of_deactivated_pricing_plan_answers_404`
    """
    pricing_unit = await pricing_units.get_pricing_unit(
        rpc_client,
        product_name=_PRODUCT_NAME,
        pricing_plan_id=seeded_pricing["deactivated_plan_id"],
        pricing_unit_id=seeded_pricing["deactivated_unit_id"],
    )
    assert isinstance(pricing_unit, RutPricingUnitGet)
    assert pricing_unit.current_cost_per_unit == Decimal("10")

    updated = await pricing_units.update_pricing_unit(
        rpc_client,
        product_name=_PRODUCT_NAME,
        data=PricingUnitWithCostUpdate(
            pricing_plan_id=seeded_pricing["deactivated_plan_id"],
            pricing_unit_id=seeded_pricing["deactivated_unit_id"],
            unit_name="renamed-unit",
            unit_extra_info=_UNIT_EXTRA_INFO,
            default=True,
            specific_info=_SPECIFIC_INFO,
            pricing_unit_cost_update=PricingUnitCostUpdate(
                cost_per_unit=Decimal("15"),
                comment="updated while the pricing plan is deactivated",
            ),
        ),
    )
    assert isinstance(updated, RutPricingUnitGet)
    assert updated.unit_name == "renamed-unit"
    assert updated.current_cost_per_unit == Decimal("15")
