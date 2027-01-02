# pylint:disable=no-name-in-module
# pylint:disable=protected-access
# pylint:disable=redefined-outer-name
# pylint:disable=too-many-arguments
# pylint:disable=too-many-positional-arguments
# pylint:disable=unused-argument
# pylint:disable=unused-variable


import random
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx2
import pytest
import sqlalchemy as sa
from faker import Faker
from fastapi import FastAPI, status
from models_library.api_schemas_storage.storage_schemas import (
    MAX_NUMBER_OF_PATHS_PER_PAGE,
    FileUploadSchema,
    PathMetaDataGet,
    PathTotalSizeCreate,
)
from models_library.products import ProductName
from models_library.projects_nodes_io import LocationID, NodeID, SimcoreS3FileID
from models_library.users import UserID
from pydantic import ByteSize, TypeAdapter
from pytest_simcore.helpers.fastapi import url_from_operation_id
from pytest_simcore.helpers.httpx_assert_checks import assert_status
from pytest_simcore.helpers.storage_utils import FileIDDict, ProjectWithFilesParams
from servicelib.fastapi.rest_pagination import CustomizedPathsCursorPage
from simcore_postgres_database.models.projects import projects
from simcore_postgres_database.models.projects_nodes import projects_nodes
from simcore_service_storage.modules.db.file_meta_data import (
    FileMetaDataRepository,
    _PathsCursorParameters,
)
from simcore_service_storage.simcore_s3_dsm import SimcoreS3DataManager
from sqlalchemy.ext.asyncio import AsyncEngine

pytest_simcore_core_services_selection = ["postgres", "rabbit"]
pytest_simcore_ops_services_selection = ["adminer"]

type _IsFile = bool


def _filter_and_group_paths_one_level_deeper(paths: list[Path], prefix: Path) -> list[tuple[Path, _IsFile]]:
    relative_paths = (path for path in paths if path.is_relative_to(prefix))
    return sorted(
        {
            (
                (path, len(path.relative_to(prefix).parts) == 1)
                if len(path.relative_to(prefix).parts) == 1
                else (prefix / path.relative_to(prefix).parts[0], False)
            )
            for path in relative_paths
        },
        key=lambda x: x[0],
    )


async def _assert_list_paths(
    initialized_app: FastAPI,
    client: httpx2.AsyncClient,
    location_id: LocationID,
    user_id: UserID,
    product_name: ProductName,
    *,
    file_filter: Path | None,
    limit: int = 25,
    expected_paths: list[tuple[Path, _IsFile]],
    check_total: bool = True,
) -> CustomizedPathsCursorPage[PathMetaDataGet]:
    offset = 0
    total_expected = len(expected_paths)
    next_cursor = 0  # NOTE: this will initialize
    total_received = 0
    page_of_files = None
    while next_cursor is not None:
        url = url_from_operation_id(client, initialized_app, "list_paths", location_id=f"{location_id}").with_query(
            user_id=user_id,
            product_name=product_name,
            size=limit,
        )
        if next_cursor:
            url = url.update_query(cursor=next_cursor)

        if file_filter is not None:
            url = url.update_query(file_filter=f"{file_filter}")
        response = await client.get(f"{url}")

        page_of_files, _ = assert_status(
            response,
            status.HTTP_200_OK,
            CustomizedPathsCursorPage[PathMetaDataGet],  # type: ignore
            expect_envelope=False,
        )
        assert page_of_files
        assert len(page_of_files.items) == min(limit, total_expected - offset)

        for (expected_path, is_file), received_path in zip(
            expected_paths[offset : offset + limit], page_of_files.items, strict=True
        ):
            assert received_path.path == expected_path
            if is_file:
                assert received_path.file_meta_data is not None
            else:
                assert received_path.file_meta_data is None

        if check_total:
            assert page_of_files.total == total_expected
        next_cursor = page_of_files.next_page
        total_received += len(page_of_files.items)
        offset += limit
    assert total_received == total_expected
    assert page_of_files
    assert page_of_files.next_page is None
    return page_of_files


async def test_list_paths_root_folder_of_empty_returns_nothing(
    initialized_app: FastAPI,
    client: httpx2.AsyncClient,
    location_id: LocationID,
    user_id: UserID,
    product_name: ProductName,
    fake_datcore_tokens: tuple[str, str],
):
    await _assert_list_paths(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name=product_name,
        file_filter=None,
        expected_paths=[],
    )


