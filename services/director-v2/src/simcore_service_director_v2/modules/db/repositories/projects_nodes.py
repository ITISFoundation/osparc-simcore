from typing import Final, NamedTuple

import sqlalchemy as sa
from models_library.projects import NodesDict, ProjectID
from models_library.projects_nodes import Node
from models_library.projects_nodes_io import NodeID
from models_library.resource_tracker import PricingPlanAndUnitIdsTuple
from models_library.services_resources import ServiceResourcesDict
from pydantic import TypeAdapter
from simcore_postgres_database.utils_repos import pass_or_acquire_connection
from sqlalchemy import RowMapping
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

_SERVICE_RESOURCES_ADAPTER: Final[TypeAdapter[ServiceResourcesDict]] = TypeAdapter(ServiceResourcesDict)


class ProjectNodesWithPricing(NamedTuple):
    nodes: NodesDict
    required_resources: dict[NodeID, ServiceResourcesDict]
    pricing_unit_ids: dict[NodeID, PricingPlanAndUnitIdsTuple]


def _node_from_row(row: RowMapping) -> Node:
    """The ``Node`` model of a ``projects_nodes`` row

    NULL columns are dropped so that Pydantic applies the model defaults (e.g. ``state``).
    """
    return Node.model_validate({column.key: row[column.key] for column in _NODE_COLUMNS if row[column.key] is not None})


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
            return _node_from_row(row)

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
            return {f"{row['node_id']}": _node_from_row(row) for row in result.mappings()}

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

    async def list_all_with_resources_and_pricing_unit_ids(
        self,
        *,
        connection: AsyncConnection | None = None,
        project_id: ProjectID,
    ) -> ProjectNodesWithPricing:
        """Returns the nodes of the project with the `required_resources` and pricing-unit link of each

        All three come from one query, so every node in `nodes` has an entry in `required_resources`.
        A node that was never sized has empty resources, and a node without a pricing-unit link is
        left out of `pricing_unit_ids`.

        The rows are read inside the connection and turned into models outside it, so the connection
        goes back to the pool before the conversion takes its time.
        """
        async with pass_or_acquire_connection(self.db_engine, connection) as conn:
            stmt = (
                sa.select(
                    projects_nodes.c.node_id,
                    *_NODE_COLUMNS,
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
            rows = result.mappings().all()

        nodes: NodesDict = {}
        required_resources: dict[NodeID, ServiceResourcesDict] = {}
        pricing_unit_ids: dict[NodeID, PricingPlanAndUnitIdsTuple] = {}
        for row in rows:
            node_id = NodeID(row["node_id"])
            nodes[f"{node_id}"] = _node_from_row(row)
            required_resources[node_id] = _SERVICE_RESOURCES_ADAPTER.validate_python(row["required_resources"] or {})
            if row["pricing_plan_id"] is not None:
                pricing_unit_ids[node_id] = PricingPlanAndUnitIdsTuple(
                    pricing_plan_id=row["pricing_plan_id"],
                    pricing_unit_id=row["pricing_unit_id"],
                )
        return ProjectNodesWithPricing(
            nodes=nodes, required_resources=required_resources, pricing_unit_ids=pricing_unit_ids
        )
