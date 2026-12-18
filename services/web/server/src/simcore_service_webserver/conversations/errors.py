from ..errors import WebServerBaseError


class ConversationError(WebServerBaseError, ValueError): ...


class ConversationErrorNotFoundError(ConversationError):
    msg_template = "Conversation {conversation_id} not found"


class ConversationMessageErrorNotFoundError(ConversationError):
    msg_template = "Conversation {conversation_id} message {message_id} not found"


class ConversationUnsupportedTypeError(ConversationError):
    msg_template = (
        "Conversation type '{conversation_type}' is not supported. Only 'support' type is currently supported"
    )


class ConversationHandledBySupportTeamError(ConversationError):
    msg_template = (
        "Chatbot stays quiet in conversation {conversation_id}: a support team member wrote "
        "there less than {quiet_time_in_minutes} minutes ago"
    )
