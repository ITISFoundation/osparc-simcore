# pylint:disable=unused-variable
# pylint:disable=unused-argument
# pylint:disable=redefined-outer-name
# pylint:disable=no-value-for-parameter
# pylint:disable=protected-access
# pylint:disable=too-many-arguments
# pylint:disable=no-name-in-module
# pylint:disable=too-many-positional-arguments
# pylint:disable=too-many-statements


import asyncio
import datetime
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, cast
from unittest import mock

import arrow
import distributed
import pytest
from _helpers import (
    PublishedProject,
    RunningProject,
    assert_comp_runs,
    assert_comp_runs_empty,
    assert_comp_tasks_and_comp_run_snapshot_tasks,
)
from dask_task_models_library.container_tasks.errors import ServiceRuntimeError, TaskCancelledError
from dask_task_models_library.container_tasks.events import TaskProgressEvent
from dask_task_models_library.container_tasks.io import TaskInputData, TaskOutputData, TaskOutputDataSchema
from dask_task_models_library.container_tasks.protocol import TaskOwner
from distributed import SpecCluster
from faker import Faker
from fastapi.applications import FastAPI
from models_library.computations import CollectionRunID
from models_library.errors import ErrorDict
from models_library.projects import ProjectAtDB, ProjectID
from models_library.projects_nodes_io import NodeID
from models_library.projects_state import RunningState
from models_library.rabbitmq_messages import (
    ComputationalPipelineStatusMessage,
    InstrumentationRabbitMessage,
    RabbitResourceTrackingBaseMessage,
    RabbitResourceTrackingHeartbeatMessage,
    RabbitResourceTrackingMessages,
    RabbitResourceTrackingStartedMessage,
    RabbitResourceTrackingStoppedMessage,
    SimcorePlatformStatus,
)
from models_library.services_types import ServiceRunID
from models_library.users import UserID
from pydantic import AnyUrl, TypeAdapter
from pytest_mock.plugin import MockerFixture
from pytest_simcore.helpers.typing_env import EnvVarsDict
from servicelib.rabbitmq import RabbitMQClient
from servicelib.rabbitmq._constants import BIND_TO_ALL_TOPICS
from simcore_postgres_database.models.comp_pipeline import StateType
from simcore_postgres_database.models.comp_runs import comp_runs
from simcore_postgres_database.models.comp_tasks import NodeClass, comp_tasks
from simcore_sdk.node_ports_common.exceptions import S3InvalidPathError
from simcore_service_director_v2.core.errors import (
    ClustersKeeperNotAvailableError,
    ComputationalBackendNotConnectedError,
    ComputationalBackendOnDemandNotReadyError,
    ComputationalBackendTaskNotFoundError,
    ComputationalBackendTaskResultsNotReadyError,
    ComputationalSchedulerChangedError,
    ComputationalSchedulerError,
    ComputationalTaskJobIdAlreadySetError,
    DaskClientAcquisisitonError,
    InvalidPipelineError,
)
from simcore_service_director_v2.models.comp_pipelines import CompPipelineAtDB
from simcore_service_director_v2.models.comp_runs import CompRunsAtDB, Iteration, RunMetadataDict
from simcore_service_director_v2.models.comp_tasks import CompTaskAtDB, Image
from simcore_service_director_v2.modules.comp_scheduler._manager import run_new_pipeline, stop_pipeline
from simcore_service_director_v2.modules.comp_scheduler._models import ReleaseTaskResultRabbitMessage
from simcore_service_director_v2.modules.comp_scheduler._scheduler_base import BaseCompScheduler
from simcore_service_director_v2.modules.comp_scheduler._scheduler_dask import (
    _TASK_RETRIEVAL_ERROR_CONTEXT_TIME_KEY,
    _TASK_RETRIEVAL_ERROR_TYPE,
    DaskScheduler,
)
from simcore_service_director_v2.modules.comp_scheduler._utils import COMPLETED_STATES
from simcore_service_director_v2.modules.comp_scheduler._worker import _get_scheduler_worker
from simcore_service_director_v2.modules.dask_client import DaskJobID, PublishedComputationTask
from simcore_service_director_v2.modules.dask_clients_pool import DaskClientsPool
from simcore_service_director_v2.modules.osparc_variables._errors import (
    OsparcVariableResolveError,
    OsparcVariableResolveTimeoutError,
)
from simcore_service_director_v2.utils.dask_client_utils import TaskHandlers
from sqlalchemy import and_
from sqlalchemy.ext.asyncio import AsyncEngine
from tenacity.asyncio import AsyncRetrying
from tenacity.retry import retry_if_exception_type
from tenacity.stop import stop_after_delay
from tenacity.wait import wait_fixed

pytest_simcore_core_services_selection = ["postgres", "rabbit", "redis"]
pytest_simcore_ops_services_selection = [
    "adminer",
]


def _assert_dask_client_correctly_initialized(mocked_dask_client: mock.MagicMock, scheduler: BaseCompScheduler) -> None:
    mocked_dask_client.create.assert_called_once_with(
        app=mock.ANY,
        settings=mock.ANY,
        endpoint=mock.ANY,
        authentication=mock.ANY,
        tasks_file_link_type=mock.ANY,
        cluster_type=mock.ANY,
    )
    mocked_dask_client.register_handlers.assert_called_once_with(
        TaskHandlers(
            cast(  # noqa: SLF001
                DaskScheduler, scheduler
            )._task_progress_change_handler,
        )
    )


@pytest.fixture
def mocked_dask_client(mocker: MockerFixture) -> mock.Mock:
    mocked_dask_client = mocker.patch(
        "simcore_service_director_v2.modules.dask_clients_pool.DaskClient",
        autospec=True,
    )
    mocked_dask_client.create.return_value = mocked_dask_client
    return mocked_dask_client


@pytest.fixture
def mocked_parse_output_data_fct(mocker: MockerFixture) -> mock.Mock:
    return mocker.patch(
        "simcore_service_director_v2.modules.comp_scheduler._scheduler_dask.parse_output_data",
        autospec=True,
    )


@pytest.fixture
def mocked_clean_task_output_fct(mocker: MockerFixture) -> mock.Mock:
    return mocker.patch(
        "simcore_service_director_v2.modules.comp_scheduler._scheduler_dask.clean_task_output_and_log_files_if_invalid",
        return_value=None,
        autospec=True,
    )


@pytest.fixture
def mocked_clean_task_output_and_log_files_if_invalid(
    mocker: MockerFixture,
) -> mock.Mock:
    return mocker.patch(
        "simcore_service_director_v2.modules.comp_scheduler._scheduler_dask.clean_task_output_and_log_files_if_invalid",
        autospec=True,
    )


@pytest.fixture
def scheduler_api(initialized_app: FastAPI) -> BaseCompScheduler:
    return _get_scheduler_worker(initialized_app)


async def _assert_start_pipeline(
    app: FastAPI,
    *,
    sqlalchemy_async_engine: AsyncEngine,
    published_project: PublishedProject,
    run_metadata: RunMetadataDict,
    computational_pipeline_rabbit_client_parser: mock.AsyncMock,
    collection_run_id: CollectionRunID,
) -> tuple[CompRunsAtDB, list[CompTaskAtDB]]:
    exp_published_tasks = deepcopy(published_project.tasks)
    assert published_project.project.prj_owner
    await run_new_pipeline(
        app,
        user_id=UserID(published_project.project.prj_owner),
        project_id=published_project.project.uuid,
        run_metadata=run_metadata,
        use_on_demand_clusters=False,
        collection_run_id=collection_run_id,
    )

    # check the database is correctly updated, the run is published
    runs = await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.PUBLISHED,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )
    await _assert_message_received(
        computational_pipeline_rabbit_client_parser,
        1,
        ComputationalPipelineStatusMessage.model_validate_json,
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[p.node_id for p in exp_published_tasks],
        expected_state=RunningState.PUBLISHED,
        expected_progress=None,
        run_id=runs[0].run_id,
    )
    return runs[0], exp_published_tasks


async def _assert_publish_in_dask_backend(
    sqlalchemy_async_engine: AsyncEngine,
    published_project: PublishedProject,
    published_tasks: list[CompTaskAtDB],
    mocked_dask_client: mock.MagicMock,
    scheduler: BaseCompScheduler,
    computational_pipeline_rabbit_client_parser: mock.AsyncMock,
) -> tuple[list[CompTaskAtDB], dict[NodeID, Callable[[], None]]]:
    expected_pending_tasks = [
        published_tasks[1],
        published_tasks[3],
    ]
    _with_mock_send_computation_tasks(published_tasks, mocked_dask_client)
    for p in expected_pending_tasks:
        published_tasks.remove(p)

    async def _return_tasks_pending(job_ids: list[str]) -> list[RunningState]:
        return [RunningState.PENDING for job_id in job_ids]

    mocked_dask_client.get_tasks_status.side_effect = _return_tasks_pending
    assert published_project.project.prj_owner
    await scheduler.apply(
        user_id=UserID(published_project.project.prj_owner),
        project_id=published_project.project.uuid,
        iteration=Iteration(1),
    )
    _assert_dask_client_correctly_initialized(mocked_dask_client, scheduler)
    _comp_runs_db = await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.PUBLISHED,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )
    updated_pending_tasks, _ = await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[p.node_id for p in expected_pending_tasks],
        expected_state=RunningState.PENDING,
        expected_progress=None,
        run_id=_comp_runs_db[0].run_id,
    )
    # the other tasks are still waiting in published state
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[p.node_id for p in published_tasks],
        expected_state=RunningState.PUBLISHED,
        expected_progress=None,  # since we bypass the API entrypoint this is correct
        run_id=_comp_runs_db[0].run_id,
    )
    # tasks were send to the backend
    assert published_project.project.prj_owner is not None
    assert isinstance(mocked_dask_client.send_computation_tasks, mock.Mock)
    assert isinstance(mocked_dask_client.get_tasks_status, mock.Mock)
    assert isinstance(mocked_dask_client.get_task_result, mock.Mock)
    mocked_dask_client.send_computation_tasks.assert_has_calls(
        calls=[
            mock.call(
                user_id=published_project.project.prj_owner,
                project_id=published_project.project.uuid,
                tasks={f"{p.node_id}": p.image},
                callback=mock.ANY,
                metadata=mock.ANY,
                hardware_info=mock.ANY,
                resource_tracking_run_id=mock.ANY,
                run_id=mock.ANY,
            )
            for p in expected_pending_tasks
        ],
        any_order=True,
    )
    task_to_callback_mapping = {
        task.node_id: mocked_dask_client.send_computation_tasks.call_args_list[i].kwargs["callback"]
        for i, task in enumerate(expected_pending_tasks)
    }
    mocked_dask_client.send_computation_tasks.reset_mock()
    mocked_dask_client.get_tasks_status.assert_not_called()
    mocked_dask_client.get_task_result.assert_not_called()
    # there is a second run of the scheduler to move comp_runs to pending, the rest does not change
    await scheduler.apply(
        user_id=UserID(published_project.project.prj_owner),
        project_id=published_project.project.uuid,
        iteration=Iteration(1),
    )
    _comp_runs_db = await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.PENDING,
        where_statement=(comp_runs.c.user_id == published_project.project.prj_owner)
        & (comp_runs.c.project_uuid == f"{published_project.project.uuid}"),
    )
    await _assert_message_received(
        computational_pipeline_rabbit_client_parser,
        1,
        ComputationalPipelineStatusMessage.model_validate_json,
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[p.node_id for p in updated_pending_tasks],
        expected_state=RunningState.PENDING,
        expected_progress=None,
        run_id=_comp_runs_db[0].run_id,
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[p.node_id for p in published_tasks],
        expected_state=RunningState.PUBLISHED,
        expected_progress=None,
        run_id=_comp_runs_db[0].run_id,
    )
    mocked_dask_client.send_computation_tasks.assert_not_called()
    mocked_dask_client.get_tasks_status.assert_has_calls(
        calls=[mock.call([p.job_id for p in updated_pending_tasks])], any_order=True
    )
    mocked_dask_client.get_tasks_status.reset_mock()
    mocked_dask_client.get_task_result.assert_not_called()
    return updated_pending_tasks, task_to_callback_mapping


@pytest.fixture
async def instrumentation_rabbit_client_parser(
    create_rabbitmq_client: Callable[[str], RabbitMQClient], mocker: MockerFixture
) -> AsyncIterator[mock.AsyncMock]:
    client = create_rabbitmq_client("instrumentation_pytest_consumer")
    mock = mocker.AsyncMock(return_value=True)
    queue_name, _ = await client.subscribe(InstrumentationRabbitMessage.get_channel_name(), mock)
    yield mock
    await client.unsubscribe(queue_name)


@pytest.fixture
async def resource_tracking_rabbit_client_parser(
    create_rabbitmq_client: Callable[[str], RabbitMQClient], mocker: MockerFixture
) -> AsyncIterator[mock.AsyncMock]:
    client = create_rabbitmq_client("resource_tracking_pytest_consumer")
    mock = mocker.AsyncMock(return_value=True)
    queue_name, _ = await client.subscribe(RabbitResourceTrackingBaseMessage.get_channel_name(), mock)
    yield mock
    await client.unsubscribe(queue_name)


@pytest.fixture
async def computational_pipeline_rabbit_client_parser(
    create_rabbitmq_client: Callable[[str], RabbitMQClient], mocker: MockerFixture
) -> AsyncIterator[mock.AsyncMock]:
    client = create_rabbitmq_client("computational_pipeline_pytest_consumer")
    mock = mocker.AsyncMock(return_value=True)
    queue_name, _ = await client.subscribe(
        ComputationalPipelineStatusMessage.get_channel_name(),
        mock,
        topics=[BIND_TO_ALL_TOPICS],
    )
    yield mock
    await client.unsubscribe(queue_name)


@pytest.fixture
async def release_task_result_rabbit_client_parser(
    create_rabbitmq_client: Callable[[str], RabbitMQClient], mocker: MockerFixture
) -> AsyncIterator[mock.AsyncMock]:
    # NOTE: observes the same fanout messages as the app's own _releaser.py consumer
    client = create_rabbitmq_client("release_task_result_pytest_consumer")
    mock = mocker.AsyncMock(return_value=True)
    queue_name, _ = await client.subscribe(ReleaseTaskResultRabbitMessage.get_channel_name(), mock)
    yield mock
    await client.unsubscribe(queue_name)


