# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument

import logging

import pytest
from aiohttp.test_utils import TestClient
from faker import Faker
from servicelib.aiohttp import status
from simcore_service_webserver.log import attach_access_log_confirmation_code_redaction

pytest_simcore_core_services_selection = [
    "postgres",
    "redis",
    "rabbit",
]


async def test_confirmation_code_is_absent_from_aiohttp_access_log(
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
    faker: Faker,
):
    """GET /v0/auth/confirmation/{code} must leave the code out of the access log

    The test app is built with create_application, so setup_logging never runs here:
    the attach call below is both the wiring under test and what the dev CLI does
    through run_service.
    """
    attach_access_log_confirmation_code_redaction()
    code = faker.pystr(32, 32)

    # the access-log protocol decides once, at connection time, whether logging is
    # enabled, so the level must be raised before the first request
    caplog.set_level(logging.INFO, logger="aiohttp.access")

    response = await client.get(f"/v0/auth/confirmation/{code}", allow_redirects=False)
    assert response.status == status.HTTP_302_FOUND

    messages = [r.getMessage() for r in caplog.records if r.name == "aiohttp.access"]
    assert messages, "expected the test server to emit aiohttp.access records"

    access_log_line = next(msg for msg in messages if "/v0/auth/confirmation/" in msg)
    assert code not in access_log_line
    assert '"GET /v0/auth/confirmation/*** HTTP/1.1" 302 ' in access_log_line
    assert "127.0.0.1" in access_log_line
