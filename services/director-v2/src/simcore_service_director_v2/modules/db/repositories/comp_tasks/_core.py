import logging
from datetime import datetime
from typing import Any, Final, cast

import sqlalchemy as sa
from models_library.basic_types import IDStr
from models_library.errors import ErrorDict
from models_library.projects import NodesDict, ProjectAtDB, ProjectID
from models_library.projects_nodes_io import NodeID
from models_library.projects_state import RunningState
from models_library.rest_ordering import OrderBy, OrderDirection
from models_library.users import UserID
from models_library.wallets import WalletInfo
from pydantic import TypeAdapter
from servicelib.logging_utils import log_context
from simcore_postgres_database.utils_repos import pass_or_acquire_connection, transaction_context
from sqlalchemy import CursorResult, literal_column
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from .....core.errors import (
    ComputationalTaskJobIdAlreadySetError,
    ComputationalTaskNotFoundError,
)
from .....models.comp_runs import RunID
from .....models.comp_tasks import CompTaskAtDB, ComputationTaskForRpcDBGet
from .....modules.resource_usage_tracker_client import ResourceUsageTrackerClient
from .....utils.computations import to_node_class
from .....utils.db import RUNNING_STATE_TO_DB
from ....catalog import CatalogClient
from ...tables import NodeClass, comp_run_snapshot_tasks, comp_tasks, projects
from .._base import BaseRepository
from ..projects_nodes import ProjectsNodesRepository
from . import _utils

_logger = logging.getLogger(__name__)

# how often the node state is read again under the project lock before the tasks are taken as they
# are, see `upsert_tasks_from_project`
_MAX_NODE_STATE_ATTEMPTS: Final[int] = 3


