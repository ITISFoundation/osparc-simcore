# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable
# pylint: disable=too-many-arguments
# pylint: disable=too-many-statements


import json

import pytest
import respx
from aiohttp import web
from aiohttp.test_utils import TestClient
from faker import Faker
from pytest_simcore.helpers.typing_env import EnvVarsDict
from simcore_service_webserver.chatbot._client import (
    Message,
    ResponseMessage,
    get_chatbot_rest_client,
)
from simcore_service_webserver.chatbot.exceptions import ChatbotNotSetupError
from simcore_service_webserver.chatbot.settings import ChatbotSettings

pytest_simcore_core_services_selection = [
    "postgres",
    "redis",
    "rabbit",
]


async def test_chatbot_client(
    app_environment: EnvVarsDict,
    client: TestClient,
    mocked_chatbot_api: respx.MockRouter,
    faker: Faker,
):
    assert client.app

    settings = ChatbotSettings.create_from_envs()
    assert settings.CHATBOT_HOST
    assert settings.CHATBOT_PORT

    chatbot_client = get_chatbot_rest_client(client.app)
    assert chatbot_client

    user_msg = Message(role="user", content=faker.sentence())
    developer_msg = Message(role="developer", content=faker.sentence())
    output = await chatbot_client.send(messages=[user_msg, developer_msg])
    assert isinstance(output, ResponseMessage)
    assert output.content == "42"
    _ = json.loads(mocked_chatbot_api.calls[0].request.content.decode())


def test_get_chatbot_rest_client_requires_setup():
    """An application that never ran setup_chatbot_rest_client has no client to hand
    out. It must raise the chatbot error, not a bare KeyError on the application key.
    """
    unsetup_app = web.Application()
    with pytest.raises(ChatbotNotSetupError) as exc_info:
        get_chatbot_rest_client(unsetup_app)

    assert "not initialized" in str(exc_info.value)
