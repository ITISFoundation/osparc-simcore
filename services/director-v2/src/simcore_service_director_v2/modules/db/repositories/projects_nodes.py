from typing import Any, Final

import sqlalchemy as sa
from models_library.projects import NodesDict, ProjectID
from models_library.projects_nodes import Node
from models_library.projects_nodes_io import NodeID
from models_library.resource_tracker import PricingPlanAndUnitIdsTuple
from simcore_postgres_database.utils_repos import pass_or_acquire_connection
from sqlalchemy.ext.asyncio import AsyncConnection

from ....core.errors import ProjectNodeNotFoundError
from ...db.repositories import BaseRepository
from ..tables import projects_node_to_pricing_unit, projects_nodes

_NODE_COLUMNS: Final = (
    projects_nodes.c.key,
    projects_nodes.c.version,
    projects_nodes.c.label,
    projects_nodes.c.progress,
    projects_nodes.c.input_access,
    projects_nodes.c.input_nodes,
    projects_nodes.c.inputs,
    projects_nodes.c.inputs_required,
    projects_nodes.c.inputs_units,
    projects_nodes.c.outputs,
    projects_nodes.c.run_hash,
    projects_nodes.c.state,
    projects_nodes.c.boot_options,
)


class ProjectsNodesRepository(BaseRepository):
    async def exists(
        self,
        *,
        connection: AsyncConnection | None = None,
        project_id: ProjectID,
        node_id: NodeID,
    ) -> bool:
        async with pass_or_acquire_connection(self.db_engine, connection) as conn:
            stmt = sa.select(
                sa.exists().where(
                    projects_nodes.c.project_uuid == f"{project_id}",
                    projects_nodes.c.node_id == f"{node_id}",
                )
            )
            result = await conn.execute(stmt)
            return result.scalar_one()

    async def get(
        self,
        *,
        connection: AsyncConnection | None = None,
        project_id: ProjectID,
        node_id: NodeID,
    ) -> Node:
        async with pass_or_acquire_connection(self.db_engine, connection) as conn:
            stmt = sa.select(*_NODE_COLUMNS).where(
                projects_nodes.c.project_uuid == f"{project_id}",
                projects_nodes.c.node_id == f"{node_id}",
            )
            result = await conn.execute(stmt)
            row = result.mappings().one_or_none()
            if row is None:
                raise ProjectNodeNotFoundError(project_id=project_id, node_id=node_id)
            return Node.model_validate({k: v for k, v in row.items() if v is not None})

    async def get_all(
        self,
        *,
        connection: AsyncConnection | None = None,
        project_id: ProjectID,
    ) -> NodesDict:
        async with pass_or_acquire_connection(self.db_engine, connection) as conn:
            stmt = sa.select(projects_nodes.c.node_id, *_NODE_COLUMNS).where(
                projects_nodes.c.project_uuid == f"{project_id}"
            )
            result = await conn.execute(stmt)
            # NOTE: drop NULL columns so Pydantic applies model defaults (e.g. ``state``)
            return {
                f"{row['node_id']}": Node.model_validate(
                    {k: v for k, v in row.items() if k != "node_id" and v is not None}
                )
                for row in result.mappings()
            }

    async def list_nodes_ids(
        self,
        *,
        connection: AsyncConnection | None = None,
        project_id: ProjectID,
    ) -> list[NodeID]:
        async with pass_or_acquire_connection(self.db_engine, connection) as conn:
            stmt = sa.select(projects_nodes.c.node_id).where(projects_nodes.c.project_uuid == f"{project_id}")
            result = await conn.execute(stmt)
            return [NodeID(node_id) for node_id in result.scalars()]

    async def list_required_resources(
        self,
        *,
        connection: AsyncConnection | None = None,
        project_id: ProjectID,
    ) -> dict[NodeID, dict[str, Any]]:
        """the `required_resources` of every node of the project, in one query

        The web-server owns these values: it links the pricing unit and sizes the node through
        `director_v2.rpc.resources` when the project is created, copied or a node is added.
        """
        async with pass_or_acquire_connection(self.db_engine, connection) as conn:
            stmt = sa.select(projects_nodes.c.node_id, projects_nodes.c.required_resources).where(
                projects_nodes.c.project_uuid == f"{project_id}"
            )
            result = await conn.execute(stmt)
            return {NodeID(row["node_id"]): row["required_resources"] or {} for row in result.mappings()}

    async def list_pricing_unit_ids(
        self,
        *,
        connection: AsyncConnection | None = None,
        project_id: ProjectID,
    ) -> dict[NodeID, PricingPlanAndUnitIdsTuple]:
        """the pricing unit linked to each node, nodes without a link left out

        A billed project must answer for every one of its computational nodes, so a node missing
        here means the web-server never linked it.
        """
        async with pass_or_acquire_connection(self.db_engine, connection) as conn:
            stmt = (
                sa.select(
                    projects_nodes.c.node_id,
                    projects_node_to_pricing_unit.c.pricing_plan_id,
                    projects_node_to_pricing_unit.c.pricing_unit_id,
                )
                .select_from(
                    projects_nodes.join(
                        projects_node_to_pricing_unit,
                        projects_nodes.c.project_node_id == projects_node_to_pricing_unit.c.project_node_id,
                    )
                )
                .where(projects_nodes.c.project_uuid == f"{project_id}")
            )
            result = await conn.execute(stmt)
            return {
                NodeID(row["node_id"]): PricingPlanAndUnitIdsTuple(
                    pricing_plan_id=row["pricing_plan_id"],
                    pricing_unit_id=row["pricing_unit_id"],
                )
                for row in result.mappings()
            }
