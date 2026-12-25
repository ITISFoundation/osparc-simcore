# pylint:disable=unused-variable
# pylint:disable=unused-argument
# pylint:disable=redefined-outer-name

import asyncio
import json
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from unittest.mock import AsyncMock, create_autospec

import pytest
from pytest_mock import MockFixture
from servicelib.progress_bar import ProgressBarData
from simcore_sdk.node_ports_common.dbmanager import DBManager
from simcore_sdk.node_ports_common.filemanager import UploadedFile
from simcore_sdk.node_ports_v2 import Nodeports
from simcore_sdk.node_ports_v2.nodeports_v2 import OutputsCallbacks
from simcore_sdk.node_ports_v2.serialization_v2 import load
from utils_port_v2 import create_valid_port_config

_DB_DOWN: Final[str] = "database down"


@dataclass
class _RowDb:
    """DBManager backed by a single in-memory comp_tasks row"""

    db_manager: DBManager
    row: dict[str, Any]
    operations: list[str] = field(default_factory=list)


@pytest.fixture
def create_row_db_manager(monkeypatch: pytest.MonkeyPatch, mock_app_name: str) -> Callable[..., _RowDb]:
    def _create(
        initial_row: dict[str, Any],
        *,
        before_write: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> _RowDb:
        state = _RowDb(
            db_manager=DBManager(application_name=mock_app_name),
            row=deepcopy(initial_row),
        )

        async def _get(*args, **kwargs) -> str:
            return json.dumps(state.row)

        async def _write(self, json_configuration: str, p_id: str, n_id: str):
            cfg: dict[str, Any] = json.loads(json_configuration)
            if before_write is not None:
                await before_write(cfg)
            state.row = cfg
            state.operations.append("write")

        monkeypatch.setattr(DBManager, "get_ports_configuration_from_node_uuid", _get)
        monkeypatch.setattr(DBManager, "write_ports_configuration", _write)
        return state

    return _create


def _create_row(output_port_keys: list[str], output_values: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": {
            "inputs": {},
            "outputs": {key: create_valid_port_config("data:*/*", key=key) for key in output_port_keys},
        },
        "inputs": {},
        "outputs": output_values,
        "run_hash": "0" * 64,
    }


def _create_file_link(path: str) -> dict[str, Any]:
    return {"store": 0, "path": path, "eTag": "old-etag"}


async def _load_node_ports(row_db: _RowDb, user_id: int, project_id: str, node_uuid: str) -> Nodeports:
    return await load(
        db_manager=row_db.db_manager,
        user_id=user_id,
        project_id=project_id,
        node_uuid=node_uuid,
        io_log_redirect_cb=None,
    )


def _mock_upload(mocker: MockFixture, side_effect: Callable[..., Awaitable[UploadedFile]] | None = None) -> AsyncMock:
    async def _upload(*args, **kwargs) -> UploadedFile:
        await asyncio.sleep(0)
        return UploadedFile(0, "new-etag", datetime.now(UTC))

    return mocker.patch(
        "simcore_sdk.node_ports_common.filemanager.upload_path",
        autospec=True,
        side_effect=side_effect or _upload,
    )


