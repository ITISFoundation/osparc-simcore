import logging
from datetime import UTC, datetime, timedelta

from aiohttp import web
from aiohttp.web import RouteTableDef
from common_library.error_codes import create_error_code
from common_library.logging.logging_errors import create_troubleshooting_log_kwargs
from common_library.user_messages import user_message
from models_library.notifications import Channel
from servicelib.aiohttp import status
from servicelib.common_headers import X_FORWARDED_FOR
from servicelib.mimetype_constants import MIMETYPE_APPLICATION_JSON
from simcore_postgres_database.models.users import UserStatus

from ...._meta import API_VTAG
from ....invitations.api import is_service_invitation_code
from ....locale import get_locale_or_none, translate_message
from ....notifications import notifications_service
from ....notifications._models import EmailContact
from ....products import products_web
from ....products.models import Product
from ....session.access_policies_web import (
    on_success_grant_session_access_to,
    session_access_required,
)
from ....users import users_product_access_service
from ....utils import MINUTE
from ....utils_aiohttp import envelope_json_response
from ....utils_rate_limiting import global_rate_limit_route
from ....web_requests_validation import parse_request_body_as
from ....web_utils import envelope_response
from ... import (
    _auth_service,
    _login_throttle_service,
    _security_service,
    _twofa_service,
)
from ..._invitations_service import (
    ConfirmedInvitationData,
    check_and_consume_invitation,
    check_other_registrations,
    extract_email_from_invitation,
)
from ...constants import (
    CODE_2FA_SMS_CODE_REQUIRED,
    MAX_2FA_CODE_RESEND,
    MAX_2FA_CODE_TRIALS,
    MSG_2FA_CODE_SENT,
    MSG_2FA_UNAVAILABLE_AFTER_REGISTRATION,
    MSG_PHONE_REGISTER_2FA_REQUIRED,
    MSG_REGISTRATION_SUCCESS,
    MSG_UNAUTHORIZED_REGISTER_PHONE,
    MSG_WEAK_PASSWORD,
)
from ...errors import SendingVerificationEmailError, SendingVerificationSmsError
from ...settings import (
    LoginSettingsForProduct,
    get_plugin_settings,
)
from ._password_login_continuation import password_login_continuation
from ._rest_exceptions import create_resend_cooldown_error, handle_rest_requests_exceptions
from ._session_trusted_identity import clear_pending_2fa_email, get_trusted_login_email
from .registration_schemas import (
    InvitationCheck,
    InvitationInfo,
    RegisterBody,
    RegisterPhoneBody,
)

_logger = logging.getLogger(__name__)


routes = RouteTableDef()


@routes.post(
    f"/{API_VTAG}/auth/register/invitations:check",
    name="auth_check_registration_invitation",
)
@global_rate_limit_route(number_of_requests=30, interval_seconds=MINUTE)
@handle_rest_requests_exceptions
async def check_registration_invitation(request: web.Request):
    """
    Decrypts invitation and extracts associated email or
    returns None if is not an encrypted invitation (might be a database invitation).

    raises HTTPForbidden, HTTPServiceUnavailable
    """
    product: Product = products_web.get_current_product(request)
    settings: LoginSettingsForProduct = get_plugin_settings(request.app, product_name=product.name)

    # disabled -> None
    if not settings.LOGIN_REGISTRATION_INVITATION_REQUIRED:
        return envelope_json_response(InvitationInfo(email=None))

    # non-encrypted -> None
    # NOTE: that None is given if the code is the old type (and does not fail)
    check = await parse_request_body_as(InvitationCheck, request)
    if not is_service_invitation_code(code=check.invitation):
        return envelope_json_response(InvitationInfo(email=None))

    # extracted -> email
    email = await extract_email_from_invitation(request.app, invitation_code=check.invitation)
    return envelope_json_response(InvitationInfo(email=email))


