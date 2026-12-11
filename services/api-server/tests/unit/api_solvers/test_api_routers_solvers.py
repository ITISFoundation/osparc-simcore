# pylint: disable=protected-access
# pylint: disable=redefined-outer-name
# pylint: disable=too-many-arguments
# pylint: disable=unused-argument
# pylint: disable=unused-variable


import httpx2
import pytest
from fastapi import status
from pydantic import TypeAdapter
from pytest_mock import MockType
from pytest_simcore.helpers.catalog_rpc import ZeroListingCatalogRpcSideEffects
from simcore_service_api_server._meta import API_VTAG
from simcore_service_api_server.models.pagination import OnePage, Page
from simcore_service_api_server.models.schemas.solvers import Solver, SolverPort


async def test_list_all_solvers(
    mocked_catalog_rpc_api: dict[str, MockType],
    client: httpx2.AsyncClient,
    auth: httpx2.BasicAuth,
):
    response = await client.get(f"/{API_VTAG}/solvers", auth=auth)
    assert response.status_code == status.HTTP_200_OK


async def test_list_all_solvers_paginated(
    mocked_catalog_rpc_api: dict[str, MockType],
    client: httpx2.AsyncClient,
    auth: httpx2.BasicAuth,
):
    response = await client.get(f"/{API_VTAG}/solvers/page", auth=auth)
    assert response.status_code == status.HTTP_200_OK
    assert len(response.json()["items"]) == response.json()["total"]


async def test_list_all_solvers_paginated_with_filters(
    mocked_catalog_rpc_api: dict[str, MockType],
    client: httpx2.AsyncClient,
    auth: httpx2.BasicAuth,
):
    # Test filter by solver_id
    response = await client.get(
        f"/{API_VTAG}/solvers/page?solver_id=simcore/services/comp/itis/*",
        auth=auth,
    )
    assert response.status_code == status.HTTP_200_OK
    solvers = response.json()["items"]
    assert all("simcore/services/comp/itis/" in solver["id"] for solver in solvers)

    # Test filter by version_display
    response = await client.get(
        f"/{API_VTAG}/solvers/page?version_display=*Xtreme*",
        auth=auth,
    )
    assert response.status_code == status.HTTP_200_OK
    solvers = response.json()["items"]
    assert all(solver["version_display"] and "Xtreme" in solver["version_display"] for solver in solvers)

    # Test combination of both filters
    response = await client.get(
        f"/{API_VTAG}/solvers/page?solver_id=simcore/services/comp/itis/*&version_display=*Xtreme*",
        auth=auth,
    )
    assert response.status_code == status.HTTP_200_OK
    solvers = response.json()["items"]
    assert all(
        "simcore/services/comp/itis/" in solver["id"]
        and solver["version_display"]
        and "Xtreme" in solver["version_display"]
        for solver in solvers
    )


async def test_list_all_solvers_releases(
    mocked_catalog_rpc_api: dict[str, MockType],
    client: httpx2.AsyncClient,
    auth: httpx2.BasicAuth,
):
    response = await client.get(f"/{API_VTAG}/solvers/releases", auth=auth)
    assert response.status_code == status.HTTP_200_OK


async def test_list_all_solvers_releases_paginated(
    mocked_catalog_rpc_api: dict[str, MockType],
    client: httpx2.AsyncClient,
    auth: httpx2.BasicAuth,
):
    solver_key = "simcore/services/comp/itis/sleeper"
    response = await client.get(f"/{API_VTAG}/solvers/{solver_key}/releases/page", auth=auth)
    assert response.status_code == status.HTTP_200_OK
    assert len(response.json()["items"]) == response.json()["total"]


async def test_list_solver_releases(
    mocked_catalog_rpc_api: dict[str, MockType],
    client: httpx2.AsyncClient,
    auth: httpx2.BasicAuth,
):
    solver_key = "simcore/services/comp/itis/sleeper"
    response = await client.get(f"/{API_VTAG}/solvers/{solver_key}/releases", auth=auth)
    assert response.status_code == status.HTTP_200_OK


@pytest.mark.parametrize("catalog_rpc_side_effects", [ZeroListingCatalogRpcSideEffects()], indirect=True)
async def test_list_solver_releases_returns_empty_list_when_history_is_empty(
    mocked_catalog_rpc_api: dict[str, MockType],
    client: httpx2.AsyncClient,
    auth: httpx2.BasicAuth,
):
    solver_key = "simcore/services/comp/itis/sleeper"
    response = await client.get(f"/{API_VTAG}/solvers/{solver_key}/releases", auth=auth)
    assert response.status_code == status.HTTP_200_OK
    assert response.json() == []


@pytest.mark.parametrize("catalog_rpc_side_effects", [ZeroListingCatalogRpcSideEffects()], indirect=True)
async def test_list_solver_releases_page_returns_empty_page_when_history_is_empty(
    mocked_catalog_rpc_api: dict[str, MockType],
    client: httpx2.AsyncClient,
    auth: httpx2.BasicAuth,
):
    solver_key = "simcore/services/comp/itis/sleeper"
    response = await client.get(f"/{API_VTAG}/solvers/{solver_key}/releases/page", auth=auth)
    assert response.status_code == status.HTTP_200_OK

    page = TypeAdapter(Page[Solver]).validate_python(response.json())
    assert page.items == []
    assert page.total == 0


