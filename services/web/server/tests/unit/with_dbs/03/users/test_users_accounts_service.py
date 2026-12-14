# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable
# pylint: disable=too-many-arguments

from collections.abc import AsyncIterable
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from aiohttp import web
from common_library.users_enums import AccountRequestStatus
from faker import Faker
from models_library.api_schemas_webserver.users import UserAccountGet
from models_library.products import ProductName
from pytest_mock import MockerFixture
from pytest_simcore.helpers.postgres_products import insert_and_get_product_lifespan
from simcore_postgres_database.models.users_details import (
    users_pre_registration_details,
)
from simcore_service_webserver.db.plugin import get_asyncpg_engine
from simcore_service_webserver.products import products_service
from simcore_service_webserver.products.errors import ProductNotFoundError
from simcore_service_webserver.users import _accounts_repository, _accounts_service
from simcore_service_webserver.users._accounts_repository import (
    create_user_pre_registration,
)
from simcore_service_webserver.users._models_pre_registration_extras import PreRegistrationExtraKey
from simcore_service_webserver.users.errors import (
    AlreadyPreRegisteredError,
    PreRegistrationAlreadyLinkedToAccountError,
    PreRegistrationAlreadyReviewedError,
    PreRegistrationDuplicateInProductError,
    PreRegistrationNotFoundError,
)
from simcore_service_webserver.users.schemas import UserAccountRestPreRegister
from sqlalchemy.ext.asyncio import AsyncEngine

pytest_simcore_core_services_selection = [
    "postgres",
    "redis",
    "rabbit",
]


async def _get_other_existing_product_name(
    app: web.Application,
    *,
    current_product_name: ProductName,
) -> ProductName:
    product_names = await products_service.list_products_names(app)
    for name in product_names:
        if name != current_product_name:
            return name

    pytest.skip("At least two products are required for move-product tests")


@pytest.fixture
async def pre_registered_user_created(
    app: web.Application,
    product_name: ProductName,
    product_owner_user: dict[str, Any],
) -> AsyncIterable[dict[str, Any]]:
    """Creates a pre-registered user and returns the details.
    Automatically cleans up after the test."""

    sqlalchemy_async_engine = get_asyncpg_engine(app)
    pre_registered_email = "pre-registered@example.com"
    created_by_user_id = product_owner_user["id"]

    pre_registration_details: dict[str, Any] = {
        "pre_first_name": "Pre-Registered",
        "pre_last_name": "User",
        "institution": "Test University",
        "address": "123 Test Street",
        "city": "Test City",
        "state": "Test State",
        "postal_code": "12345",
        "country": "US",
    }

    # Create a pre-registered user
    pre_registration_id = await create_user_pre_registration(
        sqlalchemy_async_engine,
        email=pre_registered_email,
        created_by=created_by_user_id,
        product_name=product_name,
        **pre_registration_details,
    )

    # Return all details including the ID for tests to use
    yield {
        "id": pre_registration_id,
        "email": pre_registered_email,
        "details": pre_registration_details,
        "creator_id": created_by_user_id,
    }

    # Clean up after test
    async with sqlalchemy_async_engine.connect() as conn:
        await conn.execute(
            sa.delete(users_pre_registration_details).where(users_pre_registration_details.c.id == pre_registration_id)
        )
        await conn.commit()


async def test_search_users_as_admin_real_user(
    app: web.Application,
    product_name: ProductName,
    product_owner_user: dict[str, Any],
):
    """Test searching for a real user as admin"""
    # Arrange
    user_email = product_owner_user["email"]

    # Act
    found_users = await _accounts_service.search_users_accounts(
        app,
        filter_by_email_glob=user_email,
        product_name=product_name,
        include_products=False,
    )

    # Assert
    assert len(found_users) == 1
    found_user = found_users[0]
    assert found_user.email == user_email
    assert found_user.registered is True
    assert found_user.products is None  # This test user does not have a product associated with it

    # Verify the UserForAdminGet model is populated correctly
    assert isinstance(found_user, UserAccountGet)
    assert found_user.first_name == product_owner_user["first_name"]