async def _assert_message_received(
    mocked_message_parser: mock.AsyncMock,
    expected_call_count: int,
    message_parser: Callable,
) -> list:
    if expected_call_count == 0:
        # ensure it remains so for a few seconds
        mocked_message_parser.assert_not_called()
        async for attempt in AsyncRetrying(
            wait=wait_fixed(1),
            stop=stop_after_delay(3),
            retry=retry_if_exception_type(AssertionError),
            reraise=True,
        ):
            with attempt:
                print(
                    f"--> waiting for rabbitmq message [{attempt.retry_state.attempt_number}, "
                    f"{attempt.retry_state.idle_for}]"
                )
                mocked_message_parser.assert_not_called()

        return []
    async for attempt in AsyncRetrying(
        wait=wait_fixed(0.1),
        stop=stop_after_delay(5),
        retry=retry_if_exception_type(AssertionError),
        reraise=True,
    ):
        with attempt:
            print(
                f"--> waiting for rabbitmq message [{attempt.retry_state.attempt_number}, "
                f"{attempt.retry_state.idle_for}]"
            )
            assert mocked_message_parser.call_count == expected_call_count, mocked_message_parser.call_args_list
            print(
                f"<-- rabbitmq message received after [{attempt.retry_state.attempt_number}, "
                f"{attempt.retry_state.idle_for}]"
            )
    parsed_messages = [
        message_parser(mocked_message_parser.call_args_list[c].args[0]) for c in range(expected_call_count)
    ]

    mocked_message_parser.reset_mock()
    return parsed_messages


def _with_mock_send_computation_tasks(tasks: list[CompTaskAtDB], mocked_dask_client: mock.MagicMock) -> mock.Mock:
    node_id_to_job_id_map = {
        task.node_id: task.job_id if task.job_id is not None else f"fake-dask-job-id-for-{task.node_id}"
        for task in tasks
    }

    async def _send_computation_tasks(*args, tasks: dict[NodeID, Image], **kwargs) -> list[PublishedComputationTask]:
        for node_id in tasks:
            assert NodeID(f"{node_id}") in node_id_to_job_id_map
        return [
            PublishedComputationTask(
                node_id=NodeID(f"{node_id}"),
                job_id=DaskJobID(node_id_to_job_id_map[NodeID(f"{node_id}")]),
            )
            for node_id in tasks
        ]  # type: ignore

    mocked_dask_client.send_computation_tasks.side_effect = _send_computation_tasks
    return mocked_dask_client.send_computation_tasks


async def _trigger_progress_event(
    scheduler: BaseCompScheduler,
    *,
    job_id: str,
    user_id: UserID,
    project_id: ProjectID,
    node_id: NodeID,
) -> None:
    event = TaskProgressEvent(
        job_id=job_id,
        progress=0,
        task_owner=TaskOwner(
            user_id=user_id,
            project_id=project_id,
            node_id=node_id,
            parent_project_id=None,
            parent_node_id=None,
        ),
    )
    await cast(DaskScheduler, scheduler)._task_progress_change_handler(  # noqa: SLF001
        (arrow.utcnow().timestamp(), event.model_dump_json())
    )


async def test_proper_pipeline_is_scheduled(  # noqa: PLR0915
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    initialized_app: FastAPI,
    mocked_dask_client: mock.MagicMock,
    scheduler_api: BaseCompScheduler,
    sqlalchemy_async_engine: AsyncEngine,
    published_project: PublishedProject,
    mocked_parse_output_data_fct: mock.Mock,
    mocked_clean_task_output_and_log_files_if_invalid: mock.Mock,
    instrumentation_rabbit_client_parser: mock.AsyncMock,
    resource_tracking_rabbit_client_parser: mock.AsyncMock,
    computational_pipeline_rabbit_client_parser: mock.AsyncMock,
    release_task_result_rabbit_client_parser: mock.AsyncMock,
    run_metadata: RunMetadataDict,
    fake_collection_run_id: CollectionRunID,
):
    with_disabled_auto_scheduling.assert_called_once()
    _with_mock_send_computation_tasks(published_project.tasks, mocked_dask_client)

    #
    # Initiate new pipeline run
    #
    run_in_db, expected_published_tasks = await _assert_start_pipeline(
        initialized_app,
        sqlalchemy_async_engine=sqlalchemy_async_engine,
        published_project=published_project,
        run_metadata=run_metadata,
        computational_pipeline_rabbit_client_parser=computational_pipeline_rabbit_client_parser,
        collection_run_id=fake_collection_run_id,
    )
    with_disabled_scheduler_publisher.assert_called()

    # -------------------------------------------------------------------------------
    # 1. first run will move comp_tasks to PENDING so the dask-worker can take them
    expected_pending_tasks, _ = await _assert_publish_in_dask_backend(
        sqlalchemy_async_engine,
        published_project,
        expected_published_tasks,
        mocked_dask_client,
        scheduler_api,
        computational_pipeline_rabbit_client_parser,
    )

    # -------------------------------------------------------------------------------
    # 2.1. the dask-worker takes the task
    exp_started_task = expected_pending_tasks[0]
    expected_pending_tasks.remove(exp_started_task)

    async def _return_1st_task_running(job_ids: list[str]) -> list[RunningState]:
        return [
            (RunningState.STARTED if job_id == exp_started_task.job_id else RunningState.PENDING) for job_id in job_ids
        ]

    mocked_dask_client.get_tasks_status.side_effect = _return_1st_task_running
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    _comp_runs_db = await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.STARTED,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )
    await _assert_message_received(
        computational_pipeline_rabbit_client_parser,
        1,
        ComputationalPipelineStatusMessage.model_validate_json,
    )
    updated_started_tasks, _ = await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[exp_started_task.node_id],
        expected_state=RunningState.STARTED,
        expected_progress=None,
        run_id=_comp_runs_db[0].run_id,
    )
    assert len(updated_started_tasks) == 1
    exp_started_task.job_id = updated_started_tasks[0].job_id
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[p.node_id for p in expected_pending_tasks],
        expected_state=RunningState.PENDING,
        expected_progress=None,
        run_id=_comp_runs_db[0].run_id,
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[p.node_id for p in expected_published_tasks],
        expected_state=RunningState.PUBLISHED,
        expected_progress=None,  # since we bypass the API entrypoint this is correct
        run_id=_comp_runs_db[0].run_id,
    )
    mocked_dask_client.send_computation_tasks.assert_not_called()
    mocked_dask_client.get_tasks_status.assert_called_once_with(
        [p.job_id for p in (exp_started_task, *expected_pending_tasks)],
    )
    mocked_dask_client.get_tasks_status.reset_mock()
    mocked_dask_client.get_task_result.assert_not_called()

    # -------------------------------------------------------------------------------
    # 3. the dask-worker starts processing a task here we simulate a progress event
    assert exp_started_task.job_id
    assert exp_started_task.project_id
    assert exp_started_task.node_id
    assert published_project.project.prj_owner
    await _trigger_progress_event(
        scheduler_api,
        job_id=exp_started_task.job_id,
        user_id=UserID(published_project.project.prj_owner),
        project_id=exp_started_task.project_id,
        node_id=exp_started_task.node_id,
    )

    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    # comp_run, the comp_task switch to STARTED
    _comp_runs_db = await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.STARTED,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[exp_started_task.node_id],
        expected_state=RunningState.STARTED,
        expected_progress=0,
        run_id=_comp_runs_db[0].run_id,
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[p.node_id for p in expected_pending_tasks],
        expected_state=RunningState.PENDING,
        expected_progress=None,
        run_id=_comp_runs_db[0].run_id,
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[p.node_id for p in expected_published_tasks],
        expected_state=RunningState.PUBLISHED,
        expected_progress=None,
        run_id=_comp_runs_db[0].run_id,
    )
    mocked_dask_client.send_computation_tasks.assert_not_called()
    mocked_dask_client.get_tasks_status.assert_called_once_with(
        [p.job_id for p in (exp_started_task, *expected_pending_tasks)],
    )
    mocked_dask_client.get_tasks_status.reset_mock()
    mocked_dask_client.get_task_result.assert_not_called()
    # check the metrics are properly published
    messages = await _assert_message_received(
        instrumentation_rabbit_client_parser,
        1,
        InstrumentationRabbitMessage.model_validate_json,
    )
    assert messages[0].metrics == "service_started"
    assert messages[0].service_uuid == exp_started_task.node_id

    # check the RUT messages are properly published
    messages = await _assert_message_received(
        resource_tracking_rabbit_client_parser,
        1,
        RabbitResourceTrackingStartedMessage.model_validate_json,
    )
    assert messages[0].node_id == exp_started_task.node_id

    # -------------------------------------------------------------------------------
    # 4. the dask-worker completed the task successfully
    async def _return_1st_task_success(job_ids: list[str]) -> list[RunningState]:
        return [
            (RunningState.SUCCESS if job_id == exp_started_task.job_id else RunningState.PENDING) for job_id in job_ids
        ]

    mocked_dask_client.get_tasks_status.side_effect = _return_1st_task_success

    async def _return_random_task_result(job_id) -> TaskOutputData:
        return TaskOutputData.model_validate({"out_1": None, "out_2": 45})

    mocked_dask_client.get_task_result.side_effect = _return_random_task_result
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    _comp_runs_db = await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.STARTED,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[exp_started_task.node_id],
        expected_state=RunningState.SUCCESS,
        expected_progress=1,
        run_id=_comp_runs_db[0].run_id,
    )
    # check metrics are published
    messages = await _assert_message_received(
        instrumentation_rabbit_client_parser,
        1,
        InstrumentationRabbitMessage.model_validate_json,
    )
    assert messages[0].metrics == "service_stopped"
    assert messages[0].service_uuid == exp_started_task.node_id
    # check RUT messages are published
    messages = await _assert_message_received(
        resource_tracking_rabbit_client_parser,
        1,
        RabbitResourceTrackingStoppedMessage.model_validate_json,
    )

    completed_tasks = [exp_started_task]
    released_job_ids = [completed_tasks[0].job_id]
    next_pending_task = published_project.tasks[2]
    expected_pending_tasks.append(next_pending_task)
    updated_pending_tasks, _ = await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[p.node_id for p in expected_pending_tasks],
        expected_state=RunningState.PENDING,
        expected_progress=None,
        run_id=_comp_runs_db[0].run_id,
    )
    for p in expected_pending_tasks:
        p.job_id = next(t.job_id for t in updated_pending_tasks if t.node_id == p.node_id)
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[
            p.node_id
            for p in published_project.tasks
            if p.node_id not in [t.node_id for t in expected_pending_tasks + completed_tasks]
        ],
        expected_state=RunningState.PUBLISHED,
        expected_progress=None,  # since we bypass the API entrypoint this is correct
        run_id=_comp_runs_db[0].run_id,
    )
    mocked_dask_client.send_computation_tasks.assert_called_once_with(
        user_id=published_project.project.prj_owner,
        project_id=published_project.project.uuid,
        tasks={
            f"{next_pending_task.node_id}": next_pending_task.image,
        },
        callback=mock.ANY,
        metadata=mock.ANY,
        hardware_info=mock.ANY,
        resource_tracking_run_id=mock.ANY,
        run_id=mock.ANY,
    )
    mocked_dask_client.send_computation_tasks.reset_mock()
    mocked_dask_client.get_tasks_status.assert_has_calls(
        calls=[mock.call([p.job_id for p in completed_tasks + expected_pending_tasks[:1]])],
        any_order=True,
    )
    mocked_dask_client.get_tasks_status.reset_mock()
    mocked_dask_client.get_task_result.assert_called_once_with(completed_tasks[0].job_id)
    mocked_dask_client.get_task_result.reset_mock()
    mocked_parse_output_data_fct.assert_called_once_with(
        mock.ANY,
        completed_tasks[0].job_id,
        await _return_random_task_result(completed_tasks[0].job_id),
    )
    mocked_parse_output_data_fct.reset_mock()

    # -------------------------------------------------------------------------------
    # 6. the dask-worker starts processing a task
    exp_started_task = next_pending_task

    async def _return_2and_task_running(job_ids: list[str]) -> list[RunningState]:
        return [
            (RunningState.STARTED if job_id == exp_started_task.job_id else RunningState.PENDING) for job_id in job_ids
        ]

    mocked_dask_client.get_tasks_status.side_effect = _return_2and_task_running
    # trigger the scheduler, run state should keep to STARTED, task should be as well
    assert exp_started_task.job_id
    await _trigger_progress_event(
        scheduler_api,
        job_id=exp_started_task.job_id,
        user_id=UserID(published_project.project.prj_owner),
        project_id=exp_started_task.project_id,
        node_id=exp_started_task.node_id,
    )
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    _comp_runs_db = await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.STARTED,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[exp_started_task.node_id],
        expected_state=RunningState.STARTED,
        expected_progress=0,
        run_id=_comp_runs_db[0].run_id,
    )
    mocked_dask_client.send_computation_tasks.assert_not_called()
    expected_pending_tasks.reverse()
    mocked_dask_client.get_tasks_status.assert_called_once_with([p.job_id for p in expected_pending_tasks])
    mocked_dask_client.get_tasks_status.reset_mock()
    mocked_dask_client.get_task_result.assert_not_called()
    messages = await _assert_message_received(
        instrumentation_rabbit_client_parser,
        1,
        InstrumentationRabbitMessage.model_validate_json,
    )
    assert messages[0].metrics == "service_started"
    assert messages[0].service_uuid == exp_started_task.node_id
    messages = await _assert_message_received(
        resource_tracking_rabbit_client_parser,
        1,
        RabbitResourceTrackingStartedMessage.model_validate_json,
    )
    assert messages[0].node_id == exp_started_task.node_id

    # -------------------------------------------------------------------------------
    # 7. the task fails
    async def _return_2and_task_failed(job_ids: list[str]) -> list[RunningState]:
        return [
            (RunningState.FAILED if job_id == exp_started_task.job_id else RunningState.PENDING) for job_id in job_ids
        ]

    mocked_dask_client.get_tasks_status.side_effect = _return_2and_task_failed
    mocked_dask_client.get_task_result.side_effect = ServiceRuntimeError(
        service_key="simcore/services/dynamic/some-service",
        service_version="1.0.0",
        container_id="some-container-id",
        exit_code=1,
        service_logs="simulated error",
    )
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    mocked_clean_task_output_and_log_files_if_invalid.assert_called_once()
    mocked_clean_task_output_and_log_files_if_invalid.reset_mock()

    _comp_runs_db = await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.STARTED,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[exp_started_task.node_id],
        expected_state=RunningState.FAILED,
        expected_progress=1,
        run_id=_comp_runs_db[0].run_id,
    )
    mocked_dask_client.send_computation_tasks.assert_not_called()
    mocked_dask_client.get_tasks_status.assert_called_once_with([p.job_id for p in expected_pending_tasks])
    mocked_dask_client.get_tasks_status.reset_mock()
    mocked_dask_client.get_task_result.assert_called_once_with(exp_started_task.job_id)
    mocked_dask_client.get_task_result.reset_mock()
    mocked_parse_output_data_fct.assert_not_called()
    expected_pending_tasks.remove(exp_started_task)
    released_job_ids.append(exp_started_task.job_id)
    messages = await _assert_message_received(
        instrumentation_rabbit_client_parser,
        1,
        InstrumentationRabbitMessage.model_validate_json,
    )
    assert messages[0].metrics == "service_stopped"
    assert messages[0].service_uuid == exp_started_task.node_id
    messages = await _assert_message_received(
        resource_tracking_rabbit_client_parser,
        1,
        RabbitResourceTrackingStoppedMessage.model_validate_json,
    )

    # -------------------------------------------------------------------------------
    # 8. the last task shall succeed
    exp_started_task = expected_pending_tasks[0]

    async def _return_3rd_task_success(job_ids: list[str]) -> list[RunningState]:
        return [
            (RunningState.SUCCESS if job_id == exp_started_task.job_id else RunningState.PENDING) for job_id in job_ids
        ]

    mocked_dask_client.get_tasks_status.side_effect = _return_3rd_task_success
    mocked_dask_client.get_task_result.side_effect = _return_random_task_result

    # trigger the scheduler, it should switch to FAILED, as we are done
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    mocked_clean_task_output_and_log_files_if_invalid.assert_not_called()
    _comp_runs_db = await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.FAILED,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )
    await _assert_message_received(
        computational_pipeline_rabbit_client_parser,
        1,
        ComputationalPipelineStatusMessage.model_validate_json,
    )

    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[exp_started_task.node_id],
        expected_state=RunningState.SUCCESS,
        expected_progress=1,
        run_id=_comp_runs_db[0].run_id,
    )
    mocked_dask_client.send_computation_tasks.assert_not_called()
    mocked_dask_client.get_tasks_status.assert_called_once_with([p.job_id for p in expected_pending_tasks])
    mocked_dask_client.get_task_result.assert_called_once_with(exp_started_task.job_id)
    messages = await _assert_message_received(
        instrumentation_rabbit_client_parser,
        2,
        InstrumentationRabbitMessage.model_validate_json,
    )

    # NOTE: the service was fast and went directly to success
    def _parser(x) -> RabbitResourceTrackingMessages:
        return TypeAdapter(RabbitResourceTrackingMessages).validate_json(x)

    assert messages[0].metrics == "service_started"
    assert messages[0].service_uuid == exp_started_task.node_id
    assert messages[1].metrics == "service_stopped"
    assert messages[1].service_uuid == exp_started_task.node_id
    messages = await _assert_message_received(
        resource_tracking_rabbit_client_parser,
        2,
        _parser,
    )
    assert isinstance(messages[0], RabbitResourceTrackingStartedMessage)
    assert isinstance(messages[1], RabbitResourceTrackingStoppedMessage)

    # -------------------------------------------------------------------------------
    # 9. now that the pipeline completed (FAILED is a completed state), the scheduler must
    # have requested the release of every completed task's Dask results, and since there
    # is no more comp_run using it, the underlying Dask client itself must be deleted
    # (i.e. no leaked resources, which is the whole point of this pipeline scheduling).
    released_job_ids.append(exp_started_task.job_id)
    await _assert_message_received(
        release_task_result_rabbit_client_parser,
        len(released_job_ids),
        ReleaseTaskResultRabbitMessage.model_validate_json,
    )
    async for attempt in AsyncRetrying(
        wait=wait_fixed(0.1),
        stop=stop_after_delay(5),
        retry=retry_if_exception_type(AssertionError),
        reraise=True,
    ):
        with attempt:
            mocked_dask_client.release_task_result.assert_has_calls(
                calls=[mock.call(job_id) for job_id in released_job_ids],
                any_order=True,
            )
            mocked_dask_client.delete.assert_called_once()


