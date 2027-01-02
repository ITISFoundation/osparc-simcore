import contextlib
import logging
from typing import Annotated, Any, Final

import sqlalchemy as sa
from aiohttp import web
from annotated_types import doc
from common_library.gettext_support import SupportedLocale
from common_library.users_enums import UserRole
from models_library.groups import GroupID
from models_library.products import ProductName
from models_library.users import (
    MyProfile,
    UserBillingDetails,
    UserID,
    UserIDAdapter,
    UserNameID,
    UserPermission,
)
from pydantic import TypeAdapter, ValidationError
from simcore_postgres_database.models.groups import groups, user_to_groups
from simcore_postgres_database.models.products import products
from simcore_postgres_database.models.users import UserStatus, users
from simcore_postgres_database.utils_groups_extra_properties import (
    GroupExtraPropertiesNotFoundError,
    GroupExtraPropertiesRepo,
)
from simcore_postgres_database.utils_repos import (
    pass_or_acquire_connection,
    transaction_context,
)
from simcore_postgres_database.utils_users import (
    UsersRepo,
    generate_alternative_username,
    is_public,
    visible_user_profile_cols,
)
from sqlalchemy import delete
from sqlalchemy.engine.row import Row
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from ..db.plugin import get_asyncpg_engine
from ._models import FullNameDict
from .errors import (
    BillingDetailsNotFoundError,
    UserNameDuplicateError,
    UserNotFoundError,
)

_logger = logging.getLogger(__name__)


def _parse_as_user(user_id: Any) -> UserID:
    try:
        return UserIDAdapter.validate_python(user_id)
    except ValidationError as err:
        raise UserNotFoundError(user_id=user_id) from err


def _public_user_cols(caller_id: int):
    return (
        # Fits PublicUser model
        users.c.id.label("user_id"),
        *visible_user_profile_cols(caller_id, username_label="user_name"),
        users.c.primary_gid.label("group_id"),
    )


#
#  PUBLIC User
#


async def get_public_user(
    engine: AsyncEngine,
    connection: AsyncConnection | None = None,
    *,
    caller_id: UserID,
    user_id: UserID,
):
    query = sa.select(*_public_user_cols(caller_id=caller_id)).where(users.c.id == user_id)

    async with pass_or_acquire_connection(engine, connection) as conn:
        result = await conn.execute(query)
        user = result.first()
        if not user:
            raise UserNotFoundError(user_id=user_id)
        return user


async def search_public_user(
    engine: AsyncEngine,
    connection: AsyncConnection | None = None,
    *,
    caller_id: UserID,
    product_name: ProductName,
    search_pattern: str,
    limit: int,
) -> list:
    _pattern = f"%{search_pattern}%"

    # Only return users who belong to the current product's group
    in_product_subq = (
        sa.select(sa.literal(1))
        .select_from(user_to_groups.join(products, products.c.group_id == user_to_groups.c.gid))
        .where((user_to_groups.c.uid == users.c.id) & (products.c.name == product_name))
        .exists()
    )

    query = (
        sa.select(*_public_user_cols(caller_id=caller_id))
        .where(
            in_product_subq
            & (users.c.status == UserStatus.ACTIVE)
            & (
                (is_public(users.c.privacy_hide_username, caller_id) & users.c.name.ilike(_pattern))
                | (is_public(users.c.privacy_hide_email, caller_id) & users.c.email.ilike(_pattern))
                | (
                    is_public(users.c.privacy_hide_fullname, caller_id)
                    & (users.c.first_name.ilike(_pattern) | users.c.last_name.ilike(_pattern))
                )
            )
        )
        .limit(limit)
    )

    async with pass_or_acquire_connection(engine, connection) as conn:
        result = await conn.stream(query)
        return [got async for got in result]


async def get_user_or_raise(
    engine: AsyncEngine,
    connection: AsyncConnection | None = None,
    *,
    user_id: UserID,
    return_column_names: list[str] | None = None,
) -> dict[str, Any]:
    if not return_column_names:  # None or empty list, returns all
        return_column_names = list(users.columns.keys())

    assert return_column_names is not None  # nosec
    assert set(return_column_names).issubset(users.columns.keys())  # nosec

    query = sa.select(*(users.columns[name] for name in return_column_names)).where(users.c.id == user_id)

    async with pass_or_acquire_connection(engine, connection) as conn:
        result = await conn.execute(query)
        row = result.first()
        if row is None:
            raise UserNotFoundError(user_id=user_id)

        user: dict[str, Any] = row._asdict()
        return user


