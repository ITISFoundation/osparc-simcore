# pylint:disable=unused-argument
# pylint:disable=redefined-outer-name
# pylint:disable=no-name-in-module

import asyncio
import datetime as dt
import json
import time
from collections.abc import Awaitable, Callable
from http import HTTPStatus
from typing import Any, Final
from unittest.mock import AsyncMock, MagicMock, create_autospec

import pytest
from aiohttp.test_utils import TestClient
from pytest_mock import MockerFixture, MockType
from pytest_simcore.helpers.assert_checks import assert_status
from pytest_simcore.helpers.typing_env import EnvVarsDict
from servicelib.aiohttp import status
from servicelib.aiohttp.application import create_safe_application
from simcore_service_webserver.application_settings import setup_settings
from simcore_service_webserver.products.models import Product
from simcore_service_webserver.rest import _handlers
from simcore_service_webserver.rest.plugin import setup_rest
from simcore_service_webserver.security.plugin import setup_security
from simcore_service_webserver.statuspage._client import (
    STATUSPAGE_CLIENT_APPKEY,
    StatuspageClient,
    StatuspageClientBaseError,
    StatuspageMaintenance,
)

_PRODUCT_NAME: Final[str] = "osparc"
_STATUSPAGE_PAGE_ID: Final[str] = "gytm4qzbx9t6"


@pytest.fixture
async def client(
    unused_tcp_port_factory: Callable,
    aiohttp_client: Callable[..., Awaitable[TestClient]],
    api_version_prefix: str,
    mock_webserver_service_environment: EnvVarsDict,
    mocked_db_setup_in_setup_security: MockType,
) -> TestClient:
    app = create_safe_application()

    server_kwargs = {"port": unused_tcp_port_factory(), "host": "localhost"}

    # activates only security+restAPI sub-modules
    setup_settings(app)
    setup_security(app)
    setup_rest(app)

    return await aiohttp_client(app, server_kwargs=server_kwargs)


async def test_frontend_config(client: TestClient, api_version_prefix: str, mocker: MockerFixture):
    assert client.app
    # avoids having to start database etc...
    mocker.patch(
        "simcore_service_webserver.rest._handlers.products_web.get_product_name",
        spec=True,
        return_value="osparc",
    )

    url = client.app.router["get_config"].url_for()
    assert str(url) == f"/{api_version_prefix}/config"

    response = await client.get(f"/{api_version_prefix}/config")

    data, _ = await assert_status(response, status.HTTP_200_OK)
    assert not data["invitation_required"]


@pytest.fixture
def mock_products(request: pytest.FixtureRequest, mocker: MockerFixture) -> MagicMock:
    # mocked_login_required (conftest) already stubs products_web.get_product_name -> _PRODUCT_NAME
    statuspage_page_id: str | None = getattr(request, "param", _STATUSPAGE_PAGE_ID)
    return mocker.patch(
        "simcore_service_webserver.rest._handlers.products_service.get_product",
        spec=True,
        return_value=Product.model_construct(name=_PRODUCT_NAME, statuspage_page_id=statuspage_page_id),
    )


@pytest.fixture
def mock_get_scheduled_maintenances(client: TestClient) -> AsyncMock:
    """as if setup_statuspage ran, with an API stub returning no maintenances"""
    assert client.app

    get_maintenances = AsyncMock(return_value=[])
    client_stub = create_autospec(StatuspageClient, instance=True)
    client_stub.get_scheduled_maintenances = get_maintenances
    client.app[STATUSPAGE_CLIENT_APPKEY] = client_stub
    return get_maintenances


@pytest.mark.parametrize(
    "scenario,expected_status",
    [
        pytest.param(("Release 1.0.4", "in_progress", -10, 50), HTTPStatus.OK, id="ongoing"),
        pytest.param(("Release 1.0.5", "scheduled", 60, 120), HTTPStatus.OK, id="upcoming"),
        pytest.param(("Release 1.0.4", "completed", -120, -60), HTTPStatus.NO_CONTENT, id="completed"),
        pytest.param(None, HTTPStatus.NO_CONTENT, id="none-announced"),
    ],
)
async def test_get_scheduled_maintenance_from_statuspage(
    client: TestClient,
    api_version_prefix: str,
    mocked_login_required: None,
    mock_products: MagicMock,
    mock_get_scheduled_maintenances: AsyncMock,
    scenario: tuple[str, str, int, int] | None,
    expected_status: HTTPStatus,
):
    assert client.app
    # minute offsets from the real request time, so the collection-to-run gap cannot drift
    # the windows out of the scenario they represent
    pending_maintenance: StatuspageMaintenance | None = None
    if scenario is not None:
        name, maintenance_status, started_in_m, ends_in_m = scenario
        now = dt.datetime.now(dt.UTC)
        pending_maintenance = StatuspageMaintenance(
            id="1",
            name=name,
            status=maintenance_status,
            scheduled_for=now + dt.timedelta(minutes=started_in_m),
            scheduled_until=now + dt.timedelta(minutes=ends_in_m),
        )
    mock_get_scheduled_maintenances.return_value = [] if pending_maintenance is None else [pending_maintenance]

    url = client.app.router["get_scheduled_maintenance"].url_for()

    # test url
    assert str(url) == f"/{api_version_prefix}/scheduled_maintenance"
    response = await client.get(f"{url}")

    # test response
    data, error = await assert_status(response, expected_status)
    assert error is None
    if expected_status == HTTPStatus.OK:
        assert pending_maintenance is not None
        # the frontend contract: 'data' is a JSON string with {start, end, reason}
        assert isinstance(data, str)
        parsed = json.loads(data)
        assert set(parsed) == {"start", "end", "reason"}
        assert parsed["reason"] == pending_maintenance.name
        assert dt.datetime.fromisoformat(parsed["start"]) == pending_maintenance.scheduled_for
        assert dt.datetime.fromisoformat(parsed["end"]) == pending_maintenance.scheduled_until

        # second request is served from the cache: Statuspage is hit only once
        response = await client.get(f"{url}")
        await assert_status(response, expected_status)
    mock_get_scheduled_maintenances.assert_awaited_once_with(_STATUSPAGE_PAGE_ID)


