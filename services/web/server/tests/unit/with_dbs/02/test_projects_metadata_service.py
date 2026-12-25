# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Final

import pytest
from aiohttp.test_utils import TestClient
from common_library.users_enums import UserRole
from faker import Faker
from models_library.products import ProductName
from models_library.projects import ProjectID
from models_library.users import UserID
from pytest_simcore.helpers.webserver_projects import NewProject
from pytest_simcore.helpers.webserver_users import UserInfoDict
from simcore_postgres_database.models.projects import projects
from simcore_postgres_database.models.projects_metadata import projects_metadata
from simcore_service_webserver.db.plugin import get_asyncpg_engine
from simcore_service_webserver.projects._metadata_service import (
    batch_get_project_custom_metadata_for_user,
    set_project_custom_metadata,
)
from simcore_service_webserver.projects.exceptions import (
    ProjectCustomMetadataCorruptedError,
    ProjectInvalidRightsError,
    ProjectNotFoundError,
)
from simcore_service_webserver.projects.models import ProjectDict
from sqlalchemy.dialects import postgresql

pytest_simcore_core_services_selection = [
    "postgres",
    "redis",
    "rabbit",
]


@pytest.fixture
def user_role() -> UserRole:
    return UserRole.USER


@pytest.fixture
async def second_project(
    client: TestClient,
    logged_user: UserInfoDict,
    tests_data_dir: Path,
    osparc_product_name: ProductName,
    fake_project: ProjectDict,
) -> AsyncIterator[ProjectDict]:
    assert client.app
    async with NewProject(
        {**fake_project, "uuid": None},
        client.app,
        user_id=logged_user["id"],
        product_name=osparc_product_name,
        tests_data_dir=tests_data_dir,
    ) as project:
        yield project


_ILLEGAL_CUSTOM_METADATA: Final[dict[str, Any]] = {"nested": ["not", "allowed"]}


async def _store_illegal_custom_metadata(client: TestClient, project_uuid: ProjectID, custom: Any) -> None:
    """Writes a raw custom payload directly, bypassing app validation."""
    assert client.app
    stmt = (
        postgresql.insert(projects_metadata)
        .values(project_uuid=f"{project_uuid}", custom=custom)
        .on_conflict_do_update(
            index_elements=[projects_metadata.c.project_uuid],
            set_={"custom": custom},
        )
    )
    engine = get_asyncpg_engine(client.app)
    async with engine.begin() as conn:
        await conn.execute(stmt)


async def test_batch_get_project_custom_metadata_for_user_empty_list(
    client: TestClient,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
):
    assert client.app
    result = await batch_get_project_custom_metadata_for_user(
        client.app,
        user_id=UserID(logged_user["id"]),
        project_uuids=[],
    )
    assert result == {}


async def test_batch_get_project_custom_metadata_for_user_single_project(
    client: TestClient,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
):
    assert client.app
    user_id = UserID(logged_user["id"])
    project_uuid = ProjectID(user_project["uuid"])

    custom = {"key": "value", "number": 42}
    await set_project_custom_metadata(client.app, user_id, project_uuid, custom)

    result = await batch_get_project_custom_metadata_for_user(
        client.app,
        user_id=user_id,
        project_uuids=[project_uuid],
    )
    assert result == {project_uuid: custom}


async def test_batch_get_project_custom_metadata_for_user_multiple_projects(
    client: TestClient,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
    second_project: ProjectDict,
):
    assert client.app
    user_id = UserID(logged_user["id"])
    project_uuid_1 = ProjectID(user_project["uuid"])
    project_uuid_2 = ProjectID(second_project["uuid"])

    custom_1 = {"label": "first", "x": 1}
    custom_2 = {"label": "second", "x": 2}
    await set_project_custom_metadata(client.app, user_id, project_uuid_1, custom_1)
    await set_project_custom_metadata(client.app, user_id, project_uuid_2, custom_2)

    result = await batch_get_project_custom_metadata_for_user(
        client.app,
        user_id=user_id,
        project_uuids=[project_uuid_1, project_uuid_2],
    )
    assert result == {project_uuid_1: custom_1, project_uuid_2: custom_2}


async def test_batch_get_project_custom_metadata_for_user_no_metadata_returns_empty_dicts(
    client: TestClient,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
    second_project: ProjectDict,
):
    assert client.app
    user_id = UserID(logged_user["id"])
    project_uuid_1 = ProjectID(user_project["uuid"])
    project_uuid_2 = ProjectID(second_project["uuid"])

    result = await batch_get_project_custom_metadata_for_user(
        client.app,
        user_id=user_id,
        project_uuids=[project_uuid_1, project_uuid_2],
    )
    assert result == {project_uuid_1: {}, project_uuid_2: {}}