@pytest.fixture
async def with_started_project(  # noqa: PLR0915
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    initialized_app: FastAPI,
    sqlalchemy_async_engine: AsyncEngine,
    publish_project: Callable[[], Awaitable[PublishedProject]],
    mocked_dask_client: mock.Mock,
    run_metadata: RunMetadataDict,
    scheduler_api: BaseCompScheduler,
    instrumentation_rabbit_client_parser: mock.AsyncMock,
    resource_tracking_rabbit_client_parser: mock.AsyncMock,
    computational_pipeline_rabbit_client_parser: mock.AsyncMock,
    fake_collection_run_id: CollectionRunID,
    with_product: dict[str, Any],
) -> RunningProject:
    with_disabled_auto_scheduling.assert_called_once()
    published_project = await publish_project()
    #
    # 1. Initiate new pipeline run
    #
    run_in_db, expected_published_tasks = await _assert_start_pipeline(
        initialized_app,
        sqlalchemy_async_engine=sqlalchemy_async_engine,
        published_project=published_project,
        run_metadata=run_metadata,
        computational_pipeline_rabbit_client_parser=computational_pipeline_rabbit_client_parser,
        collection_run_id=fake_collection_run_id,
    )
    with_disabled_scheduler_publisher.assert_called_once()

    #
    # 2. This runs the scheduler until the project is started scheduled in the back-end
    #
    (
        expected_pending_tasks,
        task_to_callback_mapping,
    ) = await _assert_publish_in_dask_backend(
        sqlalchemy_async_engine,
        published_project,
        expected_published_tasks,
        mocked_dask_client,
        scheduler_api,
        computational_pipeline_rabbit_client_parser,
    )

    #
    # The dask-worker can take a job when it is PENDING, but the dask scheduler makes
    # no difference between PENDING and STARTED
    #
    exp_started_task = expected_pending_tasks[0]
    expected_pending_tasks.remove(exp_started_task)

    async def _return_1st_task_running(job_ids: list[str]) -> list[RunningState]:
        return [
            (RunningState.STARTED if job_id == exp_started_task.job_id else RunningState.PENDING) for job_id in job_ids
        ]

    assert isinstance(mocked_dask_client.get_tasks_status, mock.Mock)
    assert isinstance(mocked_dask_client.send_computation_tasks, mock.Mock)
    assert isinstance(mocked_dask_client.get_task_result, mock.Mock)
    mocked_dask_client.get_tasks_status.side_effect = _return_1st_task_running
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    _comp_runs_db = await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.STARTED,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )
    await _assert_message_received(
        computational_pipeline_rabbit_client_parser,
        1,
        ComputationalPipelineStatusMessage.model_validate_json,
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[exp_started_task.node_id],
        expected_state=RunningState.STARTED,
        expected_progress=None,
        run_id=_comp_runs_db[0].run_id,
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[p.node_id for p in expected_pending_tasks],
        expected_state=RunningState.PENDING,
        expected_progress=None,
        run_id=_comp_runs_db[0].run_id,
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[p.node_id for p in expected_published_tasks],
        expected_state=RunningState.PUBLISHED,
        expected_progress=None,  # since we bypass the API entrypoint this is correct
        run_id=_comp_runs_db[0].run_id,
    )
    mocked_dask_client.send_computation_tasks.assert_not_called()
    assert mocked_dask_client.get_tasks_status.call_count == 1
    assert set(mocked_dask_client.get_tasks_status.call_args[0][0]) == {
        p.job_id for p in (exp_started_task, *expected_pending_tasks)
    }
    mocked_dask_client.get_tasks_status.reset_mock()
    mocked_dask_client.get_task_result.assert_not_called()

    # -------------------------------------------------------------------------------
    # 4. the dask-worker starts processing a task here we simulate a progress event
    assert exp_started_task.job_id
    assert exp_started_task.project_id
    assert exp_started_task.node_id
    assert published_project.project.prj_owner
    await _trigger_progress_event(
        scheduler_api,
        job_id=exp_started_task.job_id,
        user_id=UserID(published_project.project.prj_owner),
        project_id=exp_started_task.project_id,
        node_id=exp_started_task.node_id,
    )

    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    # comp_run, the comp_task switch to STARTED
    run_in_db = (
        await assert_comp_runs(
            sqlalchemy_async_engine,
            expected_total=1,
            expected_state=RunningState.STARTED,
            where_statement=and_(
                comp_runs.c.user_id == published_project.project.prj_owner,
                comp_runs.c.project_uuid == f"{published_project.project.uuid}",
            ),
        )
    )[0]

    tasks_in_db = []
    run_snapshot_tasks_in_db = []

    tasks, run_snapshot_tasks = await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[exp_started_task.node_id],
        expected_state=RunningState.STARTED,
        expected_progress=0,
        run_id=run_in_db.run_id,
    )
    tasks_in_db += tasks
    run_snapshot_tasks_in_db += run_snapshot_tasks

    tasks, run_snapshot_tasks = await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[p.node_id for p in expected_pending_tasks],
        expected_state=RunningState.PENDING,
        expected_progress=None,
        run_id=run_in_db.run_id,
    )
    tasks_in_db += tasks
    run_snapshot_tasks_in_db += run_snapshot_tasks

    tasks, run_snapshot_tasks = await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[p.node_id for p in expected_published_tasks],
        expected_state=RunningState.PUBLISHED,
        expected_progress=None,
        run_id=run_in_db.run_id,
    )
    tasks_in_db += tasks
    run_snapshot_tasks_in_db += run_snapshot_tasks
    mocked_dask_client.send_computation_tasks.assert_not_called()
    assert mocked_dask_client.get_tasks_status.call_count == 1
    assert set(mocked_dask_client.get_tasks_status.call_args[0][0]) == {
        p.job_id for p in (exp_started_task, *expected_pending_tasks)
    }
    mocked_dask_client.get_tasks_status.reset_mock()
    mocked_dask_client.get_task_result.assert_not_called()
    # check the metrics are properly published
    messages = await _assert_message_received(
        instrumentation_rabbit_client_parser,
        1,
        InstrumentationRabbitMessage.model_validate_json,
    )
    assert messages[0].metrics == "service_started"
    assert messages[0].service_uuid == exp_started_task.node_id

    # check the RUT messages are properly published
    messages = await _assert_message_received(
        resource_tracking_rabbit_client_parser,
        1,
        RabbitResourceTrackingStartedMessage.model_validate_json,
    )
    assert messages[0].node_id == exp_started_task.node_id

    return RunningProject(
        published_project.user,
        published_project.project,
        published_project.pipeline,
        tasks_in_db,
        runs=run_in_db,
        runs_snapshot_tasks=run_snapshot_tasks_in_db,
        task_to_callback_mapping=task_to_callback_mapping,
    )


@pytest.fixture
def mocked_worker_publisher(mocker: MockerFixture) -> mock.Mock:
    return mocker.patch(
        "simcore_service_director_v2.modules.comp_scheduler._scheduler_base.request_pipeline_scheduling",
        autospec=True,
    )


async def test_completed_task_triggers_new_scheduling_task(
    mocked_worker_publisher: mock.Mock,
    with_started_project: RunningProject,
):
    """When a pipeline job completes, the Dask backend provides a callback
    that runs in a separate thread. We use that callback to ask the
    director-v2 computational scheduler manager to ask for a new schedule
    After fiddling in distributed source code, here is a similar way to trigger that callback
    """
    completed_node_id = with_started_project.tasks[0].node_id
    callback = with_started_project.task_to_callback_mapping[completed_node_id]
    await asyncio.to_thread(callback)

    mocked_worker_publisher.assert_called_once_with(
        mock.ANY,
        mock.ANY,
        user_id=with_started_project.runs.user_id,
        project_id=with_started_project.runs.project_uuid,
        iteration=with_started_project.runs.iteration,
    )


async def test_broken_pipeline_configuration_is_not_scheduled_and_aborted(
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    initialized_app: FastAPI,
    scheduler_api: BaseCompScheduler,
    create_registered_user: Callable[..., dict[str, Any]],
    create_project: Callable[..., Awaitable[ProjectAtDB]],
    create_pipeline: Callable[..., Awaitable[CompPipelineAtDB]],
    fake_workbench_without_outputs: dict[str, Any],
    fake_workbench_adjacency: dict[str, Any],
    sqlalchemy_async_engine: AsyncEngine,
    run_metadata: RunMetadataDict,
    computational_pipeline_rabbit_client_parser: mock.AsyncMock,
    fake_collection_run_id: CollectionRunID,
    with_product: dict[str, Any],
):
    """A pipeline which comp_tasks are missing should not be scheduled.
    It shall be aborted and shown as such in the comp_runs db"""
    user = create_registered_user()
    sleepers_project = await create_project(user, workbench=fake_workbench_without_outputs)
    await create_pipeline(
        project_id=f"{sleepers_project.uuid}",
        dag_adjacency_list=fake_workbench_adjacency,
    )
    await assert_comp_runs_empty(sqlalchemy_async_engine)

    #
    # Initiate new pipeline scheduling
    #
    await run_new_pipeline(
        initialized_app,
        user_id=user["id"],
        project_id=sleepers_project.uuid,
        run_metadata=run_metadata,
        use_on_demand_clusters=False,
        collection_run_id=fake_collection_run_id,
    )
    with_disabled_scheduler_publisher.assert_called_once()
    # we shall have a a new comp_runs row with the new pipeline job
    run_entry = (
        await assert_comp_runs(
            sqlalchemy_async_engine,
            expected_total=1,
            expected_state=RunningState.PUBLISHED,
            where_statement=(comp_runs.c.user_id == user["id"])
            & (comp_runs.c.project_uuid == f"{sleepers_project.uuid}"),
        )
    )[0]
    await _assert_message_received(
        computational_pipeline_rabbit_client_parser,
        1,
        ComputationalPipelineStatusMessage.model_validate_json,
    )

    #
    # Trigger scheduling manually. since the pipeline is broken, it shall be aborted
    #
    await scheduler_api.apply(
        user_id=run_entry.user_id,
        project_id=run_entry.project_uuid,
        iteration=run_entry.iteration,
    )
    await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.FAILED,
        where_statement=(comp_runs.c.user_id == user["id"]) & (comp_runs.c.project_uuid == f"{sleepers_project.uuid}"),
    )
    await _assert_message_received(
        computational_pipeline_rabbit_client_parser,
        1,
        ComputationalPipelineStatusMessage.model_validate_json,
    )


async def test_task_progress_triggers(
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    initialized_app: FastAPI,
    mocked_dask_client: mock.MagicMock,
    scheduler_api: BaseCompScheduler,
    sqlalchemy_async_engine: AsyncEngine,
    published_project: PublishedProject,
    mocked_parse_output_data_fct: mock.Mock,
    mocked_clean_task_output_and_log_files_if_invalid: mock.Mock,
    run_metadata: RunMetadataDict,
    computational_pipeline_rabbit_client_parser: mock.AsyncMock,
    fake_collection_run_id: CollectionRunID,
):
    _with_mock_send_computation_tasks(published_project.tasks, mocked_dask_client)
    _run_in_db, expected_published_tasks = await _assert_start_pipeline(
        initialized_app,
        sqlalchemy_async_engine=sqlalchemy_async_engine,
        published_project=published_project,
        run_metadata=run_metadata,
        computational_pipeline_rabbit_client_parser=computational_pipeline_rabbit_client_parser,
        collection_run_id=fake_collection_run_id,
    )

    # -------------------------------------------------------------------------------
    # 1. first run will move comp_tasks to PENDING so the dask-worker can take them
    expected_pending_tasks, _ = await _assert_publish_in_dask_backend(
        sqlalchemy_async_engine,
        published_project,
        expected_published_tasks,
        mocked_dask_client,
        scheduler_api,
        computational_pipeline_rabbit_client_parser,
    )

    # send some progress
    started_task = expected_pending_tasks[0]
    assert started_task.job_id
    assert published_project.project.prj_owner
    for progress in [-1, 0, 0.3, 0.5, 1, 1.5, 0.7, 0, 20]:
        progress_event = TaskProgressEvent(
            job_id=started_task.job_id,
            progress=progress,
            task_owner=TaskOwner(
                user_id=UserID(published_project.project.prj_owner),
                project_id=published_project.project.uuid,
                node_id=started_task.node_id,
                parent_node_id=None,
                parent_project_id=None,
            ),
        )
        await cast(  # noqa: SLF001
            DaskScheduler, scheduler_api
        )._task_progress_change_handler((arrow.utcnow().timestamp(), progress_event.model_dump_json()))
        # NOTE: not sure whether it should switch to STARTED.. it would make sense
        await assert_comp_tasks_and_comp_run_snapshot_tasks(
            sqlalchemy_async_engine,
            project_uuid=published_project.project.uuid,
            task_ids=[started_task.node_id],
            expected_state=RunningState.STARTED,
            expected_progress=min(max(0, progress), 1),
            run_id=_run_in_db.run_id,
        )


