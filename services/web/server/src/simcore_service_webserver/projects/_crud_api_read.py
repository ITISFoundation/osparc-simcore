"""Utils to implement READ operations (from cRud) on the project resource


Read operations are list, get

"""

from collections.abc import Coroutine
from typing import Any, NamedTuple

from aiohttp import web
from models_library.folders import FolderID, FolderQuery, FolderScope
from models_library.groups import GroupID
from models_library.projects import ProjectTemplateType
from models_library.rest_ordering import OrderBy
from models_library.users import UserID
from models_library.workspaces import WorkspaceID, WorkspaceQuery, WorkspaceScope
from pydantic import NonNegativeInt
from servicelib.utils import logged_gather
from simcore_postgres_database.models.users import UserRole

from ..folders import _folders_repository
from ..products import products_service
from ..users import users_service
from ..workspaces.workspaces_service import check_user_workspace_access
from . import _projects_service
from ._access_rights_repository import batch_get_project_access_rights
from ._projects_repository import batch_get_trashed_by_primary_gid
from ._projects_repository_legacy import ProjectDBAPI
from ._projects_repository_legacy_utils import convert_to_schema_names
from .models import ProjectDict, ProjectTypeAPI


class _GuestFilters(NamedTuple):
    owner_id: UserID | None
    product_group_id: GroupID | None


async def _get_guest_filters(app: web.Application, *, user_id: UserID, product_name: str) -> _GuestFilters:
    """Returns guest owner/product-group filters for GUEST users, (None, None) otherwise."""
    user_role = await users_service.get_user_role(app, user_id=user_id)
    if user_role == UserRole.GUEST:
        product_group_id = products_service.get_product(app, product_name).group_id
        return _GuestFilters(owner_id=user_id, product_group_id=product_group_id)
    return _GuestFilters(owner_id=None, product_group_id=None)


