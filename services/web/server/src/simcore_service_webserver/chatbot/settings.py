from datetime import timedelta
from functools import cached_property
from typing import Literal

from aiohttp import web
from models_library.basic_types import PortInt
from pydantic import Field, PositiveInt
from pydantic_settings import SettingsConfigDict
from settings_library.base import BaseCustomSettings
from settings_library.utils_service import MixinServiceSettings, URLPart

from ..application_keys import APP_SETTINGS_APPKEY

_CHATBOT_ARCHITECTURE = Literal["simple_rag", "multi_query_rag", "simple_agentic_rag"]
_CHATBOT_MODELS = Literal["gpt-3.5-turbo", "gpt-4o-mini", "gpt-5.2", "gpt-4.1-nano", "gpt-6-luna"]


class ChatbotSettings(BaseCustomSettings, MixinServiceSettings):
    model_config = SettingsConfigDict(str_strip_whitespace=True, str_min_length=1)

    CHATBOT_HOST: str
    CHATBOT_PORT: PortInt
    CHATBOT_MODEL: _CHATBOT_MODELS
    CHATBOT_GRAPH_NAME: _CHATBOT_ARCHITECTURE
    CHATBOT_QUIET_AFTER_SUPPORT_MESSAGE_IN_MIN: PositiveInt = Field(
        default=30,
        description="Time a support team member's last message keeps the chatbot quiet",
    )

    @cached_property
    def base_url(self) -> str:
        # http://chatbot:8000
        return self._compose_url(
            prefix="CHATBOT",
            port=URLPart.REQUIRED,
            vtag=URLPart.EXCLUDE,
        )

    @cached_property
    def quiet_time_after_support_team_message(self) -> timedelta:
        """How long the newest support team member message keeps the chatbot out"""
        return timedelta(minutes=self.CHATBOT_QUIET_AFTER_SUPPORT_MESSAGE_IN_MIN)


def get_plugin_settings(app: web.Application) -> ChatbotSettings:
    settings = app[APP_SETTINGS_APPKEY].WEBSERVER_CHATBOT
    assert settings, "plugin.setup_chatbot not called?"  # nosec
    assert isinstance(settings, ChatbotSettings)  # nosec
    return settings


def get_quiet_time_after_support_team_message(app: web.Application) -> timedelta:
    """Zero when the chatbot is unconfigured: with no chatbot there is nothing to keep quiet."""
    settings = app[APP_SETTINGS_APPKEY].WEBSERVER_CHATBOT
    return timedelta() if settings is None else settings.quiet_time_after_support_team_message
