import pickle
from typing import Any

import pytest
from models_library.api_schemas_catalog.services import PageRpcServiceSummary
from models_library.rest_pagination import PageQueryParameters
from models_library.rpc.webserver.projects import PageRpcProjectJobRpcGet
from models_library.rpc_pagination import PageRefsParams, PageRpc
from pytest_simcore.examples.models_library import RPC_PAGE_EXAMPLES


@pytest.mark.parametrize("example", RPC_PAGE_EXAMPLES)
def test_create_page_rpc(example: dict[str, Any]):
    expected = PageRpc.model_validate(example)

    assert PageRpc[str].create(
        expected.data,
        total=expected.meta.total,
        limit=expected.meta.limit,
        offset=expected.meta.offset,
    )


def test_page_rpc_aliases_are_picklable():
    # RPC payloads pickle these aliases, and `pickle` resolves a class through its `__module__` and
    # `__qualname__`. They are parametrized in a module other than `rpc_pagination`, which pydantic
    # 2.14.0 and 2.14.1 did not register where `pickle` looks for it.
    # SEE https://github.com/pydantic/pydantic/issues/13991
    for alias in (PageRpcProjectJobRpcGet, PageRpcServiceSummary):
        assert pickle.loads(pickle.dumps(alias)) is alias  # noqa: S301


@pytest.mark.parametrize(
    "total, limit, offset",
    [
        pytest.param(0, 10, 0, id="empty collection at the beginning"),
        pytest.param(0, 10, 5, id="offset beyond an empty collection"),
    ],
)
def test_page_rpc_empty_collection_has_no_previous_or_next_page(total: int, limit: int, offset: int):
    refs = PageRefsParams.create(total=total, limit=limit, offset=offset)

    assert refs.self == PageQueryParameters(limit=limit, offset=offset)
    assert refs.first == PageQueryParameters(limit=limit, offset=0)
    assert refs.last == PageQueryParameters(limit=limit, offset=0)
    assert refs.prev is None
    assert refs.next is None


@pytest.mark.parametrize(
    "total, limit, offset, expected_prev_offset, expected_next_offset, expected_last_offset",
    [
        pytest.param(72, 10, 0, None, 10, 70, id="first page"),
        pytest.param(72, 10, 40, 30, 50, 70, id="middle page"),
        pytest.param(72, 10, 72, 62, None, 70, id="offset equal to total"),
        pytest.param(72, 10, 80, 70, None, 70, id="offset beyond total"),
    ],
)
def test_page_rpc_navigation_links_track_the_requested_offset(
    total: int,
    limit: int,
    offset: int,
    expected_prev_offset: int | None,
    expected_next_offset: int | None,
    expected_last_offset: int,
):
    """prev and next step one page from the requested offset

    Past the last page next is absent and prev keeps stepping back, so a client
    holding a stale offset can walk back toward the collection.
    """

    def _params(page_offset: int | None) -> PageQueryParameters | None:
        return None if page_offset is None else PageQueryParameters(limit=limit, offset=page_offset)

    refs = PageRefsParams.create(total=total, limit=limit, offset=offset)

    assert refs.self == _params(offset)
    assert refs.first == _params(0)
    assert refs.prev == _params(expected_prev_offset)
    assert refs.next == _params(expected_next_offset)
    assert refs.last == _params(expected_last_offset)
