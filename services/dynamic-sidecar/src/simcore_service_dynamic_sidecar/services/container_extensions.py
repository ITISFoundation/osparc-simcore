import asyncio
import logging
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Final

from aiodocker.networks import DockerNetwork
from fastapi import FastAPI, status
from fastapi_lifespan_manager import LifespanManager
from models_library.services import ServiceOutput
from servicelib.container_utils import run_command_in_container
from simcore_sdk.node_ports_v2.port_utils import is_file_type

from ..core.docker_utils import docker_client
from ..core.errors import BaseDynamicSidecarError
from ..core.utils import get_self_container_name
from ..modules.inputs import disable_inputs_pulling, enable_inputs_pulling
from ..modules.mounted_fs import MountedVolumes
from ..modules.outputs import get_outputs_mirror
from ..modules.outputs._mirror_models import PortUnstableError
from ..modules.outputs._signature import PortDirectoryMissingError

_logger = logging.getLogger(__name__)

_TIMEOUT_PERMISSION_CHANGES: Final[timedelta] = timedelta(minutes=5)


class OutputsMirrorEnableError(BaseDynamicSidecarError):
    """The outputs mirror could not start mirroring these ports"""

    code: str = "dynamic_sidecar.outputs_mirror.enable_failed"  # type: ignore[assignment]
    msg_template: str = "Failed enabling the output ports mirror for ports {port_keys}: {cause}"
    status_code: Final[int] = status.HTTP_500_INTERNAL_SERVER_ERROR
    port_keys: list[str]
    cause: str


def _failing_port_key(error: PortUnstableError | PortDirectoryMissingError) -> str:
    return error.port_key if isinstance(error, PortUnstableError) else Path(error.directory).name


async def toggle_ports_io(app: FastAPI, *, enable_outputs: bool, enable_inputs: bool) -> None:
    outputs_mirror = get_outputs_mirror(app)

    # inputs first: the outputs enable is the only step that can fail, so it runs last
    if enable_inputs:
        enable_inputs_pulling(app)
    else:
        disable_inputs_pulling(app)

    if enable_outputs:
        try:
            await outputs_mirror.enable()
        except (PortUnstableError, PortDirectoryMissingError) as error:
            raise OutputsMirrorEnableError(
                port_keys=[_failing_port_key(error)],
                cause=f"{error}",
            ) from error
    else:
        await outputs_mirror.disable()


async def create_output_dirs(app: FastAPI, *, outputs_labels: dict[str, ServiceOutput]) -> None:
    mounted_volumes: MountedVolumes = app.state.mounted_volumes
    outputs_mirror = get_outputs_mirror(app)

    outputs_path = mounted_volumes.disk_outputs_path
    file_type_port_keys = []
    non_file_port_keys = []
    for port_key, service_output in outputs_labels.items():
        _logger.debug("Parsing output labels, detected: %s", f"{port_key=}")
        if is_file_type(service_output.property_type):
            dir_to_create = outputs_path / port_key
            dir_to_create.mkdir(parents=True, exist_ok=True)
            file_type_port_keys.append(port_key)
        else:
            non_file_port_keys.append(port_key)

    _logger.debug("Setting: %s, %s", f"{file_type_port_keys=}", f"{non_file_port_keys=}")
    await outputs_mirror.configure_ports(file_type_port_keys, non_file_port_keys)


def _create_deny_write_access_command(inputs_path: Path) -> str:
    return f"chmod -R a-w '{inputs_path}'"


def _create_grant_write_access_command(inputs_path: Path) -> str:
    return f"chmod -R a+w '{inputs_path}'"


async def deny_write_access_to_inputs(app: FastAPI) -> None:
    mounted_volumes: MountedVolumes = app.state.mounted_volumes

    await run_command_in_container(
        get_self_container_name(),
        command=_create_deny_write_access_command(mounted_volumes.disk_inputs_path),
        timeout=_TIMEOUT_PERMISSION_CHANGES.total_seconds(),
    )


async def grant_write_access_to_inputs(app: FastAPI) -> None:
    mounted_volumes: MountedVolumes = app.state.mounted_volumes

    await run_command_in_container(
        get_self_container_name(),
        command=_create_grant_write_access_command(mounted_volumes.disk_inputs_path),
        timeout=_TIMEOUT_PERMISSION_CHANGES.total_seconds(),
    )


@dataclass
class _WritableInputsState:
    io_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    active_count: int = 0
    # whether the inputs folder is currently writable, guarded by io_lock
    is_writable: bool = False


async def _input_permissions_lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.writable_inputs_state = _WritableInputsState()
    # inputs are read-only by default, see writable_inputs for granting access
    await deny_write_access_to_inputs(app)
    yield


def configure_input_permissions(app_lifespan: LifespanManager[FastAPI]) -> None:
    app_lifespan.add(_input_permissions_lifespan)


@asynccontextmanager
async def writable_inputs(app: FastAPI) -> AsyncGenerator[None]:
    state: _WritableInputsState = app.state.writable_inputs_state

    state.active_count += 1
    try:
        async with state.io_lock:
            # NOTE: is_writable is checked instead of relying on active_count:
            # a previous entrant's grant may have failed or been cancelled,
            # in which case the inputs are still read-only and must be granted here
            if not state.is_writable:
                await grant_write_access_to_inputs(app)
                state.is_writable = True
        yield
    finally:
        state.active_count -= 1
        last = state.active_count == 0
        async with state.io_lock:
            if last and state.is_writable:
                try:
                    await deny_write_access_to_inputs(app)
                finally:
                    state.is_writable = False


async def attach_container_to_network(*, container_id: str, network_id: str, network_aliases: list[str]) -> None:
    async with docker_client() as docker:
        container_instance = await docker.containers.get(container_id)
        container_inspect = await container_instance.show()

        attached_network_ids: set[str] = {
            x["NetworkID"] for x in container_inspect["NetworkSettings"]["Networks"].values()
        }

        if network_id in attached_network_ids:
            _logger.debug(
                "Container %s already attached to network %s",
                container_id,
                network_id,
            )
            return

        # NOTE: A docker network is only visible on a docker node when it is
        # used by a container
        network = DockerNetwork(docker=docker, id_=network_id)
        await network.connect(
            {
                "Container": container_id,
                "EndpointConfig": {"Aliases": network_aliases},
            }
        )


async def detach_container_from_network(*, container_id: str, network_id: str) -> None:
    async with docker_client() as docker:
        container_instance = await docker.containers.get(container_id)
        container_inspect = await container_instance.show()

        attached_network_ids: set[str] = set(container_inspect["NetworkSettings"]["Networks"].keys())

        if network_id not in attached_network_ids:
            _logger.debug(
                "Container %s already detached from network %s",
                container_id,
                network_id,
            )
            return

        # NOTE: A docker network is only visible on a docker node when it is
        # used by a container
        network = DockerNetwork(docker=docker, id_=network_id)
        await network.disconnect({"Container": container_id, "Force": True})
