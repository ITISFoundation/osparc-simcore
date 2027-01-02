import logging
from typing import Annotated, Any, Final, Literal, Self

import httpx2
from aiohttp import web
from pydantic import BaseModel, Field, model_validator
from servicelib.aiohttp.tracing import TRACING_CONFIG_KEY
from servicelib.mimetype_constants import MIMETYPE_APPLICATION_JSON
from servicelib.tracing import TracingConfig, setup_httpx_client_tracing

from .exceptions import ChatbotNotSetupError, NoResponseFromChatbotError
from .settings import ChatbotSettings, get_plugin_settings

_logger = logging.getLogger(__name__)


class ResponseMessage(BaseModel):
    content: str


class ResponseItem(BaseModel):
    index: int  # 0-based index of the response
    message: ResponseMessage


class ChatResponse(BaseModel):
    id: str  # unique identifier for the chat response
    choices: Annotated[list[ResponseItem], Field(description="Answer from the chatbot")]


class Participant(BaseModel):
    """Whoever or whatever produces a message: a person, a model, an application.

    A role says how the model treats a message, not who wrote it; the name does.
    See GLOSSARY.md § Chatbot Support Conversation.
    """

    role: Literal["user", "assistant", "developer"]
    name: Annotated[str | None, Field(description="Optional name of the participant")] = None

    @model_validator(mode="after")
    def check_name_requires_user_role(self) -> Self:
        if self.name is not None and self.role != "user":
            msg = "Currently the chatbot only supports name for the user role"
            raise ValueError(msg)
        return self


class Message(Participant):
    """One entry in a conversation: what was said, by whom.

    See GLOSSARY.md § Chatbot Support Conversation.
    """

    content: Annotated[str, Field(description="Content of the message")]


class ChatbotRestClient:
    def __init__(self, chatbot_settings: ChatbotSettings, tracing_config: TracingConfig) -> None:
        self._client = httpx2.AsyncClient()
        if tracing_config.tracing_enabled:
            setup_httpx_client_tracing(client=self._client, tracing_config=tracing_config)
        self._chatbot_settings = chatbot_settings

    async def get_settings(self) -> dict[str, Any]:
        """Fetches chatbot settings"""
        url = httpx2.URL(self._chatbot_settings.base_url).join("/v1/chat/settings")

        async def _request() -> httpx2.Response:
            return await self._client.get(url)

        try:
            response = await _request()
            response.raise_for_status()
            response_data: dict[str, Any] = response.json()
            return response_data
        except Exception:
            _logger.error(  # noqa: TRY400
                "Failed to fetch chatbot settings from %s", url
            )
            raise

    async def send(self, messages: list[Message]) -> ResponseMessage:
        """Send a list of messages to the chatbot and returns the chatbot's response message."""
        url = httpx2.URL(self._chatbot_settings.base_url).join("/v1/chat/completions")

        async def _request() -> httpx2.Response:
            return await self._client.post(
                url,
                json={
                    "messages": [msg.model_dump(mode="json", exclude_none=True) for msg in messages],
                    "model": self._chatbot_settings.CHATBOT_MODEL,
                    "metadata": {
                        "graph_name": self._chatbot_settings.CHATBOT_GRAPH_NAME,
                    },
                },
                headers={
                    "Content-Type": MIMETYPE_APPLICATION_JSON,
                    "Accept": MIMETYPE_APPLICATION_JSON,
                },
                timeout=httpx2.Timeout(60.0),
            )

        try:
            response = await _request()
            response.raise_for_status()
            chat_response = ChatResponse.model_validate(response.json())
        except Exception:
            _logger.error(  # noqa: TRY400
                "Failed to ask question to chatbot at %s", url
            )
            raise

        if len(chat_response.choices) == 0:
            raise NoResponseFromChatbotError(chat_completion_id=chat_response.id)
        return chat_response.choices[0].message


_APPKEY: Final = web.AppKey(ChatbotRestClient.__name__, ChatbotRestClient)


async def setup_chatbot_rest_client(app: web.Application) -> None:
    chatbot_settings = get_plugin_settings(app)
    tracing_config = app[TRACING_CONFIG_KEY]

    client = ChatbotRestClient(chatbot_settings=chatbot_settings, tracing_config=tracing_config)

    app[_APPKEY] = client

    # Add cleanup on app shutdown
    async def cleanup_chatbot_client(app: web.Application) -> None:
        if client := app.get(_APPKEY):
            await client._client.aclose()  # pylint: disable=protected-access  # noqa: SLF001

    app.on_cleanup.append(cleanup_chatbot_client)


def get_chatbot_rest_client(app: web.Application) -> ChatbotRestClient:
    if (client := app.get(_APPKEY)) is None:
        raise ChatbotNotSetupError
    return client
