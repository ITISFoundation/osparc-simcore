"""Interface to communicate with Atlassian Statuspage API (Manage API, read-only)

- Lists the scheduled maintenances of a Statuspage page
- SEE https://developer.statuspage.io/#operation/getPagesPageIdScheduledMaintenances
"""

import datetime as dt
import logging
from operator import itemgetter
from typing import Annotated, Final, Self
from urllib.parse import quote

import httpx2
from aiohttp import web
from models_library.utils.common_validators import as_utc
from pydantic import AfterValidator, AnyUrl, BaseModel, Field, SecretStr
from servicelib.aiohttp import status
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception_type,
    retry_if_result,
    stop_after_attempt,
    wait_exponential,
)

from .settings import get_plugin_settings

_logger = logging.getLogger(__name__)

_PENDING_STATUSES: Final[set[str]] = {"scheduled", "in_progress"}
_PER_PAGE: Final[int] = 100
_MAX_PAGES: Final[int] = 10


class StatuspageClientBaseError(Exception):
    """Base exception class for Statuspage client errors"""


class StatuspageMaintenance(BaseModel):
    """One scheduled maintenance of a page (summary object of the Manage API)"""

    id: str
    name: str = Field(description="Title shown on the status page")
    status: str = Field(description="'scheduled', 'in_progress' or 'completed'")
    scheduled_for: Annotated[dt.datetime | None, AfterValidator(as_utc)] = None
    scheduled_until: Annotated[dt.datetime | None, AfterValidator(as_utc)] = None


def _should_retry(response: httpx2.Response | None) -> bool:
    if response is None:
        return True
    return (
        response.status_code >= status.HTTP_500_INTERNAL_SERVER_ERROR
        or response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    )


class StatuspageClient:
    """REST client for Statuspage Manage API"""

    def __init__(
        self, api_token: SecretStr, base_url: AnyUrl, transport: httpx2.AsyncBaseTransport | None = None
    ) -> None:
        self._client = httpx2.AsyncClient(
            base_url=str(base_url),
            transport=transport,
            # Statuspage expects the API key with the legacy 'OAuth' scheme prefix
            headers={"Authorization": f"OAuth {api_token.get_secret_value()}"},
            timeout=httpx2.Timeout(timeout=2.0, connect=1.0),
        )

    async def get_scheduled_maintenances(self, page_id: str) -> list[StatuspageMaintenance]:
        """All scheduled maintenances known to the page (including completed ones)

        The Manage API serves one page at a time and keeps completed maintenances, so an
        ongoing window can sit past the first page and every page has to be read.

        raises StatuspageClientBaseError on any connectivity, HTTP or parsing error
        """

        @retry(
            retry=(
                retry_if_result(_should_retry)
                | retry_if_exception_type(
                    (
                        httpx2.ConnectError,
                        httpx2.TimeoutException,
                        httpx2.NetworkError,
                        httpx2.ProtocolError,
                    )
                )
            ),
            stop=stop_after_attempt(2),
            wait=wait_exponential(multiplier=0.5, min=0.5, max=2),
            before_sleep=before_sleep_log(_logger, logging.WARNING),
            reraise=True,
        )
        async def _request(page_number: int) -> httpx2.Response:
            return await self._client.get(
                f"/pages/{quote(page_id, safe='')}/scheduled-maintenances.json",
                params={"per_page": _PER_PAGE, "page": page_number},
            )

        try:
            maintenances: list[StatuspageMaintenance] = []
            for page_number in range(1, _MAX_PAGES + 1):
                response = await _request(page_number)
                response.raise_for_status()
                entries = [StatuspageMaintenance.model_validate(entry) for entry in response.json()]
                maintenances.extend(entries)
                if len(entries) < _PER_PAGE:
                    return maintenances
            _logger.warning(
                "Statuspage page '%s' lists more than %s maintenances, got the first %s",
                page_id,
                _MAX_PAGES * _PER_PAGE,
                len(maintenances),
            )
            return maintenances
        except Exception:
            _logger.exception("Failed to fetch scheduled maintenances from Statuspage page '%s'", page_id)
            msg = f"Failed to fetch scheduled maintenances from Statuspage page '{page_id}'"
            raise StatuspageClientBaseError(msg) from None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()


def get_pending_maintenance(
    maintenances: list[StatuspageMaintenance],
    now: dt.datetime,
) -> StatuspageMaintenance | None:
    """Maintenance in progress or, if none, the nearest upcoming one; None when all are finished"""
    ongoing: list[tuple[dt.datetime, StatuspageMaintenance]] = []
    upcoming: list[tuple[dt.datetime, StatuspageMaintenance]] = []
    for maintenance in maintenances:
        if (
            maintenance.status not in _PENDING_STATUSES
            or maintenance.scheduled_for is None
            or maintenance.scheduled_until is None
            or maintenance.scheduled_until <= now
        ):
            continue
        if maintenance.scheduled_for <= now:
            ongoing.append((maintenance.scheduled_for, maintenance))
        else:
            upcoming.append((maintenance.scheduled_for, maintenance))

    if candidates := (ongoing or upcoming):
        return min(candidates, key=itemgetter(0))[1]
    return None


STATUSPAGE_CLIENT_APPKEY: Final = web.AppKey("STATUSPAGE_CLIENT", StatuspageClient)


async def setup_statuspage_client(app: web.Application) -> None:
    settings = get_plugin_settings(app)
    app[STATUSPAGE_CLIENT_APPKEY] = StatuspageClient(
        api_token=settings.STATUSPAGE_API_TOKEN,
        base_url=settings.STATUSPAGE_API_URL,
    )


async def cleanup_statuspage_client(app: web.Application) -> None:
    # cleanup runs even when on_startup failed, when the key may be missing
    if client := try_get_statuspage_client(app):
        await client.aclose()


def try_get_statuspage_client(app: web.Application) -> StatuspageClient | None:
    """None when the statuspage plugin is not setup (not configured)"""
    return app.get(STATUSPAGE_CLIENT_APPKEY)