async def test_set_one_concurrent_commits_persist_both_ports(
    create_row_db_manager: Callable[..., _RowDb],
    user_id: int,
    project_id: str,
    node_uuid: str,
    tmp_path: Path,
    mocker: MockFixture,
):
    """Two snapshots, one port each, committing under one shared lock keep both values"""
    key_a = "output_file_alpha"
    key_b = "output_file_beta"
    row_db = create_row_db_manager(_create_row([key_a, key_b], {}))

    both_transfers_started = asyncio.Barrier(2)

    async def _upload(*args, **kwargs) -> UploadedFile:
        await asyncio.wait_for(both_transfers_started.wait(), timeout=10)
        return UploadedFile(0, f"etag-{kwargs['path_to_upload'].name}", datetime.now(UTC))

    _mock_upload(mocker, _upload)

    node_ports_a = await _load_node_ports(row_db, user_id, project_id, node_uuid)
    node_ports_b = await _load_node_ports(row_db, user_id, project_id, node_uuid)

    file_a = tmp_path / "a.txt"
    file_a.write_text("a")
    file_b = tmp_path / "b.txt"
    file_b.write_text("b")

    commit_lock = asyncio.Lock()

    async def _set_one(node_ports: Nodeports, port_key: str, file: Path) -> None:
        async with ProgressBarData(num_steps=1, description=port_key) as progress_bar:
            await node_ports.set_one(port_key, file, commit_lock=commit_lock, progress_bar=progress_bar)

    await asyncio.gather(_set_one(node_ports_a, key_a, file_a), _set_one(node_ports_b, key_b, file_b))

    stored = row_db.row["outputs"]
    assert stored[key_a]["path"] == f"{project_id}/{node_uuid}/{key_a}/a.txt"
    assert stored[key_a]["eTag"] == "etag-a.txt"
    assert stored[key_b]["path"] == f"{project_id}/{node_uuid}/{key_b}/b.txt"
    assert stored[key_b]["eTag"] == "etag-b.txt"


async def test_set_one_cancelled_during_upload_leaves_db_untouched(
    create_row_db_manager: Callable[..., _RowDb],
    user_id: int,
    project_id: str,
    node_uuid: str,
    tmp_path: Path,
    mocker: MockFixture,
):
    key = "output_file_hold"
    initial_row = _create_row([key], {})
    row_db = create_row_db_manager(initial_row)

    transfer_started = asyncio.Event()
    hold_transfer = asyncio.Event()

    async def _upload(*args, **kwargs) -> UploadedFile:
        transfer_started.set()
        await hold_transfer.wait()
        return UploadedFile(0, "new-etag", datetime.now(UTC))

    _mock_upload(mocker, _upload)
    node_ports = await _load_node_ports(row_db, user_id, project_id, node_uuid)
    outputs_callbacks = create_autospec(OutputsCallbacks, spec_set=True, instance=True)

    file = tmp_path / "hold.txt"
    file.write_text("data")
    task: asyncio.Task[None] = asyncio.create_task(
        node_ports.set_one(
            key,
            file,
            commit_lock=asyncio.Lock(),
            progress_bar=ProgressBarData(num_steps=1, description=key),
            outputs_callbacks=outputs_callbacks,
        )
    )
    await transfer_started.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert row_db.operations == []
    assert row_db.row == initial_row
    outputs_callbacks.aborted.assert_awaited_once_with(key)
    outputs_callbacks.finished_successfully.assert_not_awaited()
    outputs_callbacks.finished_with_error.assert_not_awaited()


async def test_set_one_cancel_during_commit_still_writes(
    create_row_db_manager: Callable[..., _RowDb],
    user_id: int,
    project_id: str,
    node_uuid: str,
    tmp_path: Path,
    mocker: MockFixture,
):
    key = "output_file_shield"
    write_started = asyncio.Event()
    release_write = asyncio.Event()

    async def _before_write(cfg: dict[str, Any]) -> None:
        assert cfg["outputs"][key]["path"].endswith(f"{key}/shield.txt")
        write_started.set()
        await release_write.wait()

    row_db = create_row_db_manager(_create_row([key], {}), before_write=_before_write)
    _mock_upload(mocker)
    node_ports = await _load_node_ports(row_db, user_id, project_id, node_uuid)
    outputs_callbacks = create_autospec(OutputsCallbacks, spec_set=True, instance=True)

    file = tmp_path / "shield.txt"
    file.write_text("data")
    task = asyncio.create_task(
        node_ports.set_one(
            key,
            file,
            commit_lock=asyncio.Lock(),
            progress_bar=ProgressBarData(num_steps=1, description=key),
            outputs_callbacks=outputs_callbacks,
        )
    )
    await write_started.wait()

    task.cancel()
    release_write.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert row_db.row["outputs"][key]["path"] == f"{project_id}/{node_uuid}/{key}/shield.txt"
    outputs_callbacks.finished_successfully.assert_awaited_once_with(key)
    outputs_callbacks.aborted.assert_not_awaited()
    outputs_callbacks.finished_with_error.assert_not_awaited()


