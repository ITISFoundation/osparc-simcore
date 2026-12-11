"""Freezes a pod container for the duration of a test, the k8s counterpart of `paused_container`.

Neither kind nor the CRI exposes pausing a container, so this reaches into the kind node (itself
a docker container, so reachable through the host's docker socket) and freezes the pod
container's cgroup with containerd's own CLI. That is the same primitive `docker pause` uses:
the process keeps its open sockets but stops running, so a client sees an unresponsive peer
rather than a refused connection, and nothing restarts or loses state on resume.
"""

import asyncio
import datetime
import logging
import subprocess
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Final, Literal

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

_FROZEN_CGROUP_EVENT: Final[Annotated[str, doc("cgroup v2 reports a completed freeze in cgroup.events")]] = "frozen 1"

_DEFAULT_FREEZE_TIMEOUT: Final[
    Annotated[datetime.timedelta, doc("freezing is near-instant, this only absorbs the docker exec latency")]
] = datetime.timedelta(seconds=10)


def _run_on_host(cmd: list[str]) -> str:
    try:
        completed: subprocess.CompletedProcess[str] = subprocess.run(  # noqa: S603
            cmd, check=True, capture_output=True, text=True
        )
    except subprocess.CalledProcessError as err:
        msg = f"'{' '.join(cmd)}' failed with {err.returncode}: {err.stderr.strip()}"
        raise RuntimeError(msg) from err
    return completed.stdout.strip()


def _run_in_node(node: str, script: str) -> str:
    return _run_on_host(["docker", "exec", node, "sh", "-c", script])


def _find_kind_node(cluster_name: str) -> str:
    nodes = _run_on_host(
        [
            "docker",
            "ps",
            "--filter",
            f"label={_CLUSTER_LABEL}={cluster_name}",
            "--format",
            "{{.Names}}",
        ]
    ).splitlines()
    if len(nodes) != 1:
        msg = f"expected exactly one running node in kind cluster '{cluster_name}', found {nodes}"
        raise RuntimeError(msg)
    return nodes[0]


def _resolve_container_id(node: str, container_name: str) -> str:
    """CRI id of the single running container named `container_name` in the node

    Not unique across namespaces, in which case this raises rather than freeze an arbitrary one.
    """
    jq_filter = f'select(.labels["{_CONTAINER_NAME_LABEL}"] == "{container_name}") | .id'
    container_ids = _run_in_node(
        node, f"crictl -r {_CRI_ENDPOINT} ps --state running -o json | jq -r '.containers[] | {jq_filter}'"
    ).splitlines()
    if len(container_ids) != 1:
        msg = f"expected exactly one running container named '{container_name}' in node '{node}', found {container_ids}"
        raise RuntimeError(msg)
    return container_ids[0]


def _get_container_pid(node: str, container_id: str) -> int:
    pid = _run_in_node(
        node,
        f"crictl -r {_CRI_ENDPOINT} inspect -o go-template --template '{{{{.info.pid}}}}' {container_id}",
    )
    return int(pid)


def _get_cgroup_freeze_state(node: str, pid: int) -> str:
    """The `frozen` line of the cgroup.events of the cgroup holding `pid`

    A frozen process keeps reporting `S (sleeping)` in /proc/<pid>/status, only its cgroup tells.
    """
    events = _run_in_node(node, f'cat "/sys/fs/cgroup$(sed -n "s/^0:://p" /proc/{pid}/cgroup)/cgroup.events"')
    frozen_lines = [line for line in events.splitlines() if line.startswith("frozen ")]
    if len(frozen_lines) != 1:
        msg = f"expected one 'frozen' line in the cgroup.events of process {pid}, found {frozen_lines}"
        raise RuntimeError(msg)
    return frozen_lines[0]


async def _wait_for_freeze_state(node: str, pid: int, *, frozen: bool, max_wait: datetime.timedelta) -> None:
    """Retries until the cgroup of the process reaches the requested state, then raises if it never did"""
    async for attempt in AsyncRetrying(
        wait=wait_fixed(0.1),
        stop=stop_after_delay(max_wait),
        retry=retry_if_exception_type(AssertionError),
        reraise=True,
    ):
        with attempt:
            state = await asyncio.to_thread(_get_cgroup_freeze_state, node, pid)
            assert (state == _FROZEN_CGROUP_EVENT) is frozen, f"process {pid} cgroup state is '{state}'"


async def _run_ctr_task_action(node: str, container_id: str, action: Literal["pause", "resume"]) -> None:
    _logger.info("%s container %s in kind node %s", action, container_id, node)
    await asyncio.to_thread(
        _run_in_node,
        node,
        f"ctr -a {_CONTAINERD_ADDRESS} -n {_CONTAINERD_NAMESPACE} tasks {action} {container_id}",
    )


@asynccontextmanager
async def paused_k8s_container(
    cluster_name: str,
    container_name: str,
    *,
    freeze_timeout: Annotated[
        datetime.timedelta, doc("how long the freeze or thaw may take to show in the container's cgroup")
    ] = _DEFAULT_FREEZE_TIMEOUT,
) -> AsyncIterator[None]:
    """Freezes the pod container named `container_name` of the kind cluster until the block exits

    Raises RuntimeError if the container cannot be found or `ctr` fails, and AssertionError if the
    cgroup does not reach the frozen or thawed state, so a test never runs against a broker it
    believes to be paused. Once `ctr` accepts the pause, the container is thawed
    on exit, also when the freeze fails verification or the block raises.
    """
    node = await asyncio.to_thread(_find_kind_node, cluster_name)
    container_id = await asyncio.to_thread(_resolve_container_id, node, container_name)
    pid = await asyncio.to_thread(_get_container_pid, node, container_id)

    await _run_ctr_task_action(node, container_id, "pause")
    try:
        await _wait_for_freeze_state(node, pid, frozen=True, max_wait=freeze_timeout)
        yield
    finally:
        await _run_ctr_task_action(node, container_id, "resume")
        await _wait_for_freeze_state(node, pid, frozen=False, max_wait=freeze_timeout)
