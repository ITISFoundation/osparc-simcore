"""CRUD operations on a "computation" resource

A computation is a resource that represents a running pipeline of computational services in a give project
Therefore,
 - creating a computation will run the project's pipeline
 - the computation ID is the same as the associated project uuid


A task is computation sub-resource that represents a running computational service in the pipeline described above
Therefore,
 - the task ID is the same as the associated node uuid

"""

# pylint: disable=too-many-arguments
# pylint: disable=too-many-statements

import contextlib
import logging
from typing import Annotated, Any, Final, cast

import networkx as nx
from annotated_types import doc
from common_library.logging.logging_errors import create_troubleshooting_log_kwargs
from common_library.serialization import model_dump_with_secrets
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Response
from models_library.api_schemas_directorv2.computations import (
    ComputationCreate,
    ComputationDelete,
    ComputationGet,
    ComputationStop,
)
from models_library.projects import NodesDict, ProjectAtDB, ProjectID
from models_library.projects_nodes_io import NodeID
from models_library.projects_state import RunningState
from models_library.services import ServiceKeyVersion
from models_library.users import UserID
from models_library.utils.fastapi_encoders import jsonable_encoder
from pydantic import AnyHttpUrl, TypeAdapter
from servicelib.async_utils import run_sequentially_in_context
from servicelib.fastapi.db_asyncpg_engine import get_engine
from servicelib.fastapi.dependencies import get_app
from servicelib.logging_utils import log_decorator
from simcore_postgres_database.utils_projects_metadata import DBProjectNotFoundError
from simcore_postgres_database.utils_repos import pass_or_acquire_connection, transaction_context
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from starlette import status
from starlette.requests import Request
from tenacity import retry
from tenacity.before_sleep import before_sleep_log
from tenacity.retry import retry_if_result
from tenacity.stop import stop_after_delay
from tenacity.wait import wait_random

from ...core.errors import (
    ComputationalRunNotFoundError,
    ConfigurationError,
    PipelineTaskMissingError,
    PricingPlanUnitNotFoundError,
    ProjectNodeNotFoundError,
    ProjectNotFoundError,
    WalletNotEnoughCreditsError,
)
from ...models.comp_runs import (
    CompRunsAtDB,
    JobEncryptionRunMetadataDict,
    ProjectMetadataDict,
    RunMetadataDict,
)
from ...models.comp_tasks import CompTaskAtDB
from ...modules.catalog import CatalogClient
from ...modules.comp_scheduler import run_new_pipeline, stop_pipeline
from ...modules.comp_tasks_preparation import generate_tasks_list_from_project
from ...modules.db.repositories.comp_pipelines import CompPipelinesRepository
from ...modules.db.repositories.comp_runs import CompRunsRepository
from ...modules.db.repositories.comp_tasks import CompTasksRepository
from ...modules.db.repositories.projects import ProjectsRepository
from ...modules.db.repositories.projects_metadata import ProjectsMetadataRepository
from ...modules.db.repositories.projects_nodes import ProjectsNodesRepository
from ...modules.db.repositories.users import UsersRepository
from ...modules.resource_usage_tracker_client import ResourceUsageTrackerClient
from ...utils import computations as utils
from ...utils.computations_tasks import validate_pipeline
from ...utils.dags import (
    compute_pipeline_details,
    create_complete_dag,
    create_complete_dag_from_tasks,
    create_minimal_computational_graph_based_on_selection,
    find_computational_node_cycles,
)
from ..dependencies.catalog import get_catalog_client
from ..dependencies.database import get_db_engine
from ..dependencies.rut_client import get_rut_client

_logger = logging.getLogger(__name__)

router = APIRouter(prefix="/computations", tags=["computations"])


async def _check_pipeline_not_running_or_raise_409(
    comp_runs_repo: CompRunsRepository,
    computation: ComputationCreate,
) -> None:
    with contextlib.suppress(ComputationalRunNotFoundError):
        last_run = await comp_runs_repo.get_latest_run_by_project(project_id=computation.project_id)
        pipeline_state = last_run.result

        if utils.is_pipeline_running(pipeline_state):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Project {computation.project_id} already started, current state is {pipeline_state}",
            )