async def test_set_one_cancel_during_commit_with_failed_save_reports_error(
    create_row_db_manager: Callable[..., _RowDb],
    user_id: int,
    project_id: str,
    node_uuid: str,
    tmp_path: Path,
    mocker: MockFixture,
):
    """a save failure wins over a cancellation requested meanwhile"""
    key = "output_file_shield_fails"
    write_started = asyncio.Event()
    release_write = asyncio.Event()

    async def _before_write(cfg: dict[str, Any]) -> None:
        write_started.set()
        await release_write.wait()
        raise RuntimeError(_DB_DOWN)

    row_db = create_row_db_manager(_create_row([key], {}), before_write=_before_write)
    _mock_upload(mocker)
    node_ports = await _load_node_ports(row_db, user_id, project_id, node_uuid)
    outputs_callbacks = create_autospec(OutputsCallbacks, spec_set=True, instance=True)

    file = tmp_path / "shield.txt"
    file.write_text("data")
    task = asyncio.create_task(
        node_ports.set_one(
            key,
            file,
            commit_lock=asyncio.Lock(),
            progress_bar=ProgressBarData(num_steps=1, description=key),
            outputs_callbacks=outputs_callbacks,
        )
    )
    await write_started.wait()

    task.cancel()
    release_write.set()
    with pytest.raises(RuntimeError, match=_DB_DOWN):
        await task

    assert row_db.row["outputs"] == {}
    outputs_callbacks.finished_with_error.assert_awaited_once_with(key)
    outputs_callbacks.finished_successfully.assert_not_awaited()
    outputs_callbacks.aborted.assert_not_awaited()


async def test_set_one_self_cancelled_commit_with_cancelled_caller_reports_error(
    create_row_db_manager: Callable[..., _RowDb],
    user_id: int,
    project_id: str,
    node_uuid: str,
    tmp_path: Path,
    mocker: MockFixture,
):
    """a commit that ends cancelled while the caller is cancelled still reports finished_with_error"""
    key = "output_file_selfcancel_and_cancel"
    initial_row = _create_row([key], {})
    write_started = asyncio.Event()
    release_write = asyncio.Event()

    async def _before_write(cfg: dict[str, Any]) -> None:
        write_started.set()
        await release_write.wait()
        raise asyncio.CancelledError

    row_db = create_row_db_manager(initial_row, before_write=_before_write)
    _mock_upload(mocker)
    node_ports = await _load_node_ports(row_db, user_id, project_id, node_uuid)
    outputs_callbacks = create_autospec(OutputsCallbacks, spec_set=True, instance=True)

    file = tmp_path / "selfcancel.txt"
    file.write_text("data")
    task = asyncio.create_task(
        node_ports.set_one(
            key,
            file,
            commit_lock=asyncio.Lock(),
            progress_bar=ProgressBarData(num_steps=1, description=key),
            outputs_callbacks=outputs_callbacks,
        )
    )
    await write_started.wait()

    task.cancel()
    release_write.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    outputs_callbacks.finished_with_error.assert_awaited_once_with(key)
    outputs_callbacks.finished_successfully.assert_not_awaited()
    outputs_callbacks.aborted.assert_not_awaited()
    assert row_db.operations == []
    assert row_db.row == initial_row


