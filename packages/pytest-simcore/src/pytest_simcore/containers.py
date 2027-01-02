from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

import pytest

from .helpers.simcore_cluster_orchestrator import SimcoreClusterOrchestrator


@pytest.fixture
def paused_container(
    request: pytest.FixtureRequest,
    simcore_cluster_orchestrator: SimcoreClusterOrchestrator,
) -> Callable[[str], AbstractAsyncContextManager[None]]:
    """Pause a named container using the selected orchestrator."""
    fixture_name = (
        "create_paused_k8s_container"
        if simcore_cluster_orchestrator == SimcoreClusterOrchestrator.K8S
        else "create_paused_docker_container"
    )
    container_factory: Callable[[str], AbstractAsyncContextManager[None]] = request.getfixturevalue(fixture_name)
    return container_factory
