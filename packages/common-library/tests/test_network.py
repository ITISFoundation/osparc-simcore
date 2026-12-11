import pytest
from common_library.network import (
    extract_email_domain,
    is_ip_address,
    redact_url,
    redact_url_query,
    replace_email_parts,
)


@pytest.mark.parametrize(
    "host, expected",
    [
        ("127.0.0.1", True),
        ("::1", True),
        ("192.168.1.1", True),
        ("2001:0db8:85a3:0000:0000:8a2e:0370:7334", True),
        ("256.256.256.256", False),
        ("invalid_host", False),
        ("", False),
        ("1234:5678:9abc:def0:1234:5678:9abc:defg", False),
    ],
)
def test_is_ip_address(host: str, expected: bool):
    assert is_ip_address(host) == expected


@pytest.mark.parametrize(
    "url, expected",
    [
        # URLs without password - should remain unchanged
        ("https://example.com", "https://example.com"),
        ("http://localhost:8080", "http://localhost:8080"),
        ("https://user@example.com", "https://user@example.com"),
        ("ftp://example.com/path", "ftp://example.com/path"),
        (
            "https://example.com/path?query=value",
            "https://example.com/path?query=value",
        ),
        ("https://example.com/path#fragment", "https://example.com/path#fragment"),
        # URLs with password - should be redacted
        ("https://user:password@example.com", "https://user:***@example.com"),
        ("http://user:secret123@localhost:8080", "http://user:***@localhost:8080"),
        (
            "postgres://user:pass@db.example.com:5432/database",
            "postgres://user:***@db.example.com:5432/database",
        ),
        (
            "https://admin:supersecret@api.example.com/v1/endpoint",
            "https://admin:***@api.example.com/v1/endpoint",
        ),
        (
            "ftp://user:pwd@ftp.example.com/files",
            "ftp://user:***@ftp.example.com/files",
        ),
        ("amqp://admin:mysecret@rabbit:5672", "amqp://admin:***@rabbit:5672"),
        ("redis://:adminadmin@redis:6379/3", "redis://:***@redis:6379/3"),
        (
            "postgresql+asyncpg://user:pass@db.example.com:5432/database",
            "postgresql+asyncpg://user:***@db.example.com:5432/database",
        ),
        # URLs with password and query/fragment
        (
            "https://user:pass@example.com/path?query=value",
            "https://user:***@example.com/path?query=value",
        ),
        (
            "https://user:pass@example.com/path#fragment",
            "https://user:***@example.com/path#fragment",
        ),
        (
            "https://user:pass@example.com/path?query=value#fragment",
            "https://user:***@example.com/path?query=value#fragment",
        ),
        # URLs with password but no username (edge case)
        ("https://:password@example.com", "https://:***@example.com"),
        # URLs with special characters in password
        ("https://user:p@ss%40word@example.com", "https://user:***@example.com"),
        ("https://user:p:a:s:s@example.com", "https://user:***@example.com"),
        # Empty URL
        ("", ""),
        # Invalid URLs (should not crash)
        ("not-a-url", "not-a-url"),
    ],
)
def test_redact_url(url: str, expected: str):
    assert redact_url(url) == expected


@pytest.mark.parametrize(
    "url, expected",
    [
        # pre-signed links carry the credential in the query
        (
            "https://bucket.s3.amazonaws.com/key?X-Amz-Credential=AKID/20261211/us-east-1/s3/aws4_request&X-Amz-Signature=deadbeef",
            "https://bucket.s3.amazonaws.com/key",
        ),
        # path and fragment are kept, only the query is dropped
        ("https://host:8080/a/b?token=secret#frag", "https://host:8080/a/b#frag"),
        ("https://example.com/path", "https://example.com/path"),
        ("", ""),
        # values that are not URLs pass through unchanged
        ("/srv/data/file.txt", "/srv/data/file.txt"),
        (None, "None"),
    ],
)
def test_redact_url_query(url: object, expected: str):
    assert redact_url_query(url) == expected


def test_replace_email_local_valid():
    # Test with a valid email and new local part
    email = "Support Team <support@example.com>"
    new_local = "no-reply"
    expected = "No Reply <no-reply@example.com>"
    assert replace_email_parts(email, new_local) == expected


def test_replace_email_local_invalid_email():
    # Test with an invalid email format
    email = "invalid-email"
    new_local = "no-reply"
    with pytest.raises(ValueError, match="Invalid email address:"):
        replace_email_parts(email, new_local)


def test_replace_email_local_no_name():
    # Test with an email that has no display name
    email = "<user@example.com>"
    new_local = "alerts"
    expected = "alerts@example.com"
    assert replace_email_parts(email, new_local) == expected


def test_replace_email_local_no_name_no_autogen():
    # Test that display name is not auto-generated when original email has no display name
    email = "user@example.com"
    new_local = "no-reply"
    expected = "no-reply@example.com"
    assert replace_email_parts(email, new_local) == expected


def test_replace_email_local_with_hyphen():
    # Test with a new local part that contains a hyphen
    email = "Support Team <support@example.com>"
    new_local = "new-alerts"
    expected = "New Alerts <new-alerts@example.com>"
    assert replace_email_parts(email, new_local) == expected


def test_replace_email_local_with_custom_display_name():
    # Test with a custom display name override
    email = "Support Team <support@example.com>"
    new_local = "no-reply"
    new_display_name = "Custom Name"
    expected = "Custom Name <no-reply@example.com>"
    assert replace_email_parts(email, new_local, new_display_name) == expected


@pytest.mark.parametrize(
    "email, expected_domain",
    [
        ("user@example.com", "example.com"),
        ("user@sub.domain.org", "sub.domain.org"),
        ("name+tag@gmail.com", "gmail.com"),
    ],
)
def test_extract_email_domain(email: str, expected_domain: str):
    assert extract_email_domain(email) == expected_domain


def test_extract_email_domain_invalid():
    with pytest.raises(ValueError, match="Invalid email address"):
        extract_email_domain("no-at-sign")


def test_replace_email_local_with_empty_custom_display_name():
    # Test with an empty string as custom display name
    email = "Support Team <support@example.com>"
    new_local = "no-reply"
    new_display_name = ""
    expected = "no-reply@example.com"
    assert replace_email_parts(email, new_local, new_display_name) == expected
