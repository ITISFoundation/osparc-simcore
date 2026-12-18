from common_library.errors_classes import OsparcErrorMixin


class BaseChatbotError(OsparcErrorMixin, Exception): ...


class NoResponseFromChatbotError(BaseChatbotError):
    msg_template = "No response received from chatbot for chat completion {chat_completion_id}"


class ChatbotNotSetupError(BaseChatbotError):
    msg_template = "Chatbot is not usable since it is still not initialized"