async def _check_pipeline_startable(
    pipeline_dag: nx.DiGraph,
    computation: ComputationCreate,
    catalog_client: CatalogClient,
) -> None:
    assert computation.product_name  # nosec
    if deprecated_tasks := await utils.find_deprecated_tasks(
        computation.user_id,
        computation.product_name,
        [ServiceKeyVersion(key=node[1]["key"], version=node[1]["version"]) for node in pipeline_dag.nodes.data()],
        catalog_client,
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Project {computation.project_id} cannot run since "
            f"it contains deprecated tasks {jsonable_encoder(deprecated_tasks)}",
        )


_UNKNOWN_NODE: Final[str] = "unknown node"


@log_decorator(_logger)
async def _get_project_metadata(
    db_engine: AsyncEngine,
    *,
    connection: AsyncConnection | None = None,
    project_id: ProjectID,
) -> ProjectMetadataDict:
    try:
        projects_repo = ProjectsRepository(db_engine)
        projects_nodes_repo = ProjectsNodesRepository(db_engine)
        projects_metadata_repo = ProjectsMetadataRepository(db_engine)

        # all reads below share a single connection (no external I/O in this block)
        async with pass_or_acquire_connection(db_engine, connection) as conn:
            project_ancestors = await projects_metadata_repo.get_project_ancestors(
                connection=conn, project_id=project_id
            )
            if project_ancestors.parent_project_uuid is None:
                _logger.debug("no parent found for project %s", project_id)
                return {}

            assert project_ancestors.parent_node_id is not None  # nosec
            assert project_ancestors.root_project_uuid is not None  # nosec
            assert project_ancestors.root_node_id is not None  # nosec

            async def _get_project_node_names(project_uuid: ProjectID, node_id: NodeID) -> tuple[str, str]:
                project = await projects_repo.get(connection=conn, project_id=project_uuid)

                try:
                    node = await projects_nodes_repo.get(connection=conn, project_id=project_uuid, node_id=node_id)
                except ProjectNodeNotFoundError as exc:
                    _logger.exception(
                        **create_troubleshooting_log_kwargs(
                            f"Node {node_id} not found in project {project.uuid}",
                            error=exc,
                            error_context={
                                "node_id": node_id,
                                "project_uuid": project.uuid,
                                "ancestor_of_project_id": project_id,
                            },
                            tip=(
                                "This node is registered as an ancestor of the project "
                                "but is missing from its project's nodes. This likely "
                                "indicates a data inconsistency, e.g. the node was removed "
                                "from the project while still being referenced as a "
                                "parent/root node."
                            ),
                        )
                    )
                    return project.name, _UNKNOWN_NODE
                return project.name, node.label

            parent_project_name, parent_node_name = await _get_project_node_names(
                project_ancestors.parent_project_uuid, project_ancestors.parent_node_id
            )
            root_parent_project_name, root_parent_node_name = await _get_project_node_names(
                project_ancestors.root_project_uuid, project_ancestors.root_node_id
            )
            return ProjectMetadataDict(
                parent_node_id=project_ancestors.parent_node_id,
                parent_node_name=parent_node_name,
                parent_project_id=project_ancestors.parent_project_uuid,
                parent_project_name=parent_project_name,
                root_parent_node_id=project_ancestors.root_node_id,
                root_parent_node_name=root_parent_node_name,
                root_parent_project_id=project_ancestors.root_project_uuid,
                root_parent_project_name=root_parent_project_name,
            )

    except DBProjectNotFoundError:
        _logger.exception("Could not find project: %s", f"{project_id=}")
    except ProjectNotFoundError as exc:
        _logger.exception("Could not find parent project: %s", exc.error_context().get("project_id"))

    return {}


def _raise_insufficient_credits_error(computation: ComputationCreate) -> None:
    assert computation.wallet_info  # nosec
    raise WalletNotEnoughCreditsError(
        wallet_name=computation.wallet_info.wallet_name,
        wallet_credit_amount=computation.wallet_info.wallet_credit_amount,
        user_id=computation.user_id,
        product_name=computation.product_name,
        project_id=computation.project_id,
    )