class CompTasksRepository(BaseRepository):
    async def get_task(
        self,
        *,
        connection: AsyncConnection | None = None,
        project_id: ProjectID,
        node_id: NodeID,
    ) -> CompTaskAtDB:
        async with pass_or_acquire_connection(self.db_engine, connection) as conn:
            result = await conn.execute(
                sa.select(comp_tasks).where(
                    (comp_tasks.c.project_id == f"{project_id}") & (comp_tasks.c.node_id == f"{node_id}")
                )
            )
            row = result.one_or_none()
            if not row:
                raise ComputationalTaskNotFoundError(node_id=node_id)
            return CompTaskAtDB.model_validate(row)

    async def list_tasks(
        self,
        *,
        connection: AsyncConnection | None = None,
        project_id: ProjectID,
    ) -> list[CompTaskAtDB]:
        async with pass_or_acquire_connection(self.db_engine, connection) as conn:
            result = await conn.execute(sa.select(comp_tasks).where(comp_tasks.c.project_id == f"{project_id}"))
            return TypeAdapter(list[CompTaskAtDB]).validate_python(result.all())

    async def list_computational_tasks(
        self,
        *,
        connection: AsyncConnection | None = None,
        project_id: ProjectID,
    ) -> list[CompTaskAtDB]:
        async with pass_or_acquire_connection(self.db_engine, connection) as conn:
            result = await conn.execute(
                sa.select(comp_tasks).where(
                    (comp_tasks.c.project_id == f"{project_id}") & (comp_tasks.c.node_class == NodeClass.COMPUTATIONAL)
                )
            )
            return TypeAdapter(list[CompTaskAtDB]).validate_python(result.all())

    async def list_computational_tasks_rpc_domain(
        self,
        *,
        connection: AsyncConnection | None = None,
        project_ids: list[ProjectID],
        # pagination
        offset: int = 0,
        limit: int = 20,
        # ordering
        order_by: OrderBy | None = None,
    ) -> tuple[int, list[ComputationTaskForRpcDBGet]]:
        if order_by is None:
            order_by = OrderBy(field=IDStr("task_id"))  # default ordering

        base_select_query = (
            sa.select(
                comp_tasks.c.project_id.label("project_uuid"),
                comp_tasks.c.node_id,
                comp_tasks.c.state,
                comp_tasks.c.progress,
                comp_tasks.c.image,
                comp_tasks.c.start.label("started_at"),
                comp_tasks.c.end.label("ended_at"),
            )
            .select_from(comp_tasks)
            .where(
                (comp_tasks.c.project_id.in_([f"{project_id}" for project_id in project_ids]))
                & (comp_tasks.c.node_class == NodeClass.COMPUTATIONAL)
            )
        )

        # Select total count from base_query
        count_query = sa.select(sa.func.count()).select_from(base_select_query.subquery())

        # Ordering and pagination
        if order_by.direction == OrderDirection.ASC:
            list_query = base_select_query.order_by(sa.asc(getattr(comp_tasks.c, order_by.field)), comp_tasks.c.task_id)
        else:
            list_query = base_select_query.order_by(
                sa.desc(getattr(comp_tasks.c, order_by.field)), comp_tasks.c.task_id
            )
        list_query = list_query.offset(offset).limit(limit)

        async with pass_or_acquire_connection(self.db_engine, connection) as conn:
            total_count = await conn.scalar(count_query)
            result = await conn.execute(list_query)

            items = TypeAdapter(list[ComputationTaskForRpcDBGet]).validate_python(result.all())
            return cast(int, total_count), items

    async def task_exists(
        self, project_id: ProjectID, node_id: NodeID, *, connection: AsyncConnection | None = None
    ) -> bool:
        async with pass_or_acquire_connection(self.db_engine, connection) as conn:
            nid: str | None = await conn.scalar(
                sa.select(comp_tasks.c.node_id).where(
                    (comp_tasks.c.project_id == f"{project_id}") & (comp_tasks.c.node_id == f"{node_id}")
                )
            )
            return nid is not None

    async def upsert_tasks_from_project(
        self,
        *,
        project: ProjectAtDB,
        project_nodes: NodesDict,
        catalog_client: CatalogClient,
        published_nodes: list[NodeID],
        user_id: UserID,
        product_name: str,
        rut_client: ResourceUsageTrackerClient,
        wallet_info: WalletInfo | None,
    ) -> tuple[list[CompTaskAtDB], bool]:
        """Returns (comp_tasks, insufficient_credits).

        If insufficient_credits is True, affected published nodes were set to ABORTED.

        The node state is read and the backends asked outside the transaction, so that neither the
        `projects` row nor a pooled connection is held for the seconds those calls take
        (https://github.com/ITISFoundation/osparc-simcore/issues/9819). The web-server can write
        that state while the calls run, so the transaction reads it again under the project lock
        and repeats the whole generation when it moved, at most `_MAX_NODE_STATE_ATTEMPTS` times.
        """
        nodes_repo = ProjectsNodesRepository(self.db_engine)
        inserted_comp_tasks_db: list[CompTaskAtDB] = []
        attempts_left = _MAX_NODE_STATE_ATTEMPTS
        while True:
            attempts_left -= 1
            (
                node_required_resources,
                node_pricing_unit_ids,
            ) = await nodes_repo.list_required_resources_and_pricing_unit_ids(project_id=project.uuid)

            list_of_comp_tasks_in_project, insufficient_credits = await _utils.generate_tasks_list_from_project(
                project=project,
                project_nodes=project_nodes,
                catalog_client=catalog_client,
                published_nodes=published_nodes,
                user_id=user_id,
                product_name=product_name,
                rut_client=rut_client,
                wallet_info=wallet_info,
                node_required_resources=node_required_resources,
                node_pricing_unit_ids=node_pricing_unit_ids,
            )

            # NOTE: really do an upsert here because of issue https://github.com/ITISFoundation/osparc-simcore/issues/2125
            async with transaction_context(self.db_engine) as conn:
                # FOR NO KEY UPDATE on the `projects` row, the lock the web-server also takes
                # (`lock_project_for_write`) before it writes `projects_nodes`: both writers take it
                # first, so they cannot deadlock by taking it in opposite orders, see
                # https://github.com/ITISFoundation/private-issues/issues/669
                await conn.execute(
                    sa.select(projects.c.uuid)
                    .where(projects.c.uuid == f"{project.uuid}")
                    .with_for_update(key_share=True)
                )

                # the web-server can size or link a node while the backends are being asked, and a
                # pricing link sits on a table the `projects` lock does not cover, so the state is
                # read again here, under the lock
                if attempts_left > 0 and (
                    await nodes_repo.list_required_resources_and_pricing_unit_ids(
                        connection=conn, project_id=project.uuid
                    )
                    != (node_required_resources, node_pricing_unit_ids)
                ):
                    _logger.warning(
                        "node resources or pricing links of project %s changed while generating its tasks,"
                        " generating them again (%d attempts left)",
                        project.uuid,
                        attempts_left,
                    )
                    continue

                # get current tasks
                result = await conn.execute(
                    sa.select(comp_tasks.c.node_id).where(comp_tasks.c.project_id == str(project.uuid))
                )
                # remove the tasks that were removed from project workbench
                if all_nodes := result.all():
                    node_ids_to_delete = [t.node_id for t in all_nodes if t.node_id not in project_nodes]
                    for node_id in node_ids_to_delete:
                        await conn.execute(
                            sa.delete(comp_tasks).where(
                                (comp_tasks.c.project_id == str(project.uuid)) & (comp_tasks.c.node_id == node_id)
                            )
                        )

                # insert or update the remaining tasks
                # NOTE: comp_tasks DB only trigger a notification to the webserver if an UPDATE on comp_tasks.outputs or comp_tasks.state is done
                # NOTE: an exception to this is when a frontend service changes its output since there is no node_ports, the UPDATE must be done here.

                inserted_comp_tasks_db = []
                for comp_task_db in list_of_comp_tasks_in_project:
                    insert_stmt = insert(comp_tasks).values(**comp_task_db.to_db_model(exclude={"created", "modified"}))

                    exclusion_rule = {"state", "progress"} if comp_task_db.node_id not in published_nodes else set()
                    update_values = (
                        {"progress": None, "job_id": None, "start": None, "end": None, "errors": None}
                        if comp_task_db.node_id in published_nodes
                        else {}
                    )

                    if to_node_class(comp_task_db.image.name) != NodeClass.FRONTEND:
                        exclusion_rule.add("outputs")
                    else:
                        update_values = {}
                    result = await conn.execute(
                        insert_stmt.on_conflict_do_update(
                            index_elements=[comp_tasks.c.project_id, comp_tasks.c.node_id],
                            set_=comp_task_db.to_db_model(exclude=exclusion_rule) | update_values,
                        ).returning(literal_column("*"))
                    )
                    row = result.one()
                    inserted_comp_tasks_db.append(CompTaskAtDB.model_validate(row))
                    _logger.debug(
                        "inserted the following tasks in comp_tasks: %s",
                        f"{inserted_comp_tasks_db=}",
                    )
            return inserted_comp_tasks_db, insufficient_credits

    async def _update_task(
        self,
        project_id: ProjectID,
        task: NodeID,
        run_id: RunID,
        *,
        connection: AsyncConnection | None = None,
        **task_kwargs,
    ) -> CompTaskAtDB:
        with log_context(
            _logger,
            logging.DEBUG,
            msg=f"update task {project_id=}:{task=} with '{task_kwargs}'",
        ):
            async with transaction_context(self.db_engine, connection) as conn:
                result: CursorResult = await conn.execute(
                    sa.update(comp_tasks)
                    .where((comp_tasks.c.project_id == f"{project_id}") & (comp_tasks.c.node_id == f"{task}"))
                    .values(**task_kwargs)
                    .returning(literal_column("*"))
                )
                # Sync with comp_run_snapshot_tasks table
                await conn.execute(
                    sa.update(comp_run_snapshot_tasks)
                    .where(
                        (comp_run_snapshot_tasks.c.run_id == run_id)
                        & (comp_run_snapshot_tasks.c.project_id == f"{project_id}")
                        & (comp_run_snapshot_tasks.c.node_id == f"{task}")
                    )
                    .values(**task_kwargs)
                )

                row = result.one()
                return CompTaskAtDB.model_validate(row)

    async def set_task_job_id(
        self,
        project_id: ProjectID,
        task: NodeID,
        run_id: RunID,
        job_id: str,
        *,
        connection: AsyncConnection | None = None,
    ) -> None:
        """sets the task's job_id and atomically moves it to PENDING.

        Raises:
            ComputationalTaskNotFoundError: if the task does not exist
            ComputationalTaskJobIdAlreadySetError: if the task already has a job_id
        """
        task_kwargs = {"job_id": job_id, "state": RUNNING_STATE_TO_DB[RunningState.PENDING]}
        async with transaction_context(self.db_engine, connection) as conn:
            result: CursorResult = await conn.execute(
                sa.update(comp_tasks)
                .where(
                    (comp_tasks.c.project_id == f"{project_id}")
                    & (comp_tasks.c.node_id == f"{task}")
                    & (comp_tasks.c.job_id.is_(None))
                )
                .values(**task_kwargs)
                .returning(literal_column("*"))
            )
            if result.one_or_none() is None:
                task_exists = await conn.scalar(
                    sa.select(comp_tasks.c.node_id).where(
                        (comp_tasks.c.project_id == f"{project_id}") & (comp_tasks.c.node_id == f"{task}")
                    )
                )
                if task_exists is None:
                    raise ComputationalTaskNotFoundError(node_id=task)
                raise ComputationalTaskJobIdAlreadySetError(project_id=project_id, node_id=task)
            # Sync with comp_run_snapshot_tasks table
            await conn.execute(
                sa.update(comp_run_snapshot_tasks)
                .where(
                    (comp_run_snapshot_tasks.c.run_id == run_id)
                    & (comp_run_snapshot_tasks.c.project_id == f"{project_id}")
                    & (comp_run_snapshot_tasks.c.node_id == f"{task}")
                )
                .values(**task_kwargs)
            )

    async def reset_task_for_resubmission(
        self,
        project_id: ProjectID,
        task: NodeID,
        run_id: RunID,
        errors: list[ErrorDict] | None = None,
        *,
        connection: AsyncConnection | None = None,
    ) -> None:
        """clears the backend job reference so the scheduler picks the task up again"""
        await self._update_task(
            project_id,
            task,
            run_id,
            connection=connection,
            state=RUNNING_STATE_TO_DB[RunningState.WAITING_FOR_CLUSTER],
            job_id=None,
            progress=None,
            start=None,
            end=None,
            errors=errors,
        )

    async def update_project_tasks_state(  # pylint: disable=too-many-arguments
        self,
        project_id: ProjectID,
        run_id: RunID,
        tasks: list[NodeID],
        state: RunningState,
        errors: list[ErrorDict] | None = None,
        *,
        connection: AsyncConnection | None = None,
        clear_errors: bool = True,
        optional_progress: float | None = None,
        optional_started: datetime | None = None,
        optional_stopped: datetime | None = None,
    ) -> None:
        """update the task state values in the database
        passing None for the optional arguments will not update the respective values in the database
        Keyword Arguments:
            errors -- _description_ (default: {None})
            clear_errors -- if False and errors is None, the errors column is left untouched
                instead of being cleared (default: {True})
            optional_progress -- _description_ (default: {None})
            optional_started -- _description_ (default: {None})
            optional_stopped -- _description_ (default: {None})
        """
        if not tasks:
            return
        update_values: dict[str, Any] = {"state": RUNNING_STATE_TO_DB[state]}
        if clear_errors or errors is not None:
            update_values["errors"] = errors
        if optional_progress is not None:
            update_values["progress"] = optional_progress
        if optional_started is not None:
            update_values["start"] = optional_started
        if optional_stopped is not None:
            update_values["end"] = optional_stopped

        # NOTE: all the tasks share the same update_values, so this is done as a single
        # bulk update per table instead of one transaction per task (see ADR on comp_tasks batching)
        node_ids = [f"{task_id}" for task_id in tasks]
        with log_context(
            _logger,
            logging.DEBUG,
            msg=f"update tasks state {project_id=}:{node_ids=} with '{update_values}'",
        ):
            async with transaction_context(self.db_engine, connection) as conn:
                await conn.execute(
                    sa.update(comp_tasks)
                    .where((comp_tasks.c.project_id == f"{project_id}") & (comp_tasks.c.node_id.in_(node_ids)))
                    .values(**update_values)
                )
                # Sync with comp_run_snapshot_tasks table
                await conn.execute(
                    sa.update(comp_run_snapshot_tasks)
                    .where(
                        (comp_run_snapshot_tasks.c.run_id == run_id)
                        & (comp_run_snapshot_tasks.c.project_id == f"{project_id}")
                        & (comp_run_snapshot_tasks.c.node_id.in_(node_ids))
                    )
                    .values(**update_values)
                )

    async def update_project_task_progress(
        self,
        project_id: ProjectID,
        node_id: NodeID,
        run_id: RunID,
        progress: float,
        *,
        connection: AsyncConnection | None = None,
    ) -> None:
        await self._update_task(project_id, node_id, run_id, connection=connection, progress=progress)

    async def update_project_task_last_heartbeat(
        self,
        project_id: ProjectID,
        node_id: NodeID,
        run_id: RunID,
        heartbeat_time: datetime,
        *,
        connection: AsyncConnection | None = None,
    ) -> None:
        await self._update_task(project_id, node_id, run_id, connection=connection, last_heartbeat=heartbeat_time)

    async def delete_tasks_from_project(
        self,
        *,
        connection: AsyncConnection | None = None,
        project_id: ProjectID,
    ) -> None:
        async with transaction_context(self.db_engine, connection) as conn:
            await conn.execute(sa.delete(comp_tasks).where(comp_tasks.c.project_id == f"{project_id}"))

    async def get_outputs_from_tasks(
        self,
        *,
        connection: AsyncConnection | None = None,
        project_id: ProjectID,
        node_ids: set[NodeID],
    ) -> dict[NodeID, dict[IDStr, Any]]:
        selection = list(map(str, node_ids))
        query = sa.select(comp_tasks.c.node_id, comp_tasks.c.outputs).where(
            (comp_tasks.c.project_id == f"{project_id}") & (comp_tasks.c.node_id.in_(selection))
        )
        async with pass_or_acquire_connection(self.db_engine, connection) as conn:
            result = await conn.execute(query)
            rows = result.all()
            if rows:
                assert set(selection) == {f"{_.node_id}" for _ in rows}  # nosec
                return {NodeID(_.node_id): _.outputs or {} for _ in rows}
            return {}