async def test_set_one_each_commit_deletes_the_value_it_replaced_in_the_db(
    create_row_db_manager: Callable[..., _RowDb],
    user_id: int,
    project_id: str,
    node_uuid: str,
    tmp_path: Path,
    mocker: MockFixture,
):
    """a commit deletes the value the reloaded port holds, not the value its instance loaded with"""
    key = "output_file_chain"
    old_path = f"{project_id}/{node_uuid}/{key}/old.txt"
    b_path = f"{project_id}/{node_uuid}/{key}/b.txt"
    c_path = f"{project_id}/{node_uuid}/{key}/c.txt"
    row_db = create_row_db_manager(_create_row([key], {key: _create_file_link(old_path)}))
    _mock_upload(mocker)

    deleted_objects: list[str] = []

    async def _delete(*args, **kwargs) -> None:
        deleted_objects.append(kwargs["s3_object"])

    mocker.patch("simcore_sdk.node_ports_common.filemanager.delete_file", autospec=True, side_effect=_delete)

    node_ports_a = await _load_node_ports(row_db, user_id, project_id, node_uuid)
    node_ports_b = await _load_node_ports(row_db, user_id, project_id, node_uuid)

    file_b = tmp_path / "b.txt"
    file_b.write_text("b")
    file_c = tmp_path / "c.txt"
    file_c.write_text("c")

    commit_lock = asyncio.Lock()

    async def _set_one(node_ports: Nodeports, file: Path) -> None:
        async with ProgressBarData(num_steps=1, description=key) as progress_bar:
            await node_ports.set_one(key, file, commit_lock=commit_lock, progress_bar=progress_bar)

    await _set_one(node_ports_a, file_b)
    await _set_one(node_ports_b, file_c)

    assert deleted_objects == [old_path, b_path]
    assert row_db.row["outputs"][key]["path"] == c_path


async def test_set_one_deletes_replaced_object_after_save(
    create_row_db_manager: Callable[..., _RowDb],
    user_id: int,
    project_id: str,
    node_uuid: str,
    tmp_path: Path,
    mocker: MockFixture,
):
    key = "output_file_replace"
    old_path = f"{project_id}/{node_uuid}/{key}/old.txt"
    row_db = create_row_db_manager(_create_row([key], {key: _create_file_link(old_path)}))

    async def _delete(*args, **kwargs) -> None:
        row_db.operations.append("delete")

    mock_delete_file = mocker.patch(
        "simcore_sdk.node_ports_common.filemanager.delete_file", autospec=True, side_effect=_delete
    )
    _mock_upload(mocker)
    node_ports = await _load_node_ports(row_db, user_id, project_id, node_uuid)
    outputs_callbacks = create_autospec(OutputsCallbacks, spec_set=True, instance=True)

    file = tmp_path / "new.txt"
    file.write_text("new content")
    async with ProgressBarData(num_steps=1, description=key) as progress_bar:
        await node_ports.set_one(
            key, file, commit_lock=asyncio.Lock(), progress_bar=progress_bar, outputs_callbacks=outputs_callbacks
        )

    mock_delete_file.assert_awaited_once_with(user_id=user_id, store_id=0, s3_object=old_path)
    assert row_db.operations == ["write", "delete"]
    assert row_db.row["outputs"][key]["path"] == f"{project_id}/{node_uuid}/{key}/new.txt"
    outputs_callbacks.finished_successfully.assert_awaited_once_with(key)
    outputs_callbacks.aborted.assert_not_awaited()
    outputs_callbacks.finished_with_error.assert_not_awaited()


async def test_set_one_failed_save_keeps_replaced_object(
    create_row_db_manager: Callable[..., _RowDb],
    user_id: int,
    project_id: str,
    node_uuid: str,
    tmp_path: Path,
    mocker: MockFixture,
):
    key = "output_file_savefails"
    old_path = f"{project_id}/{node_uuid}/{key}/old.txt"
    initial_row = _create_row([key], {key: _create_file_link(old_path)})

    async def _before_write(cfg: dict[str, Any]) -> None:
        raise RuntimeError(_DB_DOWN)

    row_db = create_row_db_manager(initial_row, before_write=_before_write)
    _mock_upload(mocker)
    node_ports = await _load_node_ports(row_db, user_id, project_id, node_uuid)
    mock_delete_file = mocker.patch("simcore_sdk.node_ports_common.filemanager.delete_file", autospec=True)
    outputs_callbacks = create_autospec(OutputsCallbacks, spec_set=True, instance=True)

    file = tmp_path / "new.txt"
    file.write_text("new content")
    async with ProgressBarData(num_steps=1, description=key) as progress_bar:
        with pytest.raises(RuntimeError, match=_DB_DOWN):
            await node_ports.set_one(
                key, file, commit_lock=asyncio.Lock(), progress_bar=progress_bar, outputs_callbacks=outputs_callbacks
            )

    mock_delete_file.assert_not_awaited()
    assert row_db.row == initial_row
    outputs_callbacks.finished_with_error.assert_awaited_once_with(key)


