"""MirrorStateStore persisting the mirror state through the app's SharedStore"""

from typing import Final

from ...models.shared_store import OutputsMirrorState, SharedStore
from ._mirror_models import MirrorState


class SharedStoreMirrorStateStore:
    """Reads and writes the mirror state fields of the SharedStore

    A save runs inside the SharedStore context manager, so it takes the
    persist lock and writes data.json to disk on exit.
    """

    def __init__(self, shared_store: SharedStore) -> None:
        self._shared_store: Final = shared_store

    async def load(self) -> MirrorState:
        stored = self._shared_store.outputs_mirror_state
        return MirrorState(
            enabled=stored.enabled,
            file_port_keys=list(stored.file_port_keys),
            non_file_port_keys=list(stored.non_file_port_keys),
            signatures=dict(stored.signatures),
        )

    async def save(self, state: MirrorState) -> None:
        async with self._shared_store:
            self._shared_store.outputs_mirror_state = OutputsMirrorState(
                enabled=state.enabled,
                file_port_keys=list(state.file_port_keys),
                non_file_port_keys=list(state.non_file_port_keys),
                signatures=dict(state.signatures),
            )
