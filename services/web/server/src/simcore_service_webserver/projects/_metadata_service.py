import logging
from typing import Final

from aiohttp import web
from models_library.api_schemas_webserver.projects_metadata import MetadataDict
from models_library.projects import ProjectID
from models_library.projects_nodes_io import NodeID
from models_library.users import UserID
from pydantic import TypeAdapter, ValidationError

from ..db.plugin import get_asyncpg_engine
from . import _metadata_repository
from ._access_rights_service import validate_project_ownership
from .exceptions import ProjectInvalidRightsError, ProjectNotFoundError

_logger = logging.getLogger(__name__)


async def get_project_custom_metadata_for_user(
    app: web.Application, user_id: UserID, project_uuid: ProjectID
) -> MetadataDict:
    """raises: ProjectNotFoundError"""
    await validate_project_ownership(get_asyncpg_engine(app), user_id=user_id, project_uuid=project_uuid)

    return await _metadata_repository.get_project_custom_metadata(
        engine=get_asyncpg_engine(app), connection=None, project_uuid=project_uuid
    )


async def batch_get_project_custom_metadata_for_user(
    app: web.Application, *, user_id: UserID, project_uuids: list[ProjectID]
) -> dict[ProjectID, MetadataDict]:
    """raises: ProjectNotFoundError, ProjectInvalidRightsError

    Ownership is enforced here after one joined batch read, in request order:
    the first uuid that is not found raises ProjectNotFoundError (a project with
    no owner counts as not found), the first one owned by someone else raises
    ProjectInvalidRightsError. A ValidationError captured by the read for a
    project's metadata is raised only after that project passes its ownership
    check, as in the single-project flow.
    """
    rows = await _metadata_repository.get_projects_owners_custom_metadata(
        engine=get_asyncpg_engine(app), connection=None, project_uuids=project_uuids
    )

    results: dict[ProjectID, MetadataDict] = {}
    for project_uuid in project_uuids:
        row = rows.get(project_uuid)
        if row is None or row.owner is None:
            raise ProjectNotFoundError(project_uuid=project_uuid)
        if row.owner != user_id:
            raise ProjectInvalidRightsError(user_id=user_id, project_uuid=project_uuid)
        if isinstance(row.custom, ValidationError):
            raise row.custom
        results[project_uuid] = row.custom

    return results


async def get_project_custom_metadata_or_empty_dict(app: web.Application, project_uuid: ProjectID) -> MetadataDict:
    try:
        output = await _metadata_repository.get_project_custom_metadata(
            engine=get_asyncpg_engine(app), connection=None, project_uuid=project_uuid
        )
    except ProjectNotFoundError:
        # This is a valid case when the project is not found
        # but we still want to return an empty dict
        output = {}
    return output


async def set_project_custom_metadata(
    app: web.Application,
    user_id: UserID,
    project_uuid: ProjectID,
    value: MetadataDict,
) -> MetadataDict:
    await validate_project_ownership(get_asyncpg_engine(app), user_id=user_id, project_uuid=project_uuid)

    return await _metadata_repository.set_project_custom_metadata(
        engine=get_asyncpg_engine(app),
        project_uuid=project_uuid,
        custom_metadata=value,
    )


_NIL_NODE_UUID: Final[NodeID] = NodeID(int=0)


async def _project_has_ancestors(app: web.Application, *, user_id: UserID, project_uuid: ProjectID) -> bool:
    await validate_project_ownership(get_asyncpg_engine(app), user_id=user_id, project_uuid=project_uuid)

    return await _metadata_repository.project_has_ancestors(engine=get_asyncpg_engine(app), project_uuid=project_uuid)


async def set_project_ancestors_from_custom_metadata(
    app: web.Application,
    user_id: UserID,
    project_uuid: ProjectID,
    custom_metadata: MetadataDict,
) -> None:
    """NOTE: this should not be used anywhere else than from the metadata handler!"""
    await validate_project_ownership(get_asyncpg_engine(app), user_id=user_id, project_uuid=project_uuid)
    if await _project_has_ancestors(app, user_id=user_id, project_uuid=project_uuid):
        # we do not override any existing ancestors via this method
        return

    if parent_node_idstr := custom_metadata.get("node_id"):
        # NOTE: backward compatibility with S4l old client
        parent_node_id = TypeAdapter(NodeID).validate_python(parent_node_idstr)

        if parent_node_id == _NIL_NODE_UUID:
            return

        # let's try to get the parent project UUID
        parent_project_uuid = await _metadata_repository.get_project_id_from_node_id(
            get_asyncpg_engine(app), node_id=parent_node_id
        )

        await _metadata_repository.set_project_ancestors(
            get_asyncpg_engine(app),
            project_uuid=project_uuid,
            parent_project_uuid=parent_project_uuid,
            parent_node_id=parent_node_id,
        )


async def set_project_ancestors(
    app: web.Application,
    user_id: UserID,
    project_uuid: ProjectID,
    parent_project_uuid: ProjectID | None,
    parent_node_id: NodeID | None,
) -> None:
    await validate_project_ownership(get_asyncpg_engine(app), user_id=user_id, project_uuid=project_uuid)

    await _metadata_repository.set_project_ancestors(
        get_asyncpg_engine(app),
        project_uuid=project_uuid,
        parent_project_uuid=parent_project_uuid,
        parent_node_id=parent_node_id,
    )


async def get_project_uuids_by_root_parent_project_id(
    app: web.Application, root_parent_project_uuid: ProjectID
) -> list[ProjectID]:
    return await _metadata_repository.list_project_uuids_by_root_parent_project_id(
        app=app, root_parent_project_uuid=root_parent_project_uuid
    )