async def get_user_primary_group_id(
    engine: AsyncEngine,
    connection: AsyncConnection | None = None,
    *,
    user_id: UserID,
) -> GroupID:
    async with pass_or_acquire_connection(engine, connection) as conn:
        primary_gid: GroupID | None = await conn.scalar(
            sa.select(
                users.c.primary_gid,
            ).where(users.c.id == user_id)
        )
        if primary_gid is None:
            raise UserNotFoundError(user_id=user_id)
        return primary_gid


async def get_user_language(
    engine: AsyncEngine,
    connection: AsyncConnection | None = None,
    *,
    user_id: UserID,
) -> Annotated[
    SupportedLocale | None,
    doc("The user's persisted language, or None if never set"),
]:
    async with pass_or_acquire_connection(engine, connection) as conn:
        return await conn.scalar(
            sa.select(
                users.c.language,
            ).where(users.c.id == user_id)
        )


async def get_users_ids_in_group(
    engine: AsyncEngine,
    connection: AsyncConnection | None = None,
    *,
    group_id: GroupID,
) -> set[UserID]:
    async with pass_or_acquire_connection(engine, connection) as conn:
        result = await conn.stream(
            sa.select(
                user_to_groups.c.uid,
            ).where(user_to_groups.c.gid == group_id)
        )
        return {row.uid async for row in result}


async def get_active_users_email_data_by_ids(
    engine: AsyncEngine,
    connection: AsyncConnection | None = None,
    *,
    user_ids: list[UserID],
) -> list[Row]:
    if not user_ids:
        return []

    query = (
        sa.select(
            users.c.id,
            users.c.first_name,
            users.c.last_name,
            users.c.email,
        )
        .where(users.c.id.in_(user_ids))
        .where(users.c.status == UserStatus.ACTIVE)
    )

    async with pass_or_acquire_connection(engine, connection) as conn:
        result = await conn.stream(query)
        return [row async for row in result]


async def get_user_id_from_pgid(app: web.Application, *, primary_gid: int) -> UserID:
    async with pass_or_acquire_connection(engine=get_asyncpg_engine(app)) as conn:
        user_id = await conn.scalar(
            sa.select(
                users.c.id,
            ).where(users.c.primary_gid == primary_gid)
        )
        return _parse_as_user(user_id)


_NO_USER_LEGACY_EMAIL: Final[Annotated[str, doc("project API legacy: e-mail for a NULL prj_owner")]] = (
    "not_a_user@unknown.com"
)
_UNKNOWN_USER_LEGACY_EMAIL: Final[Annotated[str, doc("project API legacy: e-mail when prj_owner has no users row")]] = (
    "Unknown"
)


async def get_user_email_legacy(engine: AsyncEngine, *, user_id: UserID | None) -> str:
    if not user_id:
        return _NO_USER_LEGACY_EMAIL
    async with pass_or_acquire_connection(engine=engine) as conn:
        email: str | None = await conn.scalar(
            sa.select(
                users.c.email,
            ).where(users.c.id == user_id)
        )
        return email or _UNKNOWN_USER_LEGACY_EMAIL


async def get_users_emails_legacy(engine: AsyncEngine, *, user_ids: list[UserID | None]) -> dict[UserID | None, str]:
    """One query over 'WHERE id IN': legacy e-mails for every requested user id,
    with the same placeholders as get_user_email_legacy for None/unknown ids."""
    real_ids = {user_id for user_id in user_ids if user_id is not None}

    found_emails: dict[UserID, str] = {}
    if real_ids:
        async with pass_or_acquire_connection(engine=engine) as conn:
            result = await conn.execute(
                sa.select(
                    users.c.id,
                    users.c.email,
                ).where(users.c.id.in_(real_ids))
            )
            found_emails = {UserID(row.id): str(row.email) for row in result if row.email}

    return {
        user_id: _NO_USER_LEGACY_EMAIL if user_id is None else found_emails.get(user_id, _UNKNOWN_USER_LEGACY_EMAIL)
        for user_id in user_ids
    }