@pytest.mark.parametrize(
    "location_id",
    [SimcoreS3DataManager.get_location_id()],
    ids=[SimcoreS3DataManager.get_location_name()],
    indirect=True,
)
@pytest.mark.parametrize(
    "project_params",
    [
        ProjectWithFilesParams(
            num_nodes=10,
            allowed_file_sizes=(TypeAdapter(ByteSize).validate_python("1b"),),
            workspace_files_count=10,
        )
    ],
    ids=str,
)
async def test_list_paths_pagination(
    initialized_app: FastAPI,
    client: httpx2.AsyncClient,
    location_id: LocationID,
    user_id: UserID,
    product_name: ProductName,
    project_with_seeded_files: tuple[
        dict[str, Any],
        dict[NodeID, dict[SimcoreS3FileID, FileIDDict]],
    ],
):
    project, list_of_files = project_with_seeded_files
    num_nodes = len(list(project["workbench"]))

    # ls the nodes (DB-based)
    file_filter = Path(project["uuid"])
    expected_paths = sorted(
        ((file_filter / node_key, False) for node_key in project["workbench"]),
        key=lambda x: x[0],
    )
    await _assert_list_paths(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name=product_name,
        file_filter=file_filter,
        expected_paths=expected_paths,
        limit=int(num_nodes / 2 + 0.5),
    )

    # ls in the workspace (S3-based)
    # ls in the workspace
    selected_node_id = NodeID(random.choice(list(project["workbench"])))  # noqa: S311
    selected_node_s3_keys = [Path(s3_object_id) for s3_object_id in list_of_files[selected_node_id]]
    workspace_file_filter = file_filter / f"{selected_node_id}" / "workspace"
    expected_paths = _filter_and_group_paths_one_level_deeper(selected_node_s3_keys, workspace_file_filter)
    await _assert_list_paths(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name=product_name,
        file_filter=workspace_file_filter,
        expected_paths=expected_paths,
        limit=1,
        check_total=False,
    )
    # ls in until we get to some files
    while selected_subfolders := [p for p in expected_paths if p[1] is False]:
        selected_path_filter = random.choice(selected_subfolders)  # noqa: S311
        expected_paths = _filter_and_group_paths_one_level_deeper(selected_node_s3_keys, selected_path_filter[0])
        await _assert_list_paths(
            initialized_app,
            client,
            location_id,
            user_id,
            product_name=product_name,
            file_filter=selected_path_filter[0],
            expected_paths=expected_paths,
            check_total=False,
        )


@pytest.mark.parametrize(
    "location_id",
    [SimcoreS3DataManager.get_location_id()],
    ids=[SimcoreS3DataManager.get_location_name()],
    indirect=True,
)
@pytest.mark.parametrize(
    "project_params",
    [
        ProjectWithFilesParams(
            num_nodes=5,
            allowed_file_sizes=(TypeAdapter(ByteSize).validate_python("1b"),),
            workspace_files_count=10,
        )
    ],
    ids=str,
)
async def test_list_child_paths_empty_page_still_reports_total(
    initialized_app: FastAPI,
    location_id: LocationID,
    user_id: UserID,
    product_name: ProductName,
    sqlalchemy_async_engine: AsyncEngine,
    project_with_seeded_files: tuple[
        dict[str, Any],
        dict[NodeID, dict[SimcoreS3FileID, FileIDDict]],
    ],
):
    project, _ = project_with_seeded_files
    file_filter = Path(project["uuid"])
    repo = FileMetaDataRepository.instance(sqlalchemy_async_engine)

    # a normal first page reports the real total
    items, _, total = await repo.list_child_paths(
        user_id=user_id,
        product_name=product_name,
        filter_by_file_prefix=file_filter,
        cursor=None,
        limit=100,
        is_partial_prefix=False,
    )
    assert items
    assert total == len(project["workbench"])

    # a page whose offset overshoots the last item is empty but must still report the real total
    overshoot_cursor = _PathsCursorParameters(
        offset=total + 10, file_prefix=file_filter, partial=False
    ).model_dump_json()
    empty_items, next_cursor, total_on_empty_page = await repo.list_child_paths(
        user_id=user_id,
        product_name=product_name,
        filter_by_file_prefix=file_filter,
        cursor=overshoot_cursor,
        limit=100,
        is_partial_prefix=False,
    )
    assert empty_items == []
    assert next_cursor is None
    assert total_on_empty_page == total


