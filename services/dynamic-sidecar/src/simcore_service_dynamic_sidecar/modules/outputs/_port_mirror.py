"""Registered signature, quiet timer and single upload of one output port"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Final

import xxhash
from annotated_types import doc
from common_library.async_tools import cancel_wait_task
from servicelib.logging_utils import log_catch
from tenacity import (
    AsyncRetrying,
    before_sleep_log,
    retry_if_exception_type,
    stop_after_attempt,
    wait_fixed,
)

from ._mirror_models import PortUnstableError, PortUploader
from ._signature import (
    PortDirectoryMissingError,
    PortSignatureCache,
    ScanMode,
    scan_port_directory,
)

_logger: Final[logging.Logger] = logging.getLogger(__name__)

_EMPTY_PORT_SIGNATURE: Final[Annotated[str, doc("digest of a scan without entries, i.e. an empty remote copy")]] = (
    xxhash.xxh3_128().hexdigest()
)

_UNSTABLE_SCAN_ATTEMPTS: Final[Annotated[int, doc("bounded re-hash attempts of one unstable port scan")]] = 3
_UNSTABLE_SCAN_RETRY_INTERVAL_S: Final[float] = 0.1


@dataclass(slots=True)
class _InFlight:
    signature: str
    task: asyncio.Task[None]


@dataclass(slots=True)
class _ScanLoop:
    """The one scan task of a port and the request coalesced behind it"""

    task: asyncio.Task[None] | None = None
    queued: bool = False


@dataclass(frozen=True, slots=True)
class _PortDependencies:
    """What a PortMirror needs from its environment, fixed at creation"""

    directory: Path
    uploader: PortUploader
    upload_slots: asyncio.Semaphore
    quiet_period: timedelta
    request_scan: Callable[[str], None]
    persist: Callable[[], Awaitable[None]]
    persist_checked: Callable[[], Awaitable[None]]


class PortMirror:  # pylint: disable=too-many-instance-attributes
    """One file output port: its registered signature, its quiet timer and its
    single upload task, serialized under a per-port lock

    One scan runs per port at most, with one further request waiting behind it.
    """

    def __init__(self, port_key: str, deps: _PortDependencies) -> None:
        self.port_key: Final = port_key
        self.registered: str | None = None
        self.repair_required: bool = False
        self._deps = deps
        self._cache = PortSignatureCache()
        self._lock = asyncio.Lock()
        self._inflight: _InFlight | None = None
        self._settle_handle: asyncio.TimerHandle | None = None
        self._scans = _ScanLoop()
        self._dropped = False

    @property
    def inflight_task(self) -> asyncio.Task[None] | None:
        """The upload task this port left running, if any"""
        return None if self._inflight is None else self._inflight.task

    @property
    def scan_task(self) -> asyncio.Task[None] | None:
        """The scan task this port has running, if any"""
        return self._scans.task

    def drop_queued_scan(self) -> None:
        """Forget a scan request that has not started; a running scan keeps running"""
        self._scans.queued = False

    def mark_active(self) -> None:
        """Let this port start uploads again after an abort"""
        self._dropped = False

    def request_scan(self) -> None:
        """Ask for one scan; while a scan runs, only the first further request is kept"""
        if self._scans.task is not None:
            self._scans.queued = True
            return
        task = asyncio.create_task(self._drain_scan_requests(), name=f"scan_output_port_{self.port_key}")
        task.add_done_callback(self._on_scan_done)
        self._scans.task = task

    async def _drain_scan_requests(self) -> None:
        """Scan once per request, a request arriving during a scan adds one more scan

        The task slot and the queued flag are changed without awaiting in between,
        so a request is never lost when the last scan ends.
        """
        try:
            while True:
                await self.reconcile(ScanMode.NORMAL)
                if not self._scans.queued:
                    break
                self._scans.queued = False
        finally:
            self._scans.task = None

    def settle(self) -> None:
        """(Re-)arm the quiet timer; an event during the quiet period restarts it"""
        self.cancel_settle_timer()
        self._settle_handle = asyncio.get_running_loop().call_later(
            self._deps.quiet_period.total_seconds(), self._on_quiet_period_elapsed
        )

    def cancel_settle_timer(self) -> None:
        if self._settle_handle is not None:
            self._settle_handle.cancel()
            self._settle_handle = None

    async def capture_baseline(self) -> None:
        """Register the disk signature of a port that has none, never uploading

        Scans with the same bounded retrying mode as the final push, so a
        short burst of writes does not fail the baseline. Raises
        PortDirectoryMissingError instead of registering a missing directory
        as empty.
        """
        async with self._lock:
            if self.registered is not None:
                return
            self.registered = await self._scan(ScanMode.FULL)

    async def reconcile(self, mode: ScanMode) -> asyncio.Task[None] | None:
        """Apply the scan rules once, returning the upload task the decision left running

        Raises PortDirectoryMissingError and PortUnstableError in FULL mode; in
        NORMAL mode a missing directory is logged and an unstable scan re-arms
        the quiet timer, both without uploading.
        """
        async with self._lock:
            signature = await self._scan_or_skip(mode)
            if signature is None:
                return None
            return await self._apply_rules(signature, mode)

    async def _scan_or_skip(self, mode: ScanMode) -> str | None:
        """Scan the port; in NORMAL mode skip instead of raising, see reconcile"""
        try:
            return await self._scan(mode)
        except PortUnstableError:
            if mode is not ScanMode.NORMAL:
                raise
            _logger.info("Output port %s did not settle, re-arming its quiet timer", self.port_key)
            self.settle()
            return None
        except PortDirectoryMissingError:
            if mode is not ScanMode.NORMAL:
                raise
            _logger.exception("Output port %s directory is missing, uploading nothing", self.port_key)
            return None

    async def _apply_rules(self, signature: str, mode: ScanMode) -> asyncio.Task[None] | None:
        if self._dropped:
            # the port is dropped: its scans may finish, but no upload may start
            return None
        inflight = self._inflight
        if inflight is not None:
            if inflight.signature == signature:
                return inflight.task
            _logger.warning("Cancelling output port %s upload to re-upload newer content", self.port_key)
            # a cancelled upload can end with an error instead
            try:
                await cancel_wait_task(inflight.task)
            except Exception:  # pylint: disable=broad-exception-caught
                _logger.exception("Cancelled output port %s upload ended with an error", self.port_key)
            return self._upload(signature)

        if self.registered is None:
            if not self.repair_required and (mode is ScanMode.NORMAL or signature == _EMPTY_PORT_SIGNATURE):
                self.registered = signature
                await self._deps.persist()
                return None
        elif signature == self.registered and not self.repair_required:
            return None

        return self._upload(signature)

    async def abort(self) -> None:
        """Stop the quiet timer, the scheduled scans and the in-flight upload"""
        # a running scan checks this flag under the port lock before starting an upload
        self._dropped = True
        self.cancel_settle_timer()
        self._scans.queued = False
        scan_task = self._scans.task
        if scan_task is not None:
            scan_task.cancel()
            with log_catch(_logger, reraise=False):
                await cancel_wait_task(scan_task)
        inflight = self._inflight
        if inflight is not None:
            with log_catch(_logger, reraise=False):
                await cancel_wait_task(inflight.task)

    async def _scan(self, mode: ScanMode) -> str:
        if mode is ScanMode.NORMAL:
            return await self._scan_once(mode)
        signature: str = ""
        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(_UNSTABLE_SCAN_ATTEMPTS),
            retry=retry_if_exception_type(PortUnstableError),
            wait=wait_fixed(_UNSTABLE_SCAN_RETRY_INTERVAL_S),
            before_sleep=before_sleep_log(_logger, logging.WARNING),
            reraise=True,
        ):
            with attempt:
                signature = await self._scan_once(mode)
        return signature

    async def _scan_once(self, mode: ScanMode) -> str:
        signature = await scan_port_directory(self._deps.directory, self._cache, mode=mode)
        digest = signature.digest
        if not signature.is_stable or digest is None:
            raise PortUnstableError(port_key=self.port_key)
        return digest

    def _upload(self, signature: str) -> asyncio.Task[None]:
        task = asyncio.create_task(self._run_upload(signature), name=f"upload_output_port_{self.port_key}")
        task.add_done_callback(self._on_upload_done)
        self._inflight = _InFlight(signature=signature, task=task)
        return task

    async def _run_upload(self, signature: str) -> None:
        try:
            # the mark save is strict: a transfer must not start without it
            self.repair_required = True
            await self._deps.persist_checked()
            async with self._deps.upload_slots:
                await self._deps.uploader(self.port_key)
        except Exception, asyncio.CancelledError:  # pylint: disable=broad-exception-caught
            self._release_inflight()
            raise
        # a cancellation must not land between the upload and its registration
        self.registered = signature
        self.repair_required = False
        await self._deps.persist()
        self._release_inflight()

    def _release_inflight(self) -> None:
        # a replacement upload may already own the slot: clear only the entry of this task
        if self._inflight is not None and self._inflight.task is asyncio.current_task():
            self._inflight = None

    def _on_upload_done(self, task: asyncio.Task[None], /) -> None:
        if task.cancelled():
            return
        if (error := task.exception()) is not None:
            _logger.error("Failed uploading output port %s", self.port_key, exc_info=error)

    def _on_quiet_period_elapsed(self) -> None:
        self._settle_handle = None
        self._deps.request_scan(self.port_key)

    def _on_scan_done(self, task: asyncio.Task[None], /) -> None:
        if task.cancelled():
            return
        if (error := task.exception()) is not None:
            _logger.error("Output port %s scan failed", self.port_key, exc_info=error)