async def test_search_users_as_admin_pre_registered_user(
    app: web.Application,
    product_name: ProductName,
    pre_registered_user_created: dict[str, Any],
):
    """Test searching for a pre-registered user as admin"""
    # Arrange
    pre_registered_email = pre_registered_user_created["email"]
    pre_registration_details = pre_registered_user_created["details"]

    # Act
    found_users = await _accounts_service.search_users_accounts(
        app, filter_by_email_glob=pre_registered_email, product_name=product_name
    )

    # Assert
    assert len(found_users) == 1
    pre_registered_user_found = found_users[0]
    assert pre_registered_user_found.email == pre_registered_email
    assert pre_registered_user_found.registered is False  # Pre-registered users are not yet registered
    assert pre_registered_user_found.institution == pre_registration_details["institution"]
    assert pre_registered_user_found.first_name == pre_registration_details["pre_first_name"]
    assert pre_registered_user_found.last_name == pre_registration_details["pre_last_name"]
    assert pre_registered_user_found.address == pre_registration_details["address"]

    # Verify the invited_by field is populated (should be the name of the product owner)
    assert pre_registered_user_found.invited_by is not None


async def test_search_users_as_admin_wildcard(
    app: web.Application,
    product_name: ProductName,
    product_owner_user: dict[str, Any],
    pre_registration_details_db_cleanup: None,
):
    """Test searching for users with wildcards"""
    # Arrange
    sqlalchemy_async_engine = get_asyncpg_engine(app)
    email_domain = "@example.com"

    # Create multiple pre-registered users with the same domain
    emails = [f"user1{email_domain}", f"user2{email_domain}", "different@other.com"]
    created_by_user_id = product_owner_user["id"]

    # Create pre-registered users
    for email in emails:
        await create_user_pre_registration(
            sqlalchemy_async_engine,
            email=email,
            created_by=created_by_user_id,
            product_name=product_name,
            institution="Test Institution",
        )

    # Act - search with wildcard for the domain
    found_users = await _accounts_service.search_users_accounts(
        app, filter_by_email_glob=f"*{email_domain}", product_name=product_name
    )

    # Assert
    assert len(found_users) == 2  # Should find the two users with @example.com
    emails_found = [user.email for user in found_users]
    assert f"user1{email_domain}" in emails_found
    assert f"user2{email_domain}" in emails_found
    assert "different@other.com" not in emails_found


async def test_move_user_account_request_to_product_happy_path(
    app: web.Application,
    product_name: ProductName,
    product_owner_user: dict[str, Any],
):
    sqlalchemy_async_engine = get_asyncpg_engine(app)
    email = "move-happy@example.com"
    source_product = product_name
    target_product = await _get_other_existing_product_name(app, current_product_name=source_product)

    pre_registration_id = await create_user_pre_registration(
        sqlalchemy_async_engine,
        email=email,
        created_by=product_owner_user["id"],
        product_name=source_product,
        institution="Move University",
    )

    await _accounts_service.move_user_account_request_to_product(
        app,
        pre_registration_id=pre_registration_id,
        new_product_name=target_product,
        moved_by=product_owner_user["id"],
    )

    async with sqlalchemy_async_engine.connect() as conn:
        result = await conn.execute(
            sa.select(
                users_pre_registration_details.c.product_name,
                users_pre_registration_details.c.extras,
            ).where(users_pre_registration_details.c.id == pre_registration_id)
        )
        row = result.one()

    assert row.product_name == target_product
    assert row.extras
    assert PreRegistrationExtraKey.PRODUCT_MOVE in row.extras
    move_audit = row.extras[PreRegistrationExtraKey.PRODUCT_MOVE]
    if isinstance(move_audit, list):
        move_audit = move_audit[-1]
    assert move_audit["source"] == "po_center:move_product"
    assert move_audit["confidence"] == "high"
    assert "Moved from" in move_audit["notes"]
    assert "executed_at" in move_audit


async def test_move_user_account_request_to_product_fails_if_pre_registration_not_found(
    app: web.Application,
    product_name: ProductName,
    product_owner_user: dict[str, Any],
):
    """Test moving a non-existent pre-registration raises PreRegistrationNotFoundError."""
    target_product = await _get_other_existing_product_name(app, current_product_name=product_name)
    non_existent_id = 99999

    with pytest.raises(PreRegistrationNotFoundError):
        await _accounts_service.move_user_account_request_to_product(
            app,
            pre_registration_id=non_existent_id,
            new_product_name=target_product,
            moved_by=product_owner_user["id"],
        )


