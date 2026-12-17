from common_library.errors_classes import OsparcErrorMixin


class BaseChatbotError(OsparcErrorMixin, Exception):
    """Base exception for chatbot errors"""


class NoResponseFromChatbotError(BaseChatbotError):
    msg_template = "No response received from chatbot for chat completion {chat_completion_id}"
