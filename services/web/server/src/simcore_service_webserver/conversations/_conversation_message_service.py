# pylint: disable=unused-argument

import logging
from datetime import UTC, datetime

from aiohttp import web
from common_library.logging.logging_errors import create_troubleshooting_log_kwargs
from models_library.basic_types import IDStr
from models_library.conversations import (
    ConversationGetDB,
    ConversationID,
    ConversationMessageGetDB,
    ConversationMessageID,
    ConversationMessagePatchDB,
    ConversationMessageType,
    ConversationPatchDB,
    ConversationStatus,
    ConversationUserType,
)
from models_library.notifications import Channel
from models_library.products import ProductName
from models_library.projects import ProjectID
from models_library.rabbitmq_messages import WebserverChatbotRabbitMessage
from models_library.rest_ordering import OrderBy, OrderDirection
from models_library.rest_pagination import PageTotalCount
from models_library.users import UserID

from ..application_keys import APP_SETTINGS_APPKEY
from ..chatbot.settings import get_quiet_time_after_support_team_message
from ..locale import get_user_locale
from ..notifications import notifications_service
from ..notifications._models import EmailContact
from ..products import products_service
from ..rabbitmq import get_rabbitmq_client
from ..resource_manager.resource_manager_service import is_user_connected
from ..users import users_service
from . import (
    _conversation_message_repository,
    _conversation_repository,
    _conversation_service,
)
from ._socketio import (
    notify_via_socket_conversation_message_created,
    notify_via_socket_conversation_message_deleted,
    notify_via_socket_conversation_message_updated,
)
from .errors import ConversationError, ConversationHandledBySupportTeamError

_logger = logging.getLogger(__name__)


async def _notify_conversation_message_created(
    app: web.Application,
    *,
    project_id_or_none: ProjectID | None,
    conversation_message: ConversationMessageGetDB,
    product_name: ProductName,
) -> None:
    if project_id_or_none:
        await notify_via_socket_conversation_message_created(
            app,
            recipients=await _conversation_service.get_recipients_from_project(app, project_id_or_none),
            project_id=project_id_or_none,
            conversation_message=conversation_message,
        )
    else:
        _conversation = await _conversation_service.get_conversation(
            app, conversation_id=conversation_message.conversation_id, project_uuid_or_none=None
        )
        _conversation_creator_user = await users_service.get_user_id_from_gid(
            app, primary_gid=_conversation.user_group_id
        )
        _product_group_users = await _conversation_service.get_recipients_from_product_support_group(
            app, product_name=product_name
        )
        await notify_via_socket_conversation_message_created(
            app,
            recipients=_product_group_users | {_conversation_creator_user},
            project_id=None,
            conversation_message=conversation_message,
        )


async def _notify_support_reply(
    app: web.Application,
    *,
    product_name: ProductName,
    conversation: ConversationGetDB,
    conversation_user_type: ConversationUserType,
    message_content: str,
    message_created_at: datetime,
    sender_user_id: UserID,
) -> None:
    product = products_service.get_product(app, product_name=product_name)
    conversation_url = f"{product.base_url}#/conversation/{conversation.conversation_id}"

    match conversation_user_type:
        case ConversationUserType.SUPPORT_USER:
            # Notify the conversation creator
            conversation_creator_user_id = await users_service.get_user_id_from_gid(
                app, primary_gid=conversation.user_group_id
            )

            # Check if user is online - if so, skip email (they already receive
            # the conversation:message:created socketio notification)
            try:
                user_is_online = await is_user_connected(app, conversation_creator_user_id)
            except Exception:  # pylint: disable=broad-except
                _logger.warning(
                    "Failed to check if user %s is connected, defaulting to offline",
                    conversation_creator_user_id,
                    exc_info=True,
                )
                user_is_online = False

            if user_is_online:
                _logger.info(
                    "User %s is online, skipping email notification for conversation %s "
                    "(user receives real-time socketio notification)",
                    conversation_creator_user_id,
                    conversation.conversation_id,
                )
                return

            recipient_user = await users_service.get_user(app, conversation_creator_user_id)
            recipient_name = (
                f"{recipient_user.get('first_name') or ''} {recipient_user.get('last_name') or ''}".strip()
                or recipient_user["email"]
            )
            # NOTE: user_id below is the sender (for task/owner attribution), not the recipient,
            # so the recipient's locale must be resolved explicitly rather than deduced from user_id.
            recipient_locale = await get_user_locale(app, user_id=conversation_creator_user_id)

            await notifications_service.send_message_from_template(
                app,
                user_id=sender_user_id,
                product_name=product_name,
                channel=Channel.email,
                group_ids=None,
                external_contacts=[EmailContact(name=recipient_name, email=recipient_user["email"])],
                template_name="support_reply",
                context={
                    "user": {
                        "first_name": recipient_user.get("first_name"),
                        "user_name": recipient_user.get("name"),
                    },
                    "conversation_name": conversation.name,
                    "conversation_url": conversation_url,
                    "message_content": message_content,
                    "message_created_at": message_created_at,
                },
                locale=recipient_locale,
            )


