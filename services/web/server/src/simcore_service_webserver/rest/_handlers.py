"""Basic healthckeck and configuration handles to the rest API"""

import asyncio
import datetime as dt
import logging
import time
from dataclasses import dataclass
from typing import Annotated, Any, Final, NamedTuple

from aiohttp import web
from annotated_types import doc
from pydantic import BaseModel
from servicelib.aiohttp import status
from servicelib.aiohttp.rest_responses import create_http_error, exception_to_response

from .._meta import API_VTAG
from ..application_keys import (
    APP_PUBLIC_CONFIG_PER_PRODUCT_APPKEY,
    APP_SETTINGS_APPKEY,
)
from ..login.decorators import login_required
from ..products import products_service, products_web
from ..statuspage._client import (
    StatuspageClient,
    StatuspageClientBaseError,
    get_pending_maintenance,
    try_get_statuspage_client,
)
from ..utils_aiohttp import envelope_json_response
from .healthcheck import HEALTHCHECK_APPKEY, HealthCheckError

_logger = logging.getLogger(__name__)

routes = web.RouteTableDef()


@routes.get(f"/{API_VTAG}/health", name="healthcheck_liveness_probe")
async def healthcheck_liveness_probe(request: web.Request):
    """Liveness probe: "Check if the container is alive"

    This is checked by the containers orchestrator (docker swarm). When the service
    is unhealthy, it will restart it so it can recover a working state.

    SEE doc in healthcheck.py
    """
    healthcheck = request.app[HEALTHCHECK_APPKEY]

    try:
        # if slots append get too delayed, just timeout
        health_report = await healthcheck.run(request.app)
        return web.json_response(data={"data": health_report})
    except HealthCheckError as err:
        _logger.warning("%s", err)
        # Build the standard REST error envelope without raising to avoid noisy logs.
        return exception_to_response(
            create_http_error(
                err,
                error_message=f"{err}",
                http_error_cls=web.HTTPServiceUnavailable,
                status_reason="unhealthy",
            )
        )


@routes.get(f"/{API_VTAG}/", name="healthcheck_readiness_probe")
async def healthcheck_readiness_probe(request: web.Request):
    """Readiness probe: "Check if the container is ready to receive traffic"

    When the target service is unhealthy, no traffic should be sent to it. Service discovery
    services and load balancers (e.g. traefik) typically cut traffic from targets
    in one way or another.

    SEE doc in healthcheck.py
    """

    healthcheck = request.app[HEALTHCHECK_APPKEY]
    app_info = healthcheck.get_app_info(request.app)
    # NOTE: do NOT run healthcheck here, just return info fast.
    return envelope_json_response(app_info)


@routes.get(f"/{API_VTAG}/config", name="get_config")
async def get_config(request: web.Request):
    """
    This entrypoint aims to provide an extra configuration mechanism for
    the front-end app.

    Some of the server configuration can be forwarded to the front-end here

    Example use case: the front-end app is served to the client. Then the user wants to
    register but the server has been setup to require an invitation. This option is setup
    at runtime and the front-end can only get it upon request to /config
    """
    app_public_config: dict[str, Any] = request.app[APP_SETTINGS_APPKEY].public_dict()

    product_name = products_web.get_product_name(request=request)
    product_public_config = request.app.get(APP_PUBLIC_CONFIG_PER_PRODUCT_APPKEY, {}).get(product_name, {})

    return envelope_json_response(app_public_config | product_public_config)


def _no_content_response() -> web.Response:
    response = web.json_response(status=status.HTTP_204_NO_CONTENT)
    assert response.status == status.HTTP_204_NO_CONTENT  # nosec
    return response


class _ScheduledMaintenanceGet(BaseModel):
    start: dt.datetime | None = None
    end: dt.datetime | None = None
    reason: str | None = None


@dataclass(frozen=True)
class _CachedMaintenance:
    expires_at: float
    # JSON-encoded _ScheduledMaintenanceGet, or None when no maintenance is pending
    payload: str | None


class _Announcement(NamedTuple):
    # payload is None both when nothing is pending and when Statuspage could not be asked.
    # fetched tells the two apart so a failure is not cached as "no maintenance" for long
    payload: str | None
    fetched: bool


_MAINTENANCE_CACHE_TTL_S: Final[
    Annotated[float, doc("how long an announced maintenance stays served from cache before Statuspage is asked again")]
] = 60
_MAINTENANCE_FAILED_TTL_S: Final[
    Annotated[float, doc("shorter than the success TTL, so a failing Statuspage gets retried sooner")]
] = 5
_MAINTENANCE_CACHE_APPKEY: Final = web.AppKey("MAINTENANCE_CACHE_APPKEY", dict[str, _CachedMaintenance])
_MAINTENANCE_FETCH_LOCKS_APPKEY: Final = web.AppKey("MAINTENANCE_FETCH_LOCKS_APPKEY", dict[str, asyncio.Lock])


async def _get_announced_maintenance(client: StatuspageClient, page_id: str) -> _Announcement:
    try:
        maintenances = await client.get_scheduled_maintenances(page_id)
    except StatuspageClientBaseError:
        _logger.warning("Statuspage page '%s' unavailable; answering as if no maintenance were scheduled", page_id)
        return _Announcement(payload=None, fetched=False)

    if pending := get_pending_maintenance(maintenances, now=dt.datetime.now(dt.UTC)):
        return _Announcement(
            payload=_ScheduledMaintenanceGet(
                start=pending.scheduled_for,
                end=pending.scheduled_until,
                reason=pending.name,
            ).model_dump_json(),
            fetched=True,
        )
    return _Announcement(payload=None, fetched=True)


@routes.get(f"/{API_VTAG}/scheduled_maintenance", name="get_scheduled_maintenance")
@login_required
async def get_scheduled_maintenance(request: web.Request):
    """Maintenance announced on the product's Statuspage (single source of truth)"""

    statuspage_client = try_get_statuspage_client(request.app)
    product = products_service.get_product(request.app, product_name=products_web.get_product_name(request=request))
    if statuspage_client is None or product.statuspage_page_id is None:
        _logger.debug("Statuspage integration not configured for product '%s'", product.name)
        return _no_content_response()

    page_id = product.statuspage_page_id
    cache = request.app[_MAINTENANCE_CACHE_APPKEY]
    fetch_locks = request.app[_MAINTENANCE_FETCH_LOCKS_APPKEY]

    # one lock per page, so a slow Statuspage response cannot stall the other products
    async with fetch_locks.setdefault(page_id, asyncio.Lock()):
        entry = cache.get(page_id)
        if entry is None or entry.expires_at <= time.monotonic():
            announcement = await _get_announced_maintenance(statuspage_client, page_id)
            ttl = _MAINTENANCE_CACHE_TTL_S if announcement.fetched else _MAINTENANCE_FAILED_TTL_S
            entry = _CachedMaintenance(
                expires_at=time.monotonic() + ttl,
                payload=announcement.payload,
            )
            cache[page_id] = entry

    if entry.payload is None:
        return _no_content_response()
    return envelope_json_response(entry.payload)
