# pylint: disable=protected-access
# pylint: disable=redefined-outer-name
# pylint: disable=too-many-arguments
# pylint: disable=unused-argument
# pylint: disable=unused-variable


from types import MappingProxyType
from uuid import uuid4

import pytest
from pydantic import SecretBytes, SecretStr, ValidationError
from servicelib.utils_secrets import (
    _MIN_SECRET_NUM_BYTES,
    _PLACEHOLDER,
    MIN_PASSCODE_LENGTH,
    MIN_PASSWORD_LENGTH,
    are_secrets_equal,
    generate_passcode,
    generate_password,
    generate_token_secret_key,
    mask_sensitive_data,
    secure_randint,
    validate_credentials,
)


def test_generate_password():
    # NOT idempotent
    assert generate_password() != generate_password()

    # Avoids '"' so that we can save quoted passwords in envfiles without complications
    password = generate_password()
    assert '"' not in password

    # min length
    password = generate_password(length=MIN_PASSWORD_LENGTH + 2)
    assert len(password) == MIN_PASSWORD_LENGTH + 2

    password = generate_password(length=2)
    assert len(password) == MIN_PASSWORD_LENGTH

    password = generate_password(length=0)
    assert len(password) == MIN_PASSWORD_LENGTH


def test_generate_passcode():
    # NOT idempotent
    assert generate_passcode() != generate_passcode()

    # Avoids '"' so that we can save quoted passwords in envfiles without complications
    passcode = generate_passcode()
    assert '"' not in passcode

    # min length
    passcode = generate_passcode(number_of_digits=MIN_PASSCODE_LENGTH + 2)
    assert len(passcode) == MIN_PASSCODE_LENGTH + 2

    passcode = generate_passcode(number_of_digits=2)
    assert len(passcode) == MIN_PASSCODE_LENGTH

    passcode = generate_passcode(number_of_digits=0)
    assert len(passcode) == MIN_PASSCODE_LENGTH

    # passcode is a number
    assert int(generate_passcode()) >= 0


def test_compare_secrets():
    passcode = generate_passcode(100)
    assert not are_secrets_equal(got="foo", expected=passcode)
    assert are_secrets_equal(got=passcode, expected=passcode)


def test_generate_token_secrets():
    secret_key = generate_token_secret_key()
    assert len(secret_key) == 2 * _MIN_SECRET_NUM_BYTES


@pytest.mark.parametrize("start, end", [(1, 2), (1, 10), (99, 100)])
async def test_secure_randint(start: int, end: int):
    random_number = secure_randint(start, end)
    assert start <= random_number <= end


async def test_secure_randint_called_with_wrong_tuples():
    with pytest.raises(ValidationError):
        secure_randint(1.1, 2)  # pyright: ignore[reportArgumentType]  # wrong types on purpose


def test_mask_sensitive_data():

    # NOTE: any hasahble object can be a dict key
    uuid_obj = uuid4()
    other_obj = object()

    sensitive_data = {
        "username": "john_doe",
        "password": "sensitive_password",
        "details": {
            "secret_key": "super_secret_key",
            "nested": {"nested_password": "nested_sensitive_password"},
        },
        "credit-card": "12345",
        uuid_obj: other_obj,
    }

    masked_data = mask_sensitive_data(sensitive_data, extra_sensitive_keywords={"credit-card"})

    assert masked_data == {
        "username": "john_doe",
        "password": _PLACEHOLDER,
        "details": {
            "secret_key": _PLACEHOLDER,
            "nested": {"nested_password": _PLACEHOLDER},
        },
        "credit-card": _PLACEHOLDER,
        uuid_obj: other_obj,
    }


def test_mask_sensitive_data_masks_explicit_secret_values():
    sensitive_data = {
        "api_token": SecretStr("top-secret-token"),
        "payload": {
            "raw_bytes": SecretBytes(b"very-secret-bytes"),
        },
    }

    masked_data = mask_sensitive_data(sensitive_data)

    assert masked_data == {
        "api_token": _PLACEHOLDER,
        "payload": {
            "raw_bytes": _PLACEHOLDER,
        },
    }


def test_mask_sensitive_data_masks_http_credentials_by_default():
    masked_data = mask_sensitive_data(
        {
            "request_headers": {
                "Authorization": "Bearer eyJhbGciOiJIUzI1NiJ9",
                "Cookie": "_session_id_=gJAAAAAAR8L1Iztzv7aaWKNr5P5uNZav",
                "X-Client-Session-Id": "88da929d-60b3-4d24-ac1d-cfdeadbeef07a",
                "X-Simcore-Storage-File-Handle-Token": "file-handle-token",
                "Host": "s4l-lite.io",
                "X-Real-IP": "18.183.7.40",
            },
            "user_id": 42,
        }
    )

    assert masked_data == {
        "request_headers": {
            "Authorization": _PLACEHOLDER,
            "Cookie": _PLACEHOLDER,
            "X-Client-Session-Id": _PLACEHOLDER,
            "X-Simcore-Storage-File-Handle-Token": _PLACEHOLDER,
            "Host": "s4l-lite.io",
            "X-Real-IP": "18.183.7.40",
        },
        "user_id": 42,
    }


def test_mask_sensitive_data_descends_into_mappings_and_lists():
    masked_data = mask_sensitive_data(
        {
            "request_headers": MappingProxyType({"Cookie": "_session_id_=abc", "Host": "s4l-lite.io"}),
            "items": [{"password": "foo", "name": "bar"}, [SecretStr("foo")], "plain"],
            "tokens": ["foo"],
        }
    )

    assert masked_data == {
        "request_headers": {"Cookie": _PLACEHOLDER, "Host": "s4l-lite.io"},
        "items": [{"password": _PLACEHOLDER, "name": "bar"}, [_PLACEHOLDER], "plain"],
        "tokens": _PLACEHOLDER,
    }


@pytest.mark.parametrize(
    "username,password,expected",
    [
        ("testuser", "testpass", True),
        ("wronguser", "testpass", False),
        ("testuser", "wrongpass", False),
        ("wronguser", "wrongpass", False),
        ("", "testpass", False),
        ("testuser", "", False),
        ("", "", False),
        ("TestUser", "testpass", False),
        ("testuser", "TestPass", False),
    ],
)
def test_validate_credentials(username: str, password: str, expected: bool):
    result = validate_credentials(
        username,
        password,
        expected_username="testuser",
        expected_password="testpass",  # noqa: S106
    )
    assert result is expected


def test_validate_credentials_boundary_collision_prevention():
    result = validate_credentials(
        "test",
        "userpass",
        expected_username="testuser",
        expected_password="pass",  # noqa: S106
    )
    assert result is False

    result = validate_credentials(
        "testuser",
        "pass",
        expected_username="testuser",
        expected_password="pass",  # noqa: S106
    )
    assert result is True