async def create_message_and_notify(
    app: web.Application,
    *,
    product_name: ProductName,
    user_id: UserID,
    project_id_or_none: ProjectID | None,
    conversation_id: ConversationID,
    # Creation attributes
    content: str,
    type_: ConversationMessageType,
) -> ConversationMessageGetDB:
    message = await _create_message(
        app,
        user_id=user_id,
        conversation_id=conversation_id,
        content=content,
        type_=type_,
    )
    await _notify_conversation_message_created(
        app,
        project_id_or_none=project_id_or_none,
        conversation_message=message,
        product_name=product_name,
    )
    return message


async def _create_message(
    app: web.Application,
    *,
    user_id: UserID,
    conversation_id: ConversationID,
    # Creation attributes
    content: str,
    type_: ConversationMessageType,
) -> ConversationMessageGetDB:
    _user_group_id = await users_service.get_user_primary_group_id(app, user_id=user_id)

    return await _conversation_message_repository.create(
        app,
        conversation_id=conversation_id,
        user_group_id=_user_group_id,
        content=content,
        type_=type_,
    )


async def _trigger_chatbot_processing(
    app: web.Application,
    conversation: ConversationGetDB,
    last_message_id: ConversationMessageID,
) -> None:
    """Triggers chatbot processing for a specific conversation."""
    rabbitmq_client = get_rabbitmq_client(app)
    message = WebserverChatbotRabbitMessage(
        conversation=conversation,
        last_message_id=last_message_id,
    )
    _logger.info(
        "Publishing chatbot processing message with conversation id %s and last message id %s.",
        conversation.conversation_id,
        last_message_id,
    )
    await rabbitmq_client.publish(message.channel_name, message)


