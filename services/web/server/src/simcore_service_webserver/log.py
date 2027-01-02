"""Configuration and utilities for service logging"""

import logging
import re
from collections.abc import Awaitable, Callable, MutableMapping
from contextlib import AsyncExitStack
from typing import Annotated, Any, Final

from aiodebug import log_slow_callbacks  # type: ignore[import-untyped]
from aiohttp import web
from aiohttp.log import access_logger
from annotated_types import doc
from servicelib.logging_utils import async_loggers
from servicelib.tracing import TracingConfig

from simcore_service_webserver.application_settings import ApplicationSettings

_NOISY_LOGGERS: Final[tuple[str, ...]] = (
    "engineio",
    "engineio.server",
    "inotify.adapters",
    "openapi_spec_validator",
    "servicelib.aiohttp.monitoring",
    "socketio",
    "socketio.server",
    "sqlalchemy.engine",
    "sqlalchemy",
)

_logger: Final = logging.getLogger(__name__)

type CleanupEvent = Callable[[web.Application], Awaitable[None]]

_GUNICORN_ACCESS_LOGGER_NAME: Final[str] = "gunicorn.access"

_REDACTED: Final[str] = "***"

_CODE_IN_PATH_PARAM: Final[
    Annotated[
        re.Pattern[str],
        doc(
            "confirmation code carried as the {code} path segment of "
            "GET /v0/auth/confirmation/{code} and POST /v0/auth/reset-password/{code}"
        ),
    ]
] = re.compile(r"(?P<route>/(?:confirmation|reset-password)/)[^/?#\s\"]+")

_CODE_IN_QUERY_PARAM: Final[
    Annotated[
        re.Pattern[str],
        doc(
            "confirmation code carried as a 'code' query or fragment parameter, "
            "including one starting a bare query string (gunicorn's 'q' atom)"
        ),
    ]
] = re.compile(r"(?P<separator>^|[?&#])code=[^&#\s\"]*")

_GUNICORN_CODE_ATOM_KEYS: Final[
    Annotated[
        tuple[str, ...],
        doc(
            "gunicorn access-log atoms that can carry a confirmation code: "
            "'r' request line, 'U' path, 'q' query string, 'f' referer"
        ),
    ]
] = ("r", "U", "q", "f")


def redact_confirmation_codes(text: str) -> str:
    """Masks one-time confirmation codes in a URL, request line, or access-log line

    Idempotent: re-masking an already-masked code returns the same text.
    """
    redacted = _CODE_IN_PATH_PARAM.sub(rf"\g<route>{_REDACTED}", text)
    return _CODE_IN_QUERY_PARAM.sub(rf"\g<separator>code={_REDACTED}", redacted)


class _AccessLogConfirmationCodeFilter(logging.Filter):
    """Masks confirmation codes in records emitted to the access loggers

    aiohttp's AccessLogger logs a fully-formatted line (record.msg, empty args).
    gunicorn's Log.access logs the raw format string and carries the request data in
    a per-request atoms mapping; logging passes it as record.args, unwrapped when it
    is a single Mapping and wrapped in a one-element tuple otherwise. The mapping is
    rewritten in place: gunicorn builds a fresh one per request.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_confirmation_codes(record.msg)
        _redact_code_atoms(record.args)
        return True


def _redact_code_atoms(args: object) -> None:
    atoms: MutableMapping[str, Any] | None = None
    if isinstance(args, MutableMapping):
        atoms = args
    elif isinstance(args, tuple) and len(args) == 1 and isinstance(args[0], MutableMapping):
        atoms = args[0]
    if atoms is None:
        return
    for key in _GUNICORN_CODE_ATOM_KEYS:
        value = atoms.get(key)
        if isinstance(value, str):
            atoms[key] = redact_confirmation_codes(value)


def attach_access_log_confirmation_code_redaction() -> None:
    """Adds the confirmation-code filter to the aiohttp and gunicorn access loggers

    Logger-level filters run for every record logged or propagated through these
    loggers. Safe to call repeatedly: the filter is attached at most once per logger.
    """
    for access_log in (access_logger, logging.getLogger(_GUNICORN_ACCESS_LOGGER_NAME)):
        if not any(isinstance(f, _AccessLogConfirmationCodeFilter) for f in access_log.filters):
            access_log.addFilter(_AccessLogConfirmationCodeFilter())


def setup_logging(app_settings: ApplicationSettings, tracing_config: TracingConfig) -> CleanupEvent:
    exit_stack = AsyncExitStack()
    exit_stack.enter_context(
        async_loggers(
            log_base_level=app_settings.log_level,
            noisy_loggers=_NOISY_LOGGERS,
            log_format_local_dev_enabled=app_settings.WEBSERVER_LOG_FORMAT_LOCAL_DEV_ENABLED,
            logger_filter_mapping=app_settings.WEBSERVER_LOG_FILTER_MAPPING,
            tracing_config=tracing_config,
        )
    )

    # Enforces same log-level to aiohttp & gunicorn access loggers
    #
    # NOTE: gunicorn access_log is hard-coded to INFO (SEE https://github.com/benoitc/gunicorn/blob/master/gunicorn/glogging.py#L200)
    # and the option passed through command line is for access_log.
    # Our changes in root do not affect this config because
    # they are not applied globally but only upon setup_logging ...
    #
    gunicorn_access_log = logging.getLogger(_GUNICORN_ACCESS_LOGGER_NAME)
    access_logger.setLevel(app_settings.log_level)
    gunicorn_access_log.setLevel(app_settings.log_level)

    attach_access_log_confirmation_code_redaction()

    if app_settings.AIODEBUG_SLOW_DURATION_SECS:
        # NOTE: Every task blocking > AIODEBUG_SLOW_DURATION_SECS secs is considered slow and logged as warning
        log_slow_callbacks.enable(abs(app_settings.AIODEBUG_SLOW_DURATION_SECS))

    async def _cleanup_event(app: web.Application) -> None:
        assert app  # nosec
        _logger.info("Cleaning up application resources")
        await exit_stack.aclose()

    return _cleanup_event
