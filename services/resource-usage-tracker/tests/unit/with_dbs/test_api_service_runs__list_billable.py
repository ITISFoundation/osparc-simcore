from collections.abc import Iterator
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import sqlalchemy as sa
from models_library.api_schemas_resource_usage_tracker.service_runs import (
    ServiceRunPage,
)
from models_library.resource_tracker import (
    CreditTransactionStatus,
    ServiceResourceUsagesFilters,
    StartedAt,
)
from models_library.rest_ordering import OrderBy, OrderDirection
from pytest_simcore.helpers.postgres_tools import (
    sync_insert_and_get_row_lifespan,
)
from servicelib.rabbitmq import RabbitMQRPCClient
from servicelib.rabbitmq._errors import RPCServerError
from servicelib.rabbitmq.rpc_interfaces.resource_usage_tracker import (
    credit_transactions,
    service_runs,
)
from simcore_postgres_database.models.resource_tracker_credit_transactions import (
    resource_tracker_credit_transactions,
)
from simcore_postgres_database.models.resource_tracker_service_runs import (
    resource_tracker_service_runs,
)

pytest_simcore_core_services_selection = [
    "postgres",
    "rabbit",
]
pytest_simcore_ops_services_selection = [
    "adminer",
]

_USER_ID = 1
_SERVICE_RUN_ID_1 = "12345"
_SERVICE_RUN_ID_2 = "54321"


@pytest.fixture()
def resource_tracker_setup_db(
    postgres_db: sa.engine.Engine,
    random_resource_tracker_service_run,
    random_resource_tracker_credit_transactions,
) -> Iterator[None]:
    with postgres_db.connect() as con:
        con.execute(resource_tracker_service_runs.delete())
        con.execute(resource_tracker_credit_transactions.delete())
        # Service run table
        result = con.execute(
            resource_tracker_service_runs.insert()
            .values(
                **random_resource_tracker_service_run(
                    user_id=_USER_ID,
                    service_run_id=_SERVICE_RUN_ID_1,
                    product_name="osparc",
                    started_at=datetime.now(tz=UTC),
                )
            )
            .returning(resource_tracker_service_runs)
        )
        row = result.first()
        assert row
        result = con.execute(
            resource_tracker_service_runs.insert()
            .values(
                **random_resource_tracker_service_run(
                    user_id=_USER_ID,
                    service_run_id=_SERVICE_RUN_ID_2,
                    product_name="osparc",
                    started_at=datetime.now(tz=UTC) - timedelta(days=1),
                )
            )
            .returning(resource_tracker_service_runs)
        )
        row = result.first()
        assert row

        # Transaction table
        result = con.execute(
            resource_tracker_credit_transactions.insert()
            .values(
                **random_resource_tracker_credit_transactions(
                    user_id=_USER_ID,
                    service_run_id=_SERVICE_RUN_ID_1,
                    product_name="osparc",
                )
            )
            .returning(resource_tracker_credit_transactions)
        )
        row = result.first()
        assert row

        yield

        con.execute(resource_tracker_credit_transactions.delete())
        con.execute(resource_tracker_service_runs.delete())


@pytest.mark.rpc_test
async def test_rpc_list_service_runs_which_was_billed(
    mocked_redis_server: None,
    postgres_db: sa.engine.Engine,
    resource_tracker_setup_db: dict,
    rpc_client: RabbitMQRPCClient,
):
    result = await service_runs.get_service_run_page(
        rpc_client,
        user_id=_USER_ID,
        product_name="osparc",
    )
    assert isinstance(result, ServiceRunPage)

    assert len(result.items) == 2
    assert result.total == 2
    _get_credit_cost = result.items[0].credit_cost
    assert _get_credit_cost
    assert _get_credit_cost < 0
    assert result.items[0].transaction_status in list(CreditTransactionStatus)
    _get_service_run_id = result.items[0].service_run_id

    result = await credit_transactions.get_transaction_current_credits_by_service_run_id(
        rpc_client,
        service_run_id=_get_service_run_id,
    )
    assert isinstance(result, Decimal)
    assert result == _get_credit_cost


@pytest.mark.rpc_test
async def test_rpc_list_service_runs_with_filtered_by__started_at(
    mocked_redis_server: None,
    postgres_db: sa.engine.Engine,
    resource_tracker_setup_db: dict,
    rpc_client: RabbitMQRPCClient,
):
    result = await service_runs.get_service_run_page(
        rpc_client,
        user_id=_USER_ID,
        product_name="osparc",
        filters=ServiceResourceUsagesFilters(
            started_at=StartedAt(
                from_=datetime.now(UTC) + timedelta(days=1),
                until=datetime.now(UTC) + timedelta(days=1),
            )
        ),
    )
    assert isinstance(result, ServiceRunPage)
    assert len(result.items) == 0
    assert result.total == 0

    result = await service_runs.get_service_run_page(
        rpc_client,
        user_id=_USER_ID,
        product_name="osparc",
        filters=ServiceResourceUsagesFilters(
            started_at=StartedAt(
                from_=datetime.now(UTC),
                until=datetime.now(UTC),
            )
        ),
    )
    assert isinstance(result, ServiceRunPage)
    assert len(result.items) == 1
    assert result.total == 1


@pytest.mark.parametrize(
    "direction,service_run_id",
    [(OrderDirection.DESC, _SERVICE_RUN_ID_1), (OrderDirection.ASC, _SERVICE_RUN_ID_2)],
)
@pytest.mark.rpc_test
async def test_rpc_list_service_runs_with_order_by__started_at(
    mocked_redis_server: None,
    postgres_db: sa.engine.Engine,
    resource_tracker_setup_db: dict,
    rpc_client: RabbitMQRPCClient,
    direction: OrderDirection,
    service_run_id: str,
):
    result = await service_runs.get_service_run_page(
        rpc_client,
        user_id=_USER_ID,
        product_name="osparc",
        order_by=OrderBy(field="started_at", direction=direction),
    )
    assert isinstance(result, ServiceRunPage)
    assert len(result.items) == 2
    assert result.total == 2

    assert result.items[0].service_run_id == service_run_id