async def test_move_user_account_request_to_product_fails_if_target_product_not_found(
    app: web.Application,
    product_name: ProductName,
    product_owner_user: dict[str, Any],
):
    """Test moving pre-registration to non-existent product raises ProductNotFoundError."""
    sqlalchemy_async_engine = get_asyncpg_engine(app)
    email = "move-invalid-product@example.com"
    invalid_product_name = "non-existent-product-xyz"

    pre_registration_id = await create_user_pre_registration(
        sqlalchemy_async_engine,
        email=email,
        created_by=product_owner_user["id"],
        product_name=product_name,
        institution="Test University",
    )

    with pytest.raises(ProductNotFoundError):
        await _accounts_service.move_user_account_request_to_product(
            app,
            pre_registration_id=pre_registration_id,
            new_product_name=invalid_product_name,
            moved_by=product_owner_user["id"],
        )


async def test_move_user_account_request_to_product_fails_if_reviewed(
    app: web.Application,
    product_name: ProductName,
    product_owner_user: dict[str, Any],
):
    sqlalchemy_async_engine = get_asyncpg_engine(app)
    pre_registration_id = await create_user_pre_registration(
        sqlalchemy_async_engine,
        email="move-reviewed@example.com",
        created_by=product_owner_user["id"],
        product_name=product_name,
        institution="Reviewed University",
    )

    async with sqlalchemy_async_engine.connect() as conn:
        await conn.execute(
            users_pre_registration_details.update()
            .values(account_request_status=AccountRequestStatus.APPROVED)
            .where(users_pre_registration_details.c.id == pre_registration_id)
        )
        await conn.commit()

    with pytest.raises(PreRegistrationAlreadyReviewedError):
        await _accounts_service.move_user_account_request_to_product(
            app,
            pre_registration_id=pre_registration_id,
            new_product_name=product_name,
            moved_by=product_owner_user["id"],
        )


async def test_move_user_account_request_to_product_fails_if_linked(
    app: web.Application,
    product_name: ProductName,
    product_owner_user: dict[str, Any],
):
    sqlalchemy_async_engine = get_asyncpg_engine(app)
    target_product = await _get_other_existing_product_name(app, current_product_name=product_name)

    # Create pre-reg WITHOUT auto-linking so status stays PENDING
    pre_registration_id = await create_user_pre_registration(
        sqlalchemy_async_engine,
        email="linked-pending@example.com",
        created_by=product_owner_user["id"],
        product_name=product_name,
        institution="Linked University",
        link_to_existing_user=False,
    )

    # Manually set user_id while keeping status=PENDING to simulate
    # a pre-registration linked to an account but not yet reviewed
    async with sqlalchemy_async_engine.connect() as conn:
        await conn.execute(
            users_pre_registration_details.update()
            .values(user_id=product_owner_user["id"])
            .where(users_pre_registration_details.c.id == pre_registration_id)
        )
        await conn.commit()

    with pytest.raises(PreRegistrationAlreadyLinkedToAccountError):
        await _accounts_service.move_user_account_request_to_product(
            app,
            pre_registration_id=pre_registration_id,
            new_product_name=target_product,
            moved_by=product_owner_user["id"],
        )


async def test_move_user_account_request_to_product_fails_on_duplicate_target(
    app: web.Application,
    product_name: ProductName,
    product_owner_user: dict[str, Any],
):
    sqlalchemy_async_engine = get_asyncpg_engine(app)
    email = "duplicate-move@example.com"
    target_product = await _get_other_existing_product_name(app, current_product_name=product_name)

    source_pre_registration_id = await create_user_pre_registration(
        sqlalchemy_async_engine,
        email=email,
        created_by=product_owner_user["id"],
        product_name=product_name,
        institution="Source University",
    )
    await create_user_pre_registration(
        sqlalchemy_async_engine,
        email=email,
        created_by=product_owner_user["id"],
        product_name=target_product,
        institution="Target University",
    )

    with pytest.raises(PreRegistrationDuplicateInProductError):
        await _accounts_service.move_user_account_request_to_product(
            app,
            pre_registration_id=source_pre_registration_id,
            new_product_name=target_product,
            moved_by=product_owner_user["id"],
        )