@pytest.mark.parametrize(
    "backend_error",
    [
        ComputationalBackendNotConnectedError(msg="faked disconnected backend"),
        ComputationalSchedulerChangedError(
            original_scheduler_id="some_old_scheduler_id",
            current_scheduler_id="some_new_scheduler_id",
        ),
    ],
)
async def test_handling_of_disconnected_scheduler_dask(
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    initialized_app: FastAPI,
    mocked_dask_client: mock.MagicMock,
    scheduler_api: BaseCompScheduler,
    sqlalchemy_async_engine: AsyncEngine,
    mocker: MockerFixture,
    published_project: PublishedProject,
    backend_error: ComputationalSchedulerError,
    run_metadata: RunMetadataDict,
    computational_pipeline_rabbit_client_parser: mock.AsyncMock,
    fake_collection_run_id: CollectionRunID,
):
    # this will create a non connected backend issue that will trigger re-connection
    mocked_dask_client_send_task = mocker.patch(
        "simcore_service_director_v2.modules.comp_scheduler._scheduler_dask.DaskClient.send_computation_tasks",
        side_effect=backend_error,
    )
    assert mocked_dask_client_send_task

    # running the pipeline will now raise and the tasks are set back to PUBLISHED
    assert published_project.project.prj_owner
    await run_new_pipeline(
        initialized_app,
        user_id=UserID(published_project.project.prj_owner),
        project_id=published_project.project.uuid,
        run_metadata=run_metadata,
        use_on_demand_clusters=False,
        collection_run_id=fake_collection_run_id,
    )
    await _assert_message_received(
        computational_pipeline_rabbit_client_parser,
        1,
        ComputationalPipelineStatusMessage.model_validate_json,
    )

    # since there is no cluster, there is no dask-scheduler,
    # the tasks shall all still be in PUBLISHED state now
    runs_in_db = await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.PUBLISHED,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )
    run_in_db = runs_in_db[0]

    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[t.node_id for t in published_project.tasks],
        expected_state=RunningState.PUBLISHED,
        expected_progress=None,
        run_id=run_in_db.run_id,
    )
    # on the next iteration of the pipeline it will try to re-connect
    # now try to abort the tasks since we are wondering what is happening, this should auto-trigger the scheduler
    await stop_pipeline(
        initialized_app,
        user_id=UserID(published_project.project.prj_owner),
        project_id=published_project.project.uuid,
    )
    # we ensure the scheduler was run
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    # after this step the tasks are marked as ABORTED
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[t.node_id for t in published_project.tasks if t.node_class == NodeClass.COMPUTATIONAL],
        expected_state=RunningState.ABORTED,
        expected_progress=1,
        run_id=run_in_db.run_id,
    )
    await _assert_message_received(
        computational_pipeline_rabbit_client_parser,
        1,
        ComputationalPipelineStatusMessage.model_validate_json,
    )
    # then we have another scheduler run
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    # now the run should be ABORTED
    await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.ABORTED,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )


@pytest.fixture
def with_disabled_unknown_max_time(mocker: MockerFixture) -> None:
    mocker.patch(
        "simcore_service_director_v2.modules.comp_scheduler._scheduler_base._MAX_WAITING_TIME_FOR_UNKNOWN_TASKS",
        new=datetime.timedelta(0),
    )


@pytest.fixture
def with_disabled_task_resubmission(scheduler_api: BaseCompScheduler) -> None:
    # disables resubmission so apply() goes straight to the FAILED branch (settings are frozen, so we copy)
    scheduler_api.settings = scheduler_api.settings.model_copy(update={"COMPUTATIONAL_BACKEND_MAX_TASK_RETRIES": 0})


@dataclass(frozen=True, kw_only=True)
class RebootState:
    dask_task_status: RunningState
    task_result: Exception | TaskOutputData
    expected_task_state_group1: RunningState
    expected_task_progress_group1: float
    expected_task_state_group2: RunningState
    expected_task_progress_group2: float
    expected_run_state: RunningState
    expected_pipeline_state_notification: int


@pytest.mark.parametrize(
    "reboot_state",
    [
        pytest.param(
            RebootState(
                dask_task_status=RunningState.UNKNOWN,
                task_result=ComputationalBackendTaskNotFoundError(job_id="fake_job_id"),
                expected_task_state_group1=RunningState.FAILED,
                expected_task_progress_group1=1,
                expected_task_state_group2=RunningState.ABORTED,
                expected_task_progress_group2=1,
                expected_run_state=RunningState.FAILED,
                expected_pipeline_state_notification=1,
            ),
            id="reboot with lost tasks",
        ),
        pytest.param(
            RebootState(
                dask_task_status=RunningState.ABORTED,
                task_result=TaskCancelledError(job_id="fake_job_id"),
                expected_task_state_group1=RunningState.ABORTED,
                expected_task_progress_group1=1,
                expected_task_state_group2=RunningState.ABORTED,
                expected_task_progress_group2=1,
                expected_run_state=RunningState.ABORTED,
                expected_pipeline_state_notification=1,
            ),
            id="reboot with aborted tasks",
        ),
        pytest.param(
            RebootState(
                dask_task_status=RunningState.FAILED,
                task_result=ValueError("some error during the call"),
                expected_task_state_group1=RunningState.FAILED,
                expected_task_progress_group1=1,
                expected_task_state_group2=RunningState.ABORTED,
                expected_task_progress_group2=1,
                expected_run_state=RunningState.FAILED,
                expected_pipeline_state_notification=1,
            ),
            id="reboot with failed tasks",
        ),
        pytest.param(
            RebootState(
                dask_task_status=RunningState.STARTED,
                task_result=ComputationalBackendTaskResultsNotReadyError(job_id="fake_job_id"),
                expected_task_state_group1=RunningState.STARTED,
                expected_task_progress_group1=0,
                expected_task_state_group2=RunningState.STARTED,
                expected_task_progress_group2=0,
                expected_run_state=RunningState.STARTED,
                expected_pipeline_state_notification=0,
            ),
            id="reboot with running tasks",
        ),
        pytest.param(
            RebootState(
                dask_task_status=RunningState.SUCCESS,
                task_result=TaskOutputData.model_validate({"whatever_output": 123}),
                expected_task_state_group1=RunningState.SUCCESS,
                expected_task_progress_group1=1,
                expected_task_state_group2=RunningState.SUCCESS,
                expected_task_progress_group2=1,
                expected_run_state=RunningState.SUCCESS,
                expected_pipeline_state_notification=1,
            ),
            id="reboot with completed tasks",
        ),
    ],
)
async def test_handling_scheduled_tasks_after_director_reboots(
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    with_disabled_unknown_max_time: None,
    with_disabled_task_resubmission: None,
    mocked_dask_client: mock.MagicMock,
    sqlalchemy_async_engine: AsyncEngine,
    running_project: RunningProject,
    scheduler_api: BaseCompScheduler,
    mocked_parse_output_data_fct: mock.Mock,
    mocked_clean_task_output_fct: mock.Mock,
    reboot_state: RebootState,
    computational_pipeline_rabbit_client_parser: mock.AsyncMock,
):
    """After the dask client is rebooted, or that the director-v2 reboots the dv-2 internal scheduler
    shall continue scheduling correctly. Even though the task might have continued to run
    in the dask-scheduler."""

    async def mocked_get_tasks_status(job_ids: list[str]) -> list[RunningState]:
        return [reboot_state.dask_task_status for j in job_ids]

    mocked_dask_client.get_tasks_status.side_effect = mocked_get_tasks_status

    async def mocked_get_task_result(_job_id: str) -> TaskOutputData:
        if isinstance(reboot_state.task_result, Exception):
            raise reboot_state.task_result
        return reboot_state.task_result

    mocked_dask_client.get_task_result.side_effect = mocked_get_task_result
    assert running_project.project.prj_owner
    await scheduler_api.apply(
        user_id=UserID(running_project.project.prj_owner),
        project_id=running_project.project.uuid,
        iteration=Iteration(1),
    )
    # the status will be called once for all RUNNING tasks
    mocked_dask_client.get_tasks_status.assert_called_once()
    if reboot_state.expected_run_state in COMPLETED_STATES:
        mocked_dask_client.get_task_result.assert_has_calls(
            [mock.call(t.job_id) for t in running_project.tasks if t.node_class == NodeClass.COMPUTATIONAL],
            any_order=True,
        )
    else:
        mocked_dask_client.get_task_result.assert_not_called()
    if reboot_state.expected_run_state in [RunningState.ABORTED, RunningState.FAILED]:
        # the clean up of the outputs should be done
        mocked_clean_task_output_fct.assert_has_calls(
            [
                mock.call(
                    mock.ANY,
                    running_project.project.prj_owner,
                    running_project.project.uuid,
                    t.node_id,
                )
                for t in running_project.tasks
                if t.node_class == NodeClass.COMPUTATIONAL
            ],
            any_order=True,
        )
    else:
        mocked_clean_task_output_fct.assert_not_called()

    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=running_project.project.uuid,
        task_ids=[
            running_project.tasks[1].node_id,
            running_project.tasks[3].node_id,
        ],
        expected_state=reboot_state.expected_task_state_group1,
        expected_progress=reboot_state.expected_task_progress_group1,
        run_id=running_project.runs.run_id,
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=running_project.project.uuid,
        task_ids=[running_project.tasks[2].node_id, running_project.tasks[4].node_id],
        expected_state=reboot_state.expected_task_state_group2,
        expected_progress=reboot_state.expected_task_progress_group2,
        run_id=running_project.runs.run_id,
    )
    assert running_project.project.prj_owner
    await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=reboot_state.expected_run_state,
        where_statement=and_(
            comp_runs.c.user_id == running_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{running_project.project.uuid}",
        ),
    )
    await _assert_message_received(
        computational_pipeline_rabbit_client_parser,
        reboot_state.expected_pipeline_state_notification,
        ComputationalPipelineStatusMessage.model_validate_json,
    )


async def test_handle_task_not_found_error_resubmission_and_max_retries(
    sqlalchemy_async_engine: AsyncEngine,
    running_project: RunningProject,
    scheduler_api: BaseCompScheduler,
):
    """Verifies immediate resubmission of a lost task, and eventual failure once max retries are exhausted."""
    settings = scheduler_api.settings
    task = running_project.tasks[1]
    comp_run = running_project.runs
    result = ComputationalBackendTaskNotFoundError(job_id=task.job_id)

    async def _handle_task_not_found(
        task: CompTaskAtDB,
    ) -> tuple[RunningState, SimcorePlatformStatus, list[ErrorDict], bool]:
        return await cast(DaskScheduler, scheduler_api)._handle_task_not_found_error(  # noqa: SLF001
            task, result, {}, comp_run
        )

    for expected_resubmissions in range(1, settings.COMPUTATIONAL_BACKEND_MAX_TASK_RETRIES + 1):
        task_state, _platform_status, _errors, completed = await _handle_task_not_found(task)
        assert task_state is RunningState.WAITING_FOR_CLUSTER, "task should have been reset for resubmission"
        assert completed is False
        persisted_tasks, _ = await assert_comp_tasks_and_comp_run_snapshot_tasks(
            sqlalchemy_async_engine,
            project_uuid=running_project.project.uuid,
            task_ids=[task.node_id],
            expected_state=RunningState.WAITING_FOR_CLUSTER,
            expected_processing_state_has_job_id=False,
            expected_progress=None,
            run_id=comp_run.run_id,
        )
        task = persisted_tasks[0]
        assert task.errors is not None
        assert "ctx" in task.errors[0]
        assert task.errors[0]["ctx"]["resubmissions"] == expected_resubmissions

    # retries exhausted: the task must now fail for good
    task_state, _platform_status, _errors, completed = await _handle_task_not_found(task)
    assert task_state is RunningState.FAILED
    assert completed is True


async def test_handling_cancellation_of_jobs_after_reboot(
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    mocked_dask_client: mock.MagicMock,
    sqlalchemy_async_engine: AsyncEngine,
    running_project_mark_for_cancellation: RunningProject,
    scheduler_api: BaseCompScheduler,
    mocked_parse_output_data_fct: mock.Mock,
    mocked_clean_task_output_fct: mock.Mock,
    computational_pipeline_rabbit_client_parser: mock.AsyncMock,
):
    """A running pipeline was cancelled by a user and the DV-2 was restarted BEFORE
    It could actually cancel the task. On reboot the DV-2 shall recover
    and actually cancel the pipeline properly"""

    # check initial status
    run_in_db = (
        await assert_comp_runs(
            sqlalchemy_async_engine,
            expected_total=1,
            expected_state=RunningState.STARTED,
            where_statement=and_(
                comp_runs.c.user_id == running_project_mark_for_cancellation.project.prj_owner,
                comp_runs.c.project_uuid == f"{running_project_mark_for_cancellation.project.uuid}",
            ),
        )
    )[0]
    await _assert_message_received(
        computational_pipeline_rabbit_client_parser,
        0,
        ComputationalPipelineStatusMessage.model_validate_json,
    )

    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=running_project_mark_for_cancellation.project.uuid,
        task_ids=[t.node_id for t in running_project_mark_for_cancellation.tasks],
        expected_state=RunningState.STARTED,
        expected_progress=0,
        run_id=run_in_db.run_id,
    )

    # the backend shall report the tasks as running
    async def mocked_get_tasks_status(job_ids: list[str]) -> list[RunningState]:
        return [RunningState.STARTED for j in job_ids]

    mocked_dask_client.get_tasks_status.side_effect = mocked_get_tasks_status
    # Running the scheduler, should actually cancel the run now
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    mocked_dask_client.abort_computation_task.assert_called()
    assert mocked_dask_client.abort_computation_task.call_count == len(
        [t.node_id for t in running_project_mark_for_cancellation.tasks if t.node_class == NodeClass.COMPUTATIONAL]
    )
    # in the DB they are still running, they will be stopped in the next iteration
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=running_project_mark_for_cancellation.project.uuid,
        task_ids=[
            t.node_id for t in running_project_mark_for_cancellation.tasks if t.node_class == NodeClass.COMPUTATIONAL
        ],
        expected_state=RunningState.STARTED,
        expected_progress=0,
        run_id=run_in_db.run_id,
    )
    await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.STARTED,
        where_statement=and_(
            comp_runs.c.user_id == running_project_mark_for_cancellation.project.prj_owner,
            comp_runs.c.project_uuid == f"{running_project_mark_for_cancellation.project.uuid}",
        ),
    )

    # the backend shall now report the tasks as aborted
    async def mocked_get_tasks_status_aborted(
        job_ids: list[str],
    ) -> list[RunningState]:
        return [RunningState.ABORTED for j in job_ids]

    mocked_dask_client.get_tasks_status.side_effect = mocked_get_tasks_status_aborted

    async def _return_random_task_result(job_id) -> TaskOutputData:
        raise TaskCancelledError

    mocked_dask_client.get_task_result.side_effect = _return_random_task_result
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    # now should be stopped
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=running_project_mark_for_cancellation.project.uuid,
        task_ids=[
            t.node_id for t in running_project_mark_for_cancellation.tasks if t.node_class == NodeClass.COMPUTATIONAL
        ],
        expected_state=RunningState.ABORTED,
        expected_progress=1,
        run_id=run_in_db.run_id,
    )
    await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.ABORTED,
        where_statement=and_(
            comp_runs.c.user_id == running_project_mark_for_cancellation.project.prj_owner,
            comp_runs.c.project_uuid == f"{running_project_mark_for_cancellation.project.uuid}",
        ),
    )
    mocked_clean_task_output_fct.assert_called()
    await _assert_message_received(
        computational_pipeline_rabbit_client_parser,
        1,
        ComputationalPipelineStatusMessage.model_validate_json,
    )


