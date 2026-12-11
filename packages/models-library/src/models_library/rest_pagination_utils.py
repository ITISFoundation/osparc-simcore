from math import ceil
from typing import (  # https://docs.pydantic.dev/latest/api/standard_library_types/#typeddict
    Any,
    NamedTuple,
    Protocol,
    TypedDict,
    runtime_checkable,
)

from pydantic import AnyHttpUrl, TypeAdapter

from .rest_pagination import PageLinks, PageMetaInfoLimitOffset

# NOTE: In this repo we use two type of URL-like data structures:
#  - from yarl (aiohttp-style) and
#  - from starlette (fastapi-style)
#
# Here define protocol to avoid including starlette  or yarl in this library's requirements
# and a helper function below that can handle both protocols at runtime
#


@runtime_checkable
class _YarlURL(Protocol):
    def update_query(self, query) -> _YarlURL: ...


class _StarletteURL(Protocol):
    # SEE starlette.data_structures.URL
    #  in https://github.com/encode/starlette/blob/master/starlette/datastructures.py#L130

    def replace_query_params(self, **kwargs: Any) -> _StarletteURL: ...


_URLType = _YarlURL | _StarletteURL


def _replace_query(url: _URLType, query: dict[str, Any]) -> str:
    """This helper function ensures query replacement works with both"""
    new_url: _URLType | _StarletteURL
    if isinstance(url, _YarlURL):
        new_url = url.update_query(query)
    else:
        new_url = url.replace_query_params(**query)

    new_url_str = f"{new_url}"
    return f"{TypeAdapter(AnyHttpUrl).validate_python(new_url_str)}"


class PageDict(TypedDict):
    _meta: Any
    _links: Any
    data: list[Any]


def _last_page_index(total: int, limit: int) -> int:
    """Index of the page holding the last item; 0 for an empty collection"""
    return ceil(total / limit) - 1 if total > 0 else 0


class PagePositions(NamedTuple):
    """Offset of each navigation link; None means the link does not exist"""

    self: int
    first: int
    prev: int | None
    next: int | None
    last: int


def page_positions(*, total: int, limit: int, offset: int) -> PagePositions:
    """Navigation offsets of a limit/offset page, independent of any URL representation

    An offset at or beyond `total` addresses a valid empty page: `self` echoes the
    requested offset and `next` is absent. `prev` is `offset` one page back, clamped
    at zero, and absent only on the first page or an empty collection; from a stale
    offset it lands past the last page so that following it keeps stepping back.
    """
    last_offset = _last_page_index(total, limit) * limit
    return PagePositions(
        self=offset,
        first=0,
        prev=max(offset - limit, 0) if offset > 0 and total > 0 else None,
        next=min(offset + limit, last_offset) if offset < last_offset and total > 0 else None,
        last=last_offset,
    )


def paginate_data(
    chunk: list[Any],
    *,
    request_url: _URLType,
    total: int,
    limit: int,
    offset: int,
) -> PageDict:
    """Builds page-like objects to feed to Page[ItemT] pydantic model class

    Usage:

        obj: PageDict = paginate_data( ... )
        model = Page[MyModelItem].model_validate(obj)

    raises ValidationError
    """
    positions = page_positions(total=total, limit=limit, offset=offset)

    data = [item.model_dump() if hasattr(item, "model_dump") else item for item in chunk]

    def _url(position: int) -> str:
        return _replace_query(request_url, {"offset": position, "limit": limit})

    return PageDict(
        _meta=PageMetaInfoLimitOffset(total=total, count=len(data), limit=limit, offset=offset),
        _links=PageLinks(
            self=_url(positions.self),
            first=_url(positions.first),
            prev=None if positions.prev is None else _url(positions.prev),
            next=None if positions.next is None else _url(positions.next),
            last=_url(positions.last),
        ),
        data=data,
    )


def paginate_stream_chunk(
    chunk: list[Any],
    *,
    request_url: _URLType,
    cursor: int,
    has_more: bool,
) -> PageDict:
    data = [item.model_dump() if hasattr(item, "model_dump") else item for item in chunk]

    return PageDict(
        _meta={
            "cursor": cursor,
            "count": len(chunk),
            "has_more": has_more,
        },
        _links={
            "self": _replace_query(request_url, {"cursor": cursor}),
            "next": (_replace_query(request_url, {"cursor": cursor + len(chunk)}) if has_more else None),
        },
        data=data,
    )
