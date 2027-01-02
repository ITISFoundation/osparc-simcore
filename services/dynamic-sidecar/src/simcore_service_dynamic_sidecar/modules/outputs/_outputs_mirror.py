"""Engine routing output port events, lifecycle and the final push"""

import asyncio
import copy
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
        # every push holds it, so it is the scan gate across overlapping pushes too
        self._push_lock = asyncio.Lock()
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
        self._mirrors = self._new_mirrors(self._state.file_port_keys)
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
        """Stop every task and make configure_ports, enable and disable no-ops

        Serializes with the lifecycle lock: a lifecycle call still running
        completes, including its persist, before this returns.
        """
        self._shutdown = True
        async with self._lifecycle_lock:
            # snapshot: a cancelled task's done callback discards it from the set mid-iteration
            for task in [*self._tasks]:
                with log_catch(_logger, reraise=False):
                    await cancel_wait_task(task)
            for mirror in self._mirrors.values():
                await mirror.abort()

    async def configure_ports(self, file_port_keys: list[str], non_file_port_keys: list[str]) -> None:
        """Set the port keys, baseline every new port and persist them

        New mirrors are built and baselined out of the live state, so no save
        concurrent with this call can persist its port keys. Ports restored
        with a registered signature keep it. Raises PortDirectoryMissingError
        if a port without a registered signature has no directory,
        PortUnstableError if one changes while being scanned, and any store
        error; then nothing is persisted, memory keeps the state from before
        the call, and the call can be retried. A no-op after shutdown.
        """
        async with self._lifecycle_lock:
            if self._shutdown:
                return
            previous_state = copy.deepcopy(self._state)
            previous_mirrors = dict(self._mirrors)
            previous_port_status = {
                port_key: (mirror.registered, mirror.repair_required) for port_key, mirror in previous_mirrors.items()
            }
            staged_mirrors = self._new_mirrors(file_port_keys, previous_mirrors)
            try:
                await self._baseline_mirrors(staged_mirrors)
                self._install_ports(staged_mirrors, file_port_keys, non_file_port_keys)
                for mirror in previous_mirrors.values():
                    if mirror.port_key not in staged_mirrors:
                        await mirror.abort()
                await self._save_state()
            except Exception:  # pylint: disable=broad-exception-caught
                await self._roll_back_ports(previous_state, previous_mirrors, previous_port_status, staged_mirrors)
                raise

    def _new_mirrors(
        self, file_port_keys: list[str], existing: dict[str, PortMirror] | None = None
    ) -> dict[str, PortMirror]:
        """The mirror set of these port keys, reusing the live mirrors of kept ports"""
        live = self._mirrors if existing is None else existing
        mirrors: dict[str, PortMirror] = {}
        for port_key in file_port_keys:
            if (mirror := live.get(port_key)) is not None:
                mirrors[port_key] = mirror
                continue
            mirror = PortMirror(
                port_key,
                _PortDependencies(
                    directory=self._deps.outputs_path / port_key,
                    uploader=self._deps.uploader,
                    upload_slots=self._upload_slots,
                    quiet_period=self._deps.settings.DY_SIDECAR_OUTPUTS_MIRROR_QUIET_PERIOD,
                    request_scan=self._request_scan,
                    persist=self._save_state_logged,
                    persist_checked=self._save_state,
                ),
            )
            mirror.registered = self._state.signatures.get(port_key)
            mirror.repair_required = port_key in self._state.repair_required_port_keys
            mirrors[port_key] = mirror
        return mirrors

    @staticmethod
    async def _baseline_mirrors(mirrors: dict[str, PortMirror]) -> None:
        results = await asyncio.gather(
            *(mirror.capture_baseline() for mirror in mirrors.values()),
            return_exceptions=True,
        )
        errors = [result for result in results if isinstance(result, BaseException)]
        if errors:
            raise errors[0]

    def _install_ports(
        self, staged_mirrors: dict[str, PortMirror], file_port_keys: list[str], non_file_port_keys: list[str]
    ) -> None:
        # no await in here, so no save can observe a half-configured state
        self._state.file_port_keys = list(file_port_keys)
        self._state.non_file_port_keys = list(non_file_port_keys)
        self._mirrors = staged_mirrors

    async def _roll_back_ports(
        self,
        previous_state: MirrorState,
        previous_mirrors: dict[str, PortMirror],
        previous_port_status: dict[str, tuple[str | None, bool]],
        staged_mirrors: dict[str, PortMirror],
    ) -> None:
        """Undo a failed configure_ports in memory, so its port set never takes effect"""
        for port_key, mirror in staged_mirrors.items():
            if port_key not in previous_mirrors:
                await mirror.abort()
        self._mirrors = previous_mirrors
        for port_key, mirror in previous_mirrors.items():
            mirror.registered, mirror.repair_required = previous_port_status[port_key]
            # a mirror of a port the failed call had dropped comes back usable
            mirror.mark_active()
        self._state = previous_state

    async def enable(self) -> None:
        """Start mirroring and arm an immediate reconcile of every port

        Content written since the baseline of configure_ports uploads now; a
        push holding the scan gate defers the reconciles to its end. Raises
        when the enabled flag cannot be persisted and stays disabled. A no-op
        after shutdown.
        """
        async with self._lifecycle_lock:
            if self._shutdown or self._state.enabled:
                return
            self._state.enabled = True
            try:
                await self._save_state()
            except Exception:  # pylint: disable=broad-exception-caught
                self._state.enabled = False
                raise
            self._arm_port_scans()

    def _arm_port_scans(self) -> None:
        """Request the reconcile of every port now, or once a running push ends"""
        if not self._push_lock.locked():
            for port_key in self._mirrors:
                self._request_scan(port_key)
            return
        task = asyncio.create_task(self._request_scans_after_push(), name="outputs_mirror_rearm_after_push")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _request_scans_after_push(self) -> None:
        async with self._push_lock:
            if self._state.enabled and not self._shutdown:
                for mirror in self._mirrors.values():
                    # _request_scan would drop these scans against this very lock
                    mirror.request_scan()

    async def disable(self) -> None:
        """Ignore further events and timers and drop queued scan requests

        Uploads already running finish normally; a scan already running when
        this returns may still start its upload. A no-op after shutdown.
        """
        async with self._lifecycle_lock:
            if self._shutdown:
                return
            self._state.enabled = False
            await self._save_state_logged()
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
        if mirror is None or not self._state.enabled or self._push_lock.locked() or self._shutdown:
            return
        mirror.request_scan()

    async def push(self) -> None:
        """Final full synchronisation of every port towards the remote

        Waits for in-flight uploads and only cancels an upload when the fresh
        scan differs from it. Raises UploadPortsFailedError once every port
        finished; the persisted enabled flag is never touched and a failed push
        can be retried.
        """
        async with self._push_lock:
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

    async def _periodic_check(self) -> None:  # NOSONAR the periodic-task helper awaits its callable
        for port_key in self._mirrors:
            self._request_scan(port_key)

    async def _save_state(self) -> None:
        """Persist the state, raising when the store fails

        Serialized so that the last save carries the newest state. Only a port
        lock may be held while taking the state lock, never the reverse.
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
                repair_required_port_keys=[
                    port_key for port_key, mirror in self._mirrors.items() if mirror.repair_required
                ],
            )
            await self._deps.store.save(self._state)

    async def _save_state_logged(self) -> None:
        """Persist where a failure must not fail the caller: a stale state only costs one extra upload later"""
        try:
            await self._save_state()
        except Exception:  # pylint: disable=broad-exception-caught
            _logger.exception("Failed persisting the output ports state")
