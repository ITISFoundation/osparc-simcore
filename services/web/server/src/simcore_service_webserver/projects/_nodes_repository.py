import sqlalchemy as sa
from aiohttp import web
from models_library.projects import ProjectID
from models_library.projects_nodes import Node, PartialNode
from models_library.projects_nodes_io import NodeID
from models_library.services_types import ServiceKey, ServiceVersion
from pydantic import TypeAdapter
from simcore_postgres_database.utils_projects_nodes import ProjectNode, ProjectNodesRepo
from simcore_postgres_database.utils_repos import (
    pass_or_acquire_connection,
    transaction_context,
)
from simcore_postgres_database.webserver_models import projects_nodes

from ..db.plugin import get_asyncpg_engine
from . import _nodes_models_adapters


async def get_project_nodes_services(
    app: web.Application, *, project_uuid: ProjectID
) -> list[tuple[ServiceKey, ServiceVersion]]:
    repo = ProjectNodesRepo(project_uuid=project_uuid)

    async with pass_or_acquire_connection(get_asyncpg_engine(app)) as conn:
        project_nodes = await repo.list(conn)

    # removes duplicates by preserving order
    return list(dict.fromkeys((node.key, node.version) for node in project_nodes))


async def get_project_nodes_map(app: web.Application, *, project_id: ProjectID) -> dict[NodeID, Node]:
    repo = ProjectNodesRepo(project_uuid=project_id)

    async with pass_or_acquire_connection(get_asyncpg_engine(app)) as conn:
        project_nodes = await repo.list(conn)

    workbench = {
        project_node.node_id: _nodes_models_adapters.node_from_project_node(project_node)
        for project_node in project_nodes
    }
    return TypeAdapter(dict[NodeID, Node]).validate_python(workbench)


async def is_node_in_project(app: web.Application, *, project_id: ProjectID, node_id: NodeID) -> bool:
    stmt = (
        sa.select(sa.literal(1))
        .where(
            projects_nodes.c.project_uuid == f"{project_id}",
            projects_nodes.c.node_id == f"{node_id}",
        )
        .limit(1)
    )
    async with pass_or_acquire_connection(get_asyncpg_engine(app)) as conn:
        return await conn.scalar(stmt) is not None


async def update_project_nodes_map(
    app: web.Application,
    *,
    project_id: ProjectID,
    partial_nodes_map: dict[NodeID, PartialNode],
) -> dict[NodeID, Node]:
    repo = ProjectNodesRepo(project_uuid=project_id)

    # Use aliases so nested JSON (e.g. PortLink/NodeState) is serialized in camelCase,
    # then map top-level aliases back to DB column names.
    alias_to_column = {
        field_info.alias: field_name
        for field_name, field_info in PartialNode.model_fields.items()
        if field_info.alias and field_info.alias != field_name
    }

    workbench: dict[NodeID, Node] = {}
    async with transaction_context(get_asyncpg_engine(app)) as conn:
        for node_id, node in partial_nodes_map.items():
            values = node.model_dump(mode="json", by_alias=True, exclude_none=True, exclude_unset=True)
            values = {alias_to_column.get(k, k): v for k, v in values.items()}

            project_node = await repo.update(
                conn,
                node_id=node_id,
                **values,
            )
            workbench[node_id] = _nodes_models_adapters.node_from_project_node(project_node)

    return TypeAdapter(dict[NodeID, Node]).validate_python(workbench)


async def get_project_nodes(app: web.Application, *, project_uuid: ProjectID) -> list[ProjectNode]:
    repo = ProjectNodesRepo(project_uuid=project_uuid)

    async with pass_or_acquire_connection(get_asyncpg_engine(app)) as conn:
        return await repo.list(conn)