async def _consume_invitation(
    request: web.Request,
    registration: RegisterBody,
    product: Product,
    settings: LoginSettingsForProduct,
) -> ConfirmedInvitationData | None:
    """Validates and consumes the registration invitation when required

    Returns None when the product disables invitations; two kinds of codes are
    accepted: encrypted ones issued by the `invitation` service, and the
    deprecated codes written by hand into the db confirmation table (these do
    not understand products).

    raises web.HTTPBadRequest, web.HTTPForbidden
    """
    if not settings.LOGIN_REGISTRATION_INVITATION_REQUIRED:
        return None

    invitation_code = registration.invitation
    if invitation_code is None:
        raise web.HTTPBadRequest(
            text=user_message("Registration requires a valid invitation code."),
            content_type=MIMETYPE_APPLICATION_JSON,
        )

    return await check_and_consume_invitation(
        invitation_code,
        product=product,
        guest_email=registration.email,
        app=request.app,
    )


@routes.post(f"/{API_VTAG}/auth/register", name="auth_register")
@on_success_grant_session_access_to(
    name="auth_register_phone",
    max_access_count=MAX_2FA_CODE_TRIALS,
)
@on_success_grant_session_access_to(
    name="auth_login_2fa",
    max_access_count=MAX_2FA_CODE_TRIALS,
)
@on_success_grant_session_access_to(
    name="auth_resend_2fa_code",
    max_access_count=MAX_2FA_CODE_RESEND,
)
@handle_rest_requests_exceptions
async def register(request: web.Request):
    """
    Starts user's registration by providing an email, password and
    invitation code (required by configuration).

    New accounts are created directly (no e-mail confirmation step) and granted
    login. An email that already exists authenticates with the submitted
    password and continues with the second factor when the product requires
    2FA (same flow as auth_login).
    """
    product: Product = products_web.get_current_product(request)
    settings: LoginSettingsForProduct = get_plugin_settings(request.app, product_name=product.name)

    registration = await parse_request_body_as(RegisterBody, request)

    await check_other_registrations(request.app, email=registration.email, current_product=product)

    # Check for weak passwords
    # This should strictly happen before invitation links are checked and consumed
    # So the invitation can be re-used with a stronger password.
    if len(registration.password.get_secret_value()) < settings.LOGIN_PASSWORD_MIN_LENGTH:
        raise web.HTTPUnauthorized(
            text=MSG_WEAK_PASSWORD.format(LOGIN_PASSWORD_MIN_LENGTH=settings.LOGIN_PASSWORD_MIN_LENGTH),
            content_type=MIMETYPE_APPLICATION_JSON,
        )

    user = await _auth_service.get_user_or_none(request.app, email=registration.email)
    new_account = user is None

    if user is not None:
        # an existing account authenticates with the submitted password and
        # nothing more, throttled exactly as in auth_login. this happens before
        # the invitation code is consumed, so a wrong password cannot burn it
        await _auth_service.authenticate_user(
            request.app,
            email=registration.email,
            password=registration.password.get_secret_value(),
            product=product,
            client_ip=_login_throttle_service.parse_client_ip(
                request.headers.get(X_FORWARDED_FOR), settings=settings.LOGIN_THROTTLE
            ),
        )

    # an invalid or missing code raises: nothing is created or granted before it
    invitation = await _consume_invitation(request, registration, product, settings)

    if new_account:
        account_expires_at: datetime | None = None  # = does not expire
        if invitation and invitation.trial_account_days:
            account_expires_at = datetime.now(UTC) + timedelta(invitation.trial_account_days)
        user = await _auth_service.create_user(
            request.app,
            email=registration.email,
            password=registration.password.get_secret_value(),
            status_upon_creation=UserStatus.ACTIVE,
            expires_at=account_expires_at,
        )
    elif invitation and invitation.trial_account_days:
        # an existing account keeps the expiry set at creation: the invitation's
        # trial period cannot be applied to it
        _logger.info(
            "Invitation trial_account_days=%s not applied, an account already exists for %s",
            invitation.trial_account_days,
            registration.email,
        )

    assert user is not None  # nosec
    assert (  # nosec
        product.name == invitation.product if invitation and invitation.product else True
    )

    # an existing account is enrolled here, after the password check and before
    # the second factor below: the session, and with it any use of the product's
    # credits, still requires completing the second factor
    await users_product_access_service.grant_user_access_to_product(
        request.app,
        user_id=user["id"],
        product_name=product.name,
        extra_credits_in_usd=invitation.extra_credits_in_usd if invitation else None,
    )

    # Send welcome email: only a new account was registered by this request, an
    # existing one just authenticated
    if new_account:
        try:
            user_name = user.get("name") or registration.email.split("@")[0]
            first_name = user.get("first_name") or user_name
            await notifications_service.send_message_from_template(
                request.app,
                user_id=user["id"],
                product_name=product.name,
                channel=Channel.email,
                group_ids=None,
                external_contacts=[
                    EmailContact(
                        name=first_name,
                        email=registration.email,
                    ),
                ],
                template_name="registered",
                context={
                    "host": request.host or "osparc.io",
                    "user": {
                        "first_name": first_name,
                        "user_name": user_name,
                    },
                },
                locale=get_locale_or_none(request),
            )
        except Exception as exc:  # pylint: disable=broad-except
            _logger.exception(
                **create_troubleshooting_log_kwargs(
                    f"Failed to send 'registered' email to {registration.email}",
                    error=exc,
                    error_context={"user_id": user["id"], "email": registration.email},
                )
            )
            # Don't fail registration if email fails to send

    if not new_account:
        # existing account: continue with the second factor when required
        # (same flow as auth_login)
        try:
            return await password_login_continuation(request, user=user, product=product, settings=settings)
        except (SendingVerificationSmsError, SendingVerificationEmailError) as exc:
            # the invitation is consumed and the account enrolled, so a retry of
            # this route fails with 409: point the user to auth_login instead
            _logger.exception(
                **create_troubleshooting_log_kwargs(
                    f"Failed to send the 2FA code to {registration.email} after enrolling it in {product.name}",
                    error=exc,
                    error_context={"user_id": user["id"], "product_name": product.name},
                )
            )
            raise web.HTTPServiceUnavailable(
                text=translate_message(MSG_2FA_UNAVAILABLE_AFTER_REGISTRATION, request),
                content_type=MIMETYPE_APPLICATION_JSON,
            ) from exc

    # NOTE: Account is created directly (no confirmation step): user does not need to type its password.
    # an abandoned earlier login may have left a pending email: drop it so
    # that it cannot shadow this new account
    await clear_pending_2fa_email(request)
    return await _security_service.login_granted_response(
        request,
        user=user,
        message=translate_message(MSG_REGISTRATION_SUCCESS, request).format(email=registration.email),
    )


