import logging

from aiohttp import web
from aiohttp.web import RouteTableDef
from common_library.logging.logging_errors import create_troubleshooting_log_kwargs
from models_library.notifications import Channel
from servicelib.aiohttp.request_keys import RQT_USERID_KEY
from yarl import URL

from ...._meta import API_VTAG
from ....locale import get_locale_or_none, translate_message
from ....notifications import notifications_service
from ....notifications.models import EmailContact
from ....products import products_web
from ....products.models import Product
from ....users import users_service
from ....utils import HOUR
from ....utils_rate_limiting import global_rate_limit_route
from ....web_requests_validation import parse_request_body_as
from ....web_utils import flash_response
from ... import _auth_service, _confirmation_web
from ..._login_service import (
    ACTIVE,
    validate_user_access,
)
from ...constants import (
    MSG_EMAIL_SENT,
    MSG_OFTEN_RESET_PASSWORD,
    MSG_PASSWORD_CHANGED,
    MSG_WRONG_PASSWORD,
)
from ...decorators import login_required
from ...errors import WrongPasswordError
from ...settings import LoginSettingsForProduct, get_plugin_settings
from ._rest_dependencies import get_confirmation_service
from ._rest_exceptions import handle_rest_requests_exceptions
from .change_schemas import ChangePasswordBody, ResetPasswordBody

_logger = logging.getLogger(__name__)


routes = RouteTableDef()