async def _try_start_pipeline(
    app: FastAPI,
    *,
    computation: ComputationCreate,
    minimal_dag: nx.DiGraph,
    project: ProjectAtDB,
    project_nodes: NodesDict,
    users_repo: UsersRepository,
) -> Annotated[
    bool,
    doc("True if the pipeline was submitted to run; False if there was nothing to run"),
]:
    if not minimal_dag.nodes():
        # there is nothing else to be run here (up-to-date or no computational services)
        return False

    # Billing info
    wallet_id = None
    wallet_name = None
    if computation.wallet_info:
        wallet_id = computation.wallet_info.wallet_id
        wallet_name = computation.wallet_info.wallet_name

    if computation.collection_run_id is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Project {computation.project_id} has no collection run ID",
        )

    db_engine = get_engine(app)
    async with pass_or_acquire_connection(db_engine) as conn:
        projects_metadata = await _get_project_metadata(
            db_engine,
            connection=conn,
            project_id=computation.project_id,
        )
        user_email = await users_repo.get_user_email(computation.user_id, connection=conn)

    run_metadata = RunMetadataDict(
        node_id_names_map={NodeID(node_idstr): node_data.label for node_idstr, node_data in project_nodes.items()},
        product_name=computation.product_name,
        project_name=project.name,
        simcore_user_agent=computation.simcore_user_agent,
        user_email=user_email,
        wallet_id=wallet_id,
        wallet_name=wallet_name,
        project_metadata=projects_metadata,
    )
    if computation.job_name:
        run_metadata["job_name"] = computation.job_name
    if computation.group_name:
        run_metadata["group_name"] = computation.group_name
    if computation.encryption:
        # PoC: the base64 root_key is persisted in plaintext in the run metadata so the scheduler can
        # re-read it at async submission time and derive per-task contexts. The vault phase replaces
        # this plaintext-at-rest storage with a key reference.
        run_metadata["encryption"] = cast(
            JobEncryptionRunMetadataDict,
            model_dump_with_secrets(computation.encryption, show_secrets=True),
        )
    await run_new_pipeline(
        app,
        user_id=computation.user_id,
        project_id=computation.project_id,
        run_metadata=run_metadata or {},
        use_on_demand_clusters=computation.use_on_demand_clusters,
        collection_run_id=computation.collection_run_id,
    )
    return True


def _raise_if_pipeline_has_computational_cycles(complete_dag: nx.DiGraph, computation: ComputationCreate) -> None:
    if not computation.start_pipeline:
        return
    if computational_cycles := find_computational_node_cycles(complete_dag):
        cycle_descriptions = [[complete_dag.nodes[n].get("name", n) for n in cycle] for cycle in computational_cycles]
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Project {computation.project_id} contains cycles with "
            "computational services which are currently not supported: "
            f"{cycle_descriptions}. Please remove them.",
        )


async def _get_latest_run_state(
    comp_runs_repo: CompRunsRepository, project_id: ProjectID
) -> tuple[CompRunsAtDB | None, RunningState]:
    last_run: CompRunsAtDB | None = None
    pipeline_state = RunningState.NOT_STARTED
    with contextlib.suppress(ComputationalRunNotFoundError):
        last_run = await comp_runs_repo.get_latest_run_by_project(project_id=project_id)
        pipeline_state = last_run.result
    return last_run, pipeline_state


async def _start_pipeline_if_requested(
    app: FastAPI,
    response: Response,
    *,
    computation: ComputationCreate,
    insufficient_credits: bool,
    minimal_computational_dag: nx.DiGraph,
    project: ProjectAtDB,
    project_nodes: NodesDict,
    users_repo: UsersRepository,
) -> Annotated[
    bool,
    doc("True if the pipeline was actually started; False if start was not requested or nothing to run"),
]:
    if not computation.start_pipeline:
        return False

    if insufficient_credits:
        _raise_insufficient_credits_error(computation)

    pipeline_started = await _try_start_pipeline(
        app,
        computation=computation,
        minimal_dag=minimal_computational_dag,
        project=project,
        project_nodes=project_nodes,
        users_repo=users_repo,
    )
    if not pipeline_started:
        response.status_code = status.HTTP_200_OK
    return pipeline_started