async def get_user_fullname(app: web.Application, *, user_id: UserID) -> FullNameDict:
    """Returns first and last name values for a user.

    Raises:
        UserNotFoundError: If the user does not exist.
    """
    user_id = _parse_as_user(user_id)

    async with pass_or_acquire_connection(engine=get_asyncpg_engine(app)) as conn:
        result = await conn.execute(
            sa.select(
                users.c.first_name,
                users.c.last_name,
            ).where(users.c.id == user_id)
        )
        user = result.first()
        if not user:
            raise UserNotFoundError(user_id=user_id)

        return FullNameDict(
            first_name=user.first_name,
            last_name=user.last_name,
        )


async def get_guest_user_ids_and_names(
    app: web.Application,
) -> list[tuple[UserID, UserNameID]]:
    async with pass_or_acquire_connection(engine=get_asyncpg_engine(app)) as conn:
        result = await conn.stream(
            sa.select(
                users.c.id,
                users.c.name,
            ).where(users.c.role == UserRole.GUEST)
        )

        return TypeAdapter(list[tuple[UserID, UserNameID]]).validate_python(
            [(row.id, row.name) async for row in result]
        )


async def get_user_role(app: web.Application, *, user_id: UserID) -> UserRole:
    """Returns the role for a user.

    Raises:
        UserNotFoundError: If the user does not exist.
    """
    user_id = _parse_as_user(user_id)

    async with pass_or_acquire_connection(engine=get_asyncpg_engine(app)) as conn:
        user_role = await conn.scalar(
            sa.select(
                users.c.role,
            ).where(users.c.id == user_id)
        )
        if user_role is None:
            raise UserNotFoundError(user_id=user_id)
        assert isinstance(user_role, UserRole)  # nosec
        return user_role


async def list_user_permissions(
    app: web.Application,
    connection: AsyncConnection | None = None,
    *,
    user_id: UserID,
    product_name: str,
) -> list[UserPermission]:
    override_services_specifications = UserPermission(
        name="override_services_specifications",
        allowed=False,
    )
    engine = get_asyncpg_engine(app)
    with contextlib.suppress(GroupExtraPropertiesNotFoundError):
        async with pass_or_acquire_connection(engine, connection) as conn:
            user_group_extra_properties = await GroupExtraPropertiesRepo.get_aggregated_properties_for_user(
                conn, user_id=user_id, product_name=product_name
            )
        override_services_specifications.allowed = user_group_extra_properties.override_services_specifications

    return [override_services_specifications]


async def do_update_expired_users(
    engine: AsyncEngine,
    connection: AsyncConnection | None = None,
) -> list[UserID]:
    async with transaction_context(engine, connection) as conn:
        result = await conn.stream(
            users.update()
            .values(
                status=UserStatus.EXPIRED,
            )
            .where(
                (users.c.expires_at.is_not(None))
                & (users.c.status == UserStatus.ACTIVE)
                & (users.c.expires_at < sa.sql.func.now())  # pylint: disable=not-callable
            )
            .returning(users.c.id)
        )
        return [row.id async for row in result]


async def update_user_status(
    engine: AsyncEngine,
    connection: AsyncConnection | None = None,
    *,
    user_id: UserID,
    new_status: UserStatus,
):
    async with transaction_context(engine, connection) as conn:
        await conn.execute(
            users.update()
            .values(
                status=new_status,
            )
            .where(users.c.id == user_id)
        )


async def get_user_products(
    engine: AsyncEngine,
    connection: AsyncConnection | None = None,
    *,
    user_id: UserID,
) -> list[Row]:
    """Returns products whose group includes the user."""
    async with pass_or_acquire_connection(engine, connection) as conn:
        product_name_subq = (
            sa.select(
                products.c.name,
            )
            .where(products.c.group_id == groups.c.gid)
            .label("product_name")
        )
        products_group_ids_subq = sa.select(
            products.c.group_id,
        ).distinct()
        query = (
            sa.select(
                groups.c.gid,
                product_name_subq,
            )
            .select_from(
                users.join(user_to_groups, user_to_groups.c.uid == users.c.id).join(
                    groups,
                    (groups.c.gid == user_to_groups.c.gid) & groups.c.gid.in_(products_group_ids_subq),
                )
            )
            .where(users.c.id == user_id)
            .order_by(groups.c.gid)
        )
        result = await conn.stream(query)
        return [row async for row in result]


