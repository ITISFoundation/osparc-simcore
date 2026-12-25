import logging
from abc import ABC, abstractmethod
from asyncio import CancelledError, Lock, Task, create_task, current_task, ensure_future, shield
from collections.abc import Awaitable, Callable, Coroutine
from enum import StrEnum, auto
from pathlib import Path
from typing import Any, Final

from common_library.logging.logging_errors import create_troubleshooting_log_kwargs, format_exception_as_string
from models_library.api_schemas_storage.storage_schemas import LinkType
from models_library.projects import ProjectIDStr
from models_library.projects_nodes_io import LocationID, NodeIDStr
from models_library.services_types import ServicePortKey
from models_library.users import UserID
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic_core import InitErrorDetails
from servicelib.logging_utils import log_catch
from servicelib.progress_bar import ProgressBarData
from servicelib.utils import logged_gather
from settings_library.r_clone import RCloneSettings

from ..node_ports_common import filemanager
from ..node_ports_common.constants import SIMCORE_LOCATION
from ..node_ports_common.dbmanager import DBManager
from ..node_ports_common.exceptions import PortNotFoundError, UnboundPortError
from ..node_ports_common.file_io_utils import LogRedirectCB
from ..node_ports_v2.port import SetKWargs
from .links import DataItemValue, FileLink, ItemConcreteValue, ItemValue
from .port_utils import find_port, is_file_type
from .ports_mapping import InputsList, OutputsList

log = logging.getLogger(__name__)


def _get_error_details(task: Task, port_key: str) -> InitErrorDetails:
    # pylint:disable=protected-access
    return InitErrorDetails(
        type="value_error",
        loc=(f"{port_key}",),
        input=format_exception_as_string(task._exception),  # noqa: SLF001
        ctx={"error": task._exception},  # noqa: SLF001
    )


class _AwaitOutcome(StrEnum):
    COMPLETED = auto()
    COMPLETED_CALLER_CANCELLED = auto()
    WORK_CANCELLED = auto()
    WORK_CANCELLED_CALLER_CANCELLED = auto()


class _PortUploadEnd(StrEnum):
    COMMITTED = auto()
    UPLOAD_ABORTED = auto()
    UPLOAD_FAILED = auto()
    COMMIT_FAILED = auto()
    COMMIT_CANCELLED = auto()


def _pending_cancel_requests(task: Task[None] | None) -> int:
    return 0 if task is None else task.cancelling()


def _caller_cancelled(task: Task[None] | None, cancel_requests: int) -> bool:
    """whether the caller requested a cancellation beyond cancel_requests"""
    return task is not None and task.cancelling() > cancel_requests


async def _await_despite_cancellation(awaitable: Awaitable[None]) -> _AwaitOutcome:
    """Wait for awaitable to finish, deferring a cancellation of the caller until it did

    raises the awaitable's exception when it failed: it wins over that cancellation
    """
    task: Task[None] = ensure_future(awaitable)
    caller_cancelled = False
    while not task.done():
        try:
            await shield(task)
        except CancelledError:  # NOSONAR the caller re-raises this cancellation once the task is done
            # awaiting a shield whose work finished cancelled raises CancelledError too
            if not task.cancelled():
                caller_cancelled = True
    if task.cancelled():
        return _AwaitOutcome.WORK_CANCELLED_CALLER_CANCELLED if caller_cancelled else _AwaitOutcome.WORK_CANCELLED
    task.result()
    return _AwaitOutcome.COMPLETED_CALLER_CANCELLED if caller_cancelled else _AwaitOutcome.COMPLETED


class OutputsCallbacks(ABC):
    @abstractmethod
    async def aborted(self, key: ServicePortKey) -> None:
        pass

    @abstractmethod
    async def finished_successfully(self, key: ServicePortKey) -> None:
        pass

    @abstractmethod
    async def finished_with_error(self, key: ServicePortKey) -> None:
        pass


_COMMIT_OUTCOME_TO_PORT_UPLOAD_END: Final[dict[_AwaitOutcome, _PortUploadEnd]] = {
    _AwaitOutcome.COMPLETED: _PortUploadEnd.COMMITTED,
    _AwaitOutcome.COMPLETED_CALLER_CANCELLED: _PortUploadEnd.COMMITTED,
    _AwaitOutcome.WORK_CANCELLED: _PortUploadEnd.COMMIT_CANCELLED,
    _AwaitOutcome.WORK_CANCELLED_CALLER_CANCELLED: _PortUploadEnd.COMMIT_CANCELLED,
}