@pytest.mark.parametrize(
    "location_id",
    [SimcoreS3DataManager.get_location_id()],
    ids=[SimcoreS3DataManager.get_location_name()],
    indirect=True,
)
@pytest.mark.parametrize(
    "project_params",
    [
        ProjectWithFilesParams(
            num_nodes=1,
            allowed_file_sizes=(TypeAdapter(ByteSize).validate_python("0b"),),
            workspace_files_count=MAX_NUMBER_OF_PATHS_PER_PAGE,
        )
    ],
    ids=str,
)
async def test_list_paths_pagination_large_page(
    initialized_app: FastAPI,
    client: httpx2.AsyncClient,
    location_id: LocationID,
    user_id: UserID,
    product_name: ProductName,
    project_with_seeded_files: tuple[
        dict[str, Any],
        dict[NodeID, dict[SimcoreS3FileID, FileIDDict]],
    ],
):
    project, list_of_files = project_with_seeded_files
    selected_node_id = NodeID(random.choice(list(project["workbench"])))  # noqa: S311
    selected_node_s3_keys = [Path(s3_object_id) for s3_object_id in list_of_files[selected_node_id]]
    workspace_file_filter = Path(project["uuid"]) / f"{selected_node_id}" / "workspace"
    expected_paths = _filter_and_group_paths_one_level_deeper(selected_node_s3_keys, workspace_file_filter)
    await _assert_list_paths(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name=product_name,
        file_filter=workspace_file_filter,
        expected_paths=expected_paths,
        check_total=False,
        limit=MAX_NUMBER_OF_PATHS_PER_PAGE,
    )


