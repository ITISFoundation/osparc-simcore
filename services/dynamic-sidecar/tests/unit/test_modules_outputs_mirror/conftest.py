# pylint: disable=redefined-outer-name

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from pathlib import Path
from typing import Any, Final

import pytest
from _mirror_fakes import GatedUploader, HeldPortScan, MemoryStore
from simcore_service_dynamic_sidecar.core.settings import OutputsMirrorSettings
from simcore_service_dynamic_sidecar.modules.outputs import _port_mirror
from simcore_service_dynamic_sidecar.modules.outputs._outputs_mirror import OutputsMirror

_TEST_TIMEOUT_S: Final[float] = 10.0
_TEST_POLL_INTERVAL_S: Final[float] = 0.005
_SHORT_QUIET_PERIOD_S: Final[float] = 0.02
_LONG_PERIODIC_INTERVAL_S: Final[float] = 3600.0


@pytest.fixture
def gated_uploader() -> GatedUploader:
    return GatedUploader()


@pytest.fixture
def state_store() -> MemoryStore:
    return MemoryStore()


@pytest.fixture
def outputs_path(tmp_path: Path) -> Path:
    path = tmp_path / "outputs"
    path.mkdir()
    return path


@pytest.fixture
def create_port(outputs_path: Path) -> Callable[..., Path]:
    def _create(port_key: str, *, with_file: bool = False) -> Path:
        port_directory = outputs_path / port_key
        port_directory.mkdir()
        if with_file:
            (port_directory / "data.bin").write_bytes(b"content")
        return port_directory

    return _create


@pytest.fixture
async def create_mirror(
    outputs_path: Path,
    gated_uploader: GatedUploader,
    state_store: MemoryStore,
):
    created: list[OutputsMirror] = []

    def _create(
        *,
        quiet_period_s: float = _SHORT_QUIET_PERIOD_S,
        periodic_interval_s: float = _LONG_PERIODIC_INTERVAL_S,
        max_concurrent_uploads: int = 2,
    ) -> OutputsMirror:
        mirror = OutputsMirror(
            outputs_path,
            gated_uploader,
            state_store,
            OutputsMirrorSettings(
                DY_SIDECAR_OUTPUTS_MIRROR_QUIET_PERIOD=timedelta(seconds=quiet_period_s),
                DY_SIDECAR_OUTPUTS_MIRROR_PERIODIC_CHECK_INTERVAL=timedelta(seconds=periodic_interval_s),
                DY_SIDECAR_OUTPUTS_MIRROR_MAX_CONCURRENT_UPLOADS=(max_concurrent_uploads),
            ),
        )
        created.append(mirror)
        return mirror

    yield _create

    for mirror in created:
        await mirror.shutdown()


@pytest.fixture
def create_enabled_mirror(
    create_mirror: Callable[..., OutputsMirror],
    create_port: Callable[..., Path],
):
    async def _create(
        *port_keys: str,
        with_file: bool = True,
        **mirror_kwargs: Any,
    ) -> OutputsMirror:
        for port_key in port_keys:
            create_port(port_key, with_file=with_file)
        mirror = create_mirror(**mirror_kwargs)
        await mirror.start()
        await mirror.configure_ports(list(port_keys), [])
        await mirror.enable()
        # drain enable's immediate reconcile so tests start from a settled mirror
        await mirror.push()
        return mirror

    return _create


@pytest.fixture
def held_port_scan(monkeypatch: pytest.MonkeyPatch) -> HeldPortScan:
    held_scan = HeldPortScan()
    monkeypatch.setattr(_port_mirror, "scan_port_directory", held_scan)
    return held_scan


@pytest.fixture
def create_eventually() -> Callable[[Callable[[], bool]], Awaitable[None]]:
    async def _eventually(predicate: Callable[[], bool]) -> None:
        async with asyncio.timeout(_TEST_TIMEOUT_S):
            while not predicate():  # noqa: ASYNC110
                await asyncio.sleep(_TEST_POLL_INTERVAL_S)

    return _eventually
