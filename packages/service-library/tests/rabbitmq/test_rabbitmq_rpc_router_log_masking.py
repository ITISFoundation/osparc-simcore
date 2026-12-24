# pylint:disable=redefined-outer-name

"""Unit tests for the credentials masking in the `rpc.access` logs of `RPCRouter.expose`.

These tests call the registered handler wrapper directly and do NOT require a
running RabbitMQ server.
"""

import logging

import pytest
from servicelib.rabbitmq import RPCRouter, RPCServerError

# Mark all tests so the autouse cleanup_check_rabbitmq_server_has_no_errors
# fixture (which requires a live rabbit container) skips its teardown check.
pytestmark = pytest.mark.no_cleanup_check_rabbitmq_server_has_no_errors

_COOKIE_VALUE = "gJAAAAAAR8L1Iztzv7aaWKNr5P5uNZavAAANU8LDxIchGhRzPWLt2B6YMUU"
_SESSION_ID_VALUE = "88da929d-60b3-4d24-ac1d-cfdeadbeef07a"


@pytest.fixture
def rpc_access_logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.INFO, logger="rpc.access")
    return caplog


async def test_rpc_access_log_masks_session_cookies_in_kwargs(rpc_access_logs):
    router = RPCRouter()

    @router.expose()
    async def create_project_task(*, request_headers: dict[str, str], user_id: int) -> str:
        return "ok"

    request_headers = {
        "Host": "s4l-lite.io",
        "Cookie": f"_cookies_verified__=True; _session_id_={_COOKIE_VALUE}",
        "X-Client-Session-Id": _SESSION_ID_VALUE,
        "X-Real-IP": "18.183.7.40",
    }

    handler = router.routes["create_project_task"]
    assert await handler(request_headers=request_headers, user_id=42) == "ok"

    assert _COOKIE_VALUE not in rpc_access_logs.text
    assert _SESSION_ID_VALUE not in rpc_access_logs.text
    # identity/non-credential fields remain available for debugging
    assert "user_id=42" in rpc_access_logs.text
    assert "s4l-lite.io" in rpc_access_logs.text
    assert "18.183.7.40" in rpc_access_logs.text


async def test_rpc_task_still_receives_the_original_kwargs(rpc_access_logs):
    router = RPCRouter()
    received: dict[str, str] = {}

    @router.expose()
    async def create_project_task(*, request_headers: dict[str, str]) -> None:
        received.update(request_headers)

    request_headers = {"Cookie": f"_session_id_={_COOKIE_VALUE}", "X-Real-IP": "18.183.7.40"}
    handler = router.routes["create_project_task"]
    await handler(request_headers=request_headers)

    assert received == request_headers


async def test_rpc_error_log_masks_session_cookies_in_kwargs(rpc_access_logs):
    router = RPCRouter()

    @router.expose()
    async def create_project_task(*, request_headers: dict[str, str]) -> None:
        msg = "boom while creating project"
        raise RuntimeError(msg)

    handler = router.routes["create_project_task"]
    with pytest.raises(RPCServerError):
        await handler(request_headers={"Cookie": f"_session_id_={_COOKIE_VALUE}"})

    assert _COOKIE_VALUE not in rpc_access_logs.text
    # the failure itself remains diagnosable
    assert "boom while creating project" in rpc_access_logs.text