async def create_support_message(
    app: web.Application,
    *,
    product_name: ProductName,
    user_id: UserID,
    conversation_user_type: ConversationUserType,
    conversation: ConversationGetDB,
    # Creation attributes
    content: str,
    type_: ConversationMessageType,
) -> ConversationMessageGetDB:
    # 1. Create message and notify

    match conversation_user_type:
        case ConversationUserType.REGULAR_USER:
            _is_read_by_user = True
            _is_read_by_support = False
        case ConversationUserType.SUPPORT_USER:
            _is_read_by_user = False
            _is_read_by_support = True
        case ConversationUserType.CHATBOT_USER:
            _is_read_by_user = False
            _is_read_by_support = False
        case _:
            msg = f"Unknown conversation user type: {conversation_user_type}"
            raise ConversationError(msg)

    product = products_service.get_product(app, product_name=product_name)
    # A chatbot account enrolled in the support group is still not a support team member:
    # its own reply must not take the conversation away from itself
    is_support_team_member = (
        conversation_user_type == ConversationUserType.SUPPORT_USER and user_id != product.support_chatbot_user_id
    )

    message = await _create_message(
        app,
        user_id=user_id,
        conversation_id=conversation.conversation_id,
        content=content,
        type_=type_,
    )
    # NOTE: Update conversation last modified (for frontend listing), read states, and auto-unarchive
    updates = ConversationPatchDB(
        is_read_by_user=_is_read_by_user,
        is_read_by_support=_is_read_by_support,
        last_message_created_at=message.created,
        status=ConversationStatus.ACTIVE,
    )
    if is_support_team_member:
        # Set only here: the repository update writes the fields that were set, so leaving
        # this out keeps a customer or chatbot reply from clearing the quiet timestamp
        updates.last_support_team_member_message_at = message.created

    await _conversation_repository.update(
        app,
        conversation_id=conversation.conversation_id,
        project_uuid_or_none=None,
        updates=updates,
    )

    await _notify_conversation_message_created(
        app,
        project_id_or_none=None,  # Support conversations don't use project_id,
        conversation_message=message,
        product_name=product_name,
    )

    # 2. Notify via email

    try:
        await _notify_support_reply(
            app,
            product_name=product_name,
            conversation=conversation,
            conversation_user_type=conversation_user_type,
            message_content=message.content,
            message_created_at=message.created,
            sender_user_id=user_id,
        )
    except Exception as err:  # pylint: disable=broad-except
        _logger.exception(
            **create_troubleshooting_log_kwargs(
                f"Failed to send support reply email notification for conversation {conversation.conversation_id}.",
                error=err,
                error_context={
                    "conversation_id": conversation.conversation_id,
                    "user_id": user_id,
                    "conversation_user_type": conversation_user_type,
                },
                tip="Check notification service availability and email configuration.",
            )
        )

    # 3. Create or reopen FogBugz case if applicable

    fogbugz_settings_or_none = app[APP_SETTINGS_APPKEY].WEBSERVER_FOGBUGZ
    _conversation_url = f"{product.base_url}#/conversation/{conversation.conversation_id}"

    if (
        product.support_standard_group_id is None
        or product.support_assigned_fogbugz_project_id is None
        or product.support_assigned_fogbugz_person_id is None
        or fogbugz_settings_or_none is None
    ):
        _logger.warning(
            "Support settings NOT available, so no need to create FogBugz case. Conversation ID: %s",
            conversation.conversation_id,
        )

    elif conversation.fogbugz_case_id is None:
        _logger.info(
            "Support settings available, FogBugz doesn't exists, creating FogBugz case for Conversation ID: %s",
            conversation.conversation_id,
        )
        assert product.support_assigned_fogbugz_project_id  # nosec

        try:
            await _conversation_service.create_fogbugz_case_for_support_conversation(
                app,
                conversation=conversation,
                user_id=user_id,
                message_content=message.content,
                conversation_url=_conversation_url,
                host=product.base_url.host or "unknown",
                product_support_assigned_fogbugz_project_id=product.support_assigned_fogbugz_project_id,
                fogbugz_url=str(fogbugz_settings_or_none.FOGBUGZ_URL),
            )
        except Exception as err:  # pylint: disable=broad-except
            _logger.exception(
                **create_troubleshooting_log_kwargs(
                    f"Failed to create support request FogBugz case for conversation {conversation.conversation_id}.",
                    error=err,
                    error_context={
                        "conversation": conversation,
                        "user_id": user_id,
                        "fogbugz_url": str(fogbugz_settings_or_none.FOGBUGZ_URL),
                    },
                    tip="Check conversation in the database and inform support team "
                    "(create Fogbugz case manually if needed).",
                )
            )
    else:
        _logger.info(
            "Support settings available, Fogbugz case exists but it is closed, so we need to reopen a FogBugz case. "
            "Conversation ID: %s",
            conversation.conversation_id,
        )
        assert product.support_assigned_fogbugz_project_id  # nosec
        assert product.support_assigned_fogbugz_person_id  # nosec
        assert conversation.fogbugz_case_id  # nosec

        try:
            await _conversation_service.reopen_fogbugz_case_for_support_conversation(
                app,
                case_id=conversation.fogbugz_case_id,
                conversation_url=_conversation_url,
                product_support_assigned_fogbugz_person_id=f"{product.support_assigned_fogbugz_person_id}",
            )
        except Exception as err:  # pylint: disable=broad-except
            _logger.exception(
                **create_troubleshooting_log_kwargs(
                    f"Failed to reopen support request FogBugz case for conversation {conversation.conversation_id}",
                    error=err,
                    error_context={
                        "conversation": conversation,
                        "user_id": user_id,
                        "fogbugz_url": str(fogbugz_settings_or_none.FOGBUGZ_URL),
                    },
                    tip="Check conversation in the database and corresponding Fogbugz case",
                )
            )

    return message


