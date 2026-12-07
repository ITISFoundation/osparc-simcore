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