async def test_batch_get_project_custom_metadata_for_user_not_owned_project(
    client: TestClient,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
    faker: Faker,
):
    assert client.app
    other_user_id = UserID(faker.pyint(min_value=9000, max_value=99999))
    project_uuid = ProjectID(user_project["uuid"])

    with pytest.raises(ProjectInvalidRightsError):
        await batch_get_project_custom_metadata_for_user(
            client.app,
            user_id=other_user_id,
            project_uuids=[project_uuid],
        )


async def test_batch_get_project_custom_metadata_for_user_nonexistent_project(
    client: TestClient,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
    faker: Faker,
):
    assert client.app
    user_id = UserID(logged_user["id"])
    nonexistent_uuid = ProjectID(faker.uuid4())

    with pytest.raises(ProjectNotFoundError):
        await batch_get_project_custom_metadata_for_user(
            client.app,
            user_id=user_id,
            project_uuids=[nonexistent_uuid],
        )


async def test_batch_get_project_custom_metadata_for_user_mixed_batch_raises_first_offender(
    client: TestClient,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
    faker: Faker,
):
    assert client.app
    user_id = UserID(logged_user["id"])
    project_uuid = ProjectID(user_project["uuid"])
    nonexistent_uuid = ProjectID(faker.uuid4())
    other_user_id = UserID(faker.pyint(min_value=9000, max_value=99999))

    # a valid project before the offender does not hide it
    with pytest.raises(ProjectNotFoundError):
        await batch_get_project_custom_metadata_for_user(
            client.app,
            user_id=user_id,
            project_uuids=[project_uuid, nonexistent_uuid],
        )

    # the first offender in request order determines the error
    with pytest.raises(ProjectInvalidRightsError):
        await batch_get_project_custom_metadata_for_user(
            client.app,
            user_id=other_user_id,
            project_uuids=[project_uuid, nonexistent_uuid],
        )


async def test_batch_get_project_custom_metadata_for_user_ownerless_project_raises_not_found(
    client: TestClient,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
):
    assert client.app
    # prj_owner is nullable; an owner-less project must not expose its metadata
    engine = get_asyncpg_engine(client.app)
    async with engine.begin() as conn:
        await conn.execute(projects.update().where(projects.c.uuid == user_project["uuid"]).values(prj_owner=None))

    with pytest.raises(ProjectNotFoundError):
        await batch_get_project_custom_metadata_for_user(
            client.app,
            user_id=UserID(logged_user["id"]),
            project_uuids=[ProjectID(user_project["uuid"])],
        )


async def test_batch_get_project_custom_metadata_for_user_not_owned_with_illegal_metadata_raises_corrupted_error(
    client: TestClient,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
    faker: Faker,
):
    assert client.app
    # corrupt stored metadata is a technical error raised by the read itself,
    # ahead of the ownership check
    other_user_id = UserID(faker.pyint(min_value=9000, max_value=99999))
    project_uuid = ProjectID(user_project["uuid"])
    await _store_illegal_custom_metadata(client, project_uuid, _ILLEGAL_CUSTOM_METADATA)

    with pytest.raises(ProjectCustomMetadataCorruptedError):
        await batch_get_project_custom_metadata_for_user(
            client.app,
            user_id=other_user_id,
            project_uuids=[project_uuid],
        )


async def test_batch_get_project_custom_metadata_for_user_illegal_metadata_before_missing_raises_corrupted_error(
    client: TestClient,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
    faker: Faker,
):
    assert client.app
    # the read validates all rows, so corrupt metadata surfaces even when a
    # missing project would be the first offender in request order
    user_id = UserID(logged_user["id"])
    project_uuid = ProjectID(user_project["uuid"])
    nonexistent_uuid = ProjectID(faker.uuid4())
    await _store_illegal_custom_metadata(client, project_uuid, _ILLEGAL_CUSTOM_METADATA)

    with pytest.raises(ProjectCustomMetadataCorruptedError):
        await batch_get_project_custom_metadata_for_user(
            client.app,
            user_id=user_id,
            project_uuids=[nonexistent_uuid, project_uuid],
        )


async def test_batch_get_project_custom_metadata_for_user_falsy_illegal_metadata_raises_corrupted_error(
    client: TestClient,
    logged_user: UserInfoDict,
    user_project: ProjectDict,
):
    assert client.app
    # a falsy payload stored as custom (e.g. an empty list) is illegal and must
    # fail validation, not come back as empty metadata
    await _store_illegal_custom_metadata(client, ProjectID(user_project["uuid"]), [])

    with pytest.raises(ProjectCustomMetadataCorruptedError):
        await batch_get_project_custom_metadata_for_user(
            client.app,
            user_id=UserID(logged_user["id"]),
            project_uuids=[ProjectID(user_project["uuid"])],
        )
