import logging
from typing import Any, cast

import sqlalchemy as sa
import sqlalchemy.exc
from common_library.exclude import Unset, is_unset
from common_library.users_enums import AccountRequestStatus
from models_library.emails import LowerCaseEmailStr
from models_library.list_operations import OrderClause
from models_library.products import ProductName
from models_library.users import (
    UserID,
)
from simcore_postgres_database.models.groups import groups, user_to_groups
from simcore_postgres_database.models.products import products
from simcore_postgres_database.models.users import UserStatus, users
from simcore_postgres_database.models.users_details import (
    users_pre_registration_details,
)
from simcore_postgres_database.utils_ordering import (
    OrderByDict,
    OrderDirection,
    create_ordering_clauses,
)
from simcore_postgres_database.utils_repos import (
    pass_or_acquire_connection,
    transaction_context,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine.row import Row
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from ._models_pre_registration_extras import (
    ExtrasAuditEntry,
    PreRegistrationExtraKey,
    PreRegistrationExtrasPatch,
    merge_audit_entry_into_extras,
)
from .errors import (
    AlreadyPreRegisteredError,
    PreRegistrationAlreadyLinkedToAccountError,
    PreRegistrationAlreadyReviewedError,
    PreRegistrationDuplicateInProductError,
    PreRegistrationNotFoundError,
)

_logger = logging.getLogger(__name__)


#
# PRE-REGISTRATION
#


async def create_user_pre_registration(
    engine: AsyncEngine,
    connection: AsyncConnection | None = None,
    *,
    email: str,
    created_by: UserID | None = None,
    product_name: ProductName,
    link_to_existing_user: bool = True,
    **other_values,
) -> int:
    """Creates a user pre-registration entry.

    Args:
        engine: Database engine
        connection: Optional existing connection
        email: Email address for the pre-registration
        created_by: ID of the user creating the pre-registration (None for anonymous)
        product_name: Product name the user is requesting access to
        link_to_existing_user: Whether to link the pre-registration to an existing user with the same email
        **other_values: Additional values to insert in the pre-registration entry

    Returns:
        ID of the created pre-registration
    """
    async with transaction_context(engine, connection) as conn:
        # If link_to_existing_user is True, try to find a matching user
        user_id = None
        user_has_product_access = False
        if link_to_existing_user:
            result = await conn.execute(sa.select(users.c.id).where(users.c.email == email))
            user = result.one_or_none()
            if user:
                user_id = user.id
                user_has_product_access = bool(
                    await conn.scalar(
                        sa.select(users.c.id)
                        .select_from(
                            users.join(user_to_groups, user_to_groups.c.uid == users.c.id).join(
                                products,
                                products.c.group_id == user_to_groups.c.gid,
                            )
                        )
                        .where((users.c.id == user_id) & (products.c.name == product_name))
                    )
                )

        # Insert the pre-registration record
        values = {
            "pre_email": email,
            "product_name": product_name,
            **other_values,
        }

        # Only add created_by if not None
        if created_by is not None:
            values["created_by"] = created_by

        # Add user_id if found
        if user_id is not None:
            values["user_id"] = user_id
            if user_has_product_access:
                values["account_request_status"] = AccountRequestStatus.APPROVED
                values["account_request_reviewed_at"] = sa.func.now()
                if created_by is not None:
                    values["account_request_reviewed_by"] = created_by

        stmt = (
            postgresql.insert(users_pre_registration_details)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=[
                    users_pre_registration_details.c.pre_email,
                    users_pre_registration_details.c.product_name,
                ]
            )
            .returning(users_pre_registration_details.c.id)
        )
        result = await conn.execute(stmt)
        pre_registration_id: int | None = result.scalar_one_or_none()
        if pre_registration_id is None:
            raise AlreadyPreRegisteredError(
                email=email,
                product_name=product_name,
            )
        return pre_registration_id


