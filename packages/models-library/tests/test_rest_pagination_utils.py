import pytest
from models_library.rest_pagination import Page, PageLinks, PageMetaInfoLimitOffset
from models_library.rest_pagination_utils import PageDict, paginate_data
from yarl import URL


@pytest.mark.parametrize(
    "base_url",
    [
        "http://site.com",
        "http://site.com/",
        "http://some/random/url.com",
        "http://some/random/url.com/",
        "http://s.s.s.s.subsite.site.com",
        "http://s.s.s.s.subsite.site.com/",
        "http://10.0.0.1.nip.io/",
        "http://10.0.0.1.nip.io:8091/",
        "http://10.0.0.1.nip.io",
        "http://10.0.0.1.nip.io:8091",
    ],
)
def test_paginating_data(base_url):
    # create random data
    total_number_of_items = 29
    limit = 9
    data_chunk = list(range(limit))
    request_url = URL(f"{base_url}?some=1&random=4&query=true")

    number_of_chunks = total_number_of_items // limit + 1
    last_chunk_size = total_number_of_items % limit
    last_chunk_offset = (number_of_chunks - 1) * len(data_chunk)

    # first "call"
    offset = 0
    data_obj: PageDict = paginate_data(
        data_chunk,
        total=total_number_of_items,
        limit=limit,
        offset=offset,
        request_url=request_url,
    )
    assert data_obj

    model_instance = Page[int].model_validate(data_obj)
    assert model_instance
    assert model_instance.meta == PageMetaInfoLimitOffset(
        total=total_number_of_items, count=len(data_chunk), limit=limit, offset=offset
    )
    assert model_instance.links == PageLinks(
        self=str(URL(base_url).with_query(f"some=1&random=4&query=true&offset={offset}&limit={limit}")),
        first=str(URL(base_url).with_query(f"some=1&random=4&query=true&offset=0&limit={limit}")),
        prev=None,
        next=str(URL(base_url).with_query(f"some=1&random=4&query=true&offset={offset + limit}&limit={limit}")),
        last=str(URL(base_url).with_query(f"some=1&random=4&query=true&offset={last_chunk_offset}&limit={limit}")),
    )

    # next "call"s
    for _ in range(1, number_of_chunks - 1):
        offset += len(data_chunk)
        assert model_instance.links.next is not None

        data_obj: PageDict = paginate_data(  # type: ignore[no-redef]
            data_chunk,
            request_url=URL(model_instance.links.next),
            total=total_number_of_items,
            limit=limit,
            offset=offset,
        )

        model_instance = Page[int].model_validate(data_obj)
        assert model_instance
        assert model_instance.meta == PageMetaInfoLimitOffset(
            total=total_number_of_items,
            count=len(data_chunk),
            limit=limit,
            offset=offset,
        )
        assert model_instance.links == PageLinks(
            self=str(URL(base_url).with_query(f"some=1&random=4&query=true&offset={offset}&limit={limit}")),
            first=str(URL(base_url).with_query(f"some=1&random=4&query=true&offset=0&limit={limit}")),
            prev=str(URL(base_url).with_query(f"some=1&random=4&query=true&offset={offset - limit}&limit={limit}")),
            next=str(URL(base_url).with_query(f"some=1&random=4&query=true&offset={offset + limit}&limit={limit}")),
            last=str(URL(base_url).with_query(f"some=1&random=4&query=true&offset={last_chunk_offset}&limit={limit}")),
        )

    # last "call"
    #
    offset += len(data_chunk)
    data_chunk = data_chunk[:last_chunk_size]

    assert offset == last_chunk_offset

    assert model_instance.links.next is not None
    data_obj: PageDict = paginate_data(  # type: ignore[no-redef]
        data_chunk,
        request_url=URL(model_instance.links.next),
        total=total_number_of_items,
        limit=limit,
        offset=offset,
    )
    assert data_obj

    model_instance = Page[int].model_validate(data_obj)
    assert model_instance

    assert model_instance.meta == PageMetaInfoLimitOffset(
        total=total_number_of_items,
        count=len(data_chunk),
        limit=limit,
        offset=offset,
    )
    assert model_instance.links == PageLinks(
        self=str(URL(base_url).with_query(f"some=1&random=4&query=true&offset={offset}&limit={limit}")),
        first=str(URL(base_url).with_query(f"some=1&random=4&query=true&offset=0&limit={limit}")),
        prev=str(
            URL(base_url).with_query(f"some=1&random=4&query=true&offset={last_chunk_offset - limit}&limit={limit}")
        ),
        next=None,
        last=str(URL(base_url).with_query(f"some=1&random=4&query=true&offset={last_chunk_offset}&limit={limit}")),
    )


@pytest.mark.parametrize(
    "total_number_of_items, limit, offset, expected_prev_offset, last_page_offset",
    [
        pytest.param(72, 10, 80, 70, 70, id="one page past the end"),  # last page holds items 70-71
        pytest.param(3, 10, 1000, 990, 0, id="far past the end"),
    ],
)
def test_paginating_past_the_end_returns_an_empty_page(
    total_number_of_items: int,
    limit: int,
    offset: int,
    expected_prev_offset: int,
    last_page_offset: int,
):
    """An offset at or beyond total yields an empty page

    prev is one page before self even when that lands past the last page, so
    following prev from a stale offset decrements by limit toward the collection.
    """
    request_url = URL("http://site.com/projects")

    data_obj: PageDict = paginate_data(
        [],
        total=total_number_of_items,
        limit=limit,
        offset=offset,
        request_url=request_url,
    )
    page = Page[int].model_validate(data_obj)

    assert page.data == []
    assert page.meta == PageMetaInfoLimitOffset(total=total_number_of_items, count=0, limit=limit, offset=offset)
    assert f"{page.links.self}" == f"{request_url.with_query(f'offset={offset}&limit={limit}')}"
    assert f"{page.links.first}" == f"{request_url.with_query(f'offset=0&limit={limit}')}"
    assert f"{page.links.prev}" == f"{request_url.with_query(f'offset={expected_prev_offset}&limit={limit}')}"
    assert page.links.next is None
    assert f"{page.links.last}" == f"{request_url.with_query(f'offset={last_page_offset}&limit={limit}')}"


@pytest.mark.parametrize(
    "offset",
    [
        pytest.param(0, id="at the beginning"),
        pytest.param(5, id="beyond the empty collection"),
    ],
)
def test_paginating_empty_collection_has_no_previous_or_next_links(offset: int):
    limit = 10
    request_url = URL("http://site.com/projects")

    data_obj: PageDict = paginate_data([], total=0, limit=limit, offset=offset, request_url=request_url)
    page = Page[int].model_validate(data_obj)

    assert page.data == []
    assert page.meta == PageMetaInfoLimitOffset(total=0, count=0, limit=limit, offset=offset)
    assert f"{page.links.self}" == f"{request_url.with_query(f'offset={offset}&limit={limit}')}"
    assert f"{page.links.first}" == f"{request_url.with_query(f'offset=0&limit={limit}')}"
    assert f"{page.links.last}" == f"{request_url.with_query(f'offset=0&limit={limit}')}"
    assert page.links.prev is None
    assert page.links.next is None
