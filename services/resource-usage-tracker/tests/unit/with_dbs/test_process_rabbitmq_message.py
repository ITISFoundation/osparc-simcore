from collections.abc import Callable
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import sqlalchemy as sa
from models_library.rabbitmq_messages import (
    RabbitResourceTrackingHeartbeatMessage,
    RabbitResourceTrackingStoppedMessage,
    SimcorePlatformStatus,
)
from servicelib.rabbitmq import RabbitMQClient
from simcore_postgres_database.models.resource_tracker_service_runs import (
    resource_tracker_service_runs,
)
from simcore_service_resource_usage_tracker.services.process_message_running_service import (
    _process_heartbeat_event,
    _process_start_event,
    _process_stop_event,
)

from .conftest import assert_service_runs_db_row

pytest_simcore_core_services_selection = ["postgres", "rabbit"]
pytest_simcore_ops_services_selection = [
    "adminer",
]


async def _get_service_additional_metadata(postgres_db: sa.engine.Engine, service_run_id: str) -> dict:
    with postgres_db.connect() as con:
        return con.execute(
            sa.select(resource_tracker_service_runs.c.service_additional_metadata).where(
                resource_tracker_service_runs.c.service_run_id == service_run_id
            )
        ).scalar_one()


async def test_process_start_event_stores_job_metadata_of_the_message(
    create_rabbitmq_client: Callable[[str], RabbitMQClient],
    random_rabbit_message_start,
    mocked_redis_server: None,
    postgres_db: sa.engine.Engine,
    resource_tracker_service_run_db,
    initialized_app,
):
    engine = initialized_app.state.engine
    publisher = create_rabbitmq_client("publisher")
    msg = random_rabbit_message_start(
        wallet_id=None,
        wallet_name=None,
        pricing_plan_id=None,
        pricing_unit_id=None,
        pricing_unit_cost_id=None,
        service_additional_metadata={"job_name": "spinal cord model", "group_name": "batch 12"},
    )
    await _process_start_event(engine, msg, publisher, AsyncMock())
    assert await assert_service_runs_db_row(postgres_db, msg.service_run_id)
    assert await _get_service_additional_metadata(postgres_db, msg.service_run_id) == {
        "job_name": "spinal cord model",
        "group_name": "batch 12",
    }


async def test_process_start_event_stores_empty_job_metadata_of_a_message_without_it(
    create_rabbitmq_client: Callable[[str], RabbitMQClient],
    random_rabbit_message_start,
    mocked_redis_server: None,
    postgres_db: sa.engine.Engine,
    resource_tracker_service_run_db,
    initialized_app,
):
    engine = initialized_app.state.engine
    publisher = create_rabbitmq_client("publisher")
    msg = random_rabbit_message_start(
        wallet_id=None,
        wallet_name=None,
        pricing_plan_id=None,
        pricing_unit_id=None,
        pricing_unit_cost_id=None,
    )
    await _process_start_event(engine, msg, publisher, AsyncMock())
    assert await assert_service_runs_db_row(postgres_db, msg.service_run_id)
    assert await _get_service_additional_metadata(postgres_db, msg.service_run_id) == {}


async def test_process_event_functions(
    create_rabbitmq_client: Callable[[str], RabbitMQClient],
    random_rabbit_message_start,
    mocked_redis_server: None,
    postgres_db: sa.engine.Engine,
    resource_tracker_service_run_db,
    initialized_app,
):
    engine = initialized_app.state.engine
    publisher = create_rabbitmq_client("publisher")
    rpc_client = AsyncMock()

    msg = random_rabbit_message_start(
        wallet_id=None,
        wallet_name=None,
        pricing_plan_id=None,
        pricing_unit_id=None,
        pricing_unit_cost_id=None,
    )
    await _process_start_event(engine, msg, publisher, rpc_client)
    output = await assert_service_runs_db_row(postgres_db, msg.service_run_id)
    assert output.stopped_at is None
    assert output.service_run_status == "RUNNING"
    first_occurrence_of_last_heartbeat_at = output.last_heartbeat_at

    heartbeat_msg = RabbitResourceTrackingHeartbeatMessage(
        service_run_id=msg.service_run_id, created_at=datetime.now(tz=UTC)
    )
    await _process_heartbeat_event(engine, heartbeat_msg, publisher, rpc_client)
    output = await assert_service_runs_db_row(postgres_db, msg.service_run_id)
    assert output.stopped_at is None
    assert output.service_run_status == "RUNNING"
    assert first_occurrence_of_last_heartbeat_at < output.last_heartbeat_at

    stopped_msg = RabbitResourceTrackingStoppedMessage(
        service_run_id=msg.service_run_id,
        created_at=datetime.now(tz=UTC),
        simcore_platform_status=SimcorePlatformStatus.OK,
    )
    await _process_stop_event(engine, stopped_msg, publisher, rpc_client)
    output = await assert_service_runs_db_row(postgres_db, msg.service_run_id)
    assert output.stopped_at is not None
    assert output.service_run_status == "SUCCESS"
