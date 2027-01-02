from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import pytest
from pytest_simcore.helpers.simcore_cluster_orchestrator import SimcoreClusterOrchestrator

pytest_plugins = ["pytest_simcore.containers"]


@pytest.fixture(name="events")
def _events() -> list[str]:
    return []


@pytest.fixture
def simcore_cluster_orchestrator(request: pytest.FixtureRequest) -> SimcoreClusterOrchestrator:
    orchestrator: SimcoreClusterOrchestrator = request.param
    return orchestrator


@pytest.fixture
def create_paused_docker_container(events: list[str]) -> Callable[[str], AbstractAsyncContextManager[None]]:
    events.append("docker fixture")

    @asynccontextmanager
    async def _pause(name: str) -> AsyncGenerator[None]:
        events.append(f"docker pause {name}")
        yield
        events.append(f"docker resume {name}")

    return _pause


@pytest.fixture
def create_paused_k8s_container(events: list[str]) -> Callable[[str], AbstractAsyncContextManager[None]]:
    events.append("k8s fixture")

    @asynccontextmanager
    async def _pause(name: str) -> AsyncGenerator[None]:
        events.append(f"k8s pause {name}")
        yield
        events.append(f"k8s resume {name}")

    return _pause


@pytest.mark.parametrize(
    "simcore_cluster_orchestrator,backend",
    [(SimcoreClusterOrchestrator.DOCKER_SWARM, "docker"), (SimcoreClusterOrchestrator.K8S, "k8s")],
    indirect=["simcore_cluster_orchestrator"],
    ids=["docker-swarm", "kubernetes"],
)
async def test_paused_container_uses_only_selected_backend(
    paused_container: Callable[[str], AbstractAsyncContextManager[None]],
    events: list[str],
    backend: str,
):
    async with paused_container("rabbit"):
        assert events == [f"{backend} fixture", f"{backend} pause rabbit"]

    assert events == [f"{backend} fixture", f"{backend} pause rabbit", f"{backend} resume rabbit"]
