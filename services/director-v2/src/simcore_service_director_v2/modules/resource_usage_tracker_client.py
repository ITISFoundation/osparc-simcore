"""Interface to communicate with the resource usage tracker"""

import contextlib
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import cast

import httpx2
from fastapi import FastAPI
from fastapi_lifespan_manager import LifespanManager
from models_library.api_schemas_resource_usage_tracker.pricing_plans import RutPricingUnitGet
from models_library.products import ProductName
from models_library.resource_tracker import PricingPlanId, PricingUnitId
from servicelib.fastapi.tracing import get_tracing_config
from servicelib.tracing import setup_httpx_client_tracing

from ..core.settings import AppSettings

_logger = logging.getLogger(__name__)


@dataclass
class ResourceUsageTrackerClient:
    client: httpx2.AsyncClient
    exit_stack: contextlib.AsyncExitStack

    @classmethod
    def create(cls, app: FastAPI, settings: AppSettings) -> ResourceUsageTrackerClient:
        client = httpx2.AsyncClient(
            base_url=settings.DIRECTOR_V2_RESOURCE_USAGE_TRACKER.api_base_url,
        )
        if settings.DIRECTOR_V2_TRACING:
            setup_httpx_client_tracing(
                client=client,
                tracing_config=get_tracing_config(app),
            )
        exit_stack = contextlib.AsyncExitStack()

        return cls(client=client, exit_stack=exit_stack)

    async def start(self):
        await self.exit_stack.enter_async_context(self.client)

    async def close(self):
        await self.exit_stack.aclose()

    #
    # service diagnostics
    #
    async def ping(self) -> bool:
        """Check whether server is reachable"""
        try:
            await self.client.get("/")
            return True
        except httpx2.RequestError:
            return False

    async def is_healhy(self) -> bool:
        """Service is reachable and ready"""
        try:
            response = await self.client.get("/")
            response.raise_for_status()
            return True
        except httpx2.HTTPError:
            return False

    #
    # pricing plans methods
    #

    async def get_pricing_unit(
        self,
        product_name: ProductName,
        pricing_plan_id: PricingPlanId,
        pricing_unit_id: PricingUnitId,
    ) -> RutPricingUnitGet:
        response = await self.client.get(
            f"/pricing-plans/{pricing_plan_id}/pricing-units/{pricing_unit_id}",
            params={
                "product_name": product_name,
            },
        )
        response.raise_for_status()
        return RutPricingUnitGet.model_validate(response.json())

    #
    # app
    #

    @classmethod
    def get_from_state(cls, app: FastAPI) -> ResourceUsageTrackerClient:
        return cast("ResourceUsageTrackerClient", app.state.resource_usage_api)


async def _resource_usage_tracker_client_lifespan(app: FastAPI) -> AsyncIterator[None]:
    app_settings: AppSettings = app.state.settings
    app.state.resource_usage_api = api = ResourceUsageTrackerClient.create(app, app_settings)
    await api.start()
    try:
        yield
    finally:
        await api.close()


def configure_resource_usage_tracker_client(app_lifespan: LifespanManager) -> None:
    app_lifespan.add(_resource_usage_tracker_client_lifespan)
