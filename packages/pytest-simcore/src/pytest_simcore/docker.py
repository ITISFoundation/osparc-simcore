# pylint:disable=protected-access
# pylint:disable=redefined-outer-name
# pylint:disable=too-many-arguments
# pylint:disable=unused-argument
# pylint:disable=unused-variable

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager

import aiodocker
import pytest

from .helpers.k8s_paused_container import paused_k8s_container
from .helpers.simcore_cluster_orchestrator import SimcoreClusterOrchestrator
from .helpers.typing_env import FrozenEnvVarsDict


@pytest.fixture
async def async_docker_client() -> AsyncIterator[aiodocker.Docker]:
    async with aiodocker.Docker() as docker_client:
        yield docker_client


@contextlib.asynccontextmanager
async def _pause_docker_container(async_docker_client: aiodocker.Docker, container_name: str) -> AsyncIterator[None]:
    containers = await async_docker_client.containers.list(filters={"name": [f"{container_name}."]})
    assert containers, f"Failed to pause container {container_name=}, because it was not found"

    await asyncio.gather(*(c.pause() for c in containers))
    # refresh
    container_attrs = await asyncio.gather(*(c.show() for c in containers))
    for container_status in container_attrs:
        assert container_status["State"]["Status"] == "paused"

    yield

    await asyncio.gather(*(c.unpause() for c in containers))
    # refresh
    container_attrs = await asyncio.gather(*(c.show() for c in containers))
    for container_status in container_attrs:
        assert container_status["State"]["Status"] == "running"
    # NOTE: container takes some time to start


@pytest.fixture
async def paused_container(
    request: pytest.FixtureRequest,
    simcore_cluster_orchestrator: SimcoreClusterOrchestrator,
) -> Callable[[str], AbstractAsyncContextManager[None]]:
    """Pauses the container of `container_name` for the duration of the returned context manager

    The k8s flavor freezes the pod's container inside the kind node, which is the same cgroup
    freeze `docker pause` performs, so a test sees an unresponsive peer either way.
    """

    @contextlib.asynccontextmanager
    async def _docker_swarm(container_name: str) -> AsyncIterator[None]:
        async with aiodocker.Docker() as docker_client, _pause_docker_container(docker_client, container_name):
            yield None

    @contextlib.asynccontextmanager
    async def _k8s(container_name: str) -> AsyncIterator[None]:
        k8s_cluster_env: FrozenEnvVarsDict = request.getfixturevalue("k8s_cluster_env")
        async with paused_k8s_container(k8s_cluster_env["K8S_CLUSTER_NAME"], container_name):
            yield None

    if simcore_cluster_orchestrator == SimcoreClusterOrchestrator.K8S:
        return _k8s

    return _docker_swarm