@pytest.fixture
def with_fast_service_heartbeat_s(monkeypatch: pytest.MonkeyPatch) -> int:
    seconds = 1
    monkeypatch.setenv("SERVICE_TRACKING_HEARTBEAT", f"{datetime.timedelta(seconds=seconds)}")
    return seconds


async def test_running_pipeline_triggers_heartbeat(
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    with_fast_service_heartbeat_s: int,
    initialized_app: FastAPI,
    mocked_dask_client: mock.MagicMock,
    scheduler_api: BaseCompScheduler,
    sqlalchemy_async_engine: AsyncEngine,
    published_project: PublishedProject,
    resource_tracking_rabbit_client_parser: mock.AsyncMock,
    run_metadata: RunMetadataDict,
    computational_pipeline_rabbit_client_parser: mock.AsyncMock,
    fake_collection_run_id: CollectionRunID,
):
    _with_mock_send_computation_tasks(published_project.tasks, mocked_dask_client)
    run_in_db, expected_published_tasks = await _assert_start_pipeline(
        initialized_app,
        sqlalchemy_async_engine=sqlalchemy_async_engine,
        published_project=published_project,
        run_metadata=run_metadata,
        computational_pipeline_rabbit_client_parser=computational_pipeline_rabbit_client_parser,
        collection_run_id=fake_collection_run_id,
    )
    # -------------------------------------------------------------------------------
    # 1. first run will move comp_tasks to PENDING so the dask-worker can take them
    expected_pending_tasks, _ = await _assert_publish_in_dask_backend(
        sqlalchemy_async_engine,
        published_project,
        expected_published_tasks,
        mocked_dask_client,
        scheduler_api,
        computational_pipeline_rabbit_client_parser,
    )
    # -------------------------------------------------------------------------------
    # 2. the "worker" starts processing a task
    exp_started_task = expected_pending_tasks[0]
    expected_pending_tasks.remove(exp_started_task)

    async def _return_1st_task_running(job_ids: list[str]) -> list[RunningState]:
        return [
            (RunningState.STARTED if job_id == exp_started_task.job_id else RunningState.PENDING) for job_id in job_ids
        ]

    mocked_dask_client.get_tasks_status.side_effect = _return_1st_task_running
    assert exp_started_task.job_id
    assert published_project.project.prj_owner
    await _trigger_progress_event(
        scheduler_api,
        job_id=exp_started_task.job_id,
        user_id=UserID(published_project.project.prj_owner),
        project_id=exp_started_task.project_id,
        node_id=exp_started_task.node_id,
    )
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )

    messages = await _assert_message_received(
        resource_tracking_rabbit_client_parser,
        1,
        RabbitResourceTrackingStartedMessage.model_validate_json,
    )
    assert messages[0].node_id == exp_started_task.node_id

    # -------------------------------------------------------------------------------
    # 3. wait a bit and run again we should get another heartbeat, but only one!
    await asyncio.sleep(with_fast_service_heartbeat_s + 1)
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    messages = await _assert_message_received(
        resource_tracking_rabbit_client_parser,
        1,
        RabbitResourceTrackingHeartbeatMessage.model_validate_json,
    )
    assert isinstance(messages[0], RabbitResourceTrackingHeartbeatMessage)

    # -------------------------------------------------------------------------------
    # 4. wait a bit and run again we should get another heartbeat, but only one!
    await asyncio.sleep(with_fast_service_heartbeat_s + 1)
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    messages = await _assert_message_received(
        resource_tracking_rabbit_client_parser,
        1,
        RabbitResourceTrackingHeartbeatMessage.model_validate_json,
    )
    assert isinstance(messages[0], RabbitResourceTrackingHeartbeatMessage)


async def test_task_progress_event_reconciles_missing_job_id(
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    initialized_app: FastAPI,
    mocked_dask_client: mock.MagicMock,
    scheduler_api: BaseCompScheduler,
    sqlalchemy_async_engine: AsyncEngine,
    published_project: PublishedProject,
    run_metadata: RunMetadataDict,
    computational_pipeline_rabbit_client_parser: mock.AsyncMock,
    fake_collection_run_id: CollectionRunID,
):
    """Regression test: a progress event for a job_id dask already accepted, but whose DB
    write (job_id, PENDING) never committed (see private-issues#648), must reconcile the
    job_id instead of promoting the task to STARTED with job_id left NULL."""
    _with_mock_send_computation_tasks(published_project.tasks, mocked_dask_client)
    run_in_db, expected_published_tasks = await _assert_start_pipeline(
        initialized_app,
        sqlalchemy_async_engine=sqlalchemy_async_engine,
        published_project=published_project,
        run_metadata=run_metadata,
        computational_pipeline_rabbit_client_parser=computational_pipeline_rabbit_client_parser,
        collection_run_id=fake_collection_run_id,
    )
    expected_pending_tasks, _ = await _assert_publish_in_dask_backend(
        sqlalchemy_async_engine,
        published_project,
        expected_published_tasks,
        mocked_dask_client,
        scheduler_api,
        computational_pipeline_rabbit_client_parser,
    )
    task = expected_pending_tasks[0]
    assert task.job_id

    # simulate the DB write never being committed: job_id is lost even though dask has it
    async with sqlalchemy_async_engine.begin() as conn:
        await conn.execute(
            comp_tasks.update()
            .where(comp_tasks.c.project_id == f"{task.project_id}")
            .where(comp_tasks.c.node_id == f"{task.node_id}")
            .values(job_id=None)
        )

    await _trigger_progress_event(
        scheduler_api,
        job_id=task.job_id,
        user_id=run_in_db.user_id,
        project_id=task.project_id,
        node_id=task.node_id,
    )

    persisted_tasks, _ = await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=task.project_id,
        task_ids=[task.node_id],
        expected_state=RunningState.STARTED,
        expected_progress=0,
        run_id=run_in_db.run_id,
    )
    assert persisted_tasks[0].job_id == task.job_id


async def test_task_progress_event_with_mismatching_job_id_is_ignored(
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    initialized_app: FastAPI,
    mocked_dask_client: mock.MagicMock,
    scheduler_api: BaseCompScheduler,
    sqlalchemy_async_engine: AsyncEngine,
    published_project: PublishedProject,
    run_metadata: RunMetadataDict,
    computational_pipeline_rabbit_client_parser: mock.AsyncMock,
    fake_collection_run_id: CollectionRunID,
):
    """Regression test: a stale/duplicate progress event for a job_id the task no longer owns
    (e.g. it was resubmitted with a new job_id since) must be ignored, not applied."""
    _with_mock_send_computation_tasks(published_project.tasks, mocked_dask_client)
    run_in_db, expected_published_tasks = await _assert_start_pipeline(
        initialized_app,
        sqlalchemy_async_engine=sqlalchemy_async_engine,
        published_project=published_project,
        run_metadata=run_metadata,
        computational_pipeline_rabbit_client_parser=computational_pipeline_rabbit_client_parser,
        collection_run_id=fake_collection_run_id,
    )
    expected_pending_tasks, _ = await _assert_publish_in_dask_backend(
        sqlalchemy_async_engine,
        published_project,
        expected_published_tasks,
        mocked_dask_client,
        scheduler_api,
        computational_pipeline_rabbit_client_parser,
    )
    task = expected_pending_tasks[0]
    assert task.job_id

    await _trigger_progress_event(
        scheduler_api,
        job_id="some-other-stale-job-id",
        user_id=run_in_db.user_id,
        project_id=task.project_id,
        node_id=task.node_id,
    )

    # untouched: still PENDING with its original job_id, not promoted to STARTED
    persisted_tasks, _ = await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=task.project_id,
        task_ids=[task.node_id],
        expected_state=RunningState.PENDING,
        expected_progress=None,
        run_id=run_in_db.run_id,
    )
    assert persisted_tasks[0].job_id == task.job_id


@pytest.fixture
async def mocked_get_or_create_cluster(mocker: MockerFixture) -> mock.Mock:
    return mocker.patch(
        "simcore_service_director_v2.modules.comp_scheduler._scheduler_dask.get_or_create_on_demand_cluster",
        autospec=True,
    )


async def test_pipeline_with_on_demand_cluster_with_not_ready_backend_waits(
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    initialized_app: FastAPI,
    scheduler_api: BaseCompScheduler,
    sqlalchemy_async_engine: AsyncEngine,
    published_project: PublishedProject,
    run_metadata: RunMetadataDict,
    mocked_get_or_create_cluster: mock.Mock,
    faker: Faker,
    computational_pipeline_rabbit_client_parser: mock.AsyncMock,
    fake_collection_run_id: CollectionRunID,
):
    mocked_get_or_create_cluster.side_effect = ComputationalBackendOnDemandNotReadyError(
        eta=faker.time_delta(datetime.timedelta(hours=1))
    )
    # running the pipeline will trigger a call to the clusters-keeper
    assert published_project.project.prj_owner
    await run_new_pipeline(
        initialized_app,
        user_id=UserID(published_project.project.prj_owner),
        project_id=published_project.project.uuid,
        run_metadata=run_metadata,
        use_on_demand_clusters=True,
        collection_run_id=fake_collection_run_id,
    )

    # we ask to use an on-demand cluster, therefore the tasks are published first
    run_in_db = (
        await assert_comp_runs(
            sqlalchemy_async_engine,
            expected_total=1,
            expected_state=RunningState.PUBLISHED,
            where_statement=and_(
                comp_runs.c.user_id == published_project.project.prj_owner,
                comp_runs.c.project_uuid == f"{published_project.project.uuid}",
            ),
        )
    )[0]
    await _assert_message_received(
        computational_pipeline_rabbit_client_parser,
        1,
        ComputationalPipelineStatusMessage.model_validate_json,
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[t.node_id for t in published_project.tasks],
        expected_state=RunningState.PUBLISHED,
        expected_progress=None,
        run_id=run_in_db.run_id,
    )
    mocked_get_or_create_cluster.assert_not_called()
    # now it should switch to waiting
    expected_waiting_tasks = [
        published_project.tasks[1],
        published_project.tasks[3],
    ]
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    mocked_get_or_create_cluster.assert_called()
    assert mocked_get_or_create_cluster.call_count == 1
    mocked_get_or_create_cluster.reset_mock()
    await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.WAITING_FOR_CLUSTER,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )
    await _assert_message_received(
        computational_pipeline_rabbit_client_parser,
        1,
        ComputationalPipelineStatusMessage.model_validate_json,
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[t.node_id for t in expected_waiting_tasks],
        expected_state=RunningState.WAITING_FOR_CLUSTER,
        expected_processing_state_has_job_id=False,  # the cluster was never started, there is no job id
        expected_progress=None,
        run_id=run_in_db.run_id,
    )
    # again will trigger the same response
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    mocked_get_or_create_cluster.assert_called()
    assert mocked_get_or_create_cluster.call_count == 1
    mocked_get_or_create_cluster.reset_mock()
    await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.WAITING_FOR_CLUSTER,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[t.node_id for t in expected_waiting_tasks],
        expected_state=RunningState.WAITING_FOR_CLUSTER,
        expected_processing_state_has_job_id=False,  # the cluster was never started, there is no job id
        expected_progress=None,
        run_id=run_in_db.run_id,
    )


@pytest.mark.acceptance_test("for https://github.com/ITISFoundation/osparc-simcore/issues/8881")
@pytest.mark.parametrize(
    "cluster_unavailable_exception",
    [ComputationalBackendOnDemandNotReadyError(eta=datetime.timedelta(minutes=5)), ClustersKeeperNotAvailableError()],
)
async def test_running_task_is_not_restarted_when_on_demand_cluster_transiently_not_ready(
    with_started_project: RunningProject,
    mocked_dask_client: mock.MagicMock,
    scheduler_api: BaseCompScheduler,
    sqlalchemy_async_engine: AsyncEngine,
    mocked_get_or_create_cluster: mock.Mock,
    cluster_unavailable_exception: Exception,
):
    """Regression test: a task already submitted (dask job_id set) must NOT be
    resubmitted when the on-demand cluster is transiently unreachable.
    The bug was that WAITING_FOR_CLUSTER is in TASK_TO_START_STATES,
    so on the next scheduling cycle, the task would be sent to dask again.
    The fix: _schedule_tasks_to_start() skips tasks that already have a job_id.
    """
    run_in_db = with_started_project.runs
    started_tasks = [t for t in with_started_project.tasks if t.state is RunningState.STARTED]
    assert started_tasks, "fixture must provide at least one STARTED task"
    assert all(t.job_id for t in started_tasks), "STARTED tasks must have a job_id"

    # check the task is back to STARTED
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=with_started_project.project.uuid,
        task_ids=[t.node_id for t in started_tasks],
        expected_state=RunningState.STARTED,
        expected_progress=0.0,
        run_id=run_in_db.run_id,
    )

    # flip to on-demand clusters so _cluster_dask_client calls get_or_create_on_demand_cluster
    async with sqlalchemy_async_engine.begin() as conn:
        await conn.execute(
            comp_runs.update().where(comp_runs.c.run_id == run_in_db.run_id).values(use_on_demand_clusters=True)
        )

    # cluster becomes transiently unavailable (the production scenario)
    original_side_effect = mocked_get_or_create_cluster.side_effect
    mocked_get_or_create_cluster.side_effect = cluster_unavailable_exception
    mocked_dask_client.send_computation_tasks.reset_mock()

    # first apply: _get_tasks_status raises -> tasks go to WAITING_FOR_CLUSTER
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    # the critical assertion: no task was resubmitted to dask
    mocked_dask_client.send_computation_tasks.assert_not_called()

    # second apply: same condition, still no restart
    for _ in range(5):
        await scheduler_api.apply(
            user_id=run_in_db.user_id,
            project_id=run_in_db.project_uuid,
            iteration=run_in_db.iteration,
        )
        # simulate some wait time
        await asyncio.sleep(0.2)
    mocked_dask_client.send_computation_tasks.assert_not_called()

    # now make the cluster available again, and check that the task is still not restarted (since it was never stopped)
    mocked_get_or_create_cluster.side_effect = original_side_effect

    # Mock get_tasks_status to return STARTED for the running tasks
    async def _return_tasks_started(job_ids: list[str]) -> list[RunningState]:
        return [RunningState.STARTED for _ in job_ids]

    mocked_dask_client.get_tasks_status.side_effect = _return_tasks_started

    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    mocked_dask_client.send_computation_tasks.assert_not_called()
    # check the task is back to STARTED
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=with_started_project.project.uuid,
        task_ids=[t.node_id for t in started_tasks],
        expected_state=RunningState.STARTED,
        expected_progress=0.0,
        run_id=run_in_db.run_id,
    )


