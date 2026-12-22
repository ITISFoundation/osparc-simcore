import functools
from collections.abc import Awaitable, Callable
from typing import Any, NamedTuple

import sqlalchemy as sa
from aiohttp import web
from models_library.api_schemas_webserver.projects_metadata import MetadataDict
from models_library.projects import ProjectID
from models_library.projects_nodes_io import NodeID
from models_library.users import UserID
from pydantic import TypeAdapter, ValidationError
from simcore_postgres_database import utils_projects_metadata
from simcore_postgres_database.models.projects import projects
from simcore_postgres_database.models.projects_metadata import projects_metadata
from simcore_postgres_database.utils_projects_metadata import (
    DBProjectInvalidAncestorsError,
    DBProjectInvalidCustomMetadataError,
    DBProjectInvalidParentNodeError,
    DBProjectInvalidParentProjectError,
    DBProjectNotFoundError,
)
from simcore_postgres_database.utils_projects_nodes import (
    ProjectNodesNodeNotFoundError,
    ProjectNodesNonUniqueNodeFoundError,
    ProjectNodesRepo,
)
from simcore_postgres_database.utils_repos import pass_or_acquire_connection, transaction_context
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from ..db.plugin import get_asyncpg_engine
from .exceptions import (
    NodeNotFoundError,
    ParentNodeNotFoundError,
    ParentProjectNotFoundError,
    ProjectCustomMetadataCorruptedError,
    ProjectInvalidUsageError,
    ProjectNotFoundError,
)


def _handle_projects_metadata_exceptions[F: Callable[..., Awaitable[Any]]](fct: F) -> F:
    """Transforms project errors -> http errors"""

    @functools.wraps(fct)
    async def wrapper(*args, **kwargs) -> Any:
        try:
            return await fct(*args, **kwargs)

        except DBProjectNotFoundError as err:
            raise ProjectNotFoundError(project_uuid=err.project_uuid) from err  # type: ignore[attr-defined] # context defined in pydantic error # pylint: disable=no-member
        except DBProjectInvalidCustomMetadataError as err:
            raise ProjectCustomMetadataCorruptedError(
                project_uuid=err.project_uuid  # type: ignore[attr-defined] # context defined in pydantic error # pylint: disable=no-member
            ) from err
        except ProjectNodesNodeNotFoundError as err:
            raise NodeNotFoundError(
                project_uuid=err.project_uuid,  # type: ignore[attr-defined] # context defined in pydantic error # pylint: disable=no-member
                node_uuid=err.node_id,  # type: ignore[attr-defined] # context defined in pydantic error # pylint: disable=no-member
            ) from err
        except ProjectNodesNonUniqueNodeFoundError as err:
            raise ProjectInvalidUsageError from err
        except DBProjectInvalidParentNodeError as err:
            raise ParentNodeNotFoundError(
                project_uuid=err.project_uuid,  # type: ignore[attr-defined] # context defined in pydantic error # pylint: disable=no-member
                node_uuid=err.parent_node_id,  # type: ignore[attr-defined] # context defined in pydantic error # pylint: disable=no-member
            ) from err

        except DBProjectInvalidParentProjectError as err:
            raise ParentProjectNotFoundError(
                project_uuid=err.parent_project_uuid  # type: ignore[attr-defined] # context defined in pydantic error # pylint: disable=no-member
            ) from err
        except DBProjectInvalidAncestorsError as err:
            raise ProjectInvalidUsageError from err

    return wrapper  # type: ignore


@_handle_projects_metadata_exceptions
async def get_project_id_from_node_id(engine: AsyncEngine, *, node_id: NodeID) -> ProjectID:
    async with pass_or_acquire_connection(engine) as connection:
        return await ProjectNodesRepo.get_project_id_from_node_id(connection, node_id=node_id)


@_handle_projects_metadata_exceptions
async def get_project_custom_metadata(
    *, engine: AsyncEngine, connection: AsyncConnection | None, project_uuid: ProjectID
) -> MetadataDict:
    """
    Raises:
        ProjectNotFoundError
        ProjectCustomMetadataCorruptedError: illegal custom metadata in the database
    """
    async with pass_or_acquire_connection(engine, connection=connection) as connection_:
        try:
            metadata = await utils_projects_metadata.get(connection_, project_uuid=project_uuid)
        except ValidationError as err:  # custom stored as neither dict nor None
            raise DBProjectInvalidCustomMetadataError(project_uuid=f"{project_uuid}") from err
        return _validated_custom(f"{project_uuid}", metadata.custom)


