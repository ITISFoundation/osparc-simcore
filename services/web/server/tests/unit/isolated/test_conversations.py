from datetime import UTC, datetime, timedelta
from typing import Final

import pytest
from models_library.conversations import (
    ConversationGetDB,
    ConversationMessageType,
    ConversationType,
)
from simcore_postgres_database.models.conversation_messages import (
    ConversationMessageType as PostgresConversationMessageType,
)
from simcore_postgres_database.models.conversations import (
    ConversationType as PostgresConversationType,
)
from simcore_service_webserver.conversations._conversation_service import (
    is_support_team_member_present,
)


async def _test_conversation_enums():
    assert [member.value for member in ConversationType] == [member.value for member in PostgresConversationType]
    assert [member.value for member in ConversationMessageType] == [
        member.value for member in PostgresConversationMessageType
    ]


_NOW: Final[datetime] = datetime(2026, 1, 1, 12, tzinfo=UTC)
_QUIET_TIME: Final[timedelta] = timedelta(minutes=30)


def _conversation_with_support_team_message_at(
    last_support_team_member_message_at: datetime | None,
) -> ConversationGetDB:
    return ConversationGetDB.model_validate(
        {
            **ConversationGetDB.model_json_schema()["examples"][0],
            "last_support_team_member_message_at": last_support_team_member_message_at,
        }
    )


@pytest.mark.parametrize(
    "last_support_team_member_message_at,expected",
    [
        pytest.param(None, False, id="support-never-wrote"),
        pytest.param(_NOW - timedelta(minutes=1), True, id="just-replied"),
        pytest.param(_NOW - _QUIET_TIME + timedelta(seconds=1), True, id="inside-the-quiet-time"),
        pytest.param(_NOW - _QUIET_TIME, False, id="quiet-time-elapsed"),
        pytest.param(_NOW - 2 * _QUIET_TIME, False, id="long-ago"),
        pytest.param(_NOW + timedelta(seconds=1), True, id="clock-skew-ahead-of-app"),
    ],
)
def test_is_support_team_member_present(
    last_support_team_member_message_at: datetime | None,
    expected: bool,
):
    conversation = _conversation_with_support_team_message_at(last_support_team_member_message_at)
    assert is_support_team_member_present(conversation, now=_NOW, quiet_time=_QUIET_TIME) is expected, (
        f"{last_support_team_member_message_at=}"
    )