def _batch_update(
    key: str,
    value_per_object: list[Any],
    objects: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    for obj, value in zip(objects, value_per_object, strict=True):
        obj[key] = value
    return objects


async def _parallel_update(*update_per_object: Coroutine) -> list[Any]:
    return await logged_gather(
        *update_per_object,
        reraise=True,
        max_concurrency=100,
    )


async def _aggregate_data_to_projects_from_other_sources(
    app: web.Application,
    *,
    db_projects: list[ProjectDict],
    include_states: bool,
    user_id: UserID,
) -> list[ProjectDict]:
    """
    Aggregates data to each project from other sources, first as a batch-update and then as a parallel-update.
    """
    # updating `project.trashed_by_primary_gid`
    trashed_by_primary_gid_values = await batch_get_trashed_by_primary_gid(
        app, projects_uuids=[p["uuid"] for p in db_projects]
    )

    _batch_update("trashed_by_primary_gid", trashed_by_primary_gid_values, db_projects)

    # Add here get batch Project access rights
    project_to_access_rights = await batch_get_project_access_rights(
        app=app,
        projects_uuids_with_workspace_id=[(p["uuid"], p["workspaceId"]) for p in db_projects],
    )

    updated_projects = db_projects
    if include_states:
        updated_projects = await _projects_service.add_projects_states_for_user(
            app=app,
            projects=db_projects,
            user_id=user_id,
        )

    for project in updated_projects:
        project["accessRights"] = project_to_access_rights[f"{project['uuid']}"]

    return updated_projects


async def _legacy_convert_db_projects_to_api_projects(
    app: web.Application,
    db,
    db_projects: list[dict[str, Any]],
) -> list[dict]:
    """
    Converts db schema projects to API schema (legacy postprocessing).
    """
    # independent queries, each on its own pooled connection -- an
    # AsyncConnection cannot serve concurrent queries
    tags_by_project, emails_by_user = await logged_gather(
        db.get_tags_by_projects([db_prj["id"] for db_prj in db_projects]),
        users_service.get_users_emails_legacy(app, [db_prj["prj_owner"] for db_prj in db_projects]),
        reraise=True,
    )

    api_projects: list[dict] = []
    for db_prj in db_projects:
        db_prj_dict = db_prj
        db_prj_dict["tags"] = tags_by_project[db_prj["id"]]
        user_email = emails_by_user[db_prj["prj_owner"]]
        api_projects.append(convert_to_schema_names(db_prj_dict, user_email))
    return api_projects


type TotalCount = int


async def list_projects(  # pylint: disable=too-many-arguments  # noqa: PLR0913
    app: web.Application,
    user_id: UserID,
    product_name: str,
    *,
    include_states: bool = True,
    # hierarchy filter
    workspace_id: WorkspaceID | None,
    folder_id: FolderID | None,
    # attrs filter
    project_type: ProjectTypeAPI,
    template_type: ProjectTemplateType | None,
    show_hidden: bool,  # NOTE: Be careful, this filters only hidden projects
    trashed: bool | None,
    # search
    search_by_multi_columns: str | None = None,
    search_by_project_name: str | None = None,
    # pagination
    offset: NonNegativeInt,
    limit: int,
    # ordering
    order_by: OrderBy,
) -> tuple[list[ProjectDict], TotalCount]:
    db = ProjectDBAPI.get_from_app_context(app)

    workspace_is_private = True
    if workspace_id:
        await check_user_workspace_access(
            app,
            user_id=user_id,
            workspace_id=workspace_id,
            product_name=product_name,
            permission="read",
        )
        workspace_is_private = False

    if folder_id:
        # Check whether user has access to the folder
        await _folders_repository.get_for_user_or_workspace(
            app,
            folder_id=folder_id,
            product_name=product_name,
            user_id=user_id if workspace_is_private else None,
            workspace_id=workspace_id,
        )

    # GUEST users may only access projects they own or published projects
    guest_filters = await _get_guest_filters(app, user_id=user_id, product_name=product_name)

    db_projects, total_number_projects = await db.list_projects_dicts(
        product_name=product_name,
        user_id=user_id,
        workspace_query=(
            WorkspaceQuery(workspace_scope=WorkspaceScope.SHARED, workspace_id=workspace_id)
            if workspace_id
            else WorkspaceQuery(workspace_scope=WorkspaceScope.PRIVATE)
        ),
        folder_query=(
            FolderQuery(folder_scope=FolderScope.SPECIFIC, folder_id=folder_id)
            if folder_id
            else FolderQuery(folder_scope=FolderScope.ROOT)
        ),
        # attrs
        filter_by_project_type=ProjectTypeAPI.to_project_type_db(project_type),
        filter_by_template_type=template_type,
        filter_trashed=trashed,
        filter_hidden=show_hidden,
        filter_guest_owner_id=guest_filters.owner_id,
        filter_guest_product_group_id=guest_filters.product_group_id,
        # composed attrs
        search_by_multi_columns=search_by_multi_columns,
        search_by_project_name=search_by_project_name,
        # pagination
        offset=offset,
        limit=limit,
        # order
        order_by=order_by,
    )

    api_projects = await _legacy_convert_db_projects_to_api_projects(app, db, db_projects)

    api_projects = await _aggregate_data_to_projects_from_other_sources(
        app,
        db_projects=api_projects,
        include_states=include_states,
        user_id=user_id,
    )

    return api_projects, total_number_projects


async def list_projects_full_depth(  # pylint: disable=too-many-arguments  # noqa: PLR0913
    app: web.Application,
    *,
    user_id: UserID,
    product_name: str,
    # attrs filter
    trashed: bool | None,
    filter_by_project_type: ProjectTypeAPI,
    filter_by_template_type: ProjectTemplateType | None,
    # pagination
    offset: NonNegativeInt,
    limit: int,
    order_by: OrderBy,
    # search
    search_by_multi_columns: str | None,
    search_by_project_name: str | None,
) -> tuple[list[ProjectDict], int]:
    db = ProjectDBAPI.get_from_app_context(app)

    # GUEST users may only access projects they own or published projects
    guest_filters = await _get_guest_filters(app, user_id=user_id, product_name=product_name)

    db_projects, total_number_projects = await db.list_projects_dicts(
        product_name=product_name,
        user_id=user_id,
        workspace_query=WorkspaceQuery(workspace_scope=WorkspaceScope.ALL),
        folder_query=FolderQuery(folder_scope=FolderScope.ALL),
        filter_trashed=trashed,
        filter_by_project_type=ProjectTypeAPI.to_project_type_db(filter_by_project_type),
        filter_by_template_type=filter_by_template_type,
        filter_guest_owner_id=guest_filters.owner_id,
        filter_guest_product_group_id=guest_filters.product_group_id,
        search_by_multi_columns=search_by_multi_columns,
        search_by_project_name=search_by_project_name,
        offset=offset,
        limit=limit,
        order_by=order_by,
    )

    api_projects = await _legacy_convert_db_projects_to_api_projects(app, db, db_projects)

    final_projects = await _aggregate_data_to_projects_from_other_sources(
        app,
        db_projects=api_projects,
        include_states=True,
        user_id=user_id,
    )

    return final_projects, total_number_projects