@routes.post(f"/{API_VTAG}/auth/verify-phone-number", name="auth_register_phone")
@session_access_required(
    name="auth_register_phone",
    unauthorized_reason=MSG_UNAUTHORIZED_REGISTER_PHONE,
)
@on_success_grant_session_access_to(
    name="auth_phone_confirmation",
    max_access_count=MAX_2FA_CODE_TRIALS,
)
@on_success_grant_session_access_to(
    name="auth_resend_2fa_code",
    max_access_count=MAX_2FA_CODE_RESEND,
)
@handle_rest_requests_exceptions
async def register_phone(request: web.Request):
    """
    Submits phone registration
    - sends a code
    - registration is completed requesting to 'phone_confirmation' route with the code received
    """
    product: Product = products_web.get_current_product(request)
    settings: LoginSettingsForProduct = get_plugin_settings(request.app, product_name=product.name)

    if not settings.LOGIN_2FA_REQUIRED:
        raise web.HTTPServiceUnavailable(
            text="Phone registration is not available",
            content_type=MIMETYPE_APPLICATION_JSON,
        )

    registration = await parse_request_body_as(RegisterPhoneBody, request)

    trusted = await get_trusted_login_email(request, unauthorized_reason=MSG_UNAUTHORIZED_REGISTER_PHONE)
    user = await _auth_service.get_user_or_none(request.app, email=trusted.email)
    if user is None:
        raise web.HTTPUnauthorized(text=MSG_UNAUTHORIZED_REGISTER_PHONE)

    if not trusted.fully_authenticated and (user["phone"] or not trusted.phone_registration_allowed):
        # a login that has not passed 2FA may register a phone number only when
        # auth_login asked for one (SMS account without a phone number); changing
        # an existing phone number, or moving an email-2FA account to SMS, first
        # requires the second factor
        raise web.HTTPUnauthorized(text=MSG_PHONE_REGISTER_2FA_REQUIRED)

    assert settings.LOGIN_2FA_REQUIRED  # nosec
    assert settings.LOGIN_TWILIO  # nosec
    if not product.twilio_messaging_sid:
        _logger.error(
            "Messaging SID is not configured for product '%s'. Update product's twilio_messaging_sid in database.",
            product.name,
        )
        raise web.HTTPServiceUnavailable(
            text="Currently we cannot register phone numbers",
            content_type=MIMETYPE_APPLICATION_JSON,
        )

    # register_phone sends the SMS through the same per-account cooldown as
    # the code resend, since both deliver an SMS to this account; a failed
    # delivery releases the window this request armed
    async with _twofa_service.resend_cooldown(
        request.app,
        user_email=trusted.email,
        channel="SMS",
        cooldown_in_seconds=settings.LOGIN_2FA_CODE_RESEND_COOLDOWN_SEC,
    ) as cooldown:
        if cooldown.retry_after_s is not None:
            raise create_resend_cooldown_error(cooldown.retry_after_s)

        try:
            code = await _twofa_service.create_2fa_code(
                app=request.app,
                user_email=trusted.email,
                expiration_in_seconds=settings.LOGIN_2FA_CODE_EXPIRATION_SEC,
            )
            await _twofa_service.send_sms_code(
                request.app,
                phone_number=registration.phone,
                code=code,
                twilio_auth=settings.LOGIN_TWILIO,
                twilio_messaging_sid=product.twilio_messaging_sid,
                twilio_alpha_numeric_sender=product.twilio_alpha_numeric_sender_id,
                first_name=user["first_name"] or user["name"],
                locale=get_locale_or_none(request),
            )

            return envelope_response(
                # RegisterPhoneNextPage
                data={
                    "name": CODE_2FA_SMS_CODE_REQUIRED,
                    "parameters": {
                        "expiration_2fa": settings.LOGIN_2FA_CODE_EXPIRATION_SEC,
                    },
                    "message": MSG_2FA_CODE_SENT.format(
                        phone_number=_twofa_service.mask_phone_number(registration.phone)
                    ),
                    "level": "INFO",
                    "logger": "user",
                },
                status=status.HTTP_202_ACCEPTED,
            )

        except web.HTTPException:
            # keep its status; the cooldown context releases the window
            raise

        except Exception as err:  # pylint: disable=broad-except
            # Unhandled errors -> 503; the cooldown context releases the window
            error_code = create_error_code(err)
            user_error_msg = "Currently we cannot register phone numbers"

            _logger.exception(
                **create_troubleshooting_log_kwargs(
                    user_error_msg,
                    error=err,
                    error_code=error_code,
                    error_context={"request": request, "registration": registration},
                    tip="Check Twilio status and product's twilio_messaging_sid",
                )
            )

            raise web.HTTPServiceUnavailable(
                text=user_error_msg,
                content_type=MIMETYPE_APPLICATION_JSON,
            ) from err