async def test_set_one_with_none_clears_port_and_deletes_object(
    create_row_db_manager: Callable[..., _RowDb],
    user_id: int,
    project_id: str,
    node_uuid: str,
    mocker: MockFixture,
):
    """empty output folder: the port is cleared and its replaced object deleted"""
    key = "output_file_clear"
    old_path = f"{project_id}/{node_uuid}/{key}/old.txt"
    row_db = create_row_db_manager(_create_row([key], {key: _create_file_link(old_path)}))

    mock_upload = _mock_upload(mocker)
    node_ports = await _load_node_ports(row_db, user_id, project_id, node_uuid)
    mock_delete_file = mocker.patch("simcore_sdk.node_ports_common.filemanager.delete_file", autospec=True)
    outputs_callbacks = create_autospec(OutputsCallbacks, spec_set=True, instance=True)

    async with ProgressBarData(num_steps=1, description=key) as progress_bar:
        await node_ports.set_one(
            key, None, commit_lock=asyncio.Lock(), progress_bar=progress_bar, outputs_callbacks=outputs_callbacks
        )

    mock_upload.assert_not_awaited()
    mock_delete_file.assert_awaited_once_with(user_id=user_id, store_id=0, s3_object=old_path)
    assert key not in row_db.row["outputs"]
    outputs_callbacks.finished_successfully.assert_awaited_once_with(key)


async def test_set_one_cancel_during_success_callback_still_completes_callback(
    create_row_db_manager: Callable[..., _RowDb],
    user_id: int,
    project_id: str,
    node_uuid: str,
    tmp_path: Path,
    mocker: MockFixture,
):
    """a cancellation arriving inside a suspending success callback must not interrupt it"""
    key = "output_file_cancel_succb"
    row_db = create_row_db_manager(_create_row([key], {}))
    _mock_upload(mocker)
    node_ports = await _load_node_ports(row_db, user_id, project_id, node_uuid)

    callback_entered = asyncio.Event()
    release_callback = asyncio.Event()
    completed_keys: list[str] = []

    async def _finished_successfully(port_key: str) -> None:
        callback_entered.set()
        await release_callback.wait()
        completed_keys.append(port_key)

    outputs_callbacks = create_autospec(OutputsCallbacks, spec_set=True, instance=True)
    outputs_callbacks.finished_successfully.side_effect = _finished_successfully

    file = tmp_path / "cb.txt"
    file.write_text("data")
    task = asyncio.create_task(
        node_ports.set_one(
            key,
            file,
            commit_lock=asyncio.Lock(),
            progress_bar=ProgressBarData(num_steps=1, description=key),
            outputs_callbacks=outputs_callbacks,
        )
    )
    await callback_entered.wait()
    assert row_db.operations == ["write"]

    task.cancel()
    release_callback.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert completed_keys == [key]
    outputs_callbacks.finished_successfully.assert_awaited_once_with(key)
    outputs_callbacks.aborted.assert_not_awaited()
    outputs_callbacks.finished_with_error.assert_not_awaited()


