"""Helpers shared by `test_projects_crud_handlers.py` and
`test_projects_crud_handlers__list.py`.
"""

from math import ceil
from typing import Any

from models_library.rest_pagination import (
    DEFAULT_NUMBER_OF_ITEMS_PER_PAGE,
    MAXIMUM_NUMBER_OF_ITEMS_PER_PAGE,
    MINIMUM_NUMBER_OF_ITEMS_PER_PAGE,
)
from yarl import URL


def assert_page_meta_and_links(
    meta: dict[str, Any],
    links: dict[str, Any],
    complete_url: URL,
    query_parameters: dict[str, Any],
) -> None:
    """Asserts the metadata and navigation links of a projects listing page

    The offset and limit defaults mirror ProjectsListQueryParams, which reuses
    PageQueryParameters from models_library.rest_pagination.
    An offset at or beyond total addresses an empty page, so an empty collection has
    neither a previous nor a next link.
    """
    exp_offset = max(int(query_parameters.get("offset", 0)), 0)
    exp_limit = max(
        MINIMUM_NUMBER_OF_ITEMS_PER_PAGE,
        min(
            int(query_parameters.get("limit", DEFAULT_NUMBER_OF_ITEMS_PER_PAGE)),
            MAXIMUM_NUMBER_OF_ITEMS_PER_PAGE,
        ),
    )
    assert meta["offset"] == exp_offset
    assert meta["limit"] == exp_limit
    exp_last_page = max(ceil(meta["total"] / meta["limit"] - 1), 0)
    assert links["self"] == str(complete_url.update_query({"offset": exp_offset, "limit": exp_limit}))
    assert links["first"] == str(complete_url.update_query({"offset": 0, "limit": exp_limit}))
    assert links["last"] == str(complete_url.update_query({"offset": exp_last_page * exp_limit, "limit": exp_limit}))
    if exp_offset <= 0 or meta["total"] == 0:
        assert links["prev"] is None
    else:
        assert links["prev"] == str(
            complete_url.update_query({"offset": max(exp_offset - exp_limit, 0), "limit": exp_limit})
        )
    if exp_offset >= (exp_last_page * exp_limit):
        assert links["next"] is None
    else:
        assert links["next"] == str(
            complete_url.update_query(
                {
                    "offset": min(exp_offset + exp_limit, exp_last_page * exp_limit),
                    "limit": exp_limit,
                }
            )
        )
