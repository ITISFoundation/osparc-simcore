"""Freeze a Kubernetes pod container inside its kind node for a test."""

import datetime
import logging
import shlex
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Annotated, Final, Literal

import aiodocker
from aiodocker.containers import DockerContainer
from aiodocker.execs import Exec
from aiodocker.stream import Stream
from annotated_types import doc
from tenacity.asyncio import AsyncRetrying
from tenacity.retry import retry_if_exception_type
from tenacity.stop import stop_after_delay
from tenacity.wait import wait_fixed

_logger: Final[logging.Logger] = logging.getLogger(__name__)
_CRI_ENDPOINT: Final[str] = "unix:///run/containerd/containerd.sock"
_CONTAINERD_ADDRESS: Final[str] = "/run/containerd/containerd.sock"
_CONTAINERD_NAMESPACE: Final[str] = "k8s.io"
_CLUSTER_LABEL: Final[str] = "io.x-k8s.kind.cluster"
_CONTAINER_NAME_LABEL: Final[str] = "io.kubernetes.container.name"
_FROZEN_CGROUP_EVENT: Final[str] = "frozen 1"
_DEFAULT_FREEZE_TIMEOUT: Final[datetime.timedelta] = datetime.timedelta(seconds=10)


async def _run_in_node(node: DockerContainer, script: str) -> str:
    exec_instance: Exec = await node.exec(cmd=["sh", "-c", script], stdout=True, stderr=True, tty=False)
    stream: Stream = exec_instance.start(detach=False)
    output: list[str] = []
    async with stream:
        while message := await stream.read_out():
            output.append(message.data.decode())
    result = await exec_instance.inspect()
    command_output = "".join(output).strip()
    exit_code: int | None = result.get("ExitCode")
    if exit_code != 0:
        msg = f"command in kind node {node.id} exited with {exit_code}: {command_output}"
        raise RuntimeError(msg)
    return command_output


async def _find_kind_node(docker_client: aiodocker.Docker, cluster_name: str) -> DockerContainer:
    nodes = await docker_client.containers.list(filters={"label": [f"{_CLUSTER_LABEL}={cluster_name}"]})
    if len(nodes) != 1:
        msg = f"expected exactly one running node in kind cluster '{cluster_name}', found {[node.id for node in nodes]}"
        raise RuntimeError(msg)
    return nodes[0]


async def _resolve_container_id(node: DockerContainer, container_name: str) -> str:
    jq_filter = f'select(.labels["{_CONTAINER_NAME_LABEL}"] == $container_name) | .id'
    container_id_output = await _run_in_node(
        node,
        "crictl -r "
        f"{_CRI_ENDPOINT} ps --state running -o json | jq -r --arg container_name {shlex.quote(container_name)} "
        f"'.containers[] | {jq_filter}'",
    )
    container_ids = container_id_output.splitlines()
    if len(container_ids) != 1:
        msg = (
            f"expected exactly one running container named '{container_name}' in node '{node.id}', "
            f"found {container_ids}"
        )
        raise RuntimeError(msg)
    return container_ids[0]


async def _get_container_pid(node: DockerContainer, container_id: str) -> int:
    pid = await _run_in_node(
        node,
        f"crictl -r {_CRI_ENDPOINT} inspect -o go-template --template '{{{{.info.pid}}}}' {shlex.quote(container_id)}",
    )
    return int(pid)


async def _get_cgroup_freeze_state(node: DockerContainer, pid: int) -> str:
    """A frozen process can still report sleeping; cgroup.events reports its freeze state."""
    events = await _run_in_node(node, f'cat "/sys/fs/cgroup$(sed -n "s/^0:://p" /proc/{pid}/cgroup)/cgroup.events"')
    frozen_lines = [line for line in events.splitlines() if line.startswith("frozen ")]
    if len(frozen_lines) != 1:
        msg = f"expected one 'frozen' line in the cgroup.events of process {pid}, found {frozen_lines}"
        raise RuntimeError(msg)
    return frozen_lines[0]


async def _wait_for_freeze_state(
    node: DockerContainer, pid: int, *, frozen: bool, max_wait: datetime.timedelta
) -> None:
    async for attempt in AsyncRetrying(
        wait=wait_fixed(0.1),
        stop=stop_after_delay(max_wait),
        retry=retry_if_exception_type(AssertionError),
        reraise=True,
    ):
        with attempt:
            state = await _get_cgroup_freeze_state(node, pid)
            assert (state == _FROZEN_CGROUP_EVENT) is frozen, f"process {pid} cgroup state is '{state}'"


async def _run_ctr_task_action(node: DockerContainer, container_id: str, action: Literal["pause", "resume"]) -> None:
    _logger.info("%s container %s in kind node %s", action, container_id, node.id)
    await _run_in_node(
        node,
        f"ctr -a {_CONTAINERD_ADDRESS} -n {_CONTAINERD_NAMESPACE} tasks {action} {shlex.quote(container_id)}",
    )


@asynccontextmanager
async def paused_k8s_container(
    cluster_name: str,
    container_name: str,
    *,
    freeze_timeout: Annotated[
        datetime.timedelta, doc("how long the freeze or thaw may take to show in the container's cgroup")
    ] = _DEFAULT_FREEZE_TIMEOUT,
) -> AsyncGenerator[None]:
    """Freeze a named container and thaw it after the block or a failed freeze check."""
    async with aiodocker.Docker() as docker_client:
        node = await _find_kind_node(docker_client, cluster_name)
        container_id = await _resolve_container_id(node, container_name)
        pid = await _get_container_pid(node, container_id)
        await _run_ctr_task_action(node, container_id, "pause")
        try:
            await _wait_for_freeze_state(node, pid, frozen=True, max_wait=freeze_timeout)
            yield
        finally:
            await _run_ctr_task_action(node, container_id, "resume")
            await _wait_for_freeze_state(node, pid, frozen=False, max_wait=freeze_timeout)
