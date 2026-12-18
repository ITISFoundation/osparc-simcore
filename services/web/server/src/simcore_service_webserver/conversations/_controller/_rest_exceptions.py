"""Defines the different exceptions that may arise in the catalog subpackage"""

import logging

from common_library.user_messages import user_message
from servicelib.aiohttp import status

from ...exception_handling import (
    ExceptionToHttpErrorMap,
    HttpErrorInfo,
    exception_handling_decorator,
    to_exceptions_handlers_map,
)
from ..errors import (
    ConversationErrorNotFoundError,
    ConversationHandledBySupportTeamError,
    ConversationMessageErrorNotFoundError,
    ConversationUnsupportedTypeError,
)

_logger = logging.getLogger(__name__)


_TO_HTTP_ERROR_MAP: ExceptionToHttpErrorMap = {
    ConversationErrorNotFoundError: HttpErrorInfo(
        status.HTTP_404_NOT_FOUND,
        user_message(
            "Conversation not found.",
            _version=1,
        ),
    ),
    ConversationMessageErrorNotFoundError: HttpErrorInfo(
        status.HTTP_404_NOT_FOUND,
        user_message(
            "Conversation not found.",
            _version=1,
        ),
    ),
    ConversationUnsupportedTypeError: HttpErrorInfo(
        status.HTTP_400_BAD_REQUEST,
        user_message(
            "Unsupported conversation type.",
            _version=1,
        ),
    ),
    ConversationHandledBySupportTeamError: HttpErrorInfo(
        status.HTTP_409_CONFLICT,
        # Deliberately not user_message(): this is a control signal for the client, which
        # must drop its "chatbot is thinking" state silently. An unregistered template is
        # left untranslated by the gettext lookup.
        "Chatbot will not answer while a support team member is handling this conversation.",
    ),
}


_handle_exceptions = exception_handling_decorator(to_exceptions_handlers_map(_TO_HTTP_ERROR_MAP))
