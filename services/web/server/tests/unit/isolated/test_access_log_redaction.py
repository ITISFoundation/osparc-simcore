# pylint: disable=redefined-outer-name

import logging
from typing import Any, Final

import pytest
from simcore_service_webserver.log import (
    attach_access_log_confirmation_code_redaction,
    redact_confirmation_codes,
)

_GUNICORN_DEFAULT_ACCESS_LOG_FORMAT: Final[str] = '%(h)s %(l)s %(u)s %(t)s "%(r)s" %(s)s %(b)s "%(f)s" "%(a)s"'


@pytest.mark.parametrize(
    "access_log_text,expected_text",
    [
        pytest.param(
            "GET /v0/auth/confirmation/12345 HTTP/1.1",
            "GET /v0/auth/confirmation/*** HTTP/1.1",
            id="confirmation_path",
        ),
        pytest.param(
            "POST /v0/auth/reset-password/abcdef123456 HTTP/1.1",
            "POST /v0/auth/reset-password/*** HTTP/1.1",
            id="reset_password_path",
        ),
        pytest.param(
            "GET /v0/auth/login?code=12345 HTTP/1.1",
            "GET /v0/auth/login?code=*** HTTP/1.1",
            id="code_query_param",
        ),
        pytest.param(
            "GET /v0/auth/login?code=12345&next=%2F HTTP/1.1",
            "GET /v0/auth/login?code=***&next=%2F HTTP/1.1",
            id="code_query_param_before_other_params",
        ),
        pytest.param(
            "GET /v0/auth/login?next=%2F&code=12345 HTTP/1.1",
            "GET /v0/auth/login?next=%2F&code=*** HTTP/1.1",
            id="code_ampersand_param",
        ),
        pytest.param(
            "code=12345&next=%2F",
            "code=***&next=%2F",
            id="code_first_in_bare_query_string",
        ),
        pytest.param(
            "GET /v0/auth/confirmation/12345?x=1 HTTP/1.1",
            "GET /v0/auth/confirmation/***?x=1 HTTP/1.1",
            id="code_path_with_query_after",
        ),
        pytest.param(
            '127.0.0.1 [t] "GET / HTTP/1.1" 200 0 "https://osparc.io/#reset-password?code=abc" "UA"',
            '127.0.0.1 [t] "GET / HTTP/1.1" 200 0 "https://osparc.io/#reset-password?code=***" "UA"',
            id="code_in_referer_fragment",
        ),
        pytest.param(
            '127.0.0.1 - [02/Dec/2026:12:00:00 +0000] "GET /v0/auth/confirmation/12345 HTTP/1.1" 302 0 "-" "curl/8.0"',
            '127.0.0.1 - [02/Dec/2026:12:00:00 +0000] "GET /v0/auth/confirmation/*** HTTP/1.1" 302 0 "-" "curl/8.0"',
            id="full_access_log_line",
        ),
        pytest.param(
            "GET /v0/auth/confirmation/*** HTTP/1.1",
            "GET /v0/auth/confirmation/*** HTTP/1.1",
            id="already_masked_is_unchanged",
        ),
        pytest.param(
            "GET /v0/projects/12345678-1234-1234-1234-123456789abc HTTP/1.1",
            "GET /v0/projects/12345678-1234-1234-1234-123456789abc HTTP/1.1",
            id="no_code_passthrough",
        ),
        pytest.param(
            "GET /v0/auth/confirmation HTTP/1.1",
            "GET /v0/auth/confirmation HTTP/1.1",
            id="route_without_code_segment_passthrough",
        ),
    ],
)
def test_request_line_code_redacted(access_log_text: str, expected_text: str):
    assert redact_confirmation_codes(access_log_text) == expected_text


def _make_gunicorn_atoms(code: str) -> dict[str, Any]:
    return {
        "h": "127.0.0.1",
        "l": "-",
        "u": "-",
        "t": "[02/Dec/2026:12:00:00 +0000]",
        "r": f"GET /v0/auth/confirmation/{code} HTTP/1.1",
        "s": "302",
        "b": "0",
        "f": "-",
        "a": "curl/8.0",
        "U": f"/v0/auth/confirmation/{code}",
        "q": f"code={code}",
    }


def test_gunicorn_access_record_atoms_are_redacted(caplog: pytest.LogCaptureFixture):
    attach_access_log_confirmation_code_redaction()
    code = "a1b2c3d4e5f6071829"
    atoms = _make_gunicorn_atoms(code)

    with caplog.at_level(logging.INFO, logger="gunicorn.access"):
        logging.getLogger("gunicorn.access").info(_GUNICORN_DEFAULT_ACCESS_LOG_FORMAT, atoms)

    messages = [record.getMessage() for record in caplog.records if record.name == "gunicorn.access"]
    assert len(messages) == 1
    assert code not in messages[0]
    assert '"GET /v0/auth/confirmation/*** HTTP/1.1" 302 0' in messages[0]


def test_gunicorn_referer_atom_is_redacted(caplog: pytest.LogCaptureFixture):
    attach_access_log_confirmation_code_redaction()
    code = "a1b2c3d4e5f6071829"
    atoms = _make_gunicorn_atoms(code)
    atoms["f"] = f"https://example.test/reset-password?code={code}"

    with caplog.at_level(logging.INFO, logger="gunicorn.access"):
        logging.getLogger("gunicorn.access").info(_GUNICORN_DEFAULT_ACCESS_LOG_FORMAT, atoms)

    messages = [record.getMessage() for record in caplog.records if record.name == "gunicorn.access"]
    assert len(messages) == 1
    assert code not in messages[0]
    assert '"https://example.test/reset-password?code=***"' in messages[0]


def test_access_log_filter_handles_tuple_wrapped_atoms():
    # a record whose atoms arrive wrapped in a one-element tuple, as produced by
    # logging versions that do not unwrap a single mapping argument
    attach_access_log_confirmation_code_redaction()
    code = "a1b2c3d4e5f6071829"
    atoms = _make_gunicorn_atoms(code)
    record = logging.LogRecord(
        name="gunicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=_GUNICORN_DEFAULT_ACCESS_LOG_FORMAT,
        args=(),
        exc_info=None,
    )
    record.args = (atoms,)

    assert logging.getLogger("gunicorn.access").filter(record)
    assert atoms["r"] == "GET /v0/auth/confirmation/*** HTTP/1.1"
    assert atoms["U"] == "/v0/auth/confirmation/***"
    assert atoms["q"] == "code=***"