@pytest.mark.parametrize(
    "first_product_final_status",
    [
        AccountRequestStatus.APPROVED,
        AccountRequestStatus.REJECTED,
    ],
    ids=["approved", "rejected"],
)
async def test_pre_register_user_on_second_product_after_reviewed_on_first(
    app: web.Application,
    product_name: ProductName,
    product_owner_user: dict[str, Any],
    sqlalchemy_async_engine: AsyncEngine,
    first_product_final_status: AccountRequestStatus,
):
    """A user pre-registered (and reviewed) on product A must be allowed to
    pre-register on a different product B.

    Regression test for the bug where `_build_left_outer_join_query` returned
    all pre-registration rows for a given email regardless of product_name,
    causing `pre_register_user` to raise `AlreadyPreRegisteredError` even when
    the existing pre-registration belongs to a different product.
    """

    product_a = product_name
    email = "cross-product-prereg@example.com"
    reviewer_id = product_owner_user["id"]

    async with insert_and_get_product_lifespan(sqlalchemy_async_engine) as product_b_row:
        product_b = ProductName(product_b_row["name"])

        # 1. Pre-register on product A
        pre_registration_id = await create_user_pre_registration(
            sqlalchemy_async_engine,
            email=email,
            created_by=reviewer_id,
            product_name=product_a,
            pre_first_name="Cross",
            pre_last_name="Product",
            institution="Cross University",
        )

        # 2. Review the product-A pre-registration (approve or reject)

        await _accounts_repository.review_user_pre_registration(
            sqlalchemy_async_engine,
            pre_registration_id=pre_registration_id,
            reviewed_by=reviewer_id,
            new_status=first_product_final_status,
        )

        # 3. Build a minimal profile for product B pre-registration
        profile = UserAccountRestPreRegister.model_validate(
            {
                "firstName": "Cross",
                "lastName": "Product",
                "email": email,
                "address": "1 Test St",
                "city": "Testville",
                "postalCode": "00000",
                "country": "US",
                "phone": None,
            }
        )

        # 4. Pre-registering on product B must NOT raise AlreadyPreRegisteredError
        try:
            await _accounts_service.pre_register_user(
                app,
                profile=profile,
                creator_user_id=reviewer_id,
                product_name=product_b,
            )
        except AlreadyPreRegisteredError:
            pytest.fail(
                f"pre_register_user raised AlreadyPreRegisteredError for product {product_b!r} "
                f"even though the existing pre-registration belongs to product {product_a!r}"
            )
        finally:
            # Clean up both rows — must run even if the test fails
            async with sqlalchemy_async_engine.connect() as conn:
                await conn.execute(
                    sa.delete(users_pre_registration_details).where(users_pre_registration_details.c.pre_email == email)
                )
                await conn.commit()


async def test_pre_register_existing_account_user_on_new_product(
    app: web.Application,
    product_name: ProductName,
    product_owner_user: dict[str, Any],
    sqlalchemy_async_engine: AsyncEngine,
):
    """A user with an existing account (row in `users`) that is pre-registered and
    linked on product A must still be allowed to pre-register on a different product B.

    Regression test for the bug where `pre_register_user`'s duplicate check relied on
    `search_users_accounts`, whose right-outer-join query matched the registered user by
    email regardless of `product_name`. This caused `AlreadyPreRegisteredError` to be
    raised for product B even though no pre-registration existed there.
    """
    product_a = product_name
    # Use the existing account's email so the pre-registration links to `users`
    email = product_owner_user["email"]
    user_id = product_owner_user["id"]

    async with insert_and_get_product_lifespan(sqlalchemy_async_engine) as product_b_row:
        product_b = ProductName(product_b_row["name"])

        # 1. Pre-register the existing account on product A (auto-links user_id)
        pre_registration_id = await create_user_pre_registration(
            sqlalchemy_async_engine,
            email=email,
            created_by=user_id,
            product_name=product_a,
            pre_first_name="Existing",
            pre_last_name="Account",
            institution="Existing University",
        )

        # Sanity: the pre-registration is linked to the existing account
        async with sqlalchemy_async_engine.connect() as conn:
            linked_user_id = await conn.scalar(
                sa.select(users_pre_registration_details.c.user_id).where(
                    users_pre_registration_details.c.id == pre_registration_id
                )
            )
        assert linked_user_id == user_id

        # 2. Build a minimal profile for product B pre-registration
        profile = UserAccountRestPreRegister.model_validate(
            {
                "firstName": "Existing",
                "lastName": "Account",
                "email": email,
                "address": "1 Test St",
                "city": "Testville",
                "postalCode": "00000",
                "country": "US",
                "phone": None,
            }
        )

        # 3. Pre-registering on product B must NOT raise AlreadyPreRegisteredError
        try:
            await _accounts_service.pre_register_user(
                app,
                profile=profile,
                creator_user_id=user_id,
                product_name=product_b,
            )
        except AlreadyPreRegisteredError:
            pytest.fail(
                f"pre_register_user raised AlreadyPreRegisteredError for product {product_b!r} "
                f"even though the existing account has no pre-registration in that product"
            )
        finally:
            # Clean up both rows — must run even if the test fails
            async with sqlalchemy_async_engine.connect() as conn:
                await conn.execute(
                    sa.delete(users_pre_registration_details).where(users_pre_registration_details.c.pre_email == email)
                )
                await conn.commit()