async def test_get_scheduled_maintenance_without_statuspage_plugin(
    client: TestClient,
    api_version_prefix: str,
    mocked_login_required: None,
    mock_products: MagicMock,
):
    assert client.app
    # the statuspage plugin is not setup in this application -> "no maintenance pending", no external calls

    response = await client.get(f"/{api_version_prefix}/scheduled_maintenance")

    assert response.status == status.HTTP_204_NO_CONTENT


@pytest.mark.parametrize(
    "mock_products,expected_calls",
    [
        pytest.param(_STATUSPAGE_PAGE_ID, 1, id="product-with-page-id"),
        pytest.param(None, 0, id="product-without-page-id"),
    ],
    indirect=["mock_products"],
)
async def test_get_scheduled_maintenance_by_product_page_id(
    client: TestClient,
    api_version_prefix: str,
    mocked_login_required: None,
    mock_products: MagicMock,
    mock_get_scheduled_maintenances: AsyncMock,
    expected_calls: int,
):
    assert client.app

    response = await client.get(f"/{api_version_prefix}/scheduled_maintenance")

    assert response.status == status.HTTP_204_NO_CONTENT
    # a product without page id must not call Statuspage
    assert mock_get_scheduled_maintenances.await_count == expected_calls


async def test_get_scheduled_maintenance_on_statuspage_error(
    client: TestClient,
    api_version_prefix: str,
    mocked_login_required: None,
    mock_products: MagicMock,
    mock_get_scheduled_maintenances: AsyncMock,
    caplog: pytest.LogCaptureFixture,
):
    assert client.app
    mock_get_scheduled_maintenances.side_effect = StatuspageClientBaseError("unreachable")

    response = await client.get(f"/{api_version_prefix}/scheduled_maintenance")

    assert response.status == status.HTTP_204_NO_CONTENT
    assert _STATUSPAGE_PAGE_ID in caplog.text


class _ShiftedMonotonicTime:
    """replaces the ``time`` module of the handler, see ``clock`` fixture"""

    def __init__(self) -> None:
        self.offset_secs: float = 0.0

    def monotonic(self) -> float:
        return time.monotonic() + self.offset_secs


@pytest.fixture
def shifted_clock(monkeypatch: pytest.MonkeyPatch) -> _ShiftedMonotonicTime:
    clock = _ShiftedMonotonicTime()
    monkeypatch.setattr(_handlers, "time", clock)
    return clock


async def test_statuspage_failure_is_retried_sooner_than_a_success(
    client: TestClient,
    api_version_prefix: str,
    mocked_login_required: None,
    mock_products: MagicMock,
    mock_get_scheduled_maintenances: AsyncMock,
    shifted_clock: _ShiftedMonotonicTime,
):
    assert client.app
    url = f"/{api_version_prefix}/scheduled_maintenance"
    mock_get_scheduled_maintenances.side_effect = StatuspageClientBaseError("unreachable")

    response = await client.get(url)
    assert response.status == status.HTTP_204_NO_CONTENT

    # holding the error for a full minute would hide a maintenance starting right after it
    shifted_clock.offset_secs += 6
    mock_get_scheduled_maintenances.side_effect = None
    mock_get_scheduled_maintenances.reset_mock()

    response = await client.get(url)

    assert response.status == status.HTTP_204_NO_CONTENT
    assert mock_get_scheduled_maintenances.await_count == 1

    # by contrast an empty answer is held for its whole TTL
    mock_get_scheduled_maintenances.reset_mock()

    for _ in range(2):
        response = await client.get(url)
        assert response.status == status.HTTP_204_NO_CONTENT

    assert mock_get_scheduled_maintenances.await_count == 0

    shifted_clock.offset_secs += 61

    response = await client.get(url)

    assert response.status == status.HTTP_204_NO_CONTENT
    assert mock_get_scheduled_maintenances.await_count == 1


async def test_maintenance_fetches_of_different_pages_do_not_serialize(
    client: TestClient,
    api_version_prefix: str,
    mocked_login_required: None,
    mock_products: MagicMock,
    mock_get_scheduled_maintenances: AsyncMock,
):
    assert client.app
    page_ids = ["page-a", "page-b"]

    def _next_product(app: Any, product_name: str) -> Product:
        return Product.model_construct(name=_PRODUCT_NAME, statuspage_page_id=page_ids.pop(0))

    mock_products.side_effect = _next_product

    # both requests must reach the client: the first one blocks until the second one starts
    fetch_started: list[str] = []
    second_fetch_started = asyncio.Event()

    async def _wait_for_second_fetch(page_id: str) -> list[StatuspageMaintenance]:
        fetch_started.append(page_id)
        if len(fetch_started) == 1:
            await asyncio.wait_for(second_fetch_started.wait(), timeout=2)
        else:
            second_fetch_started.set()
        return []

    mock_get_scheduled_maintenances.side_effect = _wait_for_second_fetch

    responses = await asyncio.gather(*(client.get(f"/{api_version_prefix}/scheduled_maintenance") for _ in range(2)))

    assert [r.status for r in responses] == [status.HTTP_204_NO_CONTENT] * 2
    assert sorted(fetch_started) == ["page-a", "page-b"]
