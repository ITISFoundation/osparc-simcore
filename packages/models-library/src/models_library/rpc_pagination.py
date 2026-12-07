# mypy: disable-error-code=truthy-function
from typing import Any, Generic

from pydantic import ConfigDict, Field

from .rest_pagination import (
    DEFAULT_NUMBER_OF_ITEMS_PER_PAGE,
    MAXIMUM_NUMBER_OF_ITEMS_PER_PAGE,
    ItemT,
    Page,
    PageLimitInt,
    PageMetaInfoLimitOffset,
    PageQueryParameters,
    PageRefs,
)
from .rest_pagination_utils import page_positions

assert DEFAULT_NUMBER_OF_ITEMS_PER_PAGE  # nosec
assert MAXIMUM_NUMBER_OF_ITEMS_PER_PAGE  # nosec
assert PageLimitInt  # nosec

__all__: tuple[str, ...] = (
    "DEFAULT_NUMBER_OF_ITEMS_PER_PAGE",
    "MAXIMUM_NUMBER_OF_ITEMS_PER_PAGE",
    "PageLimitInt",
    "PageMetaInfoLimitOffset",
)


class PageRefsParams(PageRefs[PageQueryParameters]):
    @classmethod
    def create(cls, total: int, limit: int, offset: int) -> PageRefsParams:
        positions = page_positions(total=total, limit=limit, offset=offset)

        def _query(position: int | None) -> dict[str, int] | None:
            return None if position is None else {"offset": position, "limit": limit}

        return cls.model_validate(
            {
                "self": _query(positions.self),
                "first": _query(positions.first),
                "prev": _query(positions.prev),
                "next": _query(positions.next),
                "last": _query(positions.last),
            }
        )


class PageRpc(Page[ItemT], Generic[ItemT]):
    links: PageRefsParams = Field(alias="_links")  # type: ignore

    @classmethod
    def create(
        cls,
        chunk: list[Any],
        *,
        total: int,
        limit: int,
        offset: int,
    ) -> PageRpc:
        return cls(
            _meta=PageMetaInfoLimitOffset(total=total, count=len(chunk), limit=limit, offset=offset),
            _links=PageRefsParams.create(total=total, limit=limit, offset=offset),
            data=chunk,
        )

    model_config = ConfigDict(extra="forbid")