async def trigger_chatbot_processing(
    app: web.Application,
    *,
    product_name: ProductName,
    user_id: UserID,
    conversation_user_type: ConversationUserType,
    conversation: ConversationGetDB,
    message_id: ConversationMessageID,
) -> None:
    """Hands a conversation to the chatbot so it can answer the customer.

    Two guards make this a no-op, and the caller gets its 204 back: the actor is not a
    customer, or the message is no longer the latest one (the customer wrote again, and a
    newer trigger is on its way). Both mean there is nothing to answer, so there is
    nothing to tell the client.

    A support team member handling the conversation is a different case: the request is
    meaningful but refused, and the client has to react by dropping its "chatbot is
    thinking" state, so this one raises.

    Raises:
        ConversationHandledBySupportTeamError: a support team member answered recently,
            so the chatbot must stay out of a conversation a human is handling.
    """
    assert product_name  # nosec

    if conversation_user_type != ConversationUserType.REGULAR_USER:
        _logger.info(
            "Chatbot processing can only be triggered by regular users. "
            "Conversation ID: %s, User ID: %s, Conversation User Type: %s",
            conversation.conversation_id,
            user_id,
            conversation_user_type,
        )
        return  # no-op

    # Check if message is the last one in the conversation
    _, messages = await _conversation_message_repository.list_(
        app,
        conversation_id=conversation.conversation_id,
        offset=0,
        limit=1,
        order_by=OrderBy(field=IDStr("created"), direction=OrderDirection.DESC),  # Latest message first
    )
    if not messages or messages[0].message_id != message_id:
        _logger.info(
            "Chatbot processing can only be triggered for the last message in the conversation. "
            "Conversation ID: %s, Message ID: %s, Last Message ID: %s",
            conversation.conversation_id,
            message_id,
            messages[0].message_id if messages else "N/A",
        )
        return  # no-op

    quiet_time = get_quiet_time_after_support_team_message(app)
    if _conversation_service.is_support_team_member_present(
        conversation,
        now=datetime.now(UTC),
        quiet_time=quiet_time,
    ):
        raise ConversationHandledBySupportTeamError(
            conversation_id=conversation.conversation_id,
            user_id=user_id,
            quiet_time_in_minutes=int(quiet_time.total_seconds() // 60),
        )

    await _trigger_chatbot_processing(
        app,
        conversation=conversation,
        last_message_id=message_id,
    )


async def get_message(
    app: web.Application,
    *,
    conversation_id: ConversationID,
    message_id: ConversationMessageID,
) -> ConversationMessageGetDB:
    return await _conversation_message_repository.get(app, conversation_id=conversation_id, message_id=message_id)


async def update_message(
    app: web.Application,
    *,
    product_name: ProductName,
    project_id: ProjectID | None,
    conversation_id: ConversationID,
    message_id: ConversationMessageID,
    # Update attributes
    updates: ConversationMessagePatchDB,
) -> ConversationMessageGetDB:
    updated_message = await _conversation_message_repository.update(
        app,
        conversation_id=conversation_id,
        message_id=message_id,
        updates=updates,
    )

    if project_id:
        await notify_via_socket_conversation_message_updated(
            app,
            recipients=await _conversation_service.get_recipients_from_project(app, project_id),
            project_id=project_id,
            conversation_message=updated_message,
        )
    else:
        _conversation = await _conversation_service.get_conversation(
            app, conversation_id=conversation_id, project_uuid_or_none=None
        )
        _conversation_creator_user = await users_service.get_user_id_from_gid(
            app, primary_gid=_conversation.user_group_id
        )
        _product_group_users = await _conversation_service.get_recipients_from_product_support_group(
            app, product_name=product_name
        )
        await notify_via_socket_conversation_message_updated(
            app,
            recipients=_product_group_users | {_conversation_creator_user},
            project_id=None,
            conversation_message=updated_message,
        )

    return updated_message


async def delete_message(
    app: web.Application,
    *,
    product_name: ProductName,
    user_id: UserID,
    project_id: ProjectID | None,
    conversation_id: ConversationID,
    message_id: ConversationMessageID,
) -> None:
    await _conversation_message_repository.delete(
        app,
        conversation_id=conversation_id,
        message_id=message_id,
    )

    _user_group_id = await users_service.get_user_primary_group_id(app, user_id=user_id)

    if project_id:
        await notify_via_socket_conversation_message_deleted(
            app,
            recipients=await _conversation_service.get_recipients_from_project(app, project_id),
            user_group_id=_user_group_id,
            project_id=project_id,
            conversation_id=conversation_id,
            message_id=message_id,
        )
    else:
        _conversation = await _conversation_service.get_conversation(
            app, conversation_id=conversation_id, project_uuid_or_none=None
        )
        _conversation_creator_user = await users_service.get_user_id_from_gid(
            app, primary_gid=_conversation.user_group_id
        )
        _product_group_users = await _conversation_service.get_recipients_from_product_support_group(
            app, product_name=product_name
        )
        await notify_via_socket_conversation_message_deleted(
            app,
            recipients=_product_group_users | {_conversation_creator_user},
            user_group_id=_user_group_id,
            project_id=None,
            conversation_id=conversation_id,
            message_id=message_id,
        )


async def list_messages_for_conversation(
    app: web.Application,
    *,
    conversation_id: ConversationID,
    # pagination
    offset: int = 0,
    limit: int = 20,
    # ordering
    order_by: OrderBy | None = None,
) -> tuple[PageTotalCount, list[ConversationMessageGetDB]]:
    return await _conversation_message_repository.list_(
        app,
        conversation_id=conversation_id,
        offset=offset,
        limit=limit,
        order_by=order_by
        or OrderBy(
            field=IDStr("created"), direction=OrderDirection.DESC
        ),  # NOTE: Message should be ordered by creation date (latest first)
    )
