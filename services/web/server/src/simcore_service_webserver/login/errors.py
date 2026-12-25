from ..errors import WebServerBaseError


class LoginError(WebServerBaseError, ValueError): ...


class SendingVerificationSmsError(LoginError):
    msg_template = "Sending verification sms failed: {details}"


class SendingVerificationEmailError(LoginError):
    msg_template = "Sending verification email failed: {details}"


class WrongPasswordError(LoginError):
    msg_template = "Invalid password provided for user {user_id}"


class WeakPasswordError(LoginError):
    msg_template = "Password shorter than the minimum length of {LOGIN_PASSWORD_MIN_LENGTH} characters"


class LoginThrottledError(LoginError):
    msg_template = "Login throttled, retry after {retry_after_sec} sec"


class LoginThrottleUnavailableError(LoginError):
    msg_template = "Login throttle unavailable"


class InvitationCodeUnreadableError(LoginError):
    msg_template = "Invitation code is associated with data that does not validate"


class InvitationNotIssuedForThisProductError(LoginError):
    msg_template = "Invitation code was issued for product {product_name}, not the requested one"


class InvalidInvitationCodeError(LoginError):
    msg_template = "The provided code does not match any valid invitation"
