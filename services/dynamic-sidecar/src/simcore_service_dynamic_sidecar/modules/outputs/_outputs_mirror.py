"""Engine routing output port events, lifecycle and the final push"""

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from common_library.async_tools import cancel_wait_task
from servicelib.background_task import create_periodic_task
from servicelib.logging_utils import log_catch

from ...core.settings import OutputsMirrorSettings
from ._mirror_models import (
    MirrorState,
    MirrorStateStore,
    PortUploader,
    UploadPortsFailedError,
)
from ._port_mirror import PortMirror, _PortDependencies
from ._signature import ScanMode

_logger: Final[logging.Logger] = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _MirrorDependencies:
    """What OutputsMirror needs from its environment, fixed at creation"""

    outputs_path: Path
    uploader: PortUploader
    store: MirrorStateStore
    settings: OutputsMirrorSettings


class OutputsMirror:
    """One PortMirror per file output port, with a shared upload concurrency limit"""

    def __init__(
        self,
        outputs_path: Path,
        uploader: PortUploader,
        store: MirrorStateStore,
        settings: OutputsMirrorSettings,
    ) -> None:
        self._deps = _MirrorDependencies(
            outputs_path=outputs_path,
            uploader=uploader,
            store=store,
            settings=settings,
        )
        self._state = MirrorState()
        self._mirrors: dict[str, PortMirror] = {}
        self._upload_slots = asyncio.Semaphore(settings.DY_SIDECAR_OUTPUTS_MIRROR_MAX_CONCURRENT_UPLOADS)
        self._tasks: set[asyncio.Task[Any]] = set()
        # enable, disable and configure_ports serialize here, snapshots and saves on _state_lock
        self._lifecycle_lock = asyncio.Lock()
        self._state_lock = asyncio.Lock()
        self._pushing = False
        self._shutdown = False

    @property
    def non_file_port_keys(self) -> list[str]:
        return list(self._state.non_file_port_keys)

    @property
    def is_enabled(self) -> bool:
        return self._state.enabled

    async def start(self) -> None:
        """Load the persisted state and resume mirroring if it was enabled"""
        self._state = await self._deps.store.load()
        await self._sync_mirrors()
        self._tasks.add(
            create_periodic_task(
                self._periodic_check,
                interval=self._deps.settings.DY_SIDECAR_OUTPUTS_MIRROR_PERIODIC_CHECK_INTERVAL,
                wait_before_running=(self._deps.settings.DY_SIDECAR_OUTPUTS_MIRROR_PERIODIC_CHECK_INTERVAL),
                task_name="outputs_mirror_periodic_check",
            )
        )
        if self._state.enabled:
            _logger.info("Resuming output ports mirroring for %s", sorted(self._mirrors))
            for port_key in self._mirrors:
                self._request_scan(port_key)

    async def shutdown(self) -> None:
        self._shutdown = True
        for task in list(self._tasks):
            with log_catch(_logger, reraise=False):
                await cancel_wait_task(task)
        for mirror in self._mirrors.values():
            await mirror.abort()

    async def configure_ports(self, file_port_keys: list[str], non_file_port_keys: list[str]) -> None:
        """Set the port keys and persist them so a restart restores the ports"""
        async with self._lifecycle_lock:
            self._state.file_port_keys = list(file_port_keys)
            self._state.non_file_port_keys = list(non_file_port_keys)
            await self._sync_mirrors()
            await self._save_state()

    async def enable(self) -> None:
        """Baseline every port without a registered signature and start mirroring

        Raises PortDirectoryMissingError if a port without a registered
        signature has no directory: a missing directory must never become a
        baseline. Raises PortUnstableError if such a port changes while being
        scanned. Either way the mirror stays disabled and nothing is persisted
        as enabled.
        """
        async with self._lifecycle_lock:
            if self._state.enabled:
                return
            results = await asyncio.gather(
                *(mirror.capture_baseline() for mirror in self._mirrors.values()),
                return_exceptions=True,
            )
            errors = [result for result in results if isinstance(result, BaseException)]
            if errors:
                raise errors[0]
            self._state.enabled = True
            await self._save_state()
            for port_key in self._mirrors:
                self._request_scan(port_key)

    async def disable(self) -> None:
        """Ignore further events and timers and drop queued scan requests

        Uploads already running finish normally; a scan already running when
        this returns may still start its upload.
        """
        async with self._lifecycle_lock:
            self._state.enabled = False
            await self._save_state()
            for mirror in self._mirrors.values():
                mirror.cancel_settle_timer()
                mirror.drop_queued_scan()

    def notify_changed(self, port_key: str) -> None:
        """Arm the quiet timer of one port; a timer elapsed while disabled is dropped"""
        if (mirror := self._mirrors.get(port_key)) is not None:
            mirror.settle()

    def _request_scan(self, port_key: str) -> None:
        """The single gate of every triggered scan, whichever trigger asked for it"""
        mirror = self._mirrors.get(port_key)
        if mirror is None or not self._state.enabled or self._pushing or self._shutdown:
            return
        mirror.request_scan()

    async def push(self) -> None:
        """Final full synchronisation of every port towards the remote

        Waits for in-flight uploads and only cancels an upload when the fresh
        scan differs from it. Raises UploadPortsFailedError once every port
        finished; the persisted enabled flag is never touched and a failed push
        can be retried.
        """
        self._pushing = True
        try:
            port_keys = list(self._mirrors)
            for mirror in self._mirrors.values():
                # the push of a listed port overrides any earlier abort, e.g. from a shutdown
                mirror.mark_active()
                mirror.cancel_settle_timer()
                # a scan that has not started would interleave with this push
                mirror.drop_queued_scan()
            results = await asyncio.gather(
                *(mirror.reconcile(ScanMode.FULL) for mirror in self._mirrors.values()),
                return_exceptions=True,
            )
            failed_port_keys: list[str] = []

            # every upload is waited for, also the one of a port whose scan failed
            pending: dict[asyncio.Task[None], str] = {}
            for port_key, result in zip(port_keys, results, strict=True):
                if isinstance(result, BaseException):
                    _logger.error("Final scan of output port %s failed", port_key, exc_info=result)
                    failed_port_keys.append(port_key)
                elif result is not None:
                    pending[result] = port_key
            pending.update(
                {
                    task: mirror.port_key
                    for mirror in self._mirrors.values()
                    for task in (mirror.scan_task, mirror.inflight_task)
                    if task is not None and task not in pending
                }
            )

            # a running scan can start an upload later, so the wait repeats until nothing is in flight
            awaited_tasks: set[asyncio.Task[None]] = set()
            while pending:
                upload_results = await asyncio.shield(asyncio.gather(*pending, return_exceptions=True))
                for port_key, result in zip(pending.values(), upload_results, strict=True):
                    if isinstance(result, BaseException) and port_key not in failed_port_keys:
                        failed_port_keys.append(port_key)
                awaited_tasks.update(pending)
                pending = {
                    task: mirror.port_key
                    for mirror in self._mirrors.values()
                    for task in (mirror.scan_task, mirror.inflight_task)
                    if task is not None and not task.done() and task not in awaited_tasks
                }

            if failed_port_keys:
                raise UploadPortsFailedError(failed_port_keys=failed_port_keys)
        finally:
            self._pushing = False

    async def _periodic_check(self) -> None:
        for port_key in self._mirrors:
            self._request_scan(port_key)

    async def _sync_mirrors(self) -> None:
        for port_key in self._state.file_port_keys:
            if port_key in self._mirrors:
                continue
            mirror = PortMirror(
                port_key,
                _PortDependencies(
                    directory=self._deps.outputs_path / port_key,
                    uploader=self._deps.uploader,
                    upload_slots=self._upload_slots,
                    quiet_period=self._deps.settings.DY_SIDECAR_OUTPUTS_MIRROR_QUIET_PERIOD,
                    request_scan=self._request_scan,
                    persist=self._save_state,
                ),
            )
            mirror.registered = self._state.signatures.get(port_key)
            self._mirrors[port_key] = mirror
        for port_key in set(self._mirrors) - set(self._state.file_port_keys):
            # a dropped port is stopped first, so its work cannot outlive its mirror
            await self._mirrors.pop(port_key).abort()

    async def _save_state(self) -> None:
        """Persist the state, serialized so that the last save carries the newest state

        Only a port lock may be held while taking the state lock, never the reverse.
        """
        async with self._state_lock:
            self._state = MirrorState(
                enabled=self._state.enabled,
                file_port_keys=list(self._state.file_port_keys),
                non_file_port_keys=list(self._state.non_file_port_keys),
                signatures={
                    port_key: mirror.registered
                    for port_key, mirror in self._mirrors.items()
                    if mirror.registered is not None
                },
            )
            try:
                await self._deps.store.save(self._state)
            except Exception:  # pylint: disable=broad-exception-caught
                _logger.exception("Failed persisting the output ports state")
