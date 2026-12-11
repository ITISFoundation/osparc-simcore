"""Shared contracts of the outputs content monitor: types, results and constants other modules import."""

from collections.abc import Awaitable, Callable
from enum import Enum, auto
from typing import Annotated, Final, NamedTuple

import xxhash
from annotated_types import doc
from models_library.services_types import ServicePortKey

type Fingerprint = str

type OnStableContentCB = Annotated[
    Callable[[ServicePortKey, Fingerprint], Awaitable[None]], doc("called once content settles")
]

HASH_EXECUTOR_MAX_WORKERS: Final[
    Annotated[int, doc("threads of the executor that hashes port files, shared by all ports")]
] = 4

EMPTY_PORT_FINGERPRINT: Final[Annotated[Fingerprint, doc("fingerprint of a port whose scan found no entries")]] = (
    xxhash.xxh3_64().hexdigest()
)


class StabilityOutcome(Enum):
    STABLE = auto()  # two finished scans agreed and no hash is pending
    UNSTABLE = auto()  # no two finished scans agreed before the check ended


class ContentCheckResult(NamedTuple):
    outcome: StabilityOutcome
    fingerprint: Annotated[Fingerprint | None, doc("the proven fingerprint when STABLE, None otherwise")]
