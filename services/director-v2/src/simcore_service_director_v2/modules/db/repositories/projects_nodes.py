from typing import Final

import sqlalchemy as sa
from models_library.projects import NodesDict, ProjectID
from models_library.projects_nodes import Node
from models_library.projects_nodes_io import NodeID
from models_library.resource_tracker import PricingPlanAndUnitIdsTuple
from models_library.services_resources import ServiceResourcesDict
from pydantic import TypeAdapter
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

    async def list_required_resources_and_pricing_unit_ids(
        self,
        *,
        connection: AsyncConnection | None = None,
        project_id: ProjectID,
    ) -> tuple[dict[NodeID, ServiceResourcesDict], dict[NodeID, PricingPlanAndUnitIdsTuple]]:
        """Returns the `required_resources` of every node and the pricing unit linked to it

        Both mappings are read in one query. A node that was never sized has empty resources,
        and a node without a pricing-unit link is left out of the second mapping.
        """
        async with pass_or_acquire_connection(self.db_engine, connection) as conn:
            stmt = (
                sa.select(
                    projects_nodes.c.node_id,
                    projects_nodes.c.required_resources,
                    projects_node_to_pricing_unit.c.pricing_plan_id,
                    projects_node_to_pricing_unit.c.pricing_unit_id,
                )
                .select_from(
                    projects_nodes.outerjoin(
                        projects_node_to_pricing_unit,
                        projects_nodes.c.project_node_id == projects_node_to_pricing_unit.c.project_node_id,
                    )
                )
                .where(projects_nodes.c.project_uuid == f"{project_id}")
            )
            result = await conn.execute(stmt)
            node_required_resources: dict[NodeID, ServiceResourcesDict] = {}
            node_pricing_unit_ids: dict[NodeID, PricingPlanAndUnitIdsTuple] = {}
            for row in result.mappings():
                node_id = NodeID(row["node_id"])
                node_required_resources[node_id] = TypeAdapter[ServiceResourcesDict](
                    ServiceResourcesDict
                ).validate_python(row["required_resources"] or {})
                if row["pricing_plan_id"] is not None:
                    node_pricing_unit_ids[node_id] = PricingPlanAndUnitIdsTuple(
                        pricing_plan_id=row["pricing_plan_id"],
                        pricing_unit_id=row["pricing_unit_id"],
                    )
            return node_required_resources, node_pricing_unit_ids