async def _create_computation_get(
    computation: ComputationCreate,
    request: Request,
    *,
    complete_dag: nx.DiGraph,
    minimal_computational_dag: nx.DiGraph,
    comp_tasks: list[CompTaskAtDB],
    last_run: CompRunsAtDB | None,
    pipeline_state: RunningState,
    pipeline_started: bool,
) -> ComputationGet:
    return ComputationGet(
        id=computation.project_id,
        state=pipeline_state,
        pipeline_details=await compute_pipeline_details(complete_dag, minimal_computational_dag, comp_tasks),
        url=TypeAdapter(AnyHttpUrl).validate_python(
            f"{request.url}/{computation.project_id}?user_id={computation.user_id}",
        ),
        stop_url=(
            TypeAdapter(AnyHttpUrl).validate_python(
                f"{request.url}/{computation.project_id}:stop?user_id={computation.user_id}",
            )
            if computation.start_pipeline and pipeline_started
            else None
        ),
        iteration=last_run.iteration if last_run else None,
        result=None,
        started=last_run.started if last_run and pipeline_started else None,
        stopped=last_run.ended if last_run and pipeline_started else None,
        submitted=last_run.created if last_run else None,
    )


@router.post(
    "",
    description="Create and optionally start a new computation",
    response_model=ComputationGet,
    status_code=status.HTTP_201_CREATED,
    responses={
        status.HTTP_200_OK: {
            "description": "Pipeline is up-to-date, nothing was started",
        },
        status.HTTP_404_NOT_FOUND: {
            "description": "Project/cluster/pricing details not found",
        },
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "Service not available or configuration error",
        },
        status.HTTP_402_PAYMENT_REQUIRED: {"description": "Payment required"},
        status.HTTP_409_CONFLICT: {"description": "Project already started or contains deprecated services"},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "description": "Invalid computation request (e.g. missing collection_run_id)",
        },
    },
    # NOTE: This endpoint is historically used for CREATE, UPDATE or START a computation!
)
@run_sequentially_in_context(
    target_args=["computation.project_id"]
    # NOTE: in case of a burst of calls to that endpoint, we might end up in a weird state.
)
async def create_or_update_or_start_computation(
    computation: ComputationCreate,
    request: Request,
    response: Response,
    app: Annotated[FastAPI, Depends(get_app)],
    db_engine: Annotated[AsyncEngine, Depends(get_db_engine)],
    catalog_client: Annotated[CatalogClient, Depends(get_catalog_client)],
    rut_client: Annotated[ResourceUsageTrackerClient, Depends(get_rut_client)],
) -> ComputationGet:
    _logger.debug(
        "User %s is creating a new computation from project %s",
        f"{computation.user_id=}",
        f"{computation.project_id=}",
    )

    projects_nodes_repo = ProjectsNodesRepository(db_engine)
    projects_repo = ProjectsRepository(db_engine)
    comp_pipelines_repo = CompPipelinesRepository(db_engine)
    comp_tasks_repo = CompTasksRepository(db_engine)
    comp_runs_repo = CompRunsRepository(db_engine)
    users_repo = UsersRepository(db_engine)

    try:
        async with pass_or_acquire_connection(db_engine) as conn:
            project = await projects_repo.get(connection=conn, project_id=computation.project_id)
            project_nodes_with_pricing = await projects_nodes_repo.list_all_with_resources_and_pricing_unit_ids(
                connection=conn, project_id=computation.project_id
            )
        project_nodes = project_nodes_with_pricing.nodes

        await _check_pipeline_not_running_or_raise_409(comp_runs_repo, computation)

        complete_dag = create_complete_dag(project_nodes)

        # reject cycles involving computational nodes early (before catalog checks)
        _raise_if_pipeline_has_computational_cycles(complete_dag, computation)

        minimal_computational_dag: nx.DiGraph = await create_minimal_computational_graph_based_on_selection(
            complete_dag=complete_dag,
            selected_nodes=computation.subgraph or [],
            force_restart=computation.force_restart or False,
        )

        if computation.start_pipeline:
            await _check_pipeline_startable(minimal_computational_dag, computation, catalog_client)

        assert computation.product_name  # nosec
        min_computation_nodes: list[NodeID] = [NodeID(n) for n in minimal_computational_dag.nodes()]
        published_nodes: list[NodeID] = min_computation_nodes if computation.start_pipeline else []

        # the catalog and the resource-usage tracker are asked here, before anything is written, so a
        # start rejected for a missing pricing link (404) leaves no pipeline behind. A start without
        # credits still writes the pipeline and its ABORTED tasks, and answers 402 after the writes
        # in `_start_pipeline_if_requested`
        prepared_tasks, insufficient_credits = await generate_tasks_list_from_project(
            project=project,
            project_nodes_with_pricing=project_nodes_with_pricing,
            catalog_client=catalog_client,
            published_nodes=published_nodes,
            user_id=computation.user_id,
            product_name=computation.product_name,
            rut_client=rut_client,
            wallet_info=computation.wallet_info,
        )

        await comp_pipelines_repo.upsert_pipeline(
            project_id=project.uuid,
            dag_graph=minimal_computational_dag,
            publish=computation.start_pipeline or False,
        )
        comp_tasks = await comp_tasks_repo.upsert_tasks(
            project=project,
            project_node_ids=set(project_nodes),
            prepared_tasks=prepared_tasks,
            published_nodes=published_nodes,
        )

        pipeline_started = await _start_pipeline_if_requested(
            app,
            response,
            computation=computation,
            insufficient_credits=insufficient_credits,
            minimal_computational_dag=minimal_computational_dag,
            project=project,
            project_nodes=project_nodes,
            users_repo=users_repo,
        )

        last_run, pipeline_state = await _get_latest_run_state(comp_runs_repo, computation.project_id)

        return await _create_computation_get(
            computation,
            request,
            complete_dag=complete_dag,
            minimal_computational_dag=minimal_computational_dag,
            comp_tasks=comp_tasks,
            last_run=last_run,
            pipeline_state=pipeline_state,
            pipeline_started=pipeline_started,
        )

    except PricingPlanUnitNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"{e}") from e

    except ConfigurationError as e:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=f"{e}") from e

    except WalletNotEnoughCreditsError as e:
        raise HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED, detail=f"{e}") from e


