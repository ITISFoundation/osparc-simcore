"""Freezes a pod container for the duration of a test, the k8s counterpart of `paused_container`.

Neither kind nor the CRI exposes pausing a container, so this reaches into the kind node (itself
a docker container, so reachable through the host's docker socket) and freezes the pod
container's cgroup with containerd's own CLI. That is the same primitive `docker pause` uses:
the process keeps its open sockets but stops running, so a client sees an unresponsive peer
rather than a refused connection, and nothing restarts or loses state on resume.
"""

import logging
import shlex
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Annotated, Final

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

_CRI_ENDPOINT: Final[Annotated[str, doc("passed explicitly, the node image ships no crictl config")]] = (
    "unix:///run/containerd/containerd.sock"
)
_CONTAINERD_ADDRESS: Final[str] = "/run/containerd/containerd.sock"
_CONTAINERD_NAMESPACE: Final[Annotated[str, doc("where the CRI plugin registers the pod containers")]] = "k8s.io"

_CLUSTER_LABEL: Final[Annotated[str, doc("docker label kind sets on every node container")]] = "io.x-k8s.kind.cluster"
_CONTAINER_NAME_LABEL: Final[str] = "io.kubernetes.container.name"

_STOPPED_PROCESS_STATE: Final[Annotated[str, doc("the /proc/<pid>/status State of a frozen process")]] = "T (stopped)"

_FREEZE_TIMEOUT_S: Final[
    Annotated[float, doc("freezing is near-instant, this only absorbs the docker exec latency")]
] = 10.0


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
    """CRI id of the single running container named `container_name` in the node

    Not unique across namespaces, in which case this raises rather than freeze an arbitrary one.
    """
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


async def _get_process_state(node: DockerContainer, pid: int) -> str:
    status = await _run_in_node(node, f"cat /proc/{pid}/status")
    state_lines = [line for line in status.splitlines() if line.startswith("State:")]
    if len(state_lines) != 1:
        msg = f"expected one State line in /proc/{pid}/status, found {state_lines}"
        raise RuntimeError(msg)
    return state_lines[0].removeprefix("State:").strip()


async def _wait_for_process_state(node: DockerContainer, pid: int, *, frozen: bool) -> None:
    """Retries until the process reaches the requested state, then raises if it never did"""
    async for attempt in AsyncRetrying(
        wait=wait_fixed(0.1),
        stop=stop_after_delay(_FREEZE_TIMEOUT_S),
        retry=retry_if_exception_type(AssertionError),
        reraise=True,
    ):
        with attempt:
            state = await _get_process_state(node, pid)
            assert (state == _STOPPED_PROCESS_STATE) is frozen, f"process {pid} state is '{state}'"


async def _set_frozen(node: DockerContainer, container_id: str, *, frozen: bool) -> None:
    action = "pause" if frozen else "resume"
    _logger.info("%s container %s in kind node %s", "Pausing" if frozen else "Resuming", container_id, node.id)
    await _run_in_node(
        node,
        f"ctr -a {_CONTAINERD_ADDRESS} -n {_CONTAINERD_NAMESPACE} tasks {action} {shlex.quote(container_id)}",
    )
    pid = await _get_container_pid(node, container_id)
    await _wait_for_process_state(node, pid, frozen=frozen)


@asynccontextmanager
async def paused_k8s_container(cluster_name: str, container_name: str) -> AsyncGenerator[None]:
    """Freezes the pod container named `container_name` of the kind cluster until the block exits

    Raises RuntimeError if the container cannot be found, frozen or thawed, so a test never runs
    against a broker it believes to be paused.
    """
    async with aiodocker.Docker() as docker_client:
        node = await _find_kind_node(docker_client, cluster_name)
        container_id = await _resolve_container_id(node, container_name)

        await _set_frozen(node, container_id, frozen=True)
        try:
            yield
        finally:
            await _set_frozen(node, container_id, frozen=False)