@pytest.mark.acceptance_test("for https://github.com/ITISFoundation/osparc-simcore/issues/8881")
@pytest.mark.parametrize(
    "dask_offline_error",
    [
        ComputationalBackendNotConnectedError(msg="faked disconnected dask backend"),
        DaskClientAcquisisitonError(msg="faked dask client acquisition error"),
    ],
)
async def test_running_task_is_not_restarted_when_dask_scheduler_offline(
    with_started_project: RunningProject,
    mocked_dask_client: mock.MagicMock,
    scheduler_api: BaseCompScheduler,
    sqlalchemy_async_engine: AsyncEngine,
    dask_offline_error: ComputationalSchedulerError,
):
    """Regression test: a task already submitted (dask job_id set) must NOT be
    resubmitted when the dask scheduler is transiently offline.
    When get_tasks_status raises ComputationalBackendNotConnectedError or
    DaskClientAcquisisitonError, the outer schedule_pipeline() catch moves
    all PROCESSING_STATES tasks to WAITING_FOR_CLUSTER.
    On the next cycle, _schedule_tasks_to_start() must skip them because job_id is set.
    """
    run_in_db = with_started_project.runs
    started_tasks = [t for t in with_started_project.tasks if t.state is RunningState.STARTED]
    assert started_tasks, "fixture must provide at least one STARTED task"
    assert all(t.job_id for t in started_tasks), "STARTED tasks must have a job_id"

    mocked_dask_client.get_tasks_status.side_effect = dask_offline_error
    mocked_dask_client.send_computation_tasks.reset_mock()

    # first apply: outer catch fires -> all PROCESSING_STATES -> WAITING_FOR_CLUSTER
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    # critical: no task was resubmitted to dask
    mocked_dask_client.send_computation_tasks.assert_not_called()

    # repeated applies must also never trigger resubmission
    for _ in range(5):
        await scheduler_api.apply(
            user_id=run_in_db.user_id,
            project_id=run_in_db.project_uuid,
            iteration=run_in_db.iteration,
        )
    mocked_dask_client.send_computation_tasks.assert_not_called()

    # dask scheduler comes back online
    async def _return_tasks_started(job_ids: list[str]) -> list[RunningState]:
        return [RunningState.STARTED for _ in job_ids]

    mocked_dask_client.get_tasks_status.side_effect = _return_tasks_started

    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    mocked_dask_client.send_computation_tasks.assert_not_called()
    # task must be back to STARTED, never double-submitted
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=with_started_project.project.uuid,
        task_ids=[t.node_id for t in started_tasks],
        expected_state=RunningState.STARTED,
        expected_progress=0,
        run_id=run_in_db.run_id,
    )


@pytest.mark.acceptance_test("for https://github.com/ITISFoundation/osparc-simcore/issues/8881")
async def test_running_task_is_failed_when_dask_scheduler_changes(
    with_started_project: RunningProject,
    mocked_dask_client: mock.MagicMock,
    scheduler_api: BaseCompScheduler,
    sqlalchemy_async_engine: AsyncEngine,
    computational_pipeline_rabbit_client_parser: mock.AsyncMock,
):
    """When the dask scheduler is replaced while tasks are running,
    all running tasks are permanently lost and must be marked FAILED.
    Unlike a transient disconnect (ComputationalBackendNotConnectedError),
    a scheduler change is non-recoverable."""
    run_in_db = with_started_project.runs
    started_tasks = [t for t in with_started_project.tasks if t.state is RunningState.STARTED]
    processing_tasks = [
        t for t in with_started_project.tasks if t.state in {RunningState.STARTED, RunningState.PENDING}
    ]
    assert started_tasks, "fixture must provide at least one STARTED task"

    mocked_dask_client.get_tasks_status.side_effect = ComputationalSchedulerChangedError(
        original_scheduler_id="old-scheduler-id",
        current_scheduler_id="new-scheduler-id",
    )

    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )

    # all processing tasks must be FAILED — they are lost on the old scheduler
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=with_started_project.project.uuid,
        task_ids=[t.node_id for t in processing_tasks],
        expected_state=RunningState.FAILED,
        expected_progress=1,
        run_id=run_in_db.run_id,
    )
    await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.STARTED,  # the run is still STARTED, only the tasks are failed
        where_statement=and_(
            comp_runs.c.user_id == run_in_db.user_id,
            comp_runs.c.project_uuid == f"{run_in_db.project_uuid}",
        ),
    )
    # no task was resubmitted
    mocked_dask_client.send_computation_tasks.assert_not_called()

    # the pipeline shall be aborted in the next cycles since the tasks are failed
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=with_started_project.project.uuid,
        task_ids=[t.node_id for t in processing_tasks],
        expected_state=RunningState.FAILED,
        expected_progress=1,
        run_id=run_in_db.run_id,
    )
    await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.FAILED,  # the run is still STARTED, only the tasks are failed
        where_statement=and_(
            comp_runs.c.user_id == run_in_db.user_id,
            comp_runs.c.project_uuid == f"{run_in_db.project_uuid}",
        ),
    )


@pytest.mark.acceptance_test("for https://github.com/ITISFoundation/private-issues/issues/710")
async def test_run_survives_a_backend_client_being_closed_and_resumes(
    with_started_project: RunningProject,
    mocked_dask_client: mock.MagicMock,
    scheduler_api: BaseCompScheduler,
    mocked_safe_release_resources: mock.AsyncMock,
    sqlalchemy_async_engine: AsyncEngine,
):
    """The run of a pipeline must stay alive when the computational backend becomes
    unreachable, and must be picked up again when it comes back. A dask client that is
    closing is such an unreachable backend: director-v2 closes its clients on shutdown, and
    a run whose tasks were still being tracked was declared lost instead of waiting.
    """
    run_in_db = with_started_project.runs
    started_tasks = [t for t in with_started_project.tasks if t.state is RunningState.STARTED]
    assert started_tasks, "fixture must provide at least one STARTED task"

    mocked_dask_client.get_tasks_status.side_effect = ComputationalBackendNotConnectedError(
        msg="faked dask client closing during director-v2 shutdown"
    )

    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )

    # the tasks wait for the backend, they are not lost
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=with_started_project.project.uuid,
        task_ids=[t.node_id for t in started_tasks],
        expected_state=RunningState.WAITING_FOR_CLUSTER,
        expected_progress=0,
        run_id=run_in_db.run_id,
    )
    # the run waits as well, so it stays schedulable and its resources stay allocated
    await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.WAITING_FOR_CLUSTER,
        where_statement=and_(
            comp_runs.c.user_id == run_in_db.user_id,
            comp_runs.c.project_uuid == f"{run_in_db.project_uuid}",
        ),
    )
    mocked_safe_release_resources.assert_not_called()
    mocked_dask_client.send_computation_tasks.assert_not_called()

    # the backend comes back, e.g. the next director-v2 instance reconnects to the same scheduler
    async def _return_tasks_started(job_ids: list[str]) -> list[RunningState]:
        return [RunningState.STARTED for _ in job_ids]

    mocked_dask_client.get_tasks_status.side_effect = _return_tasks_started
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )

    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=with_started_project.project.uuid,
        task_ids=[t.node_id for t in started_tasks],
        expected_state=RunningState.STARTED,
        expected_progress=0,
        run_id=run_in_db.run_id,
    )
    # the run is still running, never resubmitted, and its results are still pending
    mocked_dask_client.send_computation_tasks.assert_not_called()
    mocked_safe_release_resources.assert_not_called()


@pytest.mark.parametrize(
    "get_or_create_exception",
    [ClustersKeeperNotAvailableError],
)
async def test_pipeline_with_on_demand_cluster_with_no_clusters_keeper_waits_and_eventually_timesout_fails(
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    with_short_max_wait_for_cluster: datetime.timedelta,
    initialized_app: FastAPI,
    scheduler_api: BaseCompScheduler,
    sqlalchemy_async_engine: AsyncEngine,
    published_project: PublishedProject,
    run_metadata: RunMetadataDict,
    mocked_get_or_create_cluster: mock.Mock,
    get_or_create_exception: Exception,
    computational_pipeline_rabbit_client_parser: mock.AsyncMock,
    fake_collection_run_id: CollectionRunID,
):
    mocked_get_or_create_cluster.side_effect = get_or_create_exception
    # running the pipeline will trigger a call to the clusters-keeper
    assert published_project.project.prj_owner
    await run_new_pipeline(
        initialized_app,
        user_id=UserID(published_project.project.prj_owner),
        project_id=published_project.project.uuid,
        run_metadata=run_metadata,
        use_on_demand_clusters=True,
        collection_run_id=fake_collection_run_id,
    )

    # we ask to use an on-demand cluster, therefore the tasks are published first
    run_in_db = (
        await assert_comp_runs(
            sqlalchemy_async_engine,
            expected_total=1,
            expected_state=RunningState.PUBLISHED,
            where_statement=and_(
                comp_runs.c.user_id == published_project.project.prj_owner,
                comp_runs.c.project_uuid == f"{published_project.project.uuid}",
            ),
        )
    )[0]
    await _assert_message_received(
        computational_pipeline_rabbit_client_parser,
        1,
        ComputationalPipelineStatusMessage.model_validate_json,
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[t.node_id for t in published_project.tasks],
        expected_state=RunningState.PUBLISHED,
        expected_progress=None,
        run_id=run_in_db.run_id,
    )
    # now it should switch to waiting for cluster and waits
    expected_waiting_for_cluster_tasks = [
        published_project.tasks[1],
        published_project.tasks[3],
    ]
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    mocked_get_or_create_cluster.assert_called()
    assert mocked_get_or_create_cluster.call_count == 1
    mocked_get_or_create_cluster.reset_mock()
    await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.WAITING_FOR_CLUSTER,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )
    await _assert_message_received(
        computational_pipeline_rabbit_client_parser,
        1,
        ComputationalPipelineStatusMessage.model_validate_json,
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[t.node_id for t in expected_waiting_for_cluster_tasks],
        expected_state=RunningState.WAITING_FOR_CLUSTER,
        expected_processing_state_has_job_id=False,  # the cluster was never started, there is no job id
        expected_progress=None,
        run_id=run_in_db.run_id,
    )
    # again will trigger the call again
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    mocked_get_or_create_cluster.assert_called()
    assert mocked_get_or_create_cluster.call_count == 1
    mocked_get_or_create_cluster.reset_mock()
    await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.WAITING_FOR_CLUSTER,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )
    await _assert_message_received(
        computational_pipeline_rabbit_client_parser,
        0,
        ComputationalPipelineStatusMessage.model_validate_json,
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[t.node_id for t in expected_waiting_for_cluster_tasks],
        expected_state=RunningState.WAITING_FOR_CLUSTER,
        expected_processing_state_has_job_id=False,  # the cluster was never started, there is no job id
        expected_progress=None,
        run_id=run_in_db.run_id,
    )
    await asyncio.sleep(with_short_max_wait_for_cluster.total_seconds() + 1)
    # again will trigger the call again, but now it will start failing, first the task will be mark as FAILED
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    mocked_get_or_create_cluster.assert_not_called()
    await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.FAILED,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )
    await _assert_message_received(
        computational_pipeline_rabbit_client_parser,
        1,
        ComputationalPipelineStatusMessage.model_validate_json,
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[t.node_id for t in expected_waiting_for_cluster_tasks],
        expected_state=RunningState.FAILED,
        expected_progress=1.0,
        run_id=run_in_db.run_id,
    )


@pytest.mark.parametrize(
    "get_or_create_exception",
    [ClustersKeeperNotAvailableError],
)
async def test_waiting_for_cluster_timeout_fires_despite_rapid_apply_calls(
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    with_short_max_wait_for_cluster: datetime.timedelta,
    initialized_app: FastAPI,
    scheduler_api: BaseCompScheduler,
    sqlalchemy_async_engine: AsyncEngine,
    published_project: PublishedProject,
    run_metadata: RunMetadataDict,
    mocked_get_or_create_cluster: mock.Mock,
    get_or_create_exception: Exception,
    computational_pipeline_rabbit_client_parser: mock.AsyncMock,
    fake_collection_run_id: CollectionRunID,
):
    """Regression test: the timeout must fire even when apply() is called
    many times rapidly (simulating production scheduler loops).

    Previously the timeout used `task.modified` which auto-resets on every DB
    write, so the timeout effectively never fired. Now it uses
    `comp_run.last_result_changed` which only updates when the result state
    actually changes.
    """
    mocked_get_or_create_cluster.side_effect = get_or_create_exception

    # 1. Start the pipeline
    assert published_project.project.prj_owner
    await run_new_pipeline(
        initialized_app,
        user_id=UserID(published_project.project.prj_owner),
        project_id=published_project.project.uuid,
        run_metadata=run_metadata,
        use_on_demand_clusters=True,
        collection_run_id=fake_collection_run_id,
    )
    run_in_db = (
        await assert_comp_runs(
            sqlalchemy_async_engine,
            expected_total=1,
            expected_state=RunningState.PUBLISHED,
            where_statement=and_(
                comp_runs.c.user_id == published_project.project.prj_owner,
                comp_runs.c.project_uuid == f"{published_project.project.uuid}",
            ),
        )
    )[0]
    await _assert_message_received(
        computational_pipeline_rabbit_client_parser,
        1,
        ComputationalPipelineStatusMessage.model_validate_json,
    )

    # 2. First apply() transitions to WAITING_FOR_CLUSTER
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    runs_after_first_apply = await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.WAITING_FOR_CLUSTER,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )
    modified_after_first_apply = runs_after_first_apply[0].modified
    last_result_changed_after_first_apply = runs_after_first_apply[0].last_result_changed
    assert last_result_changed_after_first_apply is not None
    await _assert_message_received(
        computational_pipeline_rabbit_client_parser,
        1,
        ComputationalPipelineStatusMessage.model_validate_json,
    )

    # 3. Call apply() many times rapidly — this is the key: in production the
    #    scheduler loop calls apply() every few seconds, which used to reset
    #    the `modified` timestamp and prevent the timeout from ever firing.
    num_rapid_calls = 10
    for _ in range(num_rapid_calls):
        await scheduler_api.apply(
            user_id=run_in_db.user_id,
            project_id=run_in_db.project_uuid,
            iteration=run_in_db.iteration,
        )

    # Should still be WAITING_FOR_CLUSTER (timeout not yet elapsed)
    runs_after_rapid_calls = await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.WAITING_FOR_CLUSTER,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )
    # The `modified` field is updated by a DB trigger on every write, so it
    # moves forward with each apply() call — this is the old bug vector.
    assert runs_after_rapid_calls[0].modified >= modified_after_first_apply
    # `last_result_changed` must NOT have moved because the result state
    # stayed WAITING_FOR_CLUSTER the entire time — this is the fix.
    assert runs_after_rapid_calls[0].last_result_changed == last_result_changed_after_first_apply

    # 4. Wait past the timeout
    await asyncio.sleep(with_short_max_wait_for_cluster.total_seconds() + 1)

    # 5. One more apply() — this should trigger the timeout and FAIL
    mocked_get_or_create_cluster.reset_mock()
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    mocked_get_or_create_cluster.assert_not_called()
    await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.FAILED,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )
    expected_waiting_for_cluster_tasks = [
        published_project.tasks[1],
        published_project.tasks[3],
    ]
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[t.node_id for t in expected_waiting_for_cluster_tasks],
        expected_state=RunningState.FAILED,
        expected_progress=1.0,
        run_id=run_in_db.run_id,
    )


