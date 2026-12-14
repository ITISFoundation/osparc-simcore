# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable

from typing import Any

import pytest
import sqlalchemy as sa
from aiohttp import web
from common_library.users_enums import AccountRequestStatus
from models_library.products import ProductName
from models_library.users import UserID
from simcore_postgres_database.models.users_details import (
    users_pre_registration_details,
)
from simcore_service_webserver.db.plugin import get_asyncpg_engine
from simcore_service_webserver.users import _accounts_repository
from simcore_service_webserver.users.errors import (
    PreRegistrationAlreadyReviewedError,
    PreRegistrationNotFoundError,
)
from sqlalchemy.engine.row import RowMapping

pytest_simcore_core_services_selection = [
    "postgres",
    "redis",
    "rabbit",
]


async def _create_pending_pre_registration(
    app: web.Application,
    *,
    email: str,
    product_name: ProductName,
    created_by: UserID,
) -> int:
    return await _accounts_repository.create_user_pre_registration(
        get_asyncpg_engine(app),
        email=email,
        created_by=created_by,
        product_name=product_name,
        pre_first_name="Review",
        pre_last_name="Test",
        institution="Test University",
    )


async def _fetch_review_fields(app: web.Application, pre_registration_id: int) -> RowMapping:
    async with get_asyncpg_engine(app).connect() as conn:
        return (
            (
                await conn.execute(
                    sa.select(
                        users_pre_registration_details.c.account_request_status,
                        users_pre_registration_details.c.account_request_reviewed_by,
                        users_pre_registration_details.c.account_request_reviewed_at,
                    ).where(users_pre_registration_details.c.id == pre_registration_id)
                )
            )
            .mappings()
            .one()
        )


async def test_review_transitions_pending_pre_registration(
    app: web.Application,
    product_name: ProductName,
    product_owner_user: dict[str, Any],
    pre_registration_details_db_cleanup: list[int],
):
    pre_registration_id = await _create_pending_pre_registration(
        app,
        email="review-me@example.com",
        product_name=product_name,
        created_by=product_owner_user["id"],
    )
    pre_registration_details_db_cleanup.append(pre_registration_id)

    await _accounts_repository.review_user_pre_registration(
        get_asyncpg_engine(app),
        pre_registration_id=pre_registration_id,
        reviewed_by=product_owner_user["id"],
        new_status=AccountRequestStatus.APPROVED,
    )

    row = await _fetch_review_fields(app, pre_registration_id)
    assert row["account_request_status"] == AccountRequestStatus.APPROVED
    assert row["account_request_reviewed_by"] == product_owner_user["id"]
    assert row["account_request_reviewed_at"] is not None


async def test_second_review_keeps_the_first_decision(
    app: web.Application,
    product_name: ProductName,
    product_owner_user: dict[str, Any],
    pre_registration_details_db_cleanup: list[int],
):
    """A review that lost a concurrent-review race must not overwrite the
    already recorded decision."""
    pre_registration_id = await _create_pending_pre_registration(
        app,
        email="review-twice@example.com",
        product_name=product_name,
        created_by=product_owner_user["id"],
    )
    pre_registration_details_db_cleanup.append(pre_registration_id)

    await _accounts_repository.review_user_pre_registration(
        get_asyncpg_engine(app),
        pre_registration_id=pre_registration_id,
        reviewed_by=product_owner_user["id"],
        new_status=AccountRequestStatus.APPROVED,
    )

    with pytest.raises(PreRegistrationAlreadyReviewedError):
        await _accounts_repository.review_user_pre_registration(
            get_asyncpg_engine(app),
            pre_registration_id=pre_registration_id,
            reviewed_by=product_owner_user["id"],
            new_status=AccountRequestStatus.REJECTED,
        )

    row = await _fetch_review_fields(app, pre_registration_id)
    assert row["account_request_status"] == AccountRequestStatus.APPROVED


async def test_review_of_missing_pre_registration_raises_not_found(
    app: web.Application,
    product_owner_user: dict[str, Any],
):
    async with get_asyncpg_engine(app).connect() as conn:
        max_id = await conn.scalar(sa.select(sa.func.max(users_pre_registration_details.c.id)))
    non_existent_id = (max_id or 0) + 1

    with pytest.raises(PreRegistrationNotFoundError):
        await _accounts_repository.review_user_pre_registration(
            get_asyncpg_engine(app),
            pre_registration_id=non_existent_id,
            reviewed_by=product_owner_user["id"],
            new_status=AccountRequestStatus.REJECTED,
        )