@routes.post(f"/{API_VTAG}/auth/reset-password", name="initiate_reset_password")
@global_rate_limit_route(number_of_requests=10, interval_seconds=HOUR, error_msg=MSG_OFTEN_RESET_PASSWORD)
async def initiate_reset_password(request: web.Request):
    """First of the "Two-Step Action Confirmation pattern": initiate_reset_password + complete_reset_password(code)


    ```mermaid
    sequenceDiagram
        participant User
        participant Frontend
        participant Backend
        participant Email

        User->>Backend: POST initiate_password_reset(email)
        Backend->>Email: Send confirmation link with code
        Note right of Email: Link: GET /auth_confirmation?code=XXX

        User->>Backend: GET auth_confirmation?code=XXX
        Backend-->>User: Redirect to /#35;reset-password?code=XXX

        User->>Frontend: Access /#35;reset-password?code=XXX
        Frontend->>User: Show form for new password (x2)

        User->>Frontend: Enters new password and confirms
        Frontend->>Backend: POST complete_password_reset(code, new_password)

        Backend-->>User: Password reset confirmation
        Backend->>Backend: Update user's password in database
    ```


    Follows guidelines from https://postmarkapp.com/guides/password-reset-email-best-practices
     - 1. You would never want to confirm or deny the existence of an account with a given email or username.
     - 2. Expiration of link
     - 3. Support contact information
     - 4. Who requested the reset?
    """

    product: Product = products_web.get_current_product(request)

    request_body = await parse_request_body_as(ResetPasswordBody, request)

    _error_msg_prefix, _error_msg_suffix = (
        "Password reset initiated",
        "Ignoring request.",
    )

    def _get_error_context(
        user=None,
    ) -> dict[str, str]:
        # NOTE: Guideline #4
        ctx = {
            "user_email": request_body.email,
            "product_name": product.name,
            "request.remote": f"{request.remote}",
            "request.method": f"{request.method}",
            "request.path": f"{request.path}",
        }

        if user:
            ctx.update(
                {
                    "user_email": request_body.email,
                    "user_id": user["id"],
                    "user_status": user["status"],
                    "user_role": user["role"],
                }
            )
        return ctx

    ok = True
    failure_reason: str | None = None

    # CHECK user exists
    user = await _auth_service.get_user_or_none(request.app, email=request_body.email)
    if not user:
        _logger.warning(
            **create_troubleshooting_log_kwargs(
                f"{_error_msg_prefix} for non-existent email. {_error_msg_suffix}",
                error=Exception("No user found with this email"),
                error_context=_get_error_context(),
            )
        )
        ok = False

    if ok:
        assert user  # nosec
        assert user["email"] == request_body.email  # nosec

        # CHECK user state
        try:
            validate_user_access(
                user_status=user["status"],
                user_role=user["role"],
                support_email=product.support_email,
            )
        except web.HTTPError as err:
            # NOTE: we abuse here (untiby reusing `validate_user_status` and catching http errors that we
            # do not want to forward but rather log due to the special rules in this entrypoint
            _logger.warning(
                **create_troubleshooting_log_kwargs(
                    f"{_error_msg_prefix} for invalid user. {err.text}. {_error_msg_suffix}",
                    error=err,
                    error_context={**_get_error_context(user), "error.text": err.text},
                )
            )
            ok = False
            failure_reason = "Your account is not active. Please contact support."

    if ok:
        assert user  # nosec
        assert user["status"] == ACTIVE  # nosec
        assert isinstance(user["id"], int)  # nosec

        # CHECK access to product
        if not await users_service.is_user_in_product(request.app, user_id=user["id"], product_name=product.name):
            _logger.warning(
                **create_troubleshooting_log_kwargs(
                    f"{_error_msg_prefix} for a user with NO access to this product. {_error_msg_suffix}",
                    error=Exception("User cannot access this product"),
                    error_context=_get_error_context(user),
                )
            )
            ok = False
            failure_reason = "You do not have access to this platform. Please contact support."

    link: str | None = None
    if ok:
        assert user  # nosec

        # Confirmation token that includes code to `complete_reset_password`.
        # Recreated if non-existent or expired  (Guideline #2)
        confirmation_service = get_confirmation_service(request.app)
        confirmation = await confirmation_service.get_or_create_confirmation_without_data(
            user_id=user["id"], action="RESET_PASSWORD"
        )

        # Produce a link so that the front-end can hit `complete_reset_password`
        link = _confirmation_web.make_confirmation_link(request, confirmation.code.get_secret_value())

    if user:
        await notifications_service.send_message_from_template(
            request.app,
            user_id=user["id"],
            product_name=product.name,
            channel=Channel.email,
            group_ids=None,
            external_contacts=[
                EmailContact(
                    name=user.get("first_name") or user["name"],
                    email=request_body.email,
                )
            ],
            template_name="reset_password",
            context={
                "user": {
                    "first_name": user.get("first_name"),
                    "user_name": user["name"],
                },
                # canonical host, same origin as the confirmation link (SEC-WS-65)
                "host": URL(str(product.base_url)).host,
                "success": ok,
                "link": link,
                "reason": failure_reason,
            },
            locale=get_locale_or_none(request),
        )

    # NOTE: Always same response: guideline #1
    translated_msg = translate_message(MSG_EMAIL_SENT, request).format(email=request_body.email)
    return flash_response(translated_msg, "INFO")


@routes.post(f"/{API_VTAG}/auth/change-password", name="auth_change_password")
@login_required
@handle_rest_requests_exceptions
async def change_password(request: web.Request):
    passwords = await parse_request_body_as(ChangePasswordBody, request)
    user_id = request[RQT_USERID_KEY]
    product: Product = products_web.get_current_product(request)
    settings: LoginSettingsForProduct = get_plugin_settings(request.app, product_name=product.name)
    _auth_service.check_password_length_or_raise(new_password=passwords.new.get_secret_value(), settings=settings)

    user = await _auth_service.get_user_or_none(request.app, user_id=user_id)

    try:
        await _auth_service.check_authorized_user_credentials(
            request.app,
            user=user,
            password=passwords.current.get_secret_value(),
            product=product,
        )
    except WrongPasswordError as err:
        raise web.HTTPUnprocessableEntity(text=MSG_WRONG_PASSWORD) from err

    await _auth_service.update_user_password(
        request.app,
        user_id=user_id,
        current_password=passwords.current.get_secret_value(),
        new_password=passwords.new.get_secret_value(),
        verify_current_password=False,
    )

    return flash_response(translate_message(MSG_PASSWORD_CHANGED, request))