async def test_set_one_cancel_during_error_callback_still_completes_callback(
    create_row_db_manager: Callable[..., _RowDb],
    user_id: int,
    project_id: str,
    node_uuid: str,
    tmp_path: Path,
    mocker: MockFixture,
):
    """the save failure wins over a cancellation requested inside the suspending error callback"""
    key = "output_file_cancel_errcb"

    async def _before_write(cfg: dict[str, Any]) -> None:
        raise RuntimeError(_DB_DOWN)

    row_db = create_row_db_manager(_create_row([key], {}), before_write=_before_write)
    _mock_upload(mocker)
    node_ports = await _load_node_ports(row_db, user_id, project_id, node_uuid)

    callback_entered = asyncio.Event()
    release_callback = asyncio.Event()
    completed_keys: list[str] = []

    async def _finished_with_error(port_key: str) -> None:
        callback_entered.set()
        await release_callback.wait()
        completed_keys.append(port_key)

    outputs_callbacks = create_autospec(OutputsCallbacks, spec_set=True, instance=True)
    outputs_callbacks.finished_with_error.side_effect = _finished_with_error

    file = tmp_path / "cb.txt"
    file.write_text("data")
    task = asyncio.create_task(
        node_ports.set_one(
            key,
            file,
            commit_lock=asyncio.Lock(),
            progress_bar=ProgressBarData(num_steps=1, description=key),
            outputs_callbacks=outputs_callbacks,
        )
    )
    await callback_entered.wait()

    task.cancel()
    release_callback.set()
    with pytest.raises(RuntimeError, match=_DB_DOWN):
        await task

    assert completed_keys == [key]
    outputs_callbacks.finished_with_error.assert_awaited_once_with(key)
    outputs_callbacks.finished_successfully.assert_not_awaited()
    outputs_callbacks.aborted.assert_not_awaited()


async def test_set_one_self_cancelled_save_reports_error(
    create_row_db_manager: Callable[..., _RowDb],
    user_id: int,
    project_id: str,
    node_uuid: str,
    tmp_path: Path,
    mocker: MockFixture,
):
    """a save that cancels itself is a finished_with_error outcome, not a silent cancellation"""
    key = "output_file_selfcancel_save"
    initial_row = _create_row([key], {})

    async def _before_write(cfg: dict[str, Any]) -> None:
        raise asyncio.CancelledError

    row_db = create_row_db_manager(initial_row, before_write=_before_write)
    _mock_upload(mocker)
    node_ports = await _load_node_ports(row_db, user_id, project_id, node_uuid)
    outputs_callbacks = create_autospec(OutputsCallbacks, spec_set=True, instance=True)

    file = tmp_path / "selfcancel.txt"
    file.write_text("data")
    async with ProgressBarData(num_steps=1, description=key) as progress_bar:
        with pytest.raises(asyncio.CancelledError):
            await node_ports.set_one(
                key, file, commit_lock=asyncio.Lock(), progress_bar=progress_bar, outputs_callbacks=outputs_callbacks
            )

    outputs_callbacks.finished_with_error.assert_awaited_once_with(key)
    outputs_callbacks.finished_successfully.assert_not_awaited()
    outputs_callbacks.aborted.assert_not_awaited()
    assert row_db.operations == []
    assert row_db.row == initial_row


async def test_set_one_self_cancelled_upload_reports_error(
    create_row_db_manager: Callable[..., _RowDb],
    user_id: int,
    project_id: str,
    node_uuid: str,
    tmp_path: Path,
    mocker: MockFixture,
):
    """an upload that cancels itself is a finished_with_error outcome, not aborted"""
    key = "output_file_selfcancel_upload"
    row_db = create_row_db_manager(_create_row([key], {}))

    async def _upload(*args, **kwargs) -> UploadedFile:
        raise asyncio.CancelledError

    _mock_upload(mocker, _upload)
    node_ports = await _load_node_ports(row_db, user_id, project_id, node_uuid)
    outputs_callbacks = create_autospec(OutputsCallbacks, spec_set=True, instance=True)

    file = tmp_path / "selfcancel.txt"
    file.write_text("data")
    async with ProgressBarData(num_steps=1, description=key) as progress_bar:
        with pytest.raises(asyncio.CancelledError):
            await node_ports.set_one(
                key, file, commit_lock=asyncio.Lock(), progress_bar=progress_bar, outputs_callbacks=outputs_callbacks
            )

    outputs_callbacks.finished_with_error.assert_awaited_once_with(key)
    outputs_callbacks.finished_successfully.assert_not_awaited()
    outputs_callbacks.aborted.assert_not_awaited()
    assert row_db.operations == []