@router.get(
    "/{project_id}",
    description="Returns a computation pipeline state",
    response_model=ComputationGet,
    status_code=status.HTTP_200_OK,
)
async def get_computation(
    request: Request,
    user_id: UserID,
    project_id: ProjectID,
    db_engine: Annotated[AsyncEngine, Depends(get_db_engine)],
) -> ComputationGet:
    _logger.debug(
        "User %s getting computation status for project %s",
        f"{user_id=}",
        f"{project_id=}",
    )

    projects_repo = ProjectsRepository(db_engine)
    comp_runs_repo = CompRunsRepository(db_engine)

    async with pass_or_acquire_connection(db_engine) as conn:
        if not await projects_repo.exists(connection=conn, project_id=project_id):
            raise ProjectNotFoundError(project_id=project_id)

        try:
            pipeline_dag, all_tasks, _filtered_tasks = await validate_pipeline(
                db_engine,
                connection=conn,
                project_id=project_id,
            )
        except PipelineTaskMissingError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The tasks referenced by the pipeline are missing",
            ) from exc

        # get run details if any
        last_run: CompRunsAtDB | None = None
        pipeline_state = RunningState.NOT_STARTED
        with contextlib.suppress(ComputationalRunNotFoundError):
            last_run = await comp_runs_repo.get_latest_run_by_project(connection=conn, project_id=project_id)
            pipeline_state = last_run.result

    # create the complete DAG graph
    complete_dag = create_complete_dag_from_tasks(all_tasks)
    pipeline_details = await compute_pipeline_details(complete_dag, pipeline_dag, all_tasks)

    _logger.debug(
        "Computational task status by %s for %s has %s",
        f"{user_id=}",
        f"{project_id=}",
        f"{pipeline_state=}",
    )

    self_url = request.url.remove_query_params("user_id")
    return ComputationGet(
        id=project_id,
        state=pipeline_state,
        pipeline_details=pipeline_details,
        url=TypeAdapter(AnyHttpUrl).validate_python(f"{request.url}"),
        stop_url=(
            TypeAdapter(AnyHttpUrl).validate_python(f"{self_url}:stop?user_id={user_id}")
            if pipeline_state.is_running()
            else None
        ),
        iteration=last_run.iteration if last_run else None,
        result=None,
        started=last_run.started if last_run else None,
        stopped=last_run.ended if last_run else None,
        submitted=last_run.created if last_run else None,
    )


