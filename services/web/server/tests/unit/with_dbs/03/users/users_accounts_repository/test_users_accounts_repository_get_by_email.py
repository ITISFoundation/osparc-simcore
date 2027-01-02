# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable
# pylint: disable=too-many-arguments

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from aiohttp import web
from common_library.users_enums import AccountRequestStatus
from models_library.products import ProductName
from simcore_service_webserver.db.plugin import get_asyncpg_engine
from simcore_service_webserver.users import _accounts_repository

pytest_simcore_core_services_selection = [
    "postgres",
    "redis",
    "rabbit",
]

_STORED_EMAIL = "existing.user@example.com"


async def test_get_by_email_returns_only_the_exact_row(
    app: web.Application,
    product_name: ProductName,
    create_pending_pre_registration: Callable[[str], Awaitable[int]],
):
    """One applicant's email can contain another's; the lookup must tell them apart."""
    sqlalchemy_async_engine = get_asyncpg_engine(app)

    short_email = "short@example.com"
    containing_email = "short@example.com.secondary.example"

    short_id = await create_pending_pre_registration(short_email)
    await create_pending_pre_registration(containing_email)

    row = await _accounts_repository.get_pre_registration_by_email_in_product(
        sqlalchemy_async_engine,
        email=short_email,
        product_name=product_name,
    )

    assert row is not None
    assert row["id"] == short_id
    assert row["pre_email"] == short_email
    assert row["product_name"] == product_name
    assert row["account_request_status"] == AccountRequestStatus.PENDING


async def test_get_by_email_does_not_match_substrings(
    app: web.Application,
    product_name: ProductName,
    create_pending_pre_registration: Callable[[str], Awaitable[int]],
):
    sqlalchemy_async_engine = get_asyncpg_engine(app)
    email = "substring.user@example.com"

    await create_pending_pre_registration(email)

    for partial in ("substring", "user@example", email.removesuffix(".com")):
        row = await _accounts_repository.get_pre_registration_by_email_in_product(
            sqlalchemy_async_engine,
            email=partial,
            product_name=product_name,
        )
        assert row is None, f"partial value {partial!r} must not match a stored row"


async def test_get_by_email_status_filter(
    app: web.Application,
    product_name: ProductName,
    product_owner_user: dict[str, Any],
    create_pending_pre_registration: Callable[[str], Awaitable[int]],
):
    sqlalchemy_async_engine = get_asyncpg_engine(app)
    created_by_user_id = product_owner_user["id"]
    email = "status.filter@example.com"

    pre_registration_id = await create_pending_pre_registration(email)

    row = await _accounts_repository.get_pre_registration_by_email_in_product(
        sqlalchemy_async_engine,
        email=email,
        product_name=product_name,
        account_request_status=AccountRequestStatus.REJECTED,
    )
    assert row is None, "a pending row must not match a rejected lookup"

    await _accounts_repository.review_user_pre_registration(
        sqlalchemy_async_engine,
        pre_registration_id=pre_registration_id,
        reviewed_by=created_by_user_id,
        new_status=AccountRequestStatus.APPROVED,
    )

    row = await _accounts_repository.get_pre_registration_by_email_in_product(
        sqlalchemy_async_engine,
        email=email,
        product_name=product_name,
        account_request_status=AccountRequestStatus.PENDING,
    )
    assert row is None, "an approved row must not match a pending lookup"

    row = await _accounts_repository.get_pre_registration_by_email_in_product(
        sqlalchemy_async_engine,
        email=email,
        product_name=product_name,
        account_request_status=AccountRequestStatus.APPROVED,
    )
    assert row is not None
    assert row["id"] == pre_registration_id

    row = await _accounts_repository.get_pre_registration_by_email_in_product(
        sqlalchemy_async_engine,
        email=email,
        product_name=product_name,
    )
    assert row is not None, "no status filter must match regardless of status"


@pytest.mark.parametrize(
    "email,product_name_override",
    [
        ("nobody@example.com", None),
        # the stored email queried against a different product: only the
        # product filter can make this lookup miss
        (_STORED_EMAIL, "not-a-product"),
    ],
)
async def test_get_by_email_returns_none_when_no_row_matches(
    app: web.Application,
    product_name: ProductName,
    create_pending_pre_registration: Callable[[str], Awaitable[int]],
    email: str,
    product_name_override: ProductName | None,
):
    sqlalchemy_async_engine = get_asyncpg_engine(app)

    await create_pending_pre_registration(_STORED_EMAIL)

    row = await _accounts_repository.get_pre_registration_by_email_in_product(
        sqlalchemy_async_engine,
        email=email,
        product_name=product_name if product_name_override is None else product_name_override,
    )
    assert row is None