@pytest.mark.parametrize(
    "location_id",
    [SimcoreS3DataManager.get_location_id()],
    ids=[SimcoreS3DataManager.get_location_name()],
    indirect=True,
)
@pytest.mark.parametrize(
    "project_params, num_projects",
    [
        (
            ProjectWithFilesParams(
                num_nodes=3,
                allowed_file_sizes=(TypeAdapter(ByteSize).validate_python("1b"),),
                workspace_files_count=10,
            ),
            3,
        )
    ],
    ids=str,
)
async def test_list_paths(
    initialized_app: FastAPI,
    client: httpx2.AsyncClient,
    location_id: LocationID,
    user_id: UserID,
    product_name: ProductName,
    project_with_seeded_files_factory: Callable[
        [ProjectWithFilesParams],
        Awaitable[tuple[dict[str, Any], dict[NodeID, dict[SimcoreS3FileID, FileIDDict]]]],
    ],
    project_params: ProjectWithFilesParams,
    num_projects: int,
):
    project_to_files_mapping = [await project_with_seeded_files_factory(project_params) for _ in range(num_projects)]
    project_to_files_mapping.sort(key=lambda x: x[0]["uuid"])

    # ls root returns our projects
    expected_paths = sorted(
        ((Path(f"{prj_db['uuid']}"), False) for prj_db, _ in project_to_files_mapping),
        key=lambda x: x[0],
    )
    await _assert_list_paths(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name=product_name,
        file_filter=None,
        expected_paths=expected_paths,
    )

    # ls with only some part of the path should return only the projects that match
    selected_project, selected_project_files = random.choice(  # noqa: S311
        project_to_files_mapping
    )
    partial_file_filter = Path(selected_project["uuid"][: len(selected_project["uuid"]) // 2])
    partial_expected_paths = [p for p in expected_paths if f"{p[0]}".startswith(f"{partial_file_filter}")]

    await _assert_list_paths(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name=product_name,
        file_filter=partial_file_filter,
        expected_paths=partial_expected_paths,
    )

    # now we ls inside one of the projects returns the nodes
    file_filter = Path(selected_project["uuid"])
    expected_paths = sorted(
        ((file_filter / node_key, False) for node_key in selected_project["workbench"]),
        key=lambda x: x[0],
    )
    await _assert_list_paths(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name=product_name,
        file_filter=file_filter,
        expected_paths=expected_paths,
    )

    # now we ls in one of the nodes
    selected_node_id = NodeID(
        random.choice(list(selected_project["workbench"]))  # noqa: S311
    )
    selected_node_s3_keys = [Path(s3_object_id) for s3_object_id in selected_project_files[selected_node_id]]
    file_filter = file_filter / f"{selected_node_id}"
    expected_node_files = _filter_and_group_paths_one_level_deeper(
        selected_node_s3_keys,
        file_filter,
    )
    await _assert_list_paths(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name=product_name,
        file_filter=file_filter,
        expected_paths=expected_node_files,
    )

    # ls in the outputs will list 1 entry which is a folder
    node_outputs_file_filter = file_filter / "outputs"
    expected_paths = _filter_and_group_paths_one_level_deeper(selected_node_s3_keys, node_outputs_file_filter)
    await _assert_list_paths(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name=product_name,
        file_filter=node_outputs_file_filter,
        expected_paths=expected_paths,
    )

    # ls in output_3 shall reveal the file
    node_outputs_file_filter = file_filter / "outputs" / "output_3"
    expected_paths = _filter_and_group_paths_one_level_deeper(selected_node_s3_keys, node_outputs_file_filter)
    await _assert_list_paths(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name=product_name,
        file_filter=node_outputs_file_filter,
        expected_paths=expected_paths,
    )

    # ls in the workspace
    workspace_file_filter = file_filter / "workspace"
    expected_paths = _filter_and_group_paths_one_level_deeper(selected_node_s3_keys, workspace_file_filter)
    await _assert_list_paths(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name=product_name,
        file_filter=workspace_file_filter,
        expected_paths=expected_paths,
        check_total=False,
    )
    # ls in until we get to some files
    while selected_subfolders := [p for p in expected_paths if p[1] is False]:
        selected_path_filter = random.choice(selected_subfolders)  # noqa: S311
        expected_paths = _filter_and_group_paths_one_level_deeper(selected_node_s3_keys, selected_path_filter[0])
        await _assert_list_paths(
            initialized_app,
            client,
            location_id,
            user_id,
            product_name=product_name,
            file_filter=selected_path_filter[0],
            expected_paths=expected_paths,
            check_total=False,
        )


@pytest.mark.parametrize(
    "location_id",
    [SimcoreS3DataManager.get_location_id()],
    ids=[SimcoreS3DataManager.get_location_name()],
    indirect=True,
)
@pytest.mark.parametrize(
    "project_params",
    [
        ProjectWithFilesParams(
            num_nodes=1,
            allowed_file_sizes=(TypeAdapter(ByteSize).validate_python("0b"),),
            workspace_files_count=10,
        )
    ],
    ids=str,
)
async def test_list_paths_with_display_name_containing_slashes(
    initialized_app: FastAPI,
    client: httpx2.AsyncClient,
    location_id: LocationID,
    user_id: UserID,
    product_name: ProductName,
    project_with_seeded_files: tuple[
        dict[str, Any],
        dict[NodeID, dict[SimcoreS3FileID, FileIDDict]],
    ],
    sqlalchemy_async_engine: AsyncEngine,
):
    project, list_of_files = project_with_seeded_files
    project_name_with_slashes = "soméà$èq¨thing with/ slas/h/es/"
    node_name_with_non_ascii = "my node / is not ascii: éàèù"
    # adjust project to contain "difficult" characters
    async with sqlalchemy_async_engine.begin() as conn:
        await conn.execute(
            sa.update(projects).where(projects.c.uuid == project["uuid"]).values(name=project_name_with_slashes)
        )
        # Update node label via projects_nodes table
        assert len(project["workbench"]) == 1
        node_id = next(iter(project["workbench"]))
        await conn.execute(
            sa.update(projects_nodes)
            .where((projects_nodes.c.project_uuid == project["uuid"]) & (projects_nodes.c.node_id == node_id))
            .values(label=node_name_with_non_ascii)
        )

    # ls the root
    file_filter = None
    expected_paths = [(Path(project["uuid"]), False)]

    page_of_paths = await _assert_list_paths(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name=product_name,
        file_filter=file_filter,
        expected_paths=expected_paths,
    )

    assert page_of_paths.items[0].display_path == Path(quote(project_name_with_slashes, safe="")), (
        "display path parts should be url encoded"
    )

    # ls the nodes to ensure / is still there between project and node
    file_filter = Path(project["uuid"])
    expected_paths = sorted(
        ((file_filter / node_key, False) for node_key in project["workbench"]),
        key=lambda x: x[0],
    )
    assert len(expected_paths) == 1, "test configuration problem"
    page_of_paths = await _assert_list_paths(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name=product_name,
        file_filter=file_filter,
        expected_paths=expected_paths,
    )
    assert page_of_paths.items[0].display_path == Path(quote(project_name_with_slashes, safe="")) / quote(
        node_name_with_non_ascii, safe=""
    ), "display path parts should be url encoded"

    # ls in the node workspace
    selected_node_id = NodeID(random.choice(list(project["workbench"])))  # noqa: S311
    selected_node_s3_keys = [Path(s3_object_id) for s3_object_id in list_of_files[selected_node_id]]
    workspace_file_filter = file_filter / f"{selected_node_id}" / "workspace"
    expected_paths = _filter_and_group_paths_one_level_deeper(selected_node_s3_keys, workspace_file_filter)
    await _assert_list_paths(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name=product_name,
        file_filter=workspace_file_filter,
        expected_paths=expected_paths,
        check_total=False,
    )

    # ls in until we get to some files
    while selected_subfolders := [p for p in expected_paths if p[1] is False]:
        selected_path_filter = random.choice(selected_subfolders)  # noqa: S311
        expected_paths = _filter_and_group_paths_one_level_deeper(selected_node_s3_keys, selected_path_filter[0])
        page_of_paths = await _assert_list_paths(
            initialized_app,
            client,
            location_id,
            user_id,
            product_name=product_name,
            file_filter=selected_path_filter[0],
            expected_paths=expected_paths,
            check_total=False,
        )

        expected_display_path = "/".join(
            [
                quote(project_name_with_slashes, safe=""),
                quote(node_name_with_non_ascii, safe=""),
                *(expected_paths[0][0].parts[2:]),
            ],
        )
        assert page_of_paths.items[0].display_path == Path(expected_display_path), (
            "display path parts should be url encoded"
        )


async def _assert_compute_path_size(
    initialized_app: FastAPI,
    client: httpx2.AsyncClient,
    location_id: LocationID,
    user_id: UserID,
    product_name: ProductName,
    *,
    path: Path,
    expected_total_size: int,
) -> ByteSize:
    url = url_from_operation_id(
        client,
        initialized_app,
        "compute_path_size",
        location_id=f"{location_id}",
        path=f"{path}",
    ).with_query(user_id=user_id, product_name=product_name)
    response = await client.post(f"{url}")

    received, _ = assert_status(
        response,
        status.HTTP_200_OK,
        PathTotalSizeCreate,
    )
    assert received
    assert received.path == path
    assert received.size == expected_total_size
    return received.size


@pytest.mark.parametrize(
    "location_id",
    [SimcoreS3DataManager.get_location_id()],
    ids=[SimcoreS3DataManager.get_location_name()],
    indirect=True,
)
@pytest.mark.parametrize(
    "project_params",
    [
        ProjectWithFilesParams(
            num_nodes=5,
            allowed_file_sizes=(TypeAdapter(ByteSize).validate_python("1b"),),
            workspace_files_count=10,
        )
    ],
    ids=str,
)
async def test_path_compute_size(
    initialized_app: FastAPI,
    client: httpx2.AsyncClient,
    location_id: LocationID,
    user_id: UserID,
    product_name: ProductName,
    project_with_seeded_files: tuple[
        dict[str, Any],
        dict[NodeID, dict[SimcoreS3FileID, FileIDDict]],
    ],
    project_params: ProjectWithFilesParams,
):
    assert len(project_params.allowed_file_sizes) == 1, (
        "test preconditions are not filled! allowed file sizes should have only 1 option for this test"
    )
    project, list_of_files = project_with_seeded_files

    total_num_files = sum(len(files_in_node) for files_in_node in list_of_files.values())

    # get size of a full project
    expected_total_size = project_params.allowed_file_sizes[0] * total_num_files
    path = Path(project["uuid"])
    await _assert_compute_path_size(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name,
        path=path,
        expected_total_size=expected_total_size,
    )

    # get size of one of the nodes
    selected_node_id = NodeID(random.choice(list(project["workbench"])))  # noqa: S311
    path = Path(project["uuid"]) / f"{selected_node_id}"
    selected_node_s3_keys = [Path(s3_object_id) for s3_object_id in list_of_files[selected_node_id]]
    expected_total_size = project_params.allowed_file_sizes[0] * len(selected_node_s3_keys)
    await _assert_compute_path_size(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name,
        path=path,
        expected_total_size=expected_total_size,
    )

    # get size of the outputs of one of the nodes
    path = Path(project["uuid"]) / f"{selected_node_id}" / "outputs"
    selected_node_s3_keys = [
        Path(s3_object_id) for s3_object_id in list_of_files[selected_node_id] if s3_object_id.startswith(f"{path}")
    ]
    expected_total_size = project_params.allowed_file_sizes[0] * len(selected_node_s3_keys)
    await _assert_compute_path_size(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name,
        path=path,
        expected_total_size=expected_total_size,
    )

    # get size of workspace in one of the nodes (this is semi-cached in the DB)
    path = Path(project["uuid"]) / f"{selected_node_id}" / "workspace"
    selected_node_s3_keys = [
        Path(s3_object_id) for s3_object_id in list_of_files[selected_node_id] if s3_object_id.startswith(f"{path}")
    ]
    expected_total_size = project_params.allowed_file_sizes[0] * len(selected_node_s3_keys)
    workspace_total_size = await _assert_compute_path_size(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name,
        path=path,
        expected_total_size=expected_total_size,
    )

    # get size of folders inside the workspace
    folders_inside_workspace = [
        p[0] for p in _filter_and_group_paths_one_level_deeper(selected_node_s3_keys, path) if p[1] is False
    ]
    accumulated_subfolder_size = 0
    for workspace_subfolder in folders_inside_workspace:
        selected_node_s3_keys = [
            Path(s3_object_id)
            for s3_object_id in list_of_files[selected_node_id]
            if s3_object_id.startswith(f"{workspace_subfolder}")
        ]
        expected_total_size = project_params.allowed_file_sizes[0] * len(selected_node_s3_keys)
        accumulated_subfolder_size += await _assert_compute_path_size(
            initialized_app,
            client,
            location_id,
            user_id,
            product_name,
            path=workspace_subfolder,
            expected_total_size=expected_total_size,
        )

    assert workspace_total_size == accumulated_subfolder_size


@pytest.mark.parametrize(
    "location_id",
    [SimcoreS3DataManager.get_location_id()],
    ids=[SimcoreS3DataManager.get_location_name()],
    indirect=True,
)
@pytest.mark.parametrize(
    "project_params",
    [
        ProjectWithFilesParams(
            num_nodes=5,
            allowed_file_sizes=(TypeAdapter(ByteSize).validate_python("1b"),),
            workspace_files_count=10,
        )
    ],
    ids=str,
)
@pytest.mark.regression
async def test_path_compute_size_with_file_currently_uploading(
    initialized_app: FastAPI,
    client: httpx2.AsyncClient,
    location_id: LocationID,
    user_id: UserID,
    product_name: ProductName,
    project_with_seeded_files: tuple[
        dict[str, Any],
        dict[NodeID, dict[SimcoreS3FileID, FileIDDict]],
    ],
    project_params: ProjectWithFilesParams,
):
    """compute_path_size serves committed sizes while uploads are in flight

    A file whose first upload is in flight has no committed version, so it reports size 0
    and stays out of its parent path's total. A file whose re-upload is in flight keeps
    reporting the size it committed.

    Before https://github.com/ITISFoundation/osparc-simcore/pull/9949, the
    request on an uploading file's path raised S3KeyNotFoundError (HTTP 404).
    """
    assert len(project_params.allowed_file_sizes) == 1, (
        "test preconditions are not filled! allowed file sizes should have only 1 option for this test"
    )
    project, list_of_files = project_with_seeded_files
    single_file_size = project_params.allowed_file_sizes[0]
    all_file_ids = [file_id for files_in_node in list_of_files.values() for file_id in files_in_node]
    node_id = next(iter(list_of_files))
    first_upload_file_id = TypeAdapter(SimcoreS3FileID).validate_python(
        f"{project['uuid']}/{node_id}/file_currently_uploading.file"
    )
    reuploaded_file_id = all_file_ids[0]

    async def _start_upload(file_id: SimcoreS3FileID) -> None:
        url = url_from_operation_id(
            client,
            initialized_app,
            "upload_file",
            location_id=f"{location_id}",
            file_id=file_id,
        ).with_query(user_id=user_id, product_name=product_name, file_size=f"{int(single_file_size)}")
        response = await client.put(f"{url}")
        assert_status(response, status.HTTP_200_OK, FileUploadSchema)

    await _start_upload(first_upload_file_id)
    await _start_upload(reuploaded_file_id)

    await _assert_compute_path_size(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name,
        path=Path(project["uuid"]),
        expected_total_size=single_file_size * len(all_file_ids),
    )

    await _assert_compute_path_size(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name,
        path=Path(first_upload_file_id),
        expected_total_size=0,
    )

    await _assert_compute_path_size(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name,
        path=Path(reuploaded_file_id),
        expected_total_size=single_file_size,
    )


async def test_path_compute_size_inexistent_path(
    initialized_app: FastAPI,
    client: httpx2.AsyncClient,
    location_id: LocationID,
    user_id: UserID,
    product_name: ProductName,
    faker: Faker,
    fake_datcore_tokens: tuple[str, str],
):
    await _assert_compute_path_size(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name=product_name,
        path=Path(faker.file_path(absolute=False)),
        expected_total_size=0,
    )


@pytest.mark.parametrize(
    "location_id",
    [SimcoreS3DataManager.get_location_id()],
    ids=[SimcoreS3DataManager.get_location_name()],
    indirect=True,
)
@pytest.mark.parametrize(
    "project_params",
    [
        ProjectWithFilesParams(
            num_nodes=2,
            allowed_file_sizes=(TypeAdapter(ByteSize).validate_python("1b"),),
            workspace_files_count=5,
        )
    ],
    ids=str,
)
async def test_list_paths_filters_by_product(
    initialized_app: FastAPI,
    client: httpx2.AsyncClient,
    location_id: LocationID,
    user_id: UserID,
    create_product: Callable[..., Awaitable[dict[str, Any]]],
    project_with_seeded_files_factory: Callable[
        [ProjectWithFilesParams, dict[str, Any]],
        Awaitable[tuple[dict[str, Any], dict[NodeID, dict[SimcoreS3FileID, FileIDDict]]]],
    ],
    project_params: ProjectWithFilesParams,
    faker: Faker,
):
    """Test that file listings are scoped to the correct product.

    Creates 2 projects connected to 2 different products, uploads files to both,
    and verifies that listing paths for one product only returns files from that product.
    """
    # Create two different product names
    product_1 = await create_product(name=faker.word())
    product_2 = await create_product(name=faker.word())

    # Create project 1 with product 1
    project_1, _ = await project_with_seeded_files_factory(project_params, product_1["name"])

    # Create project 2 with product 2
    project_2, _ = await project_with_seeded_files_factory(project_params, product_2["name"])

    # List paths for product 1 - should only see project 1
    expected_paths_product_1 = [(Path(project_1["uuid"]), False)]
    await _assert_list_paths(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name=product_1["name"],
        file_filter=None,
        expected_paths=expected_paths_product_1,
    )

    # List paths for product 2 - should only see project 2
    expected_paths_product_2 = [(Path(project_2["uuid"]), False)]
    await _assert_list_paths(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name=product_2["name"],
        file_filter=None,
        expected_paths=expected_paths_product_2,
    )

    # Verify that listing for product 1 does NOT include project 2
    page = await _assert_list_paths(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name=product_1["name"],
        file_filter=None,
        expected_paths=expected_paths_product_1,
    )
    assert all(item.path != Path(project_2["uuid"]) for item in page.items), (
        "Product 1 listing should not contain project 2"
    )

    # Verify that listing for product 2 does NOT include project 1
    page = await _assert_list_paths(
        initialized_app,
        client,
        location_id,
        user_id,
        product_name=product_2["name"],
        file_filter=None,
        expected_paths=expected_paths_product_2,
    )
    assert all(item.path != Path(project_1["uuid"]) for item in page.items), (
        "Product 2 listing should not contain project 1"
    )
