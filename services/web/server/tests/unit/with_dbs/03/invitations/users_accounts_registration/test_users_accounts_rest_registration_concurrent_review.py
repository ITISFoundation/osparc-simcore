# pylint: disable=redefined-outer-name
# pylint: disable=too-many-arguments
# pylint: disable=unused-argument
# pylint: disable=unused-variable

import asyncio
from typing import Any

import pytest
from aiohttp.test_utils import TestClient
from common_library.users_enums import UserRole
from faker import Faker
from models_library.products import ProductName
from pytest_simcore.helpers.assert_checks import assert_status
from pytest_simcore.helpers.webserver_login import UserInfoDict
from servicelib.aiohttp import status
from servicelib.rest_constants import X_PRODUCT_NAME_HEADER
from simcore_service_webserver.users._models_pre_registration_extras import PreRegistrationExtraKey

pytest_simcore_core_services_selection = [
    "postgres",
    "redis",
    "rabbit",
]


@pytest.fixture
def user_role() -> UserRole:
    return UserRole.PRODUCT_OWNER


async def test_concurrent_rejections_commit_exactly_one_decision(
    client: TestClient,
    logged_user: UserInfoDict,
    account_request_form: dict[str, Any],
    faker: Faker,
    product_name: ProductName,
    pre_registration_details_db_cleanup: None,
):
    """Two simultaneous reviews of one request must leave exactly one decision.

    The loser answers 409 when it read the request while still PENDING (its
    guarded update then finds no pending row), or 400 when the winner's decision
    was already visible to its lookup.
    """
    assert client.app

    form_data = account_request_form.copy()
    form_data["firstName"] = faker.first_name()
    form_data["lastName"] = faker.last_name()
    form_data["email"] = faker.email()

    url = client.app.router["pre_register_user_account"].url_for()
    resp = await client.post(f"{url}", json=form_data, headers={X_PRODUCT_NAME_HEADER: product_name})
    pre_registered_data, _ = await assert_status(resp, status.HTTP_200_OK)
    pre_registered_email = pre_registered_data["email"]

    url = client.app.router["reject_user_account"].url_for()
    responses = await asyncio.gather(
        *(
            client.post(
                f"{url}",
                headers={X_PRODUCT_NAME_HEADER: product_name},
                json={"email": pre_registered_email},
            )
            for _ in range(2)
        )
    )
    codes = []
    for response in responses:
        await response.text()
        codes.append(response.status)

    assert codes.count(status.HTTP_204_NO_CONTENT) == 1
    loser_code = next(code for code in codes if code != status.HTTP_204_NO_CONTENT)
    assert loser_code in {status.HTTP_409_CONFLICT, status.HTTP_400_BAD_REQUEST}

    url = client.app.router["search_user_accounts"].url_for()
    resp = await client.get(
        f"{url}",
        params={"email": pre_registered_email},
        headers={X_PRODUCT_NAME_HEADER: product_name},
    )
    found, _ = await assert_status(resp, status.HTTP_200_OK)
    assert len(found) == 1
    assert found[0]["accountRequestStatus"] == "REJECTED"
    assert found[0]["accountRequestReviewedBy"] == logged_user["name"]
    assert found[0]["accountRequestReviewedAt"] is not None
    assert found[0]["extras"][PreRegistrationExtraKey.REJECTION] == {"send_mail": False}
