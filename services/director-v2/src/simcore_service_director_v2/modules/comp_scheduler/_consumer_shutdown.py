import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Annotated, Any

from annotated_types import doc

_logger = logging.getLogger(__name__)


@dataclass
class ConsumerShutdownDrain:
    """Bounds how long a message handler may outlive its consumer.

    Unsubscribing sends AMQP ``basic.cancel``, which stops new deliveries but leaves
    already-delivered messages running. Without waiting for those, a handler keeps using
    clients that the following lifespans close.
    """

    name: Annotated[str, doc("name of the consumer, used in logs")]
    drain_timeout: Annotated[float, doc("maximum seconds to wait for running handlers")]

    _in_flight: set[asyncio.Task[Any]] = field(default_factory=set, repr=False)
    _accepting: bool = field(default=True, repr=False)

    @property
    def accepting(self) -> bool:
        """False once shutdown started, so handlers can reject messages instead of starting"""
        return self._accepting

    def stop_accepting(self) -> None:
        """Makes subsequent handlers reject their message instead of starting work"""
        self._accepting = False

    @asynccontextmanager
    async def track(self) -> AsyncIterator[None]:
        """Marks the current task as in-flight until the block exits"""
        task = asyncio.current_task()
        if task is None:
            # only possible when the handler is not driven by a Task, in which case
            # there is nothing to await at shutdown
            _logger.warning("%s: message handler is not running in a task, cannot track it", self.name)
            yield
            return
        self._in_flight.add(task)
        try:
            yield
        finally:
            self._in_flight.discard(task)

    async def drain(self) -> None:
        """Waits for the handlers that are already running

        Handlers still running when the timeout expires keep running: cancelling them
        mid-database-write is worse than letting the process exit with them.
        """
        self.stop_accepting()
        if not self._in_flight:
            return
        # NOTE: the tracked tasks remove themselves when they finish, so pass a copy
        _, pending = await asyncio.wait(set(self._in_flight), timeout=self.drain_timeout)
        if pending:
            _logger.warning(
                "%s: %d message handler(s) still running after %s s, shutting down anyway",
                self.name,
                len(pending),
                self.drain_timeout,
            )