def _validated_custom(project_uuid: str, custom: Any) -> MetadataDict:
    try:
        # NOTE: no metadata row gives None here -- which converts to --> {}
        return TypeAdapter(MetadataDict).validate_python(custom if custom is not None else {})
    except ValidationError as err:
        raise DBProjectInvalidCustomMetadataError(project_uuid=project_uuid) from err


class ProjectOwnerCustomMetadata(NamedTuple):
    owner: UserID | None
    custom: MetadataDict


@_handle_projects_metadata_exceptions
async def get_projects_owners_custom_metadata(
    *,
    engine: AsyncEngine,
    connection: AsyncConnection | None,
    project_uuids: list[ProjectID],
) -> dict[ProjectID, ProjectOwnerCustomMetadata]:
    """Single joined read of owner + custom metadata for a set of projects.

    The LEFT JOIN keeps projects without a projects_metadata row (metadata = {})
    and projects are kept even when the requester does not own them, so callers
    can tell "not found" apart from "not owned" without extra queries. A project
    with NULL prj_owner comes back with owner=None.

    Raises:
        ProjectCustomMetadataCorruptedError: custom stored as illegal metadata
    """
    if not project_uuids:
        return {}

    async with pass_or_acquire_connection(engine, connection=connection) as connection_:
        result = await connection_.execute(
            sa.select(
                projects.c.uuid,
                projects.c.prj_owner,
                projects_metadata.c.custom,
            )
            .select_from(
                sa.join(
                    projects,
                    projects_metadata,
                    projects.c.uuid == projects_metadata.c.project_uuid,
                    isouter=True,
                )
            )
            .where(projects.c.uuid.in_([f"{project_uuid}" for project_uuid in project_uuids]))
        )
        return {
            ProjectID(row.uuid): ProjectOwnerCustomMetadata(
                owner=UserID(row.prj_owner) if row.prj_owner is not None else None,
                custom=_validated_custom(row.uuid, row.custom),
            )
            for row in result
        }


@_handle_projects_metadata_exceptions
async def set_project_custom_metadata(
    engine: AsyncEngine,
    project_uuid: ProjectID,
    custom_metadata: MetadataDict,
) -> MetadataDict:
    """
    Raises:
        ProjectNotFoundError
    """
    async with transaction_context(engine) as connection:
        metadata = await utils_projects_metadata.set_project_custom_metadata(
            connection,
            project_uuid=project_uuid,
            custom_metadata=custom_metadata,
        )

        return TypeAdapter(MetadataDict).validate_python(metadata.custom)


@_handle_projects_metadata_exceptions
async def project_has_ancestors(engine: AsyncEngine, *, project_uuid: ProjectID) -> bool:
    async with pass_or_acquire_connection(engine) as connection:
        metadata = await utils_projects_metadata.get(connection, project_uuid=project_uuid)
    return bool(metadata.parent_project_uuid is not None)


@_handle_projects_metadata_exceptions
async def set_project_ancestors(
    engine: AsyncEngine,
    *,
    project_uuid: ProjectID,
    parent_project_uuid: ProjectID | None,
    parent_node_id: NodeID | None,
) -> None:
    """
    Raises:
        ProjectNotFoundError
        NodeNotFoundError
        ParentNodeNotFoundError
        ProjectInvalidUsageError
        ValidationError: illegal metadata format in the database
    """
    if parent_project_uuid and (parent_project_uuid == project_uuid):
        # this is not allowed!
        msg = "Project cannot be parent of itself"
        raise ProjectInvalidUsageError(msg)

    async with transaction_context(engine) as connection:
        await utils_projects_metadata.set_project_ancestors(
            connection,
            project_uuid=project_uuid,
            parent_project_uuid=parent_project_uuid,
            parent_node_id=parent_node_id,
        )


async def list_project_uuids_by_root_parent_project_id(
    app: web.Application,
    connection: AsyncConnection | None = None,
    *,
    root_parent_project_uuid: ProjectID,
) -> list[ProjectID]:
    stmt = sa.select(projects_metadata.c.project_uuid).where(
        projects_metadata.c.root_parent_project_uuid == f"{root_parent_project_uuid}"
    )

    async with pass_or_acquire_connection(get_asyncpg_engine(app), connection) as conn:
        result = await conn.stream_scalars(stmt)
        return [ProjectID(project_uuid) async for project_uuid in result]