async def test_list_solver_releases_page_returns_empty_page_when_offset_past_last_release(
    mocked_catalog_rpc_api: dict[str, MockType],
    client: httpx2.AsyncClient,
    auth: httpx2.BasicAuth,
):
    """An offset past the last release is an empty page, not an error."""
    solver_key = "simcore/services/comp/itis/sleeper"

    first_response = await client.get(f"/{API_VTAG}/solvers/{solver_key}/releases/page", auth=auth)
    assert first_response.status_code == status.HTTP_200_OK
    first_page = TypeAdapter(Page[Solver]).validate_python(first_response.json())
    assert first_page.items, "expected a non-empty first page"

    response = await client.get(
        f"/{API_VTAG}/solvers/{solver_key}/releases/page",
        params={"offset": first_page.total},
        auth=auth,
    )
    assert response.status_code == status.HTTP_200_OK

    page = TypeAdapter(Page[Solver]).validate_python(response.json())
    assert page.items == []
    assert page.total == first_page.total


async def test_get_solver_release(
    mocked_catalog_rpc_api: dict[str, MockType],
    client: httpx2.AsyncClient,
    auth: httpx2.BasicAuth,
):
    solver_key = "simcore/services/comp/itis/sleeper"
    solver_version = "2.2.1"
    response = await client.get(f"/{API_VTAG}/solvers/{solver_key}/releases/{solver_version}", auth=auth)
    assert response.status_code == status.HTTP_200_OK

    solver = Solver.model_validate(response.json())
    assert solver.version_display == "2 Xtreme"


async def test_list_solver_ports(
    mocked_catalog_rpc_api: dict[str, MockType],
    client: httpx2.AsyncClient,
    auth: httpx2.BasicAuth,
):
    resp = await client.get(
        f"/{API_VTAG}/solvers/simcore/services/comp/itis/sleeper/releases/2.1.4/ports",
        auth=auth,
    )
    assert resp.status_code == status.HTTP_200_OK

    assert resp.json() == {
        "total": 2,
        "items": [
            {
                "key": "input_1",
                "kind": "input",
                "content_schema": {
                    "title": "Sleep interval",
                    "type": "integer",
                    "x_unit": "second",
                    "minimum": 0,
                    "maximum": 5,
                },
            },
            {
                "key": "output_1",
                "kind": "output",
                "content_schema": {
                    "description": "Integer is generated in range [1-9]",
                    "title": "File containing one random integer",
                    "type": "string",
                },
            },
        ],
    }


async def test_list_solver_ports_again(
    mocked_catalog_rpc_api: dict[str, MockType],
    client: httpx2.AsyncClient,
    auth: httpx2.BasicAuth,
):
    solver_key = "simcore/services/comp/itis/sleeper"
    solver_version = "3.2.1"
    response = await client.get(f"/{API_VTAG}/solvers/{solver_key}/releases/{solver_version}/ports", auth=auth)
    assert response.status_code == status.HTTP_200_OK
    assert TypeAdapter(OnePage[SolverPort]).validate_python(response.json())


async def test_solvers_page_pagination_links(
    mocked_catalog_rpc_api: dict[str, MockType],
    client: httpx2.AsyncClient,
    auth: httpx2.BasicAuth,
):
    # Use a small limit to ensure pagination is needed
    limit = 2
    response = await client.get(f"/{API_VTAG}/solvers/page?limit={limit}", auth=auth)

    assert response.status_code == status.HTTP_200_OK

    response_data = response.json()
    assert "links" in response_data, "Response should contain links section"

    links = response_data["links"]
    assert "next" in links, "Pagination should include 'next' link"
    assert "prev" in links, "Pagination should include 'prev' link"
    assert "first" in links, "Pagination should include 'first' link"
    assert "last" in links, "Pagination should include 'last' link"
    assert "self" in links, "Pagination should include 'self' link"

    # Verify the self link contains the correct limit parameter
    assert f"limit={limit}" in links["self"], "Self link should reflect the requested limit"


async def test_solvers_page_pagination_last_page(
    mocked_catalog_rpc_api: dict[str, MockType],
    client: httpx2.AsyncClient,
    auth: httpx2.BasicAuth,
):
    # Get total count first
    response = await client.get(f"/{API_VTAG}/solvers/page", auth=auth)
    assert response.status_code == status.HTTP_200_OK
    total_items = response.json()["total"]

    assert total_items > 1, (
        "Total items in MOCK examples should be greater than 1 for pagination test "
        "since we need 'prev', 'self' and 'prev' links"
    )
    last_item = total_items - 1
    page_size = 1

    # Request the last page by using the total count as offset
    response = await client.get(f"/{API_VTAG}/solvers/page?limit={page_size}&offset={last_item}", auth=auth)
    assert response.status_code == status.HTTP_200_OK

    response_data = response.json()
    assert "links" in response_data, "Response should contain links section"

    links = response_data["links"]
    assert links["next"] is None, "Next link should be None for the last page (size=1)"
    assert links["prev"] is not None, "Prev link should be present for the last page (size=1)"
    assert links["last"] == links["self"], "Last link should be the same as self link for the last page"