async def test_pre_register_user_concurrent_duplicate_submission_is_a_conflict(
    app: web.Application,
    product_name: ProductName,
    sqlalchemy_async_engine: AsyncEngine,
    faker: Faker,
    country_name: str,
    mocker: MockerFixture,
):
    email = faker.email()
    first_name = faker.first_name()
    last_name = faker.last_name()
    profile = UserAccountRestPreRegister.model_validate(
        {
            "firstName": first_name,
            "lastName": last_name,
            "email": email,
            "address": faker.address().replace("\n", ", "),
            "city": faker.city(),
            "postalCode": faker.postcode(),
            "country": country_name,
            "phone": None,
        }
    )

    # A concurrent request inserts and commits first ...
    await create_user_pre_registration(
        sqlalchemy_async_engine,
        email=email,
        product_name=product_name,
        pre_first_name=first_name,
        pre_last_name=last_name,
    )

    mocker.patch.object(
        _accounts_repository,
        "check_pre_registration_email_exists_in_product",
        new_callable=AsyncMock,
        return_value=False,
    )

    try:
        with pytest.raises(AlreadyPreRegisteredError):
            await _accounts_service.pre_register_user(
                app,
                profile=profile,
                creator_user_id=None,
                product_name=product_name,
            )

        # the losing insert left no partial row behind
        async with sqlalchemy_async_engine.connect() as conn:
            num_rows = await conn.scalar(
                sa.select(sa.func.count())
                .select_from(users_pre_registration_details)
                .where(users_pre_registration_details.c.pre_email == email)
            )
        assert num_rows == 1
    finally:
        async with sqlalchemy_async_engine.connect() as conn:
            await conn.execute(
                sa.delete(users_pre_registration_details).where(users_pre_registration_details.c.pre_email == email)
            )
            await conn.commit()


async def test_pending_request_lookup_resolves_only_the_exact_email(
    app: web.Application,
    product_name: ProductName,
    product_owner_user: dict[str, Any],
    pre_registration_details_db_cleanup: None,
):
    """A lookup for a reviewed email must resolve that email's own row, never a
    newer row whose email merely contains it."""
    sqlalchemy_async_engine = get_asyncpg_engine(app)
    reviewed_email = "reviewed@example.com"
    containing_email = "reviewed@example.com.secondary.example"

    reviewed_id = await create_user_pre_registration(
        sqlalchemy_async_engine,
        email=reviewed_email,
        created_by=product_owner_user["id"],
        product_name=product_name,
        pre_first_name="First",
        pre_last_name="Applicant",
        institution="Test University",
    )
    containing_id = await create_user_pre_registration(
        sqlalchemy_async_engine,
        email=containing_email,
        created_by=product_owner_user["id"],
        product_name=product_name,
        pre_first_name="Second",
        pre_last_name="Applicant",
        institution="Test University",
    )

    async with sqlalchemy_async_engine.connect() as conn:
        reviewed_created = await conn.scalar(
            sa.select(users_pre_registration_details.c.created).where(
                users_pre_registration_details.c.id == reviewed_id
            )
        )
        assert reviewed_created is not None
        # the second row is linked to an account and is the newest row, so a
        # substring lookup would answer from it instead of the reviewed row
        await conn.execute(
            sa.update(users_pre_registration_details)
            .values(user_id=product_owner_user["id"], created=reviewed_created + timedelta(hours=1))
            .where(users_pre_registration_details.c.id == containing_id)
        )
        await conn.commit()

    assert (
        await _accounts_service.get_registered_user_id_for_pending_request(
            app, email=reviewed_email, product_name=product_name
        )
        is None
    )

    # the reviewed row answers for itself once it has an account
    async with sqlalchemy_async_engine.connect() as conn:
        await conn.execute(
            sa.update(users_pre_registration_details)
            .values(user_id=product_owner_user["id"])
            .where(users_pre_registration_details.c.id == reviewed_id)
        )
        await conn.commit()

    assert (
        await _accounts_service.get_registered_user_id_for_pending_request(
            app, email=reviewed_email, product_name=product_name
        )
        == product_owner_user["id"]
    )
