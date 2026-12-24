# pylint:disable=redefined-outer-name
# pylint:disable=unused-argument

import logging
from collections.abc import Awaitable, Callable
from typing import Annotated, Final, cast

import pytest
from annotated_types import doc
from common_library.errors_classes import OsparcErrorMixin
from faker import Faker
from servicelib.rabbitmq import (
    RabbitMQRPCClient,
    RPCInterfaceError,
    RPCNamespace,
    RPCRouter,
    RPCServerError,
)

pytest_simcore_core_services_selection = [
    "rabbit",
]

_COOKIE_VALUE: Final[str] = "gJAAAAAAR8L1Iztzv7aaWKNr5P5uNZavAAANU8LDxIchGhRzPWLt2B6YMUU"
_SESSION_ID_VALUE: Final[Annotated[str, doc("value of the `X-Client-Session-Id` header")]] = (
    "88da929d-60b3-4d24-ac1d-cfdeadbeef07a"
)


class MyServiceError(OsparcErrorMixin, Exception): ...


class MyDomainError(MyServiceError):
    msg_template = "This could happen"


def raise_my_expected_error():
    raise MyDomainError(user_id=33, project_id=3)


router = RPCRouter()  # Server-side


class MyExpectedRpcError(RPCInterfaceError): ...


@router.expose()
async def a_str_method(a_global_arg: str, *, a_global_kwarg: str, a_specific_kwarg: str) -> str:
    return f"{a_global_arg}, that was a winner! {a_global_kwarg} {a_specific_kwarg}"


@router.expose()
async def an_int_method(a_global_arg: str, *, a_global_kwarg: str) -> int:
    return 34


@router.expose(reraise_if_error_type=(MyExpectedRpcError,))
async def raising_expected_error(a_global_arg: str, *, a_global_kwarg: str):
    try:
        raise_my_expected_error()
    except MyDomainError as exc:
        # NOTE how it is adapted from a domain exception to an interface exception
        raise MyExpectedRpcError.from_domain_error(exc) from exc


@router.expose()
async def raising_unexpected_error(a_global_arg: str, *, a_global_kwarg: str) -> int:
    msg = "This is not good!"
    raise ValueError(msg)


@pytest.fixture
def router_namespace(faker: Faker) -> RPCNamespace:
    return cast(RPCNamespace, faker.pystr())


async def test_exposed_methods(
    rabbitmq_rpc_client: Callable[[str], Awaitable[RabbitMQRPCClient]],
    router_namespace: RPCNamespace,
):
    rpc_client = await rabbitmq_rpc_client("client")

    a_arg = "The A-Team"
    a_kwargs = "What about McGiver?"
    a_specific_kwarg = "Yeah, it was actually good, too!"

    await rpc_client.register_router(router, router_namespace, a_arg, a_global_kwarg=a_kwargs)

    rpc_result = await rpc_client.request(
        router_namespace,
        a_str_method.__name__,
        a_specific_kwarg=a_specific_kwarg,
    )
    assert isinstance(rpc_result, str)
    result = rpc_result
    assert result == f"{a_arg}, that was a winner! {a_kwargs} {a_specific_kwarg}"

    rpc_result = await rpc_client.request(
        router_namespace,
        an_int_method.__name__,
    )
    assert isinstance(rpc_result, int)
    result = rpc_result
    assert result == 34

    # unexpected errors are turned into RPCServerError
    with pytest.raises(RPCServerError) as exc_info:
        await rpc_client.request(
            router_namespace,
            raising_unexpected_error.__name__,
        )
    assert "This is not good!" in f"{exc_info.value}"
    assert "builtins.ValueError" in f"{exc_info.value}"

    # This error was classified int he interface
    with pytest.raises(RPCInterfaceError) as exc_info:
        await rpc_client.request(
            router_namespace,
            raising_expected_error.__name__,
        )

    assert isinstance(exc_info.value, MyExpectedRpcError)
    assert exc_info.value.error_context() == {
        "message": "This could happen [MyServiceError.MyDomainError]",
        "code": "RuntimeError.BaseRPCError.RPCServerError",
        "domain_error_message": "This could happen",
        "domain_error_code": "MyServiceError.MyDomainError",
        "user_id": 33,
        "project_id": 3,
    }


@pytest.fixture
def rpc_access_logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.INFO, logger="rpc.access")
    return caplog


@pytest.mark.no_cleanup_check_rabbitmq_server_has_no_errors
async def test_rpc_access_log_masks_session_cookies_in_kwargs(rpc_access_logs: pytest.LogCaptureFixture):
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
    assert "user_id=42" in rpc_access_logs.text
    assert "s4l-lite.io" in rpc_access_logs.text
    assert "18.183.7.40" in rpc_access_logs.text


@pytest.mark.no_cleanup_check_rabbitmq_server_has_no_errors
async def test_rpc_task_still_receives_the_original_kwargs():
    router = RPCRouter()
    received: dict[str, str] = {}

    @router.expose()
    async def create_project_task(*, request_headers: dict[str, str]) -> None:
        received.update(request_headers)

    request_headers = {"Cookie": f"_session_id_={_COOKIE_VALUE}", "X-Real-IP": "18.183.7.40"}
    handler = router.routes["create_project_task"]
    await handler(request_headers=request_headers)

    assert received == request_headers


@pytest.mark.no_cleanup_check_rabbitmq_server_has_no_errors
async def test_rpc_error_log_masks_session_cookies_in_kwargs(rpc_access_logs: pytest.LogCaptureFixture):
    router = RPCRouter()

    @router.expose()
    async def create_project_task(*, request_headers: dict[str, str]) -> None:
        msg = "boom while creating project"
        raise RuntimeError(msg)

    handler = router.routes["create_project_task"]
    with pytest.raises(RPCServerError):
        await handler(request_headers={"Cookie": f"_session_id_={_COOKIE_VALUE}"})

    assert _COOKIE_VALUE not in rpc_access_logs.text
    assert "boom while creating project" in rpc_access_logs.text
