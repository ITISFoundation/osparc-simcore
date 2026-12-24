import secrets
import string
from collections.abc import Mapping
from typing import Annotated, Any, Final

from annotated_types import doc
from pydantic import SecretBytes, SecretStr, StrictInt, validate_call

MIN_PASSWORD_LENGTH = 30
_SAFE_SYMBOLS: Final[Annotated[str, doc("symbols chosen to limit parsing and escaping issues")]] = "!$%*+,-.:=?@^_~"
_ALPHABET: Final = string.digits + _SAFE_SYMBOLS + string.ascii_letters


def generate_password(length: int = MIN_PASSWORD_LENGTH) -> str:
    """Generates a random password; a `length` below MIN_PASSWORD_LENGTH is raised to it."""
    length = max(length, MIN_PASSWORD_LENGTH)
    return "".join(secrets.choice(_ALPHABET) for _ in range(length))


_MIN_SECRET_NUM_BYTES = 32


def generate_token_secret_key(nbytes: int = _MIN_SECRET_NUM_BYTES) -> str:
    """Generates `nbytes` random bytes in hex, like `openssl rand -hex <nbytes>`."""
    return secrets.token_hex(nbytes)


MIN_PASSCODE_LENGTH = 6


def generate_passcode(number_of_digits: int = MIN_PASSCODE_LENGTH) -> str:
    """Generates a numerical code of at least MIN_PASSCODE_LENGTH digits, zero-padded (e.g. "000100").

    NIST considers 6-digit one-time passwords acceptable for two-factor authentication.
    """
    number_of_digits = max(number_of_digits, MIN_PASSCODE_LENGTH)
    passcode = secrets.randbelow(10**number_of_digits)
    return f"{passcode}".zfill(number_of_digits)


def are_secrets_equal(got: str, expected: str) -> bool:
    """Constant-time evaluation of 'got == expected'"""
    return secrets.compare_digest(got.encode("utf8"), expected.encode("utf8"))


def validate_credentials(username: str, password: str, expected_username: str, expected_password: str) -> bool:
    username_matches = are_secrets_equal(username, expected=expected_username)
    password_matches = are_secrets_equal(password, expected=expected_password)
    return username_matches and password_matches


@validate_call
def secure_randint(start: StrictInt, end: StrictInt) -> int:
    """Generate a random integer between start (inclusive) and end (exclusive)."""
    if start >= end:
        msg = f"{start=} must be less than {end=}"
        raise ValueError(msg)

    diff = end - start
    return secrets.randbelow(diff) + start


_PLACEHOLDER: Final[str] = "*" * 8
_DEFAULT_SENSITIVE_KEYWORDS: Final[
    Annotated[
        set[str],
        doc("key-name substrings that mark a value as a credential"),
    ]
] = {
    "authorization",
    "cookie",
    "pass",
    "secret",
    "session",
    "token",
}


def _is_possibly_sensitive(name: str, sensitive_keywords: set[str]) -> bool:
    return any(k.lower() in name.lower() for k in sensitive_keywords)


def _mask_nested(value: Any, sensitive_keywords: set[str]) -> Any:
    if isinstance(value, Mapping):
        return mask_sensitive_data(value, extra_sensitive_keywords=sensitive_keywords)
    if isinstance(value, list):
        return [_mask_nested(item, sensitive_keywords) for item in value]
    if isinstance(value, SecretStr | SecretBytes):
        return _PLACEHOLDER
    return value


def mask_sensitive_data(data: Mapping[str, Any], *, extra_sensitive_keywords: set[str] | None = None) -> dict:
    """Returns a copy of `data` with credentials replaced by a placeholder, for logging.

    A value is a credential if it is a `SecretStr`/`SecretBytes` or its key contains, ignoring case,
    one of `_DEFAULT_SENSITIVE_KEYWORDS` or `extra_sensitive_keywords`. Nested dicts are always
    traversed; lists and other mappings are traversed only under non-sensitive keys.
    """
    sensitive_keywords = _DEFAULT_SENSITIVE_KEYWORDS | (extra_sensitive_keywords or set())
    masked_data: dict[str, Any] = {}
    for key, value in data.items():
        if isinstance(value, dict):
            masked_data[key] = mask_sensitive_data(value, extra_sensitive_keywords=sensitive_keywords)
        elif _is_possibly_sensitive(f"{key}", sensitive_keywords):
            masked_data[key] = _PLACEHOLDER
        else:
            masked_data[key] = _mask_nested(value, sensitive_keywords)

    return masked_data