async def list_user_pre_registrations(
    engine: AsyncEngine,
    connection: AsyncConnection | None = None,
    *,
    filter_by_pre_email: LowerCaseEmailStr | None = None,
    filter_by_product_name: ProductName | Unset = Unset.VALUE,
    filter_by_account_request_status: AccountRequestStatus | None = None,
    pagination_limit: int = 50,
    pagination_offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    """Lists user pre-registrations with optional filters.

    Args:
        engine: Database engine
        connection: Optional existing connection
        filter_by_pre_email: Exact email address. One applicant's email can contain
            another's, so a review lookup must never match by substring
        filter_by_product_name: Filter by product name
        filter_by_account_request_status: Filter by account request status
        pagination_limit: Maximum number of results to return
        pagination_offset: Number of results to skip (for pagination)

    Returns:
        Tuple of (list of pre-registration records, total count)
    """
    # Base query conditions
    where_conditions: list[sa.ColumnElement[bool]] = []

    # Apply filters if provided
    if filter_by_pre_email is not None:
        where_conditions.append(users_pre_registration_details.c.pre_email == filter_by_pre_email)

    if not is_unset(filter_by_product_name):
        where_conditions.append(users_pre_registration_details.c.product_name == filter_by_product_name)

    if filter_by_account_request_status is not None:
        where_conditions.append(
            users_pre_registration_details.c.account_request_status == filter_by_account_request_status
        )

    # Combine conditions
    where_clause = sa.and_(*where_conditions) if where_conditions else sa.true()

    # Create an alias for the users table for the created_by join
    creator_users_alias = sa.alias(users, name="creator")
    reviewer_users_alias = sa.alias(users, name="reviewer")

    # Count query for pagination
    count_query = (
        sa.select(sa.func.count().label("total")).select_from(users_pre_registration_details).where(where_clause)
    )

    # Main query to get pre-registration data
    main_query = (
        sa.select(
            users_pre_registration_details.c.id,
            users_pre_registration_details.c.user_id,
            users_pre_registration_details.c.pre_email,
            users_pre_registration_details.c.pre_first_name,
            users_pre_registration_details.c.pre_last_name,
            users_pre_registration_details.c.pre_phone,
            users_pre_registration_details.c.institution,
            users_pre_registration_details.c.address,
            users_pre_registration_details.c.city,
            users_pre_registration_details.c.state,
            users_pre_registration_details.c.postal_code,
            users_pre_registration_details.c.country,
            users_pre_registration_details.c.product_name,
            users_pre_registration_details.c.account_request_status,
            users_pre_registration_details.c.extras,
            users_pre_registration_details.c.created,
            users_pre_registration_details.c.modified,
            users_pre_registration_details.c.created_by,
            creator_users_alias.c.name.label("created_by_name"),
            users_pre_registration_details.c.account_request_reviewed_by,
            reviewer_users_alias.c.name.label("reviewed_by_name"),
            users_pre_registration_details.c.account_request_reviewed_at,
        )
        .select_from(
            users_pre_registration_details.outerjoin(
                creator_users_alias,
                users_pre_registration_details.c.created_by == creator_users_alias.c.id,
            ).outerjoin(
                reviewer_users_alias,
                users_pre_registration_details.c.account_request_reviewed_by == reviewer_users_alias.c.id,
            )
        )
        .where(where_clause)
        .order_by(
            users_pre_registration_details.c.created.desc(),
            users_pre_registration_details.c.pre_email,
        )
        .limit(pagination_limit)
        .offset(pagination_offset)
    )

    async with pass_or_acquire_connection(engine, connection) as conn:
        # Get total count
        count_result = await conn.execute(count_query)
        total_count = count_result.scalar_one()

        # Get pre-registration records
        result = await conn.execute(main_query)
        records = result.mappings().all()

    return cast(list[dict[str, Any]], list(records)), total_count


async def review_user_pre_registration(
    engine: AsyncEngine,
    connection: AsyncConnection | None = None,
    *,
    pre_registration_id: int,
    reviewed_by: UserID,
    new_status: AccountRequestStatus,
    extras: PreRegistrationExtrasPatch | None = None,
) -> None:
    """Updates the account request status of a pre-registered user.

    Args:
        engine: The database engine
        connection: Optional existing connection
        pre_registration_id: ID of the pre-registration record
        reviewed_by: ID of the user who reviewed the request
        new_status: New status (APPROVED or REJECTED)
        extras: Optional patch of known top-level extras keys (``PreRegistrationExtraKey``,
            build entries via the ``create_*_extras`` helpers) merged into the record's
            existing extras

    A review only transitions from PENDING. When a concurrent review already
    moved the record, this raises instead of overwriting the recorded decision.

    Raises:
        PreRegistrationNotFoundError: the record does not exist
        PreRegistrationAlreadyReviewedError: the record is no longer PENDING
    """
    if new_status not in {AccountRequestStatus.APPROVED, AccountRequestStatus.REJECTED}:
        msg = f"Invalid status for review: {new_status}. Must be APPROVED or REJECTED."
        raise ValueError(msg)

    async with transaction_context(engine, connection) as conn:
        # Base update values
        update_values: dict[str, Any] = {
            "account_request_status": new_status,
            "account_request_reviewed_by": reviewed_by,
            "account_request_reviewed_at": sa.func.now(),
        }

        # Merge the provided extras into the existing extras if provided
        if extras is not None:
            # Get the current extras first
            current_extras_result = await conn.execute(
                sa.select(users_pre_registration_details.c.extras).where(
                    users_pre_registration_details.c.id == pre_registration_id
                )
            )
            current_extras_row = current_extras_result.one_or_none()
            current_extras = current_extras_row.extras if current_extras_row and current_extras_row.extras else {}

            merged_extras = {**current_extras, **extras}
            update_values["extras"] = merged_extras

        result = await conn.execute(
            users_pre_registration_details.update()
            .values(**update_values)
            .where(
                users_pre_registration_details.c.id == pre_registration_id,
                users_pre_registration_details.c.account_request_status == AccountRequestStatus.PENDING,
            )
        )
        if result.rowcount == 0:
            current_status = (
                await conn.execute(
                    sa.select(users_pre_registration_details.c.account_request_status).where(
                        users_pre_registration_details.c.id == pre_registration_id
                    )
                )
            ).scalar_one_or_none()
            if current_status is None:
                raise PreRegistrationNotFoundError(pre_registration_id=pre_registration_id)
            raise PreRegistrationAlreadyReviewedError(
                pre_registration_id=pre_registration_id, status=current_status.value
            )


async def get_pre_registration_by_id(
    engine: AsyncEngine,
    connection: AsyncConnection | None = None,
    *,
    pre_registration_id: int,
    with_for_update: bool = False,
) -> dict[str, Any] | None:
    query = sa.select(
        users_pre_registration_details.c.id,
        users_pre_registration_details.c.pre_email,
        users_pre_registration_details.c.product_name,
        users_pre_registration_details.c.user_id,
        users_pre_registration_details.c.account_request_status,
        users_pre_registration_details.c.extras,
    ).where(users_pre_registration_details.c.id == pre_registration_id)

    if with_for_update:
        query = query.with_for_update()

    async with pass_or_acquire_connection(engine, connection) as conn:
        result = await conn.execute(query)
        row = result.mappings().one_or_none()
        return dict(row) if row else None


async def check_pre_registration_email_exists_in_product(
    engine: AsyncEngine,
    connection: AsyncConnection | None = None,
    *,
    email: str,
    product_name: ProductName,
    exclude_pre_registration_id: int | None = None,
) -> bool:
    conditions = [
        users_pre_registration_details.c.pre_email == email,
        users_pre_registration_details.c.product_name == product_name,
    ]
    if exclude_pre_registration_id is not None:
        conditions.append(users_pre_registration_details.c.id != exclude_pre_registration_id)

    query = sa.select(sa.exists().where(sa.and_(*conditions)))

    async with pass_or_acquire_connection(engine, connection) as conn:
        result = await conn.execute(query)
        return bool(result.scalar_one())


async def update_pre_registration_product(
    engine: AsyncEngine,
    connection: AsyncConnection | None = None,
    *,
    pre_registration_id: int,
    new_product_name: ProductName,
    moved_by: UserID,
) -> None:
    async with transaction_context(engine, connection) as conn:
        pre_registration = await get_pre_registration_by_id(
            engine,
            conn,
            pre_registration_id=pre_registration_id,
            with_for_update=True,
        )
        if pre_registration is None:
            raise PreRegistrationNotFoundError(pre_registration_id=pre_registration_id)

        current_status = pre_registration["account_request_status"]
        if current_status != AccountRequestStatus.PENDING:
            raise PreRegistrationAlreadyReviewedError(
                pre_registration_id=pre_registration_id,
                status=f"{current_status}",
            )

        existing_user_id = pre_registration["user_id"]
        if existing_user_id is not None:
            raise PreRegistrationAlreadyLinkedToAccountError(
                pre_registration_id=pre_registration_id,
                user_id=existing_user_id,
            )

        current_product_name = pre_registration["product_name"]
        if current_product_name == new_product_name:
            return

        pre_email = pre_registration["pre_email"]
        assert pre_email is not None  # nosec

        current_extras = pre_registration["extras"]
        audit_entry = ExtrasAuditEntry.create_now(
            source="po_center:move_product",
            confidence="high",
            notes=f"Moved from '{current_product_name}' to '{new_product_name}' by user {moved_by}",
        )
        merged_extras = merge_audit_entry_into_extras(
            current_extras=current_extras,
            key=PreRegistrationExtraKey.PRODUCT_MOVE,
            entry=audit_entry,
        )

        # Duplicate detection is enforced at DB level on update. We intentionally
        # rely on the constraint + IntegrityError mapping here to avoid TOCTOU races
        # that can happen with a separate pre-check query under concurrency.
        try:
            await conn.execute(
                users_pre_registration_details.update()
                .values(
                    product_name=new_product_name,
                    extras=merged_extras,
                )
                .where(users_pre_registration_details.c.id == pre_registration_id)
            )
        except sqlalchemy.exc.IntegrityError as exc:
            _logger.debug(
                "IntegrityError while moving pre-registration %s to product %s: %s",
                pre_registration_id,
                new_product_name,
                exc,
            )
            raise PreRegistrationDuplicateInProductError(
                email=pre_email,
                product_name=new_product_name,
            ) from exc


#
# PRE AND REGISTERED USERS
#


def _create_account_request_reviewed_by_username_subquery() -> Any:
    """Creates a reusable subquery for getting reviewer username by ID."""
    reviewer_alias = sa.alias(users, name="reviewer_alias")
    return (
        sa.select(
            reviewer_alias.c.name,
        )
        .where(users_pre_registration_details.c.account_request_reviewed_by == reviewer_alias.c.id)
        .label("account_request_reviewed_by_username")
    )


def _build_left_outer_join_query(
    email_like: str | None,
    product_name: ProductName | None,
    columns: tuple,
) -> sa.sql.Select | None:
    left_where_conditions: list[sa.ColumnElement[bool]] = []
    if email_like is not None:
        left_where_conditions.append(users_pre_registration_details.c.pre_email.like(email_like))
    if product_name:
        left_where_conditions.append(users_pre_registration_details.c.product_name == product_name)
    join_condition = users.c.id == users_pre_registration_details.c.user_id
    left_outer_join = sa.select(*columns).select_from(users_pre_registration_details.outerjoin(users, join_condition))

    return left_outer_join.where(sa.and_(*left_where_conditions)) if left_where_conditions else None


def _build_right_outer_join_query(
    email_like: str | None,
    user_name_like: str | None,
    primary_group_id: int | None,
    product_name: ProductName | None,
    columns: tuple,
) -> sa.sql.Select | None:
    right_where_conditions: list[sa.ColumnElement[bool]] = []
    if email_like is not None:
        right_where_conditions.append(users.c.email.like(email_like))
    if user_name_like is not None:
        right_where_conditions.append(users.c.name.like(user_name_like))
    if primary_group_id is not None:
        right_where_conditions.append(users.c.primary_gid == primary_group_id)
    join_condition = users.c.id == users_pre_registration_details.c.user_id
    if product_name:
        join_condition = join_condition & (users_pre_registration_details.c.product_name == product_name)
    right_outer_join = sa.select(*columns).select_from(
        users.outerjoin(
            users_pre_registration_details,
            join_condition,
        )
    )

    return right_outer_join.where(sa.and_(*right_where_conditions)) if right_where_conditions else None


async def search_merged_pre_and_registered_users(
    engine: AsyncEngine,
    connection: AsyncConnection | None = None,
    *,
    filter_by_email_like: str | None = None,
    filter_by_user_name_like: str | None = None,
    filter_by_primary_group_id: int | None = None,
    product_name: ProductName | None = None,
) -> list[Row]:
    """Searches and merges users from both users and pre-registration tables"""
    users_alias = sa.alias(users, name="users_alias")

    invited_by = (
        sa.select(
            users_alias.c.name,
        )
        .where(users_pre_registration_details.c.created_by == users_alias.c.id)
        .label("invited_by")
    )

    account_request_reviewed_by_username = _create_account_request_reviewed_by_username_subquery()

    columns = (
        users_pre_registration_details.c.id,
        users.c.first_name,
        users.c.last_name,
        users.c.email,
        users.c.phone,
        users_pre_registration_details.c.pre_email,
        users_pre_registration_details.c.pre_first_name,
        users_pre_registration_details.c.pre_last_name,
        users_pre_registration_details.c.institution,
        users_pre_registration_details.c.pre_phone,
        users_pre_registration_details.c.address,
        users_pre_registration_details.c.city,
        users_pre_registration_details.c.state,
        users_pre_registration_details.c.postal_code,
        users_pre_registration_details.c.country,
        users_pre_registration_details.c.product_name,
        users_pre_registration_details.c.user_id.label("pre_reg_user_id"),
        users_pre_registration_details.c.extras,
        users_pre_registration_details.c.account_request_status,
        users_pre_registration_details.c.account_request_reviewed_by,
        users_pre_registration_details.c.account_request_reviewed_at,
        invited_by,
        account_request_reviewed_by_username,  # account_request_reviewed_by converted to username
        users_pre_registration_details.c.created,
        # NOTE: some users have no pre-registration details (e.g. s4l-lite)
        users.c.id.label("user_id"),  # real user_id from users table
        users.c.name.label("user_name"),
        users.c.primary_gid.label("user_primary_group_id"),
        users.c.status,
    )

    left_outer_join = _build_left_outer_join_query(
        filter_by_email_like,
        product_name,
        columns,
    )
    right_outer_join = _build_right_outer_join_query(
        filter_by_email_like,
        filter_by_user_name_like,
        filter_by_primary_group_id,
        product_name,
        columns,
    )

    queries = []
    if left_outer_join is not None:
        queries.append(left_outer_join)
    if right_outer_join is not None:
        queries.append(right_outer_join)

    if not queries:
        # No search criteria provided, return empty result
        return []

    final_query = queries[0] if len(queries) == 1 else sa.union(*queries)

    async with pass_or_acquire_connection(engine, connection) as conn:
        result = await conn.execute(final_query)
        return list(result.fetchall())


async def list_merged_pre_and_registered_users(
    engine: AsyncEngine,
    connection: AsyncConnection | None = None,
    *,
    product_name: ProductName,
    filter_any_account_request_status: list[AccountRequestStatus] | None = None,
    filter_registered: bool | None = None,
    filter_include_deleted: bool = False,
    pagination_limit: int = 50,
    pagination_offset: int = 0,
    sort_by: list[OrderClause] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Retrieves and merges users from both users and pre-registration tables.

    This returns:
    1. Users who are registered with the platform (in users table)
    2. Users who are pre-registered (in users_pre_registration_details table)
    3. Users who are both registered and pre-registered

    Args:
        engine: Database engine
        connection: Optional existing connection
        product_name: Product name to filter by
        filter_any_account_request_status: If provided, only returns users with account request status in this list
            (only pre-registered users with any of these statuses will be included)
        filter_registered: If provided, filters records by registration completion
            (True => linked to a user, False => not linked)
        filter_include_deleted: Whether to include deleted users
        pagination_limit: Maximum number of results to return
        pagination_offset: Number of results to skip (for pagination)

    Returns:
        Tuple of (list of merged user data, total count)
    """
    # Base where conditions for both queries
    pre_reg_where = [users_pre_registration_details.c.product_name == product_name]
    users_where = []

    # Add account request status filter if specified
    if filter_any_account_request_status:
        pre_reg_where.append(
            users_pre_registration_details.c.account_request_status.in_(filter_any_account_request_status)
        )

    # Add filter for deleted users
    if not filter_include_deleted:
        users_where.append(users.c.status != UserStatus.DELETED)

    # Create subquery for reviewer username
    account_request_reviewed_by_username = _create_account_request_reviewed_by_username_subquery()

    # Query for pre-registered users
    # We need to left join with users to identify if the pre-registered user is already in the system
    pre_reg_query = (
        sa.select(
            users_pre_registration_details.c.id,
            users_pre_registration_details.c.pre_email.label("email"),
            users_pre_registration_details.c.pre_first_name.label("first_name"),
            users_pre_registration_details.c.pre_last_name.label("last_name"),
            users_pre_registration_details.c.pre_phone.label("phone"),
            users_pre_registration_details.c.institution,
            users_pre_registration_details.c.address,
            users_pre_registration_details.c.city,
            users_pre_registration_details.c.state,
            users_pre_registration_details.c.postal_code,
            users_pre_registration_details.c.country,
            users_pre_registration_details.c.product_name,
            users_pre_registration_details.c.user_id.label("pre_reg_user_id"),
            users_pre_registration_details.c.extras,
            users_pre_registration_details.c.created,
            users_pre_registration_details.c.account_request_status,
            users_pre_registration_details.c.account_request_reviewed_by,
            users_pre_registration_details.c.account_request_reviewed_at,
            users.c.id.label("user_id"),
            users.c.name.label("user_name"),
            users.c.primary_gid.label("user_primary_group_id"),
            users.c.status,
            # Use created_by directly instead of a subquery
            users_pre_registration_details.c.created_by.label("created_by"),
            account_request_reviewed_by_username,
            sa.literal_column("true").label("is_pre_registered"),
        )
        .select_from(
            users_pre_registration_details.outerjoin(users, users_pre_registration_details.c.user_id == users.c.id)
        )
        .where(sa.and_(*pre_reg_where))
    )

    # Query for users that are associated with the product through groups
    users_query = (
        sa.select(
            sa.literal(None).label("id"),
            users.c.email,
            users.c.first_name,
            users.c.last_name,
            users.c.phone,
            sa.literal(None).label("institution"),
            sa.literal(None).label("address"),
            sa.literal(None).label("city"),
            sa.literal(None).label("state"),
            sa.literal(None).label("postal_code"),
            sa.literal(None).label("country"),
            sa.literal(None).label("product_name"),
            sa.literal(None).label("pre_reg_user_id"),
            sa.literal(None).label("extras"),
            users.c.created_at.label("created"),
            sa.literal(None).label("account_request_status"),
            sa.literal(None).label("account_request_reviewed_by"),
            sa.literal(None).label("account_request_reviewed_at"),
            users.c.id.label("user_id"),
            users.c.name.label("user_name"),
            users.c.primary_gid.label("user_primary_group_id"),
            users.c.status,
            # Match the created_by field from the pre_reg query
            sa.literal(None).label("created_by"),
            sa.literal(None).label("account_request_reviewed_by_username"),
            sa.literal_column("false").label("is_pre_registered"),
        )
        .select_from(
            users.join(user_to_groups, user_to_groups.c.uid == users.c.id)
            .join(groups, groups.c.gid == user_to_groups.c.gid)
            .join(products, products.c.group_id == groups.c.gid)
        )
        .where(sa.and_(products.c.name == product_name, *users_where))
    )

    # If filtering by account request status, we only want pre-registered users with any of those statuses
    # No need to union with regular users as they don't have account_request_status
    merged_query: sa.sql.Select | sa.sql.CompoundSelect
    merged_query = pre_reg_query if filter_any_account_request_status else pre_reg_query.union_all(users_query)

    # Apply optional registration linkage filter on the merged view before pagination/count
    merged_query_subq = merged_query.subquery()
    filtered_query = sa.select(merged_query_subq).select_from(merged_query_subq)
    if filter_registered is True:
        filtered_query = filtered_query.where(merged_query_subq.c.user_id.is_not(None))
    elif filter_registered is False:
        filtered_query = filtered_query.where(merged_query_subq.c.user_id.is_(None))

    filtered_query_subq = filtered_query.subquery()

    # De-duplicate by email first while preserving the previous preference for
    # pre-registered rows and the newest record per email.
    dedupe_rank = sa.func.row_number().over(
        partition_by=filtered_query_subq.c.email,
        order_by=(
            filtered_query_subq.c.is_pre_registered.desc(),
            filtered_query_subq.c.created.desc(),
            filtered_query_subq.c.user_id.asc().nullsfirst(),
        ),
    )
    deduped_rows_subq = (
        sa.select(filtered_query_subq, dedupe_rank.label("email_rank")).select_from(filtered_query_subq).subquery()
    )
    deduped_query_subq = (
        sa.select(*[deduped_rows_subq.c[column.name] for column in filtered_query_subq.c])
        .where(deduped_rows_subq.c.email_rank == 1)
        .subquery()
    )

    # Apply the requested ordering after de-duplication.
    if sort_by:
        order_by_dicts: list[OrderByDict] = [
            {"field": c.field, "direction": OrderDirection(c.direction.value)} for c in sort_by
        ]
        column_map = {
            "first_name": deduped_query_subq.c.first_name,
            "email": deduped_query_subq.c.email,
            "status": deduped_query_subq.c.status,
            "account_request_reviewed_at": deduped_query_subq.c.account_request_reviewed_at,
            "created": deduped_query_subq.c.created,
        }
        primary_clauses = create_ordering_clauses(order_by_dicts, column_map)
        sort_fields = {c.field for c in sort_by}
    else:
        primary_clauses = [deduped_query_subq.c.email.asc()]
        sort_fields = {"email"}

    final_order_by_clauses = list(primary_clauses)
    if "email" not in sort_fields:
        final_order_by_clauses.append(deduped_query_subq.c.email.asc())
    final_order_by_clauses.append(deduped_query_subq.c.user_id.asc().nullsfirst())

    distinct_query = (
        sa.select(deduped_query_subq)
        .select_from(deduped_query_subq)
        .order_by(*final_order_by_clauses)
        .limit(pagination_limit)
        .offset(pagination_offset)
    )

    # Count query (for pagination)
    count_query = sa.select(sa.func.count().label("total")).select_from(
        sa.select(filtered_query_subq.c.email).select_from(filtered_query_subq).distinct().subquery()
    )

    async with pass_or_acquire_connection(engine, connection) as conn:
        # Get total count
        count_result = await conn.execute(count_query)
        total_count = count_result.scalar_one()

        # Get user records
        result = await conn.execute(distinct_query)
        records = result.mappings().all()

    return cast(list[dict[str, Any]], records), total_count