async def get_user_billing_details(
    engine: AsyncEngine,
    connection: AsyncConnection | None = None,
    *,
    user_id: UserID,
) -> UserBillingDetails:
    """Returns billing details for a user.

    Raises:
        BillingDetailsNotFoundError: If billing details are missing.
    """
    row = await UsersRepo(engine).get_billing_details(connection, user_id=user_id)
    if not row:
        raise BillingDetailsNotFoundError(user_id=user_id)
    return UserBillingDetails.model_validate(row)


async def update_user_billing_details(
    engine: AsyncEngine,
    connection: AsyncConnection | None = None,
    *,
    user_id: UserID,
    updates: Annotated[
        dict[str, Any],
        doc("Fields to upsert in the user's billing details"),
    ],
) -> None:
    """Creates or updates (upsert) the user's billing address"""
    await UsersRepo(engine).update_billing_details(connection, user_id=user_id, updates=updates)


async def delete_user_by_id(engine: AsyncEngine, connection: AsyncConnection | None = None, *, user_id: UserID) -> bool:
    async with transaction_context(engine, connection) as conn:
        result = await conn.execute(
            delete(users)
            .where(users.c.id == user_id)
            .returning(users.c.id)  # Return the ID of the deleted row otherwise None
        )
        deleted_user = result.first()

        # If no row was deleted, the user did not exist
        return bool(deleted_user)


async def is_user_in_product_name(
    engine: AsyncEngine,
    connection: AsyncConnection | None = None,
    *,
    user_id: UserID,
    product_name: ProductName,
) -> bool:
    query = (
        sa.select(users.c.id)
        .select_from(
            users.join(
                user_to_groups,
                user_to_groups.c.uid == users.c.id,
            ).join(
                products,
                products.c.group_id == user_to_groups.c.gid,
            )
        )
        .where((users.c.id == user_id) & (products.c.name == product_name))
    )
    async with pass_or_acquire_connection(engine, connection) as conn:
        value = await conn.scalar(query)
        assert value is None or value == user_id  # nosec
        return value is not None


#
# USER PROFILE
#


async def get_my_profile(app: web.Application, *, user_id: UserID) -> MyProfile:
    user_id = _parse_as_user(user_id)

    async with pass_or_acquire_connection(engine=get_asyncpg_engine(app)) as conn:
        result = await conn.stream(
            sa.select(
                # users -> MyProfile map
                users.c.id,
                users.c.name.label("user_name"),
                users.c.first_name,
                users.c.last_name,
                users.c.email,
                users.c.role,
                users.c.phone,
                users.c.language,
                sa.func.json_build_object(
                    "hide_username",
                    users.c.privacy_hide_username,
                    "hide_fullname",
                    users.c.privacy_hide_fullname,
                    "hide_email",
                    users.c.privacy_hide_email,
                ).label("privacy"),
                sa.case(
                    (
                        users.c.expires_at.isnot(None),
                        # renders the UTC calendar date regardless of the session timezone
                        sa.func.date(sa.func.timezone("UTC", users.c.expires_at)),
                    ),
                    else_=None,
                ).label("expiration_date"),
            ).where(users.c.id == user_id)
        )
        row = await result.one_or_none()
        if not row:
            raise UserNotFoundError(user_id=user_id)

        my_profile = MyProfile.model_validate(row, from_attributes=True)
        assert my_profile.id == user_id  # nosec

    return my_profile


async def update_user_profile(
    app: web.Application,
    *,
    user_id: UserID,
    updated_values: dict[str, Any],
) -> None:
    """Updates fields in a user's profile.

    Raises:
        UserNameDuplicateError: If updating the name causes a uniqueness conflict.
    """
    if updated_values:
        user_id = _parse_as_user(user_id)

        try:
            async with transaction_context(engine=get_asyncpg_engine(app)) as conn:
                await conn.execute(
                    users.update()
                    .where(
                        users.c.id == user_id,
                    )
                    .values(**updated_values)
                )

        except IntegrityError as err:
            if user_name := updated_values.get("name"):
                raise UserNameDuplicateError(
                    user_name=user_name,
                    alternative_user_name=generate_alternative_username(user_name),
                    user_id=user_id,
                    updated_values=updated_values,
                ) from err

            raise  # not due to name duplication
