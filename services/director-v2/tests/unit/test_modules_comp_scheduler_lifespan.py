# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument

import asyncio
from typing import Final
from unittest import mock

import pytest
from fastapi import FastAPI
from fastapi_lifespan_manager import LifespanManager
from pytest_mock import MockerFixture
from simcore_service_director_v2.modules.comp_scheduler import configure_comp_scheduler
from simcore_service_director_v2.modules.comp_scheduler._consumer_shutdown import ConsumerShutdownDrain
from simcore_service_director_v2.modules.comp_scheduler._releaser import shutdown_releaser
from simcore_service_director_v2.modules.comp_scheduler._worker import (
    _handle_apply_distributed_schedule,
    shutdown_worker,
)

_SHORT_WAIT_S: Final = 0.1
_GENEROUS_DRAIN_TIMEOUT_S: Final = 10


async def test_partial_startup_failure_only_tears_down_started_resources(mocker: MockerFixture):
    """If `setup_worker` fails, the releaser (already started) must be shut down while the
    manager (never started) must not."""
    setup_releaser = mocker.patch(
        "simcore_service_director_v2.modules.comp_scheduler.setup_releaser",
        autospec=True,
        side_effect=RuntimeError("boom"),
    )
    shutdown_releaser = mocker.patch(
        "simcore_service_director_v2.modules.comp_scheduler.shutdown_releaser", autospec=True
    )
    setup_worker = mocker.patch("simcore_service_director_v2.modules.comp_scheduler.setup_worker", autospec=True)
    shutdown_worker = mocker.patch("simcore_service_director_v2.modules.comp_scheduler.shutdown_worker", autospec=True)
    setup_manager = mocker.patch("simcore_service_director_v2.modules.comp_scheduler.setup_manager", autospec=True)
    shutdown_manager = mocker.patch(
        "simcore_service_director_v2.modules.comp_scheduler.shutdown_manager", autospec=True
    )

    app = FastAPI()
    app_lifespan: LifespanManager = LifespanManager()
    configure_comp_scheduler(app_lifespan)

    with pytest.raises(RuntimeError, match="boom"):
        async with app_lifespan(app):
            pytest.fail("lifespan should have failed to start")

    setup_worker.assert_called_once_with(app)
    setup_releaser.assert_called_once_with(app)
    setup_manager.assert_not_called()

    shutdown_worker.assert_called_once_with(app)
    shutdown_releaser.assert_not_called()
    shutdown_manager.assert_not_called()


async def test_full_startup_and_shutdown_order(mocker: MockerFixture):
    calls: list[str] = []

    def _record(name: str):
        async def _fct(_app: FastAPI) -> None:
            calls.append(name)

        return _fct

    mocker.patch(
        "simcore_service_director_v2.modules.comp_scheduler.setup_releaser",
        side_effect=_record("setup_releaser"),
    )
    mocker.patch(
        "simcore_service_director_v2.modules.comp_scheduler.setup_worker",
        side_effect=_record("setup_worker"),
    )
    mocker.patch(
        "simcore_service_director_v2.modules.comp_scheduler.setup_manager",
        side_effect=_record("setup_manager"),
    )
    mocker.patch(
        "simcore_service_director_v2.modules.comp_scheduler.shutdown_manager",
        side_effect=_record("shutdown_manager"),
    )
    mocker.patch(
        "simcore_service_director_v2.modules.comp_scheduler.shutdown_worker",
        side_effect=_record("shutdown_worker"),
    )
    mocker.patch(
        "simcore_service_director_v2.modules.comp_scheduler.shutdown_releaser",
        side_effect=_record("shutdown_releaser"),
    )

    app = FastAPI()
    app_lifespan: LifespanManager = LifespanManager()
    configure_comp_scheduler(app_lifespan)

    async with app_lifespan(app):
        pass

    assert calls == [
        "setup_worker",
        "setup_releaser",
        "setup_manager",
        "shutdown_manager",
        "shutdown_releaser",
        "shutdown_worker",
    ]


async def test_worker_shutdown_waits_for_an_in_flight_scheduling_iteration():
    """Unsubscribing only stops new deliveries, so a scheduling iteration that is already
    running would otherwise keep using the clients that the next lifespans close.
    See https://github.com/ITISFoundation/private-issues/issues/710
    """
    app = FastAPI()
    drain = ConsumerShutdownDrain(name="test", drain_timeout=_GENEROUS_DRAIN_TIMEOUT_S)
    app.state.comp_scheduler_worker_drain = drain
    app.state.scheduler_worker = mock.Mock()
    app.state.scheduler_worker_consumers = [("test-client", "test-consumer-tag")]
    rabbitmq_client = mock.AsyncMock()
    app.state.rabbitmq_client = rabbitmq_client

    started = asyncio.Event()
    release = asyncio.Event()

    async def _running_handler() -> None:
        async with drain.track():
            started.set()
            await release.wait()

    handler = asyncio.create_task(_running_handler())
    await asyncio.wait_for(started.wait(), _SHORT_WAIT_S)

    shutdown = asyncio.create_task(shutdown_worker(app))
    await asyncio.sleep(0.1)
    # the cancellation was sent to the broker, but the iteration that was already
    # running is still using this application
    rabbitmq_client.unsubscribe_consumer.assert_awaited_once_with("test-client", "test-consumer-tag")
    assert not shutdown.done(), "shutdown must wait for the iteration that is already running"

    release.set()
    await asyncio.wait_for(shutdown, _SHORT_WAIT_S)
    await handler


async def test_releaser_shutdown_waits_for_an_in_flight_release():
    """Same contract as the worker: the task results already being released must not outlive
    the clients that the next lifespans close
    """
    app = FastAPI()
    drain = ConsumerShutdownDrain(name="test", drain_timeout=_GENEROUS_DRAIN_TIMEOUT_S)
    app.state.comp_scheduler_releaser_drain = drain
    app.state.task_result_releaser_consumers = [("test-client", "test-consumer-tag")]
    rabbitmq_client = mock.AsyncMock()
    app.state.rabbitmq_client = rabbitmq_client

    started = asyncio.Event()
    release = asyncio.Event()

    async def _running_handler() -> None:
        async with drain.track():
            started.set()
            await release.wait()

    handler = asyncio.create_task(_running_handler())
    await asyncio.wait_for(started.wait(), _SHORT_WAIT_S)

    shutdown = asyncio.create_task(shutdown_releaser(app))
    await asyncio.sleep(0.1)
    rabbitmq_client.unsubscribe_consumer.assert_awaited_once_with("test-client", "test-consumer-tag")
    assert not shutdown.done(), "shutdown must wait for the release that is already running"

    release.set()
    await asyncio.wait_for(shutdown, _SHORT_WAIT_S)
    await handler


async def test_scheduling_is_not_started_once_shutdown_began():
    """A straggler that the broker delivers after `basic.cancel` was sent must be left for
    another replica instead of starting work that shutdown will not wait for
    """
    app = FastAPI()
    drain = ConsumerShutdownDrain(name="test", drain_timeout=_GENEROUS_DRAIN_TIMEOUT_S)
    app.state.comp_scheduler_worker_drain = drain
    drain.stop_accepting()

    with mock.patch(
        "simcore_service_director_v2.modules.comp_scheduler._worker._exclusively_schedule_pipeline",
        autospec=True,
    ) as schedule_pipeline:
        # an unparsable body proves the handler returned before it touched the message
        handled = await _handle_apply_distributed_schedule(app, b"not even a valid message")

    assert handled is False
    schedule_pipeline.assert_not_awaited()
