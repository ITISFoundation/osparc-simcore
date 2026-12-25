import logging

from aiohttp import web
from common_library.logging.logging_errors import create_troubleshooting_log_kwargs
from common_library.user_messages import user_message
from models_library.rest_error import EnvelopedError, ErrorGet
from models_library.users import UserID
from servicelib.aiohttp import status
from servicelib.aiohttp.rest_middlewares import handle_aiohttp_web_http_error
from servicelib.mimetype_constants import MIMETYPE_APPLICATION_JSON

from ....exception_handling import (
    ExceptionToHttpErrorMap,
    HttpErrorInfo,
    create_error_response,
    exception_handling_decorator,
    to_exceptions_handlers_map,
)
from ....groups import groups_service
from ....locale import translate_message
from ....products import products_service, products_web
from ....products.errors import ProductNotFoundError
from ....session.errors import HTTPRefundableTooManyRequests
from ....users.errors import AlreadyPreRegisteredError
from ....utils_rate_limiting import MSG_TOO_MANY_REQUESTS
from ...constants import (
    MSG_2FA_UNAVAILABLE,
    MSG_INVALID_CREDENTIALS,
    MSG_LOGIN_TOO_MANY_ATTEMPTS,
    MSG_LOGIN_UNAVAILABLE,
    MSG_WEAK_PASSWORD,
    MSG_WRONG_PASSWORD_MERGED_ACCOUNTS,
)
from ...errors import (
    InvalidInvitationCodeError,
    InvitationCodeUnreadableError,
    InvitationNotIssuedForThisProductError,
    LoginThrottledError,
    LoginThrottleUnavailableError,
    SendingVerificationEmailError,
    SendingVerificationSmsError,
    WeakPasswordError,
    WrongPasswordError,
)

_logger = logging.getLogger(__name__)

_TO_HTTP_ERROR_MAP: ExceptionToHttpErrorMap = {
    AlreadyPreRegisteredError: HttpErrorInfo(
        status.HTTP_409_CONFLICT,
        user_message(
            "An account for the email {email} was already submitted. "
            "If you haven't received any updates, please contact support.",
            _version=2,
        ),
    ),
    InvalidInvitationCodeError: HttpErrorInfo(
        status.HTTP_403_FORBIDDEN,
        user_message(
            "Invalid invitation code. Your invitation was already used or might have expired. "
            "Please contact our support team to request a new invitation.",
            _version=1,
        ),
    ),
    InvitationCodeUnreadableError: HttpErrorInfo(
        status.HTTP_403_FORBIDDEN,
        user_message(
            "Invalid invitation code. This invitation code could not be read. "
            "Please contact our support team to request a new invitation.",
            _version=1,
        ),
    ),
    InvitationNotIssuedForThisProductError: HttpErrorInfo(
        status.HTTP_403_FORBIDDEN,
        user_message(
            "Invalid invitation code. This invitation was not issued for this product, please contact our support.",
            _version=1,
        ),
    ),
    LoginThrottleUnavailableError: HttpErrorInfo(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        MSG_LOGIN_UNAVAILABLE,
    ),
    SendingVerificationSmsError: HttpErrorInfo(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        MSG_2FA_UNAVAILABLE,
    ),
    SendingVerificationEmailError: HttpErrorInfo(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        MSG_2FA_UNAVAILABLE,
    ),
    WeakPasswordError: HttpErrorInfo(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        MSG_WEAK_PASSWORD,
    ),
}


async def _try_show_login_fallbacks_on_wrong_password(
    app: web.Application, *, user_id: UserID, product_name: str
) -> str | None:
    """Returns the suggested product display name when a login tip should be shown.

    Checks if the current product has ``marketing_fallback_products_on_wrong_password``
    configured with a list of product names. If the user belongs to any of those
    products, returns the display name of the matching product.
    """
    try:
        current_product = products_service.get_product(app, product_name=product_name)
        vendor = current_product.vendor or {}
        tip_products: list[str] = vendor.get("marketing_fallback_products_on_wrong_password", [])
        if not tip_products:
            return None

        for check_product_name in tip_products:
            try:
                check_product = products_service.get_product(app, product_name=check_product_name)
            except ProductNotFoundError:
                continue
            if check_product.group_id is not None and await groups_service.is_user_in_group(
                app, user_id=user_id, group_id=check_product.group_id
            ):
                return check_product.display_name
    except Exception as exc:  # pylint: disable=broad-except
        _logger.exception(
            **create_troubleshooting_log_kwargs(
                "Unexpected error checking fallback products for wrong password",
                error=exc,
                error_context={
                    "user_id": user_id,
                    "product_name": product_name,
                },
            )
        )
    return None


async def _handle_legacy_error_response(request: web.Request, exception: Exception):
    """
    This handlers keeps compatibility with error responses that include deprecated
    `ErrorGet.errors` field

    SEE packages/models-library/src/models_library/rest_error.py
    """
    assert isinstance(  # nosec
        exception, WrongPasswordError
    ), f"Expected WrongPasswordError, got {type(exception)}"

    # user_id is None for unknown emails (same response as wrong password)
    user_id = exception.error_context().get("user_id")

    msg = translate_message(MSG_INVALID_CREDENTIALS, request)
    product_name = products_web.get_product_name(request)
    suggested_product = (
        await _try_show_login_fallbacks_on_wrong_password(request.app, user_id=user_id, product_name=product_name)
        if user_id is not None
        else None
    )
    if suggested_product:
        msg = translate_message(MSG_WRONG_PASSWORD_MERGED_ACCOUNTS.format(suggested_product=suggested_product), request)

    return handle_aiohttp_web_http_error(
        request=request,
        exception=web.HTTPUnauthorized(text=msg),
    )


async def _handle_login_throttled(request: web.Request, exception: Exception):  # NOSONAR
    assert isinstance(  # nosec
        exception, LoginThrottledError
    ), f"Expected LoginThrottledError, got {type(exception)}"
    assert "retry_after_sec" in exception.error_context()  # nosec

    response = create_error_response(
        ErrorGet.model_construct(
            message=translate_message(MSG_LOGIN_TOO_MANY_ATTEMPTS, request),
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        ),
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
    )
    # SEE https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/429
    response.headers["Retry-After"] = f"{exception.error_context()['retry_after_sec']}"
    return response


handle_rest_requests_exceptions = exception_handling_decorator(
    {
        **to_exceptions_handlers_map(_TO_HTTP_ERROR_MAP),
        LoginThrottledError: _handle_login_throttled,
        WrongPasswordError: _handle_legacy_error_response,
    },
)


def create_resend_cooldown_error(retry_after_seconds: int) -> HTTPRefundableTooManyRequests:
    """429 for the per-account cooldown between 2FA code resends

    The refundable subclass makes session_access_required give back the access
    this request consumed, so retrying after Retry-After still works.
    """
    return HTTPRefundableTooManyRequests(
        headers={
            "Content-Type": MIMETYPE_APPLICATION_JSON,
            "Retry-After": f"{retry_after_seconds}",
        },
        text=EnvelopedError(
            error=ErrorGet(
                message=MSG_TOO_MANY_REQUESTS,
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        ).model_dump_json(),
    )