async def test_run_new_pipeline_called_twice_prevents_duplicate_runs(
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    initialized_app: FastAPI,
    sqlalchemy_async_engine: AsyncEngine,
    published_project: PublishedProject,
    run_metadata: RunMetadataDict,
    computational_pipeline_rabbit_client_parser: mock.AsyncMock,
    fake_collection_run_id: CollectionRunID,
):
    # Ensure we start with an empty database
    await assert_comp_runs_empty(sqlalchemy_async_engine)

    # First call to run_new_pipeline - should succeed
    assert published_project.project.prj_owner
    await run_new_pipeline(
        initialized_app,
        user_id=UserID(published_project.project.prj_owner),
        project_id=published_project.project.uuid,
        run_metadata=run_metadata,
        use_on_demand_clusters=False,
        collection_run_id=fake_collection_run_id,
    )

    # Verify first run was created and published
    runs_after_first_call = await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.PUBLISHED,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )
    first_run = runs_after_first_call[0]

    # Verify first RabbitMQ message was sent
    await _assert_message_received(
        computational_pipeline_rabbit_client_parser,
        1,
        ComputationalPipelineStatusMessage.model_validate_json,
    )

    # Second call to run_new_pipeline - should be ignored since first run is still running
    await run_new_pipeline(
        initialized_app,
        user_id=UserID(published_project.project.prj_owner),
        project_id=published_project.project.uuid,
        run_metadata=run_metadata,
        use_on_demand_clusters=False,
        collection_run_id=fake_collection_run_id,
    )

    # Verify still only one run exists with same run_id
    runs_after_second_call = await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.PUBLISHED,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )
    second_run = runs_after_second_call[0]

    # Verify it's the same run (same run_id, same created timestamp)
    assert first_run.run_id == second_run.run_id
    assert first_run.created == second_run.created
    assert first_run.iteration == second_run.iteration

    # Verify no additional RabbitMQ message was sent (still only 1 total)
    await _assert_message_received(
        computational_pipeline_rabbit_client_parser,
        0,  # No new messages expected
        ComputationalPipelineStatusMessage.model_validate_json,
    )


async def test_getting_task_result_raises_exception_does_not_fail_task_and_retries(
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    with_short_max_wait_for_retrieving_results: datetime.timedelta,
    mocked_dask_client: mock.MagicMock,
    initialized_app: FastAPI,
    scheduler_api: BaseCompScheduler,
    sqlalchemy_async_engine: AsyncEngine,
    running_project: RunningProject,
    mocked_parse_output_data_fct: mock.Mock,
):
    # this tests the behavior of the scheduling when the dask client cannot retrieve
    # the result of a task because of some communication error. In this case the task
    # should be processed again in the next iteration and not marked as failed
    # immediately.
    async def mocked_get_tasks_status(job_ids: list[str]) -> list[RunningState]:
        return [RunningState.SUCCESS for j in job_ids]

    mocked_dask_client.get_tasks_status.side_effect = mocked_get_tasks_status

    computational_tasks = [t for t in running_project.tasks if t.node_class is NodeClass.COMPUTATIONAL]
    expected_timeouted_tasks = random.sample(computational_tasks, k=len(computational_tasks) - 1)
    successful_tasks = [t for t in computational_tasks if t not in expected_timeouted_tasks]

    async def mocked_get_task_result(job_id: str) -> TaskOutputData:
        if job_id in [t.job_id for t in successful_tasks]:
            return TaskOutputData.model_validate({"whatever_output": 123})
        raise ComputationalBackendTaskResultsNotReadyError(job_id=job_id)

    mocked_dask_client.get_task_result.side_effect = mocked_get_task_result
    # calling apply should not raise
    assert running_project.project.prj_owner
    await scheduler_api.apply(
        user_id=UserID(running_project.project.prj_owner),
        project_id=running_project.project.uuid,
        iteration=Iteration(1),
    )
    assert mocked_dask_client.get_task_result.call_count == len(computational_tasks)
    mocked_dask_client.get_task_result.reset_mock()

    # check the tasks in the DB, the error shall be set there and the task state is set back to STARTED
    comp_tasks, _ = await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=running_project.project.uuid,
        task_ids=[t.node_id for t in expected_timeouted_tasks],
        expected_state=RunningState.STARTED,
        expected_progress=0,
        run_id=running_project.runs.run_id,
    )
    # we should have an error in all these comp_tasks
    retrieval_times = []
    for t in comp_tasks:
        assert t.errors
        assert len(t.errors) == 1
        error_dict = TypeAdapter(ErrorDict).validate_python(t.errors[0])
        assert error_dict["type"] == _TASK_RETRIEVAL_ERROR_TYPE
        assert "ctx" in error_dict
        assert _TASK_RETRIEVAL_ERROR_CONTEXT_TIME_KEY in error_dict["ctx"]
        retrieval_times.append(error_dict["ctx"][_TASK_RETRIEVAL_ERROR_CONTEXT_TIME_KEY])
    assert len(retrieval_times) == len(expected_timeouted_tasks)

    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=running_project.project.uuid,
        task_ids=[t.node_id for t in successful_tasks],
        expected_state=RunningState.SUCCESS,
        expected_progress=1.0,
        run_id=running_project.runs.run_id,
    )
    await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.STARTED,
        where_statement=and_(
            comp_runs.c.user_id == running_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{running_project.project.uuid}",
        ),
    )

    # calling again should not raise neither but try again
    assert running_project.project.prj_owner
    for _ in range(3):
        await scheduler_api.apply(
            user_id=UserID(running_project.project.prj_owner),
            project_id=running_project.project.uuid,
            iteration=Iteration(1),
        )
        assert mocked_dask_client.get_task_result.call_count == (len(expected_timeouted_tasks))
        mocked_dask_client.get_task_result.reset_mock()

    comp_tasks, _ = await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=running_project.project.uuid,
        task_ids=[t.node_id for t in expected_timeouted_tasks],
        expected_state=RunningState.STARTED,
        expected_progress=0,
        run_id=running_project.runs.run_id,
    )
    # the times shall remain the same
    for t in comp_tasks:
        assert t.errors
        assert len(t.errors) == 1
        error_dict = TypeAdapter(ErrorDict).validate_python(t.errors[0])
        assert error_dict["type"] == _TASK_RETRIEVAL_ERROR_TYPE
        assert "ctx" in error_dict
        assert _TASK_RETRIEVAL_ERROR_CONTEXT_TIME_KEY in error_dict["ctx"]
        # the time shall be the same as before
        assert error_dict["ctx"][_TASK_RETRIEVAL_ERROR_CONTEXT_TIME_KEY] in retrieval_times
    await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.STARTED,
        where_statement=and_(
            comp_runs.c.user_id == running_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{running_project.project.uuid}",
        ),
    )

    # now we wait for the max time and the task should be marked as FAILED
    await asyncio.sleep(with_short_max_wait_for_retrieving_results.total_seconds() + 1)
    await scheduler_api.apply(
        user_id=UserID(running_project.project.prj_owner),
        project_id=running_project.project.uuid,
        iteration=Iteration(1),
    )
    assert mocked_dask_client.get_task_result.call_count == len(expected_timeouted_tasks)
    # NOTE: we do not check all tasks here as some are depending on random others
    # so some are ABORTED and others are FAILED depending on the random sample above
    await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.FAILED,
        where_statement=and_(
            comp_runs.c.user_id == running_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{running_project.project.uuid}",
        ),
    )


async def test_getting_task_result_raises_s3_invalid_path_fails_task_immediately_and_mark_platform_as_bad(
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    mocked_dask_client: mock.MagicMock,
    initialized_app: FastAPI,
    scheduler_api: BaseCompScheduler,
    sqlalchemy_async_engine: AsyncEngine,
    running_project: RunningProject,
    mocked_parse_output_data_fct: mock.Mock,
):
    # this tests the behavior of the scheduling when the dask client cannot retrieve
    # the result of a task because the data is not found in S3. In this case the task
    # should be marked as FAILED immediately and the platform status set to BAD
    async def mocked_get_tasks_status(job_ids: list[str]) -> list[RunningState]:
        return [RunningState.SUCCESS for j in job_ids]

    mocked_dask_client.get_tasks_status.side_effect = mocked_get_tasks_status

    computational_tasks = [t for t in running_project.tasks if t.node_class is NodeClass.COMPUTATIONAL]

    fake_error_msg = "s3://invalid/path/to/data"
    mocked_parse_output_data_fct.side_effect = S3InvalidPathError(fake_error_msg)

    async def mocked_get_task_result(job_id: str) -> TaskOutputData:
        return TaskOutputData.model_validate({"whatever_output": 123})

    mocked_dask_client.get_task_result.side_effect = mocked_get_task_result
    # calling apply should not raise
    assert running_project.project.prj_owner
    await scheduler_api.apply(
        user_id=UserID(running_project.project.prj_owner),
        project_id=running_project.project.uuid,
        iteration=Iteration(1),
    )
    assert mocked_dask_client.get_task_result.call_count == len(computational_tasks)

    await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.FAILED,
        where_statement=and_(
            comp_runs.c.user_id == running_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{running_project.project.uuid}",
        ),
    )


@pytest.mark.acceptance_test("https://github.com/ITISFoundation/osparc-issues/issues/2018")
async def test_variable_resolution_timeout_while_starting_tasks_sets_waiting_for_cluster(
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    initialized_app: FastAPI,
    scheduler_api: BaseCompScheduler,
    sqlalchemy_async_engine: AsyncEngine,
    published_project: PublishedProject,
    run_metadata: RunMetadataDict,
    computational_pipeline_rabbit_client_parser: mock.AsyncMock,
    fake_collection_run_id: CollectionRunID,
    mocker: MockerFixture,
    faker: Faker,
):
    run_in_db, published_tasks = await _assert_start_pipeline(
        initialized_app,
        sqlalchemy_async_engine=sqlalchemy_async_engine,
        published_project=published_project,
        run_metadata=run_metadata,
        computational_pipeline_rabbit_client_parser=computational_pipeline_rabbit_client_parser,
        collection_run_id=fake_collection_run_id,
    )
    ready_to_start_tasks = [published_tasks[1], published_tasks[3]]

    mocked_start_tasks = mocker.patch.object(scheduler_api, "_start_tasks", new=mocker.AsyncMock())
    mocked_start_tasks.side_effect = OsparcVariableResolveTimeoutError(
        variable_key="OSPARC_VARIABLE_API_SECRET",
        handler_name="request_api_secret",
        timeout_seconds=faker.pyfloat(min_value=1),
    )

    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )

    mocked_start_tasks.assert_awaited_once()
    await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.WAITING_FOR_CLUSTER,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[task.node_id for task in ready_to_start_tasks],
        expected_state=RunningState.WAITING_FOR_CLUSTER,
        expected_processing_state_has_job_id=False,
        expected_progress=None,
        run_id=run_in_db.run_id,
    )


@pytest.mark.acceptance_test("https://github.com/ITISFoundation/osparc-issues/issues/2018")
async def test_variable_resolution_error_while_starting_tasks_fails_ready_tasks(
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    initialized_app: FastAPI,
    scheduler_api: BaseCompScheduler,
    sqlalchemy_async_engine: AsyncEngine,
    published_project: PublishedProject,
    run_metadata: RunMetadataDict,
    computational_pipeline_rabbit_client_parser: mock.AsyncMock,
    fake_collection_run_id: CollectionRunID,
    mocker: MockerFixture,
):
    run_in_db, published_tasks = await _assert_start_pipeline(
        initialized_app,
        sqlalchemy_async_engine=sqlalchemy_async_engine,
        published_project=published_project,
        run_metadata=run_metadata,
        computational_pipeline_rabbit_client_parser=computational_pipeline_rabbit_client_parser,
        collection_run_id=fake_collection_run_id,
    )
    ready_to_start_tasks = [published_tasks[1], published_tasks[3]]

    mocked_start_tasks = mocker.patch.object(scheduler_api, "_start_tasks", new=mocker.AsyncMock())
    mocked_start_tasks.side_effect = OsparcVariableResolveError(
        variable_key="OSPARC_VARIABLE_API_SECRET",
        handler_name="request_api_secret",
    )

    with pytest.raises(OsparcVariableResolveError):
        await scheduler_api.apply(
            user_id=run_in_db.user_id,
            project_id=run_in_db.project_uuid,
            iteration=run_in_db.iteration,
        )

    mocked_start_tasks.assert_awaited_once()
    await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.PUBLISHED,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[task.node_id for task in ready_to_start_tasks],
        expected_state=RunningState.FAILED,
        expected_progress=1.0,
        run_id=run_in_db.run_id,
    )

    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.FAILED,
        where_statement=and_(
            comp_runs.c.user_id == published_project.project.prj_owner,
            comp_runs.c.project_uuid == f"{published_project.project.uuid}",
        ),
    )


@pytest.fixture
def mocked_safe_release_resources(scheduler_api: BaseCompScheduler, mocker: MockerFixture) -> mock.AsyncMock:
    return mocker.patch.object(
        scheduler_api,
        "_safe_release_resources",
        wraps=scheduler_api._safe_release_resources,  # noqa: SLF001
    )


