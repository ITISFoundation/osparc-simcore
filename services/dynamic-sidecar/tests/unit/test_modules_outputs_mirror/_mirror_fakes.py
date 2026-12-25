"""Fakes for the outputs mirror engine tests"""

import asyncio
import copy
from collections import defaultdict
from pathlib import Path

from simcore_service_dynamic_sidecar.modules.outputs._mirror_models import MirrorState
from simcore_service_dynamic_sidecar.modules.outputs._signature import (
    PortSignature,
    PortSignatureCache,
    ScanMode,
)
from simcore_service_dynamic_sidecar.modules.outputs._signature import (
    scan_port_directory as real_scan_port_directory,
)

_ScanKey = tuple[str, ScanMode]


class HeldPortScan:
    """scan_port_directory replacement that can hold chosen port scans at the scan entry"""

    def __init__(self) -> None:
        self.started: list[_ScanKey] = []
        self.finished: list[_ScanKey] = []
        self._pending_holds: dict[_ScanKey, int] = defaultdict(int)
        self._gates: dict[_ScanKey, list[asyncio.Event]] = defaultdict(list)

    async def __call__(
        self,
        port_directory: Path,
        cache: PortSignatureCache,
        *,
        mode: ScanMode = ScanMode.NORMAL,
    ) -> PortSignature:
        key: _ScanKey = (port_directory.name, mode)
        self.started.append(key)
        if self._pending_holds[key] > 0:
            self._pending_holds[key] -= 1
            gate = asyncio.Event()
            self._gates[key].append(gate)
            await gate.wait()
        signature = await real_scan_port_directory(port_directory, cache, mode=mode)
        self.finished.append(key)
        return signature

    def hold(self, port_key: str, mode: ScanMode) -> None:
        self._pending_holds[(port_key, mode)] += 1

    def release(self, port_key: str, mode: ScanMode) -> None:
        key: _ScanKey = (port_key, mode)
        if self._gates[key]:
            self._gates[key].pop(0).set()
        elif self._pending_holds[key] > 0:
            # the held scan never arrived, e.g. its request was dropped
            self._pending_holds[key] -= 1


class OnceUnstableScan:
    """scan_port_directory replacement reporting the first attempts of one port as unstable"""

    def __init__(self, port_key: str, unstable_attempts: int) -> None:
        self._port_key = port_key
        self._unstable_attempts = unstable_attempts
        self.attempts: int = 0

    async def __call__(
        self,
        port_directory: Path,
        cache: PortSignatureCache,
        *,
        mode: ScanMode = ScanMode.NORMAL,
    ) -> PortSignature:
        if port_directory.name == self._port_key and self.attempts < self._unstable_attempts:
            self.attempts += 1
            return PortSignature(digest=None, is_stable=False)
        return await real_scan_port_directory(port_directory, cache, mode=mode)


class GatedUploader:
    """Port uploader recording calls, gated by an event, failing on demand"""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.uploaded: list[str] = []
        self.max_concurrent: int = 0
        self.fail_port_keys: set[str] = set()
        self.cancel_error_port_keys: set[str] = set()
        self._hold: asyncio.Event = asyncio.Event()
        self._hold.set()
        self._running: int = 0

    async def __call__(self, port_key: str) -> None:
        self._running += 1
        self.max_concurrent = max(self.max_concurrent, self._running)
        try:
            self.started.append(port_key)
            await self._hold.wait()
            if port_key in self.fail_port_keys:
                msg = f"upload of {port_key} failed"
                raise RuntimeError(msg)
            self.uploaded.append(port_key)
        except asyncio.CancelledError:
            if port_key in self.cancel_error_port_keys:
                msg = f"upload of {port_key} turned its cancellation into an error"
                raise RuntimeError(msg) from None
            raise
        finally:
            self._running -= 1

    def block(self) -> None:
        self._hold.clear()

    def release(self) -> None:
        self._hold.set()

    def fail_for(self, *port_keys: str) -> None:
        self.fail_port_keys.update(port_keys)

    def stop_failing(self, *port_keys: str) -> None:
        self.fail_port_keys.difference_update(port_keys)

    def error_on_cancel(self, *port_keys: str) -> None:
        self.cancel_error_port_keys.update(port_keys)


class MemoryStore:
    """In-memory MirrorStateStore recording every saved state

    A save can be held inside the store, so that a save started earlier can
    finish later than a save started after it.
    """

    def __init__(self) -> None:
        self.state: MirrorState = MirrorState()
        self.saves: list[MirrorState] = []
        self.fail_saves: bool = False
        self._fail_after_ok_saves: int | None = None
        self.in_flight: int = 0
        self._holds_to_take: int = 0
        self._waiting_gates: list[asyncio.Event] = []

    async def load(self) -> MirrorState:
        return copy.deepcopy(self.state)

    async def save(self, state: MirrorState) -> None:
        if self.fail_saves:
            msg = "store save failed"
            raise RuntimeError(msg)
        if self._fail_after_ok_saves is not None:
            if self._fail_after_ok_saves == 0:
                msg = "store save failed"
                raise RuntimeError(msg)
            self._fail_after_ok_saves -= 1
        # the snapshot is taken on entry, the state only lands on completion
        snapshot = copy.deepcopy(state)
        self.in_flight += 1
        try:
            if self._holds_to_take:
                self._holds_to_take -= 1
                gate = asyncio.Event()
                self._waiting_gates.append(gate)
                await gate.wait()
            self.state = snapshot
            self.saves.append(copy.deepcopy(snapshot))
        finally:
            self.in_flight -= 1

    def hold_next_save(self) -> None:
        """Block the next save inside the store until release_saves is called"""
        self._holds_to_take += 1

    def fail_saves_after(self, successful_saves: int) -> None:
        """From now on, fail every save once this many further saves have succeeded"""
        self._fail_after_ok_saves = successful_saves

    def release_saves(self) -> None:
        for gate in self._waiting_gates:
            gate.set()
        self._waiting_gates.clear()
