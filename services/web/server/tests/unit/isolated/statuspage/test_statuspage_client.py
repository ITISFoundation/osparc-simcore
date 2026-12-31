# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable
import datetime as dt
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http import HTTPStatus
from typing import Any, Final

import httpx2
import pytest
from pydantic import AnyUrl, SecretStr
from simcore_service_webserver.statuspage._client import (
    StatuspageClient,
    StatuspageClientBaseError,
    StatuspageMaintenance,
    get_pending_maintenance,
)

_FAKE_API_TOKEN: Final[str] = "synthetic-statuspage-token-do-not-log"  # noqa: S105
_API_URL: Final[str] = "https://api.statuspage.io/v1"
_PAGE_ID: Final[str] = "gytm4qzbx9t6"
_MAINTENANCES_PATH: Final[str] = f"/pages/{_PAGE_ID}/scheduled-maintenances.json"

_NOW: Final[dt.datetime] = dt.datetime(2026, 1, 15, 12, tzinfo=dt.UTC)


def _at_delta(minutes: int) -> dt.datetime:
    return _NOW + dt.timedelta(minutes=minutes)


def _entry(
    *,
    name: str = "Release 1.0.0",
    status: str = "scheduled",
    scheduled_for: dt.datetime | None = None,
    scheduled_until: dt.datetime | None = None,
) -> dict[str, Any]:
    return {
        "id": name,
        "name": name,
        "status": status,
        "scheduled_for": scheduled_for.isoformat() if scheduled_for else None,
        "scheduled_until": scheduled_until.isoformat() if scheduled_until else None,
    }


@asynccontextmanager
async def _client_serving(response: httpx2.Response, requests: list[httpx2.Request]) -> AsyncIterator[StatuspageClient]:
    def _handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return response

    async with StatuspageClient(
        api_token=SecretStr(_FAKE_API_TOKEN),
        base_url=AnyUrl(_API_URL),
        transport=httpx2.MockTransport(_handler),
    ) as client:
        yield client


async def _fetch(response: httpx2.Response, requests: list[httpx2.Request]) -> list[StatuspageMaintenance]:
    async with _client_serving(response, requests) as client:
        return await client.get_scheduled_maintenances(_PAGE_ID)


async def test_requests_send_api_key_with_oauth_scheme():
    requests: list[httpx2.Request] = []

    await _fetch(httpx2.Response(200, json=[]), requests)

    assert len(requests) == 1
    request = requests[0]
    assert request.method == "GET"
    assert str(request.url) == f"{_API_URL}{_MAINTENANCES_PATH}?per_page=100&page=1"
    assert request.headers["Authorization"] == f"OAuth {_FAKE_API_TOKEN}"


async def test_get_scheduled_maintenances_parses_entries():
    entries = [_entry(scheduled_for=_at_delta(60), scheduled_until=_at_delta(120))]

    maintenances = await _fetch(httpx2.Response(200, json=entries), [])

    assert maintenances == [
        StatuspageMaintenance(
            id="Release 1.0.0",
            name="Release 1.0.0",
            status="scheduled",
            scheduled_for=_at_delta(60),
            scheduled_until=_at_delta(120),
        )
    ]


async def test_get_scheduled_maintenances_follows_pagination():
    # a full first page means more entries follow, e.g. an ongoing maintenance
    requests: list[httpx2.Request] = []
    first_page = [_entry(name=f"completed-{n}") for n in range(100)]

    def _handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        page = request.url.params["page"]
        return httpx2.Response(200, json=first_page if page == "1" else [_entry(name="ongoing")])

    async with StatuspageClient(
        api_token=SecretStr(_FAKE_API_TOKEN),
        base_url=AnyUrl(_API_URL),
        transport=httpx2.MockTransport(_handler),
    ) as client:
        maintenances = await client.get_scheduled_maintenances(_PAGE_ID)

    assert [request.url.params["page"] for request in requests] == ["1", "2"]
    assert [entry.name for entry in maintenances[-2:]] == ["completed-99", "ongoing"]
    assert len(maintenances) == 101


@pytest.mark.parametrize(
    "response,expected_attempts",
    [
        pytest.param(httpx2.Response(HTTPStatus.UNAUTHORIZED, json={"error": "Could not authenticate"}), 1, id="401"),
        pytest.param(httpx2.Response(HTTPStatus.FORBIDDEN, json={"error": "not authorized"}), 1, id="403"),
        pytest.param(httpx2.Response(HTTPStatus.NOT_FOUND, json={"error": "page not found"}), 1, id="404"),
        pytest.param(httpx2.Response(HTTPStatus.TOO_MANY_REQUESTS, json={}), 2, id="429"),
        pytest.param(httpx2.Response(HTTPStatus.INTERNAL_SERVER_ERROR, json={"error": "boom"}), 2, id="500"),
        pytest.param(httpx2.Response(HTTPStatus.OK, text="not json"), 1, id="malformed"),
    ],
)
async def test_get_scheduled_maintenances_raises_on_bad_responses(
    response: httpx2.Response,
    expected_attempts: int,
):
    requests: list[httpx2.Request] = []

    with pytest.raises(StatuspageClientBaseError):
        await _fetch(response, requests)

    assert len(requests) == expected_attempts


@pytest.mark.parametrize(
    "entries,expected_name",
    [
        pytest.param([], None, id="empty"),
        pytest.param(
            [_entry(status="completed", scheduled_for=_at_delta(-180), scheduled_until=_at_delta(-120))],
            None,
            id="only-completed",
        ),
        pytest.param(
            [_entry(status="in_progress", scheduled_for=_at_delta(-60), scheduled_until=_at_delta(-30))],
            None,
            id="finished-but-not-marked-completed",
        ),
        pytest.param(
            [_entry(status="scheduled", scheduled_for=None, scheduled_until=_at_delta(60))],
            None,
            id="missing-window",
        ),
        pytest.param(
            [
                _entry(name="later", status="scheduled", scheduled_for=_at_delta(120), scheduled_until=_at_delta(180)),
                _entry(name="nearest", status="scheduled", scheduled_for=_at_delta(30), scheduled_until=_at_delta(90)),
            ],
            "nearest",
            id="nearest-upcoming",
        ),
        pytest.param(
            [
                _entry(
                    name="upcoming", status="scheduled", scheduled_for=_at_delta(60), scheduled_until=_at_delta(120)
                ),
                _entry(
                    name="ongoing", status="in_progress", scheduled_for=_at_delta(-10), scheduled_until=_at_delta(50)
                ),
            ],
            "ongoing",
            id="ongoing-preferred",
        ),
    ],
)
def test_get_pending_maintenance_selection(
    entries: list[dict[str, Any]],
    expected_name: str | None,
):
    maintenances = [StatuspageMaintenance.model_validate(entry) for entry in entries]

    pending = get_pending_maintenance(maintenances, now=_NOW)

    if expected_name is None:
        assert pending is None
    else:
        assert pending is not None
        assert pending.name == expected_name
