# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument

import json
from pathlib import Path

import pytest
from simcore_service_dynamic_sidecar.models.shared_store import (
    STORE_FILE_NAME,
    OutputsMirrorState,
    SharedStore,
)
from simcore_service_dynamic_sidecar.modules.outputs._mirror_models import MirrorState
from simcore_service_dynamic_sidecar.modules.outputs._mirror_store import (
    SharedStoreMirrorStateStore,
)

_OLD_FORMAT_DATA: dict = {
    "compose_spec": None,
    "container_names": ["a_container"],
    "original_to_container_names": {},
    "volume_states": {},
}


@pytest.fixture
def shared_store_dir(tmp_path: Path) -> Path:
    path = tmp_path / "shared-store"
    path.mkdir()
    return path


async def test_a_fresh_shared_store_loads_the_default_state(shared_store_dir: Path):
    store = SharedStoreMirrorStateStore(
        await SharedStore.init_from_disk(shared_store_dir, store_file_name=STORE_FILE_NAME)
    )

    assert await store.load() == MirrorState()


async def test_saved_state_survives_reopening_the_shared_store(shared_store_dir: Path):
    state = MirrorState(
        enabled=True,
        file_port_keys=["file_1", "file_2"],
        non_file_port_keys=["num_1"],
        signatures={"file_1": "deadbeef"},
    )
    store = SharedStoreMirrorStateStore(
        await SharedStore.init_from_disk(shared_store_dir, store_file_name=STORE_FILE_NAME)
    )

    await store.save(state)

    reopened = SharedStoreMirrorStateStore(
        await SharedStore.init_from_disk(shared_store_dir, store_file_name=STORE_FILE_NAME)
    )
    assert await reopened.load() == state


async def test_loaded_state_does_not_share_lists_or_dicts_with_the_shared_store(
    shared_store_dir: Path,
):
    shared_store = await SharedStore.init_from_disk(shared_store_dir, store_file_name=STORE_FILE_NAME)
    async with shared_store:
        shared_store.outputs_mirror_state = OutputsMirrorState(
            enabled=True,
            file_port_keys=["file_1"],
            non_file_port_keys=["num_1"],
            signatures={"file_1": "deadbeef"},
        )

    state = await SharedStoreMirrorStateStore(shared_store).load()
    state.file_port_keys.append("file_2")
    state.non_file_port_keys.append("num_2")
    state.signatures["file_1"] = "changed"
    state.signatures["file_2"] = "new"

    stored = shared_store.outputs_mirror_state
    assert stored.file_port_keys == ["file_1"]
    assert stored.non_file_port_keys == ["num_1"]
    assert stored.signatures == {"file_1": "deadbeef"}


async def test_saving_keeps_the_other_shared_store_contents(shared_store_dir: Path):
    shared_store = await SharedStore.init_from_disk(shared_store_dir, store_file_name=STORE_FILE_NAME)
    async with shared_store:
        shared_store.container_names = ["a_container"]

    await SharedStoreMirrorStateStore(shared_store).save(MirrorState(enabled=True))

    reopened = await SharedStore.init_from_disk(shared_store_dir, store_file_name=STORE_FILE_NAME)
    assert reopened.container_names == ["a_container"]
    assert reopened.outputs_mirror_state.enabled is True


async def test_shared_store_written_without_the_mirror_fields_loads_with_defaults(
    tmp_path: Path,
):
    (tmp_path / STORE_FILE_NAME).write_text(json.dumps(_OLD_FORMAT_DATA))

    store = SharedStoreMirrorStateStore(await SharedStore.init_from_disk(tmp_path, store_file_name=STORE_FILE_NAME))

    assert await store.load() == MirrorState()