class Nodeports(BaseModel):
    """
    Represents a node in a project and all its input/output ports
    """

    internal_inputs: InputsList = Field(..., alias="inputs")
    internal_outputs: OutputsList = Field(..., alias="outputs")
    db_manager: DBManager
    user_id: UserID
    project_id: ProjectIDStr
    node_uuid: NodeIDStr
    save_to_db_cb: Callable[[Nodeports], Coroutine[Any, Any, None]]
    node_port_creator_cb: Callable[
        [DBManager, UserID, ProjectIDStr, NodeIDStr],
        Coroutine[Any, Any, type[Nodeports]],
    ]
    auto_update: bool = False
    r_clone_settings: RCloneSettings | None = None
    io_log_redirect_cb: LogRedirectCB | None
    model_config = ConfigDict(
        arbitrary_types_allowed=True,
    )

    def __init__(self, **data: Any):
        super().__init__(**data)
        # pylint: disable=protected-access

        # let's pass ourselves down
        for input_key in self.internal_inputs:
            self.internal_inputs[input_key]._node_ports = self  # noqa: SLF001
        for output_key in self.internal_outputs:
            self.internal_outputs[output_key]._node_ports = self  # noqa: SLF001

    @property
    async def inputs(self) -> InputsList:
        log.debug("Getting inputs with autoupdate: %s", self.auto_update)
        if self.auto_update:
            await self._auto_update_from_db()
        return self.internal_inputs

    @property
    async def outputs(self) -> OutputsList:
        log.debug("Getting outputs with autoupdate: %s", self.auto_update)
        if self.auto_update:
            await self._auto_update_from_db()
        return self.internal_outputs

    async def get_value_link(self, item_key: ServicePortKey, *, file_link_type: LinkType) -> ItemValue | None:
        try:
            return await (await self.inputs)[item_key].get_value(file_link_type=file_link_type)
        except UnboundPortError:
            # not available try outputs
            pass
        # if this fails it will raise an exception
        return await (await self.outputs)[item_key].get_value(file_link_type=file_link_type)

    async def get(
        self, item_key: ServicePortKey, progress_bar: ProgressBarData | None = None
    ) -> ItemConcreteValue | None:
        try:
            return await (await self.inputs)[item_key].get(progress_bar)
        except UnboundPortError:
            # not available try outputs
            pass
        # if this fails it will raise an exception
        return await (await self.outputs)[item_key].get(progress_bar)

    async def set(self, item_key: ServicePortKey, item_value: ItemConcreteValue) -> None:
        # first try to set the inputs.
        try:
            the_updated_inputs = await self.inputs
            await the_updated_inputs[item_key].set(item_value)
            return
        except UnboundPortError:
            # not available try outputs
            # if this fails it will raise another exception
            the_updated_outputs = await self.outputs
            await the_updated_outputs[item_key].set(item_value)

    async def set_file_by_keymap(self, item_value: Path) -> None:
        for output in (await self.outputs).values():
            if (is_file_type(output.property_type) and output.file_to_key_map) and (
                item_value.name in output.file_to_key_map
            ):
                await output.set(item_value)
                return
        raise PortNotFoundError(msg=f"output port for item {item_value} not found")

    async def _node_ports_creator_cb(self, node_uuid: NodeIDStr) -> type[Nodeports]:
        return await self.node_port_creator_cb(self.db_manager, self.user_id, self.project_id, node_uuid)

    async def _auto_update_from_db(self) -> None:
        # get the newest from the DB
        updated_node_ports = await self._node_ports_creator_cb(self.node_uuid)
        # update our stuff
        self.internal_inputs = updated_node_ports.internal_inputs
        self.internal_outputs = updated_node_ports.internal_outputs
        # let's pass ourselves down
        # pylint: disable=protected-access
        for input_key in self.internal_inputs:
            self.internal_inputs[input_key]._node_ports = self  # noqa: SLF001
        for output_key in self.internal_outputs:
            self.internal_outputs[output_key]._node_ports = self  # noqa: SLF001

    async def safe_delete_replaced_file_link(
        self,
        port_key: ServicePortKey,
        old_value: DataItemValue | None,
        new_value: DataItemValue | None,
    ) -> None:
        """Delete the storage object that a replaced port value pointed to

        Failures don't abort the caller. Call this only after the new value has been
        uploaded and persisted. The object is kept if any of these hold:

        - the new value uses the same path
        - the object is outside the simcore store
        - the object is outside this node's prefix
        - another port of this node still references it
        """
        if not isinstance(old_value, FileLink):
            return
        if isinstance(new_value, FileLink) and (new_value.store, new_value.path) == (old_value.store, old_value.path):
            return  # re-upload to the same path, object kept

        s3_prefix = f"{self.project_id}/{self.node_uuid}/"
        if old_value.store != SIMCORE_LOCATION or not old_value.path.startswith(s3_prefix):
            return

        ports = (*self.internal_inputs.values(), *self.internal_outputs.values())
        if any(
            isinstance(port.value, FileLink)
            and (port.value.store, port.value.path) == (old_value.store, old_value.path)
            for port in ports
        ):
            return  # another port still references the object

        try:
            await filemanager.delete_file(user_id=self.user_id, store_id=old_value.store, s3_object=old_value.path)
        except Exception as exc:  # pylint: disable=broad-except
            # storage answers are mapped onto NodeportsError subclasses, but not every
            # failure is mapped: an unexpected status below 400 leaves handle_client_exception
            # raising RuntimeError and the session lifecycle can raise aiohttp errors of its own
            # the new value is already uploaded and persisted here: a failed cleanup must
            # neither fail the publication nor abort a multi-port update
            msg = f"could not delete old file '{old_value.path}' replaced on port '{port_key}'"
            log.warning(
                **create_troubleshooting_log_kwargs(
                    msg,
                    error=exc,
                    error_context={
                        "node_id": f"{self.node_uuid}",
                        "port_key": f"{port_key}",
                        "store_id": old_value.store,
                        "s3_object": old_value.path,
                    },
                )
            )
            if self.io_log_redirect_cb:
                with log_catch(log, reraise=False):
                    await self.io_log_redirect_cb(f"Something went wrong while removing outdated data: {msg}")

    async def _delete_replaced_files(
        self,
        previous_values: dict[ServicePortKey, DataItemValue | None],
    ) -> None:
        # ports already hold their new values, so the still-referenced guard
        # misses a link shared by two ports of this batch: delete each one once
        deleted_paths: set[tuple[LocationID, str]] = set()
        for port_key, previous_value in previous_values.items():
            if isinstance(previous_value, FileLink):
                old_key = (previous_value.store, previous_value.path)
                if old_key in deleted_paths:
                    continue
                deleted_paths.add(old_key)
            current_port = find_port(port_key, self.internal_inputs, self.internal_outputs)
            await self.safe_delete_replaced_file_link(
                port_key,
                previous_value,
                current_port.value if current_port is not None else None,
            )

    @staticmethod
    async def _fire_callback_despite_cancellation(
        outputs_callbacks: OutputsCallbacks | None,
        end: _PortUploadEnd,
        port_key: ServicePortKey,
    ) -> _AwaitOutcome:
        if outputs_callbacks is None:
            return _AwaitOutcome.COMPLETED
        callback: Coroutine[Any, Any, None]
        match end:
            case _PortUploadEnd.COMMITTED:
                callback = outputs_callbacks.finished_successfully(port_key)
            case _PortUploadEnd.UPLOAD_ABORTED:
                callback = outputs_callbacks.aborted(port_key)
            case _:
                callback = outputs_callbacks.finished_with_error(port_key)
        return await _await_despite_cancellation(callback)

    async def set_one(
        self,
        port_key: ServicePortKey,
        item_value: ItemConcreteValue | None,
        *,
        commit_lock: Lock,
        progress_bar: ProgressBarData,
        set_kwargs: SetKWargs | None = None,
        outputs_callbacks: OutputsCallbacks | None = None,
    ) -> None:
        """Upload one port value, then commit only this port under commit_lock.

        Concurrent single-port commits of the same node must not overwrite each
        other's values, so the commit waits for commit_lock. The caller must not
        hold it. The commit is shielded: a cancelled call must not leave the
        database half written. Cancelling during the upload leaves the database
        untouched. outputs_callbacks resolves exactly once per call.

        :raises UnboundPortError: the port is not bound
        """
        port = find_port(port_key, self.internal_inputs, self.internal_outputs)
        if port is None:
            raise UnboundPortError(port_key)

        outer_task: Task[None] | None = current_task()
        cancel_requests: int = _pending_cancel_requests(outer_task)

        end: _PortUploadEnd
        pending_exception: BaseException | None = None
        commit_caller_cancelled = False

        try:
            # upload phase
            try:
                async with progress_bar.sub_progress(steps=1, description=f"set port {port_key}") as sub_progress:
                    # pylint: disable=protected-access
                    await port._set(  # noqa: SLF001
                        item_value, set_kwargs=set_kwargs, progress_bar=sub_progress
                    )
            except CancelledError:
                # cancelling() counts the caller requests, so an upload that cancelled itself is not caller cancellation
                if _caller_cancelled(outer_task, cancel_requests):
                    end = _PortUploadEnd.UPLOAD_ABORTED
                else:
                    end = _PortUploadEnd.UPLOAD_FAILED
                raise
            except Exception:
                end = _PortUploadEnd.UPLOAD_FAILED
                raise

            # commit phase
            end = _PortUploadEnd.COMMIT_FAILED
            uploaded_value: DataItemValue | None = port.value
            commit_task: Task[None] = create_task(self._commit_port_value(port_key, uploaded_value, commit_lock))
            commit_outcome: _AwaitOutcome = await _await_despite_cancellation(commit_task)
            end = _COMMIT_OUTCOME_TO_PORT_UPLOAD_END[commit_outcome]
            commit_caller_cancelled = commit_outcome is _AwaitOutcome.COMPLETED_CALLER_CANCELLED
        except (Exception, CancelledError) as exc:  # NOSONAR re-raised after the report step
            pending_exception = exc

        if end is _PortUploadEnd.COMMIT_CANCELLED:
            # a commit that ends cancelled is an error outcome, even when the caller was cancelled too
            pending_exception = CancelledError()

        # report phase: one callback for the final end, then the pending exception or cancellation
        callback_outcome: _AwaitOutcome = await self._fire_callback_despite_cancellation(
            outputs_callbacks, end, port_key
        )
        if pending_exception is not None:
            raise pending_exception
        if commit_caller_cancelled or callback_outcome is not _AwaitOutcome.COMPLETED:
            raise CancelledError

    async def _commit_port_value(
        self,
        port_key: ServicePortKey,
        new_value: DataItemValue | None,
        commit_lock: Lock,
    ) -> None:
        async with commit_lock:
            await self._auto_update_from_db()
            port = find_port(port_key, self.internal_inputs, self.internal_outputs)
            if port is None:
                raise UnboundPortError(port_key)
            # the value in the database is the one this commit replaces
            replaced_value: DataItemValue | None = port.value
            port.value = new_value
            port.value_item = None
            port.value_concrete = None
            # pylint: disable=protected-access
            port._used_default_value = False  # noqa: SLF001
            await self.save_to_db_cb(self)
        await self.safe_delete_replaced_file_link(port_key, replaced_value, new_value)

    async def set_multiple(
        self,
        port_values: dict[ServicePortKey, tuple[ItemConcreteValue | None, SetKWargs | None]],
        *,
        progress_bar: ProgressBarData,
        outputs_callbacks: OutputsCallbacks | None,
    ) -> None:
        """
        Sets the provided values to the respective input or output ports
        Only supports port_key by name, not able to distinguish between inputs
        and outputs using the index.

        If a port's file value is replaced, this deletes the old object from
        storage after the new values are persisted. Best-effort, see
        ``safe_delete_replaced_file_link``.

        raises ValidationError
        """

        async def _set_with_notifications(
            port_key: ServicePortKey,
            value: ItemConcreteValue | None,
            set_kwargs: SetKWargs | None,
            sub_progress: ProgressBarData,
        ) -> None:
            try:
                # pylint: disable=protected-access
                await self.internal_outputs[port_key]._set(  # noqa: SLF001
                    value, set_kwargs=set_kwargs, progress_bar=sub_progress
                )
                if outputs_callbacks:
                    await outputs_callbacks.finished_successfully(port_key)
            except UnboundPortError:
                # not available try inputs
                # if this fails it will raise another exception
                # pylint: disable=protected-access
                await self.internal_inputs[port_key]._set(  # noqa: SLF001
                    value, set_kwargs=set_kwargs, progress_bar=sub_progress
                )
            except CancelledError:
                if outputs_callbacks:
                    await outputs_callbacks.aborted(port_key)
                raise
            except Exception:
                if outputs_callbacks:
                    await outputs_callbacks.finished_with_error(port_key)
                raise

        tasks = []
        previous_values: dict[ServicePortKey, DataItemValue | None] = {
            port_key: port.value
            for port_key in port_values
            if (port := find_port(port_key, self.internal_inputs, self.internal_outputs)) is not None
        }
        async with progress_bar.sub_progress(
            steps=len(port_values.items()), description="set multiple"
        ) as sub_progress:
            for port_key, (value, set_kwargs) in port_values.items():
                tasks.append(_set_with_notifications(port_key, value, set_kwargs, sub_progress))

            results = await logged_gather(*tasks)
            await self.save_to_db_cb(self)

        await self._delete_replaced_files(previous_values)

        # groups all ValidationErrors pre-pending 'port_key' to loc and raises ValidationError
        if error_details := [
            _get_error_details(r, port_key)
            for port_key, r in zip(port_values.keys(), results, strict=False)
            if r is not None
        ]:
            raise ValidationError.from_exception_data(title="Multiple port_key errors", line_errors=error_details)