_JOB_NAME_RUN_1 = "aortic valve model"
_GROUP_NAME_RUN_1 = "batch 1"


@pytest.fixture()
def resource_tracker_setup_db_with_job_metadata(
    postgres_db: sa.engine.Engine,
    random_resource_tracker_service_run,
) -> Iterator[None]:
    """Two runs: one snapshotted with job and group names, one recorded without them.

    The first run's job name sorts opposite to its parent project name, so an order by the displayed
    name can tell the two apart.
    """
    with postgres_db.connect() as con:
        con.execute(resource_tracker_service_runs.delete())
        con.execute(resource_tracker_credit_transactions.delete())

    primary_keys = [
        resource_tracker_service_runs.c.product_name,
        resource_tracker_service_runs.c.service_run_id,
    ]
    with ExitStack() as stack:
        stack.enter_context(
            sync_insert_and_get_row_lifespan(
                postgres_db,
                table=resource_tracker_service_runs,
                values=random_resource_tracker_service_run(
                    user_id=_USER_ID,
                    service_run_id=_SERVICE_RUN_ID_1,
                    product_name="osparc",
                    root_parent_project_name="zzz parent project",
                    service_additional_metadata={"job_name": _JOB_NAME_RUN_1, "group_name": _GROUP_NAME_RUN_1},
                ),
                pk_cols=primary_keys,
            )
        )
        stack.enter_context(
            sync_insert_and_get_row_lifespan(
                postgres_db,
                table=resource_tracker_service_runs,
                values=random_resource_tracker_service_run(
                    user_id=_USER_ID,
                    service_run_id=_SERVICE_RUN_ID_2,
                    product_name="osparc",
                    root_parent_project_name="mmm parent project",
                ),
                pk_cols=primary_keys,
            )
        )
        yield


@pytest.mark.rpc_test
async def test_rpc_list_service_runs_serves_job_metadata_of_the_run(
    mocked_redis_server: None,
    postgres_db: sa.engine.Engine,
    resource_tracker_setup_db_with_job_metadata: None,
    rpc_client: RabbitMQRPCClient,
):
    result = await service_runs.get_service_run_page(
        rpc_client,
        user_id=_USER_ID,
        product_name="osparc",
        order_by=OrderBy(field="service_run_id", direction=OrderDirection.ASC),
    )
    assert isinstance(result, ServiceRunPage)
    assert result.total == 2
    by_run_id = {item.service_run_id: item for item in result.items}
    assert by_run_id[_SERVICE_RUN_ID_1].job_name == _JOB_NAME_RUN_1
    assert by_run_id[_SERVICE_RUN_ID_1].group_name == _GROUP_NAME_RUN_1
    # a run recorded before the names were snapshotted serves none of them
    assert by_run_id[_SERVICE_RUN_ID_2].job_name is None
    assert by_run_id[_SERVICE_RUN_ID_2].group_name is None


@pytest.mark.rpc_test
async def test_rpc_list_service_runs_with_order_by__project_display_name(
    mocked_redis_server: None,
    postgres_db: sa.engine.Engine,
    resource_tracker_setup_db_with_job_metadata: None,
    rpc_client: RabbitMQRPCClient,
):
    # the displayed name is the job name, falling back to the parent project name
    result = await service_runs.get_service_run_page(
        rpc_client,
        user_id=_USER_ID,
        product_name="osparc",
        order_by=OrderBy(field="project_display_name", direction=OrderDirection.ASC),
    )
    assert isinstance(result, ServiceRunPage)
    assert result.total == 2
    assert [item.service_run_id for item in result.items] == [_SERVICE_RUN_ID_1, _SERVICE_RUN_ID_2]

    result = await service_runs.get_service_run_page(
        rpc_client,
        user_id=_USER_ID,
        product_name="osparc",
        order_by=OrderBy(field="project_display_name", direction=OrderDirection.DESC),
    )
    assert [item.service_run_id for item in result.items] == [_SERVICE_RUN_ID_2, _SERVICE_RUN_ID_1]


@pytest.mark.rpc_test
async def test_rpc_list_service_runs_with_order_by__group_name(
    mocked_redis_server: None,
    postgres_db: sa.engine.Engine,
    resource_tracker_setup_db_with_job_metadata: None,
    rpc_client: RabbitMQRPCClient,
):
    result = await service_runs.get_service_run_page(
        rpc_client,
        user_id=_USER_ID,
        product_name="osparc",
        order_by=OrderBy(field="group_name", direction=OrderDirection.ASC),
    )
    assert isinstance(result, ServiceRunPage)
    assert result.total == 2
    assert result.items[0].service_run_id == _SERVICE_RUN_ID_1
    assert result.items[-1].service_run_id == _SERVICE_RUN_ID_2


@pytest.mark.rpc_test
async def test_rpc_list_service_runs_raising_custom_error(
    mocked_redis_server: None,
    postgres_db: sa.engine.Engine,
    resource_tracker_setup_db: dict,
    rpc_client: RabbitMQRPCClient,
):
    with pytest.raises(RPCServerError) as e:
        await service_runs.get_service_run_page(
            rpc_client,
            user_id=_USER_ID,
            product_name="osparc",
            access_all_wallet_usage=True,
        )
    assert e
