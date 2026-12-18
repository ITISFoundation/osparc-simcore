# pylint: disable=protected-access
# pylint: disable=redefined-outer-name
# pylint: disable=too-many-arguments
# pylint: disable=unused-argument
# pylint: disable=unused-variable

from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import UUID

import pytest
from aiohttp.test_utils import TestClient
from models_library.conversations import (
    ConversationID,
    ConversationMessageType,
    ConversationPatchDB,
    ConversationUserType,
)
from models_library.users import UserID
from pytest_mock import MockerFixture, MockType
from pytest_simcore.helpers.assert_checks import assert_status
from pytest_simcore.helpers.monkeypatch_envs import setenvs_from_dict
from pytest_simcore.helpers.typing_env import EnvVarsDict
from pytest_simcore.helpers.webserver_login import UserInfoDict
from servicelib.aiohttp import status
from simcore_service_webserver.conversations import (
    _conversation_message_service,
    _conversation_repository,
    _conversation_service,
)
from simcore_service_webserver.db.models import UserRole
from simcore_service_webserver.products import products_service

pytest_simcore_core_services_selection = [
    "postgres",
    "redis",
    "rabbit",
]

_QUIET_TIME_IN_MIN: Final[int] = 30
_QUIET_TIME: Final[timedelta] = timedelta(minutes=_QUIET_TIME_IN_MIN)


@pytest.fixture
def app_environment(monkeypatch: pytest.MonkeyPatch, app_environment: EnvVarsDict) -> EnvVarsDict:
    """The quiet time is read from the chatbot settings, which with_dbs disables by default"""
    return app_environment | setenvs_from_dict(
        monkeypatch,
        {
            "WEBSERVER_CHATBOT": "{}",
            "CHATBOT_HOST": "chatbot",
            "CHATBOT_PORT": "8000",
            "CHATBOT_MODEL": "gpt-4o-mini",
            "CHATBOT_GRAPH_NAME": "simple_rag",
            "CHATBOT_QUIET_AFTER_SUPPORT_MESSAGE_IN_MIN": f"{_QUIET_TIME_IN_MIN}",
        },
    )


@pytest.fixture
def mocked_product(mocker: MockerFixture) -> MockType:
    """Product without FogBugz settings, so these tests never create a case"""
    mock = mocker.patch.object(products_service, "get_product")
    product = mocker.Mock()
    product.support_standard_group_id = 123
    product.support_chatbot_user_id = None
    product.support_assigned_fogbugz_project_id = None
    product.support_assigned_fogbugz_person_id = None
    mock.return_value = product
    return mock


@pytest.fixture
def mocked_notifications(mocker: MockerFixture) -> None:
    """Keeps the socketio fan-out and the support reply email out of these tests"""
    mocker.patch.object(_conversation_message_service, "_notify_conversation_message_created")
    mocker.patch.object(_conversation_message_service, "_notify_support_reply")


@pytest.fixture
def mocked_publishing_to_chatbot(mocker: MockerFixture) -> MockType:
    return mocker.patch.object(_conversation_message_service, "_trigger_chatbot_processing")


@pytest.fixture
async def conversation_id(client: TestClient) -> ConversationID:
    assert client.app
    url = client.app.router["list_conversations"].url_for()
    resp = await client.post(f"{url}", json={"name": "Chatbot quiet test", "type": "SUPPORT"})
    data, _ = await assert_status(resp, status.HTTP_201_CREATED)
    return UUID(data["conversationId"])


@pytest.mark.parametrize("user_role", [UserRole.USER])
@pytest.mark.parametrize(
    "conversation_user_type,is_chatbot_account,expect_quiet_time_stamped",
    [
        pytest.param(ConversationUserType.SUPPORT_USER, False, True, id="support-team-member"),
        pytest.param(ConversationUserType.SUPPORT_USER, True, False, id="chatbot-account-in-support-group"),
        pytest.param(ConversationUserType.REGULAR_USER, False, False, id="customer"),
        pytest.param(ConversationUserType.CHATBOT_USER, False, False, id="chatbot-reply"),
    ],
)
async def test_only_a_support_team_member_message_stamps_the_quiet_time(
    client: TestClient,
    logged_user: UserInfoDict,
    conversation_id: ConversationID,
    mocked_product: MockType,
    mocked_notifications: None,
    conversation_user_type: ConversationUserType,
    is_chatbot_account: bool,
    expect_quiet_time_stamped: bool,
):
    """A chatbot account enrolled in the support group must not take the conversation away
    from itself, so only a real support team member stamps the quiet time.
    """
    assert client.app
    sender_user_id = UserID(logged_user["id"])
    if is_chatbot_account:
        mocked_product.return_value.support_chatbot_user_id = sender_user_id

    conversation = await _conversation_service.get_conversation(
        client.app, conversation_id=conversation_id, project_uuid_or_none=None
    )

    await _conversation_message_service.create_support_message(
        client.app,
        product_name=conversation.product_name,
        user_id=sender_user_id,
        conversation_user_type=conversation_user_type,
        conversation=conversation,
        content="A message",
        type_=ConversationMessageType.MESSAGE,
    )

    updated = await _conversation_repository.get(client.app, conversation_id=conversation_id, project_uuid_or_none=None)
    if expect_quiet_time_stamped:
        assert updated.last_support_team_member_message_at is not None
    else:
        assert updated.last_support_team_member_message_at is None


@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_trigger_chatbot_refused_while_a_support_team_member_is_handling(
    client: TestClient,
    logged_user: UserInfoDict,
    conversation_id: ConversationID,
    mocked_product: MockType,
    mocked_notifications: None,
    mocked_publishing_to_chatbot: MockType,
):
    """The endpoint answers 409 while a support team member is replying, and lets the
    chatbot go back to work once the quiet time has passed.
    """
    assert client.app

    conversation_uuid = f"{conversation_id}"
    create_message_url = client.app.router["create_conversation_message"].url_for(conversation_id=conversation_uuid)
    resp = await client.post(f"{create_message_url}", json={"content": "How do I run this?", "type": "MESSAGE"})
    message_data, _ = await assert_status(resp, status.HTTP_201_CREATED)

    trigger_url = client.app.router["trigger_chatbot_processing"].url_for(
        conversation_id=conversation_uuid, message_id=message_data["messageId"]
    )

    async def _set_time_since_support_message(since: timedelta) -> None:
        await _conversation_repository.update(
            client.app,
            conversation_id=conversation_id,
            project_uuid_or_none=None,
            updates=ConversationPatchDB(
                last_support_team_member_message_at=datetime.now(UTC) - since,
            ),
        )

    # a support team member replied just now, so the chatbot stays out of it
    await _set_time_since_support_message(timedelta(0))

    resp = await client.post(f"{trigger_url}")
    await assert_status(resp, status.HTTP_409_CONFLICT)
    mocked_publishing_to_chatbot.assert_not_called()

    # nobody from the support team replied for longer than the quiet time
    await _set_time_since_support_message(2 * _QUIET_TIME)

    resp = await client.post(f"{trigger_url}")
    await assert_status(resp, status.HTTP_204_NO_CONTENT)
    assert mocked_publishing_to_chatbot.call_count == 1
