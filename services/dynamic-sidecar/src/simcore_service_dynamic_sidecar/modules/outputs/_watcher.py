import logging
from asyncio import CancelledError, Task, create_task, to_thread
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from typing import Final

from fastapi import FastAPI
from fastapi_lifespan_manager import LifespanManager
from servicelib.logging_utils import log_context
from watchdog.observers.api import DEFAULT_OBSERVER_TIMEOUT

from ._context import OutputsContext
from ._event_handler import EventHandlerObserver
from ._manager import OutputsManager

_logger: Final[logging.Logger] = logging.getLogger(__name__)


class OutputsWatcher:
    def __init__(self, *, outputs_manager: OutputsManager, outputs_context: OutputsContext) -> None:
        self.outputs_manager = outputs_manager
        self.outputs_context = outputs_context

        self._task_events_worker: Task | None = None
        self._observer_monitor: EventHandlerObserver = EventHandlerObserver(
            outputs_context=self.outputs_context,
            outputs_manager=self.outputs_manager,
            heart_beat_interval_s=DEFAULT_OBSERVER_TIMEOUT,
        )

    async def _worker_events(self) -> None:
        while True:
            event: str | None = await to_thread(self.outputs_context.port_key_events_queue.get)
            if event is None:
                break

            self.outputs_manager.on_port_key_change(event)

    async def enable_event_propagation(self) -> None:
        self.outputs_manager.set_background_uploads_enabled(is_enabled=True)
        await self.outputs_context.toggle_event_propagation(is_enabled=True)

    async def disable_event_propagation(self) -> None:
        self.outputs_manager.set_background_uploads_enabled(is_enabled=False)
        await self.outputs_context.toggle_event_propagation(is_enabled=False)

    async def start(self) -> None:
        with log_context(_logger, logging.INFO, f"{OutputsWatcher.__name__} start"):
            self._task_events_worker = create_task(self._worker_events(), name="outputs_watcher_events_worker")

            await self._observer_monitor.start()

    async def shutdown(self) -> None:
        """cleans up spawned tasks which might be pending"""
        with log_context(_logger, logging.INFO, f"{OutputsWatcher.__name__} shutdown"):
            await self._observer_monitor.stop()

            if self._task_events_worker is not None:
                self._task_events_worker.cancel("shutting down outputs watcher")
                with suppress(CancelledError):
                    await self._task_events_worker


def configure_outputs_watcher(app_lifespan: LifespanManager[FastAPI]) -> None:
    async def _lifespan(app: FastAPI) -> AsyncGenerator[None]:
        outputs_watcher: OutputsWatcher | None = None
        try:
            assert isinstance(app.state.outputs_context, OutputsContext)  # nosec
            outputs_context: OutputsContext = app.state.outputs_context
            outputs_manager: OutputsManager = app.state.outputs_manager  # nosec

            outputs_watcher = app.state.outputs_watcher = OutputsWatcher(
                outputs_manager=outputs_manager,
                outputs_context=outputs_context,
            )
            await outputs_watcher.start()
            await disable_event_propagation(app)
            yield
        finally:
            if outputs_watcher is not None:
                await outputs_watcher.shutdown()

    app_lifespan.add(_lifespan)


async def disable_event_propagation(app: FastAPI) -> None:
    outputs_watcher: OutputsWatcher | None = app.state.outputs_watcher
    if outputs_watcher is not None:
        await outputs_watcher.disable_event_propagation()


async def enable_event_propagation(app: FastAPI) -> None:
    outputs_watcher: OutputsWatcher | None = app.state.outputs_watcher
    if outputs_watcher is not None:
        await outputs_watcher.enable_event_propagation()


@asynccontextmanager
async def event_propagation_disabled(app: FastAPI) -> AsyncGenerator[None]:
    try:
        await disable_event_propagation(app)
        yield None
    finally:
        await enable_event_propagation(app)
