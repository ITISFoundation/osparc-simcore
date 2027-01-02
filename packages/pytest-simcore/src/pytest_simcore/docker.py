# pylint:disable=protected-access
# pylint:disable=redefined-outer-name
# pylint:disable=too-many-arguments
# pylint:disable=unused-argument
# pylint:disable=unused-variable

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import aiodocker
import pytest


@pytest.fixture
async def async_docker_client() -> AsyncIterator[aiodocker.Docker]:
    async with aiodocker.Docker() as docker_client:
        yield docker_client


@pytest.fixture
def create_paused_docker_container(
    async_docker_client: aiodocker.Docker,
) -> Callable[[str], AbstractAsyncContextManager[None]]:
    @asynccontextmanager
    async def _pause_container(container_name: str) -> AsyncGenerator[None]:
        containers = await async_docker_client.containers.list(filters={"name": [f"{container_name}."]})
        assert containers, f"Failed to pause container {container_name=}, because it was not found"

        await asyncio.gather(*(container.pause() for container in containers))
        container_attrs = await asyncio.gather(*(container.show() for container in containers))
        for container_status in container_attrs:
            assert container_status["State"]["Status"] == "paused"

        yield

        await asyncio.gather(*(container.unpause() for container in containers))
        container_attrs = await asyncio.gather(*(container.show() for container in containers))
        for container_status in container_attrs:
            assert container_status["State"]["Status"] == "running"

    return _pause_container
