# pylint:disable=unused-variable
# pylint:disable=unused-argument
# pylint:disable=redefined-outer-name

import asyncio
from typing import Final

from simcore_service_director_v2.modules.comp_scheduler._consumer_shutdown import ConsumerShutdownDrain

_TEST_CONSUMER_NAME: Final[str] = "test-consumer"
_SHORT_WAIT_S: Final[float] = 0.1
_GENEROUS_DRAIN_TIMEOUT_S: Final[float] = 10


async def test_shutdown_drain_waits_for_a_tracked_message_handler():
    drain = ConsumerShutdownDrain(name=_TEST_CONSUMER_NAME, drain_timeout=_GENEROUS_DRAIN_TIMEOUT_S)
    handler_started = asyncio.Event()
    release_handler = asyncio.Event()
    handler_finished = asyncio.Event()

    async def _handler() -> None:
        async with drain.track():
            handler_started.set()
            await release_handler.wait()
        handler_finished.set()

    handler_task = asyncio.create_task(_handler())
    await asyncio.wait_for(handler_started.wait(), timeout=_GENEROUS_DRAIN_TIMEOUT_S)

    drain_finished = asyncio.create_task(drain.drain())
    done, _ = await asyncio.wait({drain_finished}, timeout=_SHORT_WAIT_S)
    assert not done, "drain finished while a handler it tracks was still running"

    release_handler.set()
    await asyncio.wait_for(drain_finished, timeout=_GENEROUS_DRAIN_TIMEOUT_S)
    await asyncio.wait_for(handler_task, timeout=_GENEROUS_DRAIN_TIMEOUT_S)
    assert handler_finished.is_set()


async def test_shutdown_drain_gives_up_after_its_timeout():
    drain = ConsumerShutdownDrain(name=_TEST_CONSUMER_NAME, drain_timeout=_SHORT_WAIT_S)
    handler_started = asyncio.Event()
    release_handler = asyncio.Event()

    async def _handler() -> None:
        async with drain.track():
            handler_started.set()
            await release_handler.wait()

    handler_task = asyncio.create_task(_handler())
    await asyncio.wait_for(handler_started.wait(), timeout=_GENEROUS_DRAIN_TIMEOUT_S)

    # the handler outlives the drain, which must return instead of raising or blocking
    await asyncio.wait_for(drain.drain(), timeout=_GENEROUS_DRAIN_TIMEOUT_S)
    assert not handler_task.done()

    release_handler.set()
    await asyncio.wait_for(handler_task, timeout=_GENEROUS_DRAIN_TIMEOUT_S)


async def test_shutdown_drain_stops_accepting_handlers():
    drain = ConsumerShutdownDrain(name=_TEST_CONSUMER_NAME, drain_timeout=_SHORT_WAIT_S)
    assert drain.accepting

    drain.stop_accepting()
    assert not drain.accepting


async def test_shutdown_drain_returns_right_away_when_nothing_is_running():
    drain = ConsumerShutdownDrain(name=_TEST_CONSUMER_NAME, drain_timeout=_GENEROUS_DRAIN_TIMEOUT_S)

    async def _handler() -> None:
        async with drain.track():
            return

    await _handler()

    await asyncio.wait_for(drain.drain(), timeout=_SHORT_WAIT_S)