@router.post(
    "/{project_id}:stop",
    description="Stops a computation pipeline",
    response_model=ComputationGet,
    status_code=status.HTTP_202_ACCEPTED,
)
async def stop_computation(
    request: Request,
    computation_stop: ComputationStop,
    project_id: ProjectID,
    app: Annotated[FastAPI, Depends(get_app)],
    db_engine: Annotated[AsyncEngine, Depends(get_db_engine)],
) -> ComputationGet:
    _logger.debug(
        "User %s stopping computation for project %s",
        computation_stop.user_id,
        project_id,
    )

    comp_pipelines_repo = CompPipelinesRepository(db_engine)
    comp_tasks_repo = CompTasksRepository(db_engine)
    comp_runs_repo = CompRunsRepository(db_engine)

    async with pass_or_acquire_connection(db_engine) as conn:
        pipeline_at_db = await comp_pipelines_repo.get_pipeline(connection=conn, project_id=project_id)
        tasks = await comp_tasks_repo.list_tasks(connection=conn, project_id=project_id)
        last_run: CompRunsAtDB | None = None
        with contextlib.suppress(ComputationalRunNotFoundError):
            last_run = await comp_runs_repo.get_latest_run_by_project(connection=conn, project_id=project_id)

    pipeline_dag = pipeline_at_db.get_graph()
    # create the complete DAG graph
    complete_dag = create_complete_dag_from_tasks(tasks)

    pipeline_state = last_run.result if last_run else RunningState.NOT_STARTED
    # stop the pipeline if it is running (external I/O, outside the DB connection)
    if last_run and utils.is_pipeline_running(last_run.result):
        await stop_pipeline(app, user_id=computation_stop.user_id, project_id=project_id)

    return ComputationGet(
        id=project_id,
        state=pipeline_state,
        pipeline_details=await compute_pipeline_details(complete_dag, pipeline_dag, tasks),
        url=TypeAdapter(AnyHttpUrl).validate_python(f"{request.url}"),
        stop_url=None,
        iteration=last_run.iteration if last_run else None,
        result=None,
        started=last_run.started if last_run else None,
        stopped=last_run.ended if last_run else None,
        submitted=last_run.created if last_run else None,
    )


@router.delete(
    "/{project_id}",
    description="Deletes a computation pipeline",
    response_model=None,
    status_code=status.HTTP_204_NO_CONTENT,
    responses={status.HTTP_409_CONFLICT: {"description": "Pipeline could not be stopped in time"}},
)
async def delete_computation(
    computation_stop: ComputationDelete,
    project_id: ProjectID,
    app: Annotated[FastAPI, Depends(get_app)],
    db_engine: Annotated[AsyncEngine, Depends(get_db_engine)],
) -> None:
    """Deletes a computation pipeline if it is not running, otherwise stops it first
        and waits for it to stop before deleting it.
        Calling this endpoint multiple times is idempotent, it will not raise an error
        if the pipeline is already stopped or deleted.
    Raises:
        HTTPException: if the pipeline could not be stopped in time"""

    comp_pipelines_repo = CompPipelinesRepository(db_engine)
    comp_tasks_repo = CompTasksRepository(db_engine)
    comp_runs_repo = CompRunsRepository(db_engine)

    # check if current state allow to stop the computation
    pipeline_state = RunningState.UNKNOWN
    with contextlib.suppress(ComputationalRunNotFoundError):
        last_run = await comp_runs_repo.get_latest_run_by_project(project_id=project_id)
        pipeline_state = last_run.result
    if utils.is_pipeline_running(pipeline_state):
        if not computation_stop.force:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Project {project_id} is currently running and cannot be deleted, "
                f"current state is {pipeline_state}",
            )
        # abort the pipeline first
        await stop_pipeline(app, user_id=computation_stop.user_id, project_id=project_id)

        def return_last_value(retry_state: Any) -> Any:
            """return the result of the last call attempt"""
            return retry_state.outcome.result()

        @retry(
            stop=stop_after_delay(computation_stop.wait_for),
            wait=wait_random(0, 2),
            retry_error_callback=return_last_value,
            retry=retry_if_result(lambda result: result is False),
            reraise=False,
            before_sleep=before_sleep_log(_logger, logging.INFO),
        )
        async def check_pipeline_stopped() -> bool:
            last_run = await comp_runs_repo.get_latest_run_by_project(project_id=project_id)
            pipeline_state = last_run.result
            return utils.is_pipeline_stopped(pipeline_state)

        # wait for the pipeline to be stopped
        if not await check_pipeline_stopped():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Pipeline {project_id} could not be stopped properly "
                f"after {computation_stop.wait_for.total_seconds()}s. ",
            )

    # delete the pipeline now
    async with transaction_context(db_engine) as conn:
        await comp_tasks_repo.delete_tasks_from_project(connection=conn, project_id=project_id)
        await comp_pipelines_repo.delete_pipeline(connection=conn, project_id=project_id)