async def test_set_one_failed_save_wins_over_cancelled_error_callback(
    create_row_db_manager: Callable[..., _RowDb],
    user_id: int,
    project_id: str,
    node_uuid: str,
    tmp_path: Path,
    mocker: MockFixture,
):
    """the save failure wins over a CancelledError raised inside the error callback"""
    key = "output_file_errcb_selfcancel"

    async def _before_write(cfg: dict[str, Any]) -> None:
        raise RuntimeError(_DB_DOWN)

    row_db = create_row_db_manager(_create_row([key], {}), before_write=_before_write)
    _mock_upload(mocker)
    node_ports = await _load_node_ports(row_db, user_id, project_id, node_uuid)

    async def _finished_with_error(port_key: str) -> None:
        raise asyncio.CancelledError

    outputs_callbacks = create_autospec(OutputsCallbacks, spec_set=True, instance=True)
    outputs_callbacks.finished_with_error.side_effect = _finished_with_error

    file = tmp_path / "cb.txt"
    file.write_text("data")
    async with ProgressBarData(num_steps=1, description=key) as progress_bar:
        with pytest.raises(RuntimeError, match=_DB_DOWN):
            await node_ports.set_one(
                key, file, commit_lock=asyncio.Lock(), progress_bar=progress_bar, outputs_callbacks=outputs_callbacks
            )

    outputs_callbacks.finished_with_error.assert_awaited_once_with(key)
    outputs_callbacks.finished_successfully.assert_not_awaited()
    outputs_callbacks.aborted.assert_not_awaited()


async def test_set_one_second_cancel_during_aborted_callback_still_completes_callback(
    create_row_db_manager: Callable[..., _RowDb],
    user_id: int,
    project_id: str,
    node_uuid: str,
    tmp_path: Path,
    mocker: MockFixture,
):
    """a cancellation during the suspending aborted callback of an upload cancel must not interrupt it"""
    key = "output_file_cancel_abortcb"
    initial_row = _create_row([key], {})
    row_db = create_row_db_manager(initial_row)

    transfer_started = asyncio.Event()
    hold_transfer = asyncio.Event()

    async def _upload(*args, **kwargs) -> UploadedFile:
        transfer_started.set()
        await hold_transfer.wait()
        return UploadedFile(0, "new-etag", datetime.now(UTC))

    _mock_upload(mocker, _upload)
    node_ports = await _load_node_ports(row_db, user_id, project_id, node_uuid)

    callback_entered = asyncio.Event()
    release_callback = asyncio.Event()
    completed_keys: list[str] = []

    async def _aborted(port_key: str) -> None:
        callback_entered.set()
        await release_callback.wait()
        completed_keys.append(port_key)

    outputs_callbacks = create_autospec(OutputsCallbacks, spec_set=True, instance=True)
    outputs_callbacks.aborted.side_effect = _aborted

    file = tmp_path / "cb.txt"
    file.write_text("data")
    task = asyncio.create_task(
        node_ports.set_one(
            key,
            file,
            commit_lock=asyncio.Lock(),
            progress_bar=ProgressBarData(num_steps=1, description=key),
            outputs_callbacks=outputs_callbacks,
        )
    )
    await transfer_started.wait()

    task.cancel()
    await callback_entered.wait()
    task.cancel()
    release_callback.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert completed_keys == [key]
    outputs_callbacks.aborted.assert_awaited_once_with(key)
    outputs_callbacks.finished_successfully.assert_not_awaited()
    outputs_callbacks.finished_with_error.assert_not_awaited()
    assert row_db.row == initial_row