async def test_invalid_pipeline_error_aborts_scheduling(
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    initialized_app: FastAPI,
    mocked_dask_client: mock.MagicMock,
    scheduler_api: BaseCompScheduler,
    mocked_safe_release_resources: mock.AsyncMock,
    sqlalchemy_async_engine: AsyncEngine,
    published_project: PublishedProject,
    run_metadata: RunMetadataDict,
    computational_pipeline_rabbit_client_parser: mock.AsyncMock,
    fake_collection_run_id: CollectionRunID,
    mocker: MockerFixture,
):
    """When _get_pipeline_tasks detects a mismatch between DAG nodes and comp_tasks,
    InvalidPipelineError is raised, resources are released and the run is set to FAILED."""
    _with_mock_send_computation_tasks(published_project.tasks, mocked_dask_client)
    run_in_db, _ = await _assert_start_pipeline(
        initialized_app,
        sqlalchemy_async_engine=sqlalchemy_async_engine,
        published_project=published_project,
        run_metadata=run_metadata,
        computational_pipeline_rabbit_client_parser=computational_pipeline_rabbit_client_parser,
        collection_run_id=fake_collection_run_id,
    )

    mocker.patch.object(
        scheduler_api,
        "_get_pipeline_tasks",
        side_effect=InvalidPipelineError(
            pipeline_id=run_in_db.project_uuid,
            msg="simulated: tasks in DB do not match pipeline DAG",
        ),
    )

    # Scheduling must handle InvalidPipelineError gracefully and mark the run FAILED
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    await assert_comp_runs(
        sqlalchemy_async_engine,
        expected_total=1,
        expected_state=RunningState.FAILED,
        where_statement=and_(
            comp_runs.c.user_id == run_in_db.user_id,
            comp_runs.c.project_uuid == f"{run_in_db.project_uuid}",
        ),
    )
    mocked_safe_release_resources.assert_called_once_with(run_in_db.user_id, run_in_db.project_uuid, mock.ANY)
    await _assert_message_received(
        computational_pipeline_rabbit_client_parser,
        1,
        ComputationalPipelineStatusMessage.model_validate_json,
    )


async def test_computational_run_not_found_error_does_not_release_resources(
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    initialized_app: FastAPI,
    mocked_dask_client: mock.MagicMock,
    scheduler_api: BaseCompScheduler,
    mocked_safe_release_resources: mock.AsyncMock,
    sqlalchemy_async_engine: AsyncEngine,
    published_project: PublishedProject,
    run_metadata: RunMetadataDict,
    computational_pipeline_rabbit_client_parser: mock.AsyncMock,
    fake_collection_run_id: CollectionRunID,
):
    """When the comp_run row is missing, ComputationalRunNotFoundError is raised.
    There is no run to release resources for (comp_run was never fetched), so
    resources must not be released and no run-result update is attempted."""
    _with_mock_send_computation_tasks(published_project.tasks, mocked_dask_client)
    run_in_db, _ = await _assert_start_pipeline(
        initialized_app,
        sqlalchemy_async_engine=sqlalchemy_async_engine,
        published_project=published_project,
        run_metadata=run_metadata,
        computational_pipeline_rabbit_client_parser=computational_pipeline_rabbit_client_parser,
        collection_run_id=fake_collection_run_id,
    )

    # Simulate a corrupted state: remove the run from comp_runs
    async with sqlalchemy_async_engine.begin() as conn:
        await conn.execute(comp_runs.delete().where(comp_runs.c.run_id == run_in_db.run_id))

    # Scheduling must handle ComputationalRunNotFoundError gracefully without raising
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )

    mocked_safe_release_resources.assert_not_called()
    # no comp_run row should exist (was deleted before apply)
    await assert_comp_runs_empty(sqlalchemy_async_engine)


async def test_task_job_id_already_set_error_does_not_fail_other_tasks(
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    initialized_app: FastAPI,
    mocked_dask_client: mock.MagicMock,
    scheduler_api: BaseCompScheduler,
    sqlalchemy_async_engine: AsyncEngine,
    published_project: PublishedProject,
    run_metadata: RunMetadataDict,
    computational_pipeline_rabbit_client_parser: mock.AsyncMock,
    fake_collection_run_id: CollectionRunID,
    mocker: MockerFixture,
):
    """If _start_tasks unexpectedly raises ComputationalTaskJobIdAlreadySetError (see
    https://github.com/ITISFoundation/private-issues/issues/648), scheduling must handle it
    gracefully: not crash, and not mark the tasks to start as FAILED (some might already be
    legitimately running with their job_id already persisted)."""
    _with_mock_send_computation_tasks(published_project.tasks, mocked_dask_client)
    run_in_db, expected_published_tasks = await _assert_start_pipeline(
        initialized_app,
        sqlalchemy_async_engine=sqlalchemy_async_engine,
        published_project=published_project,
        run_metadata=run_metadata,
        computational_pipeline_rabbit_client_parser=computational_pipeline_rabbit_client_parser,
        collection_run_id=fake_collection_run_id,
    )

    mocker.patch.object(
        scheduler_api,
        "_start_tasks",
        side_effect=ComputationalTaskJobIdAlreadySetError(
            project_id=run_in_db.project_uuid, node_id=expected_published_tasks[0].node_id
        ),
    )

    # scheduling must not raise
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )

    # tasks must remain untouched (still PUBLISHED), not forced to FAILED
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[t.node_id for t in expected_published_tasks],
        expected_state=RunningState.PUBLISHED,
        expected_progress=None,
        run_id=run_in_db.run_id,
    )


async def test_fix_tasks_stuck_pending_without_job_id_resets_to_published(
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    mocked_dask_client: mock.MagicMock,
    sqlalchemy_async_engine: AsyncEngine,
    running_project: RunningProject,
    scheduler_api: BaseCompScheduler,
):
    """Safety-net regression test for https://github.com/ITISFoundation/private-issues/issues/648:
    a task stuck PENDING with no job_id must be reset to PUBLISHED so it gets restarted."""
    comp_run = running_project.runs
    # tasks[2] depends on tasks[1] (not yet SUCCESS), so once reset to PUBLISHED it is not
    # immediately eligible to (re)start in the same apply() call
    stuck_task = running_project.tasks[2]

    # simulate the invalid state: PENDING with no job_id
    async with sqlalchemy_async_engine.begin() as conn:
        await conn.execute(
            comp_tasks.update()
            .where(comp_tasks.c.project_id == f"{stuck_task.project_id}")
            .where(comp_tasks.c.node_id == f"{stuck_task.node_id}")
            .values(state=RunningState.PENDING.value, job_id=None)
        )

    async def mocked_get_tasks_status(job_ids: list[str]) -> list[RunningState]:
        return [RunningState.STARTED for _ in job_ids]

    mocked_dask_client.get_tasks_status.side_effect = mocked_get_tasks_status
    assert running_project.project.prj_owner
    await scheduler_api.apply(
        user_id=UserID(running_project.project.prj_owner),
        project_id=running_project.project.uuid,
        iteration=comp_run.iteration,
    )

    mocked_dask_client.send_computation_tasks.assert_not_called()
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=stuck_task.project_id,
        task_ids=[stuck_task.node_id],
        expected_state=RunningState.PUBLISHED,
        expected_progress=stuck_task.progress,
        run_id=comp_run.run_id,
    )


async def test_fix_tasks_stuck_started_without_job_id_resets_to_published_and_stops_heartbeat(
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    with_fast_service_heartbeat_s: int,
    mocked_dask_client: mock.MagicMock,
    sqlalchemy_async_engine: AsyncEngine,
    running_project: RunningProject,
    resource_tracking_rabbit_client_parser: mock.AsyncMock,
    scheduler_api: BaseCompScheduler,
):
    """Regression test: a task found STARTED in the DB with no job_id (e.g. after a crash/
    re-deployment or a silenced exception) is invisible to `_update_states_from_comp_backend`
    (which only polls tasks with a job_id) and must not be heartbeated forever. It must be reset
    to PUBLISHED by the safety-net so it gets restarted."""
    comp_run = running_project.runs
    stuck_task = running_project.tasks[2]

    # simulate the invalid state: STARTED with no job_id (DB enum value for STARTED is RUNNING)
    async with sqlalchemy_async_engine.begin() as conn:
        await conn.execute(
            comp_tasks.update()
            .where(comp_tasks.c.project_id == f"{stuck_task.project_id}")
            .where(comp_tasks.c.node_id == f"{stuck_task.node_id}")
            .values(state=StateType.RUNNING.value, job_id=None)
        )

    assert running_project.project.prj_owner

    async def mocked_get_tasks_status(job_ids: list[str]) -> list[RunningState]:
        return [RunningState.STARTED for _ in job_ids]

    mocked_dask_client.get_tasks_status.side_effect = mocked_get_tasks_status

    await asyncio.sleep(with_fast_service_heartbeat_s + 1)
    await scheduler_api.apply(
        user_id=UserID(running_project.project.prj_owner),
        project_id=running_project.project.uuid,
        iteration=comp_run.iteration,
    )

    mocked_dask_client.send_computation_tasks.assert_not_called()
    await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=stuck_task.project_id,
        task_ids=[stuck_task.node_id],
        expected_state=RunningState.PUBLISHED,
        expected_progress=stuck_task.progress,
        run_id=comp_run.run_id,
    )
    # the other legitimately running computational tasks (with a job_id) still get heartbeated
    # normally, but the stuck task must not, since it is no longer RUNNING (reset to PUBLISHED)
    computational_tasks = [t for t in running_project.tasks if t.node_class is NodeClass.COMPUTATIONAL]
    messages = await _assert_message_received(
        resource_tracking_rabbit_client_parser,
        len(computational_tasks) - 1,
        RabbitResourceTrackingHeartbeatMessage.model_validate_json,
    )
    stuck_task_service_run_id = ServiceRunID.get_resource_tracking_run_id_for_computational(
        UserID(running_project.project.prj_owner), stuck_task.project_id, stuck_task.node_id, comp_run.iteration
    )
    assert all(m.service_run_id != stuck_task_service_run_id for m in messages)


@pytest.fixture
def with_real_dask_cluster_url(
    mock_env: EnvVarsDict,
    dask_spec_local_cluster: SpecCluster,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COMPUTATIONAL_BACKEND_DASK_CLIENT_ENABLED", "1")
    monkeypatch.setenv("COMPUTATIONAL_BACKEND_DEFAULT_CLUSTER_URL", dask_spec_local_cluster.scheduler_address)


@pytest.fixture
def with_mocked_node_ports_and_storage(
    mock_env: EnvVarsDict, mocker: MockerFixture, mocked_storage_service_api: Any
) -> None:
    # file-transfer machinery is out of scope here: only dask job submission/idempotency is under test
    mocker.patch(
        "simcore_service_director_v2.modules.dask_client.dask_utils.create_node_ports",
        return_value=None,
    )
    mocker.patch(
        "simcore_service_director_v2.modules.dask_client.dask_utils.compute_input_data",
        return_value=TaskInputData.model_validate({}),
    )
    mocker.patch(
        "simcore_service_director_v2.modules.dask_client.dask_utils.compute_output_data_schema",
        return_value=TaskOutputDataSchema.model_validate({}),
    )
    mocker.patch(
        "simcore_service_director_v2.modules.dask_client.dask_utils.compute_service_log_file_upload_link",
        return_value=TypeAdapter(AnyUrl).validate_python("file://undefined"),
    )


@pytest.fixture
def with_long_running_dask_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    """run every submitted job as an endless sleep instead of the real sidecar function

    The workers of `dask_spec_local_cluster` run inside this test process, where
    `simcore_service_dask_sidecar` is not installed: the submitted job crashes there within
    milliseconds and the scheduler then races to persist FAILED, while the test expects the
    job to stay PENDING. Submission, the deterministic job_id key and dataset publishing all
    still go through the real code.
    """

    async def _sleep_forever(*_args: Any, **_kwargs: Any) -> None:
        await asyncio.sleep(3600)

    original_submit = distributed.Client.submit

    def _submit(self: distributed.Client, _func: Any, *args: Any, **kwargs: Any) -> Any:
        return original_submit(self, _sleep_forever, *args, **kwargs)

    monkeypatch.setattr(distributed.Client, "submit", _submit)


async def test_start_tasks_retry_after_db_write_failure_does_not_duplicate_dask_job(
    with_disabled_auto_scheduling: mock.Mock,
    with_disabled_scheduler_publisher: mock.Mock,
    with_real_dask_cluster_url: None,
    with_long_running_dask_tasks: None,
    with_mocked_node_ports_and_storage: None,
    initialized_app: FastAPI,
    with_disabled_distributed_scheduling: None,
    scheduler_api: BaseCompScheduler,
    sqlalchemy_async_engine: AsyncEngine,
    published_project: PublishedProject,
    run_metadata: RunMetadataDict,
    computational_pipeline_rabbit_client_parser: mock.AsyncMock,
    fake_collection_run_id: CollectionRunID,
):
    """End-to-end regression test with a REAL dask cluster for
    https://github.com/ITISFoundation/private-issues/issues/648: dask accepts the job, but the DB
    write of (job_id, PENDING) never gets committed (e.g. the process crashes right after). The task
    is found back in PUBLISHED with no job_id, so the next apply() resubmits it. Thanks to the
    deterministic job_id, dask must not end up with two jobs for the same task."""
    run_in_db, published_tasks = await _assert_start_pipeline(
        initialized_app,
        sqlalchemy_async_engine=sqlalchemy_async_engine,
        published_project=published_project,
        run_metadata=run_metadata,
        computational_pipeline_rabbit_client_parser=computational_pipeline_rabbit_client_parser,
        collection_run_id=fake_collection_run_id,
    )
    task_to_start = published_tasks[1]

    # 1. the scheduler submits the job to the (real) dask cluster and persists (job_id, PENDING)
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    persisted_tasks, _ = await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[task_to_start.node_id],
        expected_state=RunningState.PENDING,
        expected_progress=None,
        run_id=run_in_db.run_id,
    )
    job_id = persisted_tasks[0].job_id
    assert job_id

    # 2. simulate the DB write never being committed: the task is found back in PUBLISHED
    # with no job_id, even though dask already accepted the job
    async with sqlalchemy_async_engine.begin() as conn:
        await conn.execute(
            comp_tasks.update()
            .where(comp_tasks.c.project_id == f"{task_to_start.project_id}")
            .where(comp_tasks.c.node_id == f"{task_to_start.node_id}")
            .values(state=RunningState.PUBLISHED.value, job_id=None)
        )

    # 3. the next scheduling pass picks it up again and resubmits it with the same deterministic job_id
    await scheduler_api.apply(
        user_id=run_in_db.user_id,
        project_id=run_in_db.project_uuid,
        iteration=run_in_db.iteration,
    )
    persisted_tasks, _ = await assert_comp_tasks_and_comp_run_snapshot_tasks(
        sqlalchemy_async_engine,
        project_uuid=published_project.project.uuid,
        task_ids=[task_to_start.node_id],
        expected_state=RunningState.PENDING,
        expected_progress=None,
        run_id=run_in_db.run_id,
    )
    assert persisted_tasks[0].job_id == job_id

    # 4. the critical assertion: only ONE dask job exists, despite 2 submission attempts
    dask_clients_pool = DaskClientsPool.instance(initialized_app)
    default_cluster = initialized_app.state.settings.DIRECTOR_V2_COMPUTATIONAL_BACKEND.default_cluster
    async with dask_clients_pool.acquire(default_cluster, ref="test-verify-single-dask-job") as dask_client:
        published_datasets = await dask_client.backend.client.list_datasets()  # type: ignore
    assert published_datasets.count(job_id) == 1
