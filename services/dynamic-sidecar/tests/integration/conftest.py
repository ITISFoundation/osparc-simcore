# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument

from collections.abc import AsyncIterable, Iterable
from typing import cast

import aioboto3
import pytest
import sqlalchemy as sa
from aiobotocore.session import ClientCreatorContext
from botocore.client import Config
from models_library.api_schemas_storage.storage_schemas import S3BucketName
from models_library.projects import ProjectID
from models_library.users import UserID
from pydantic import TypeAdapter
from pytest_mock import MockerFixture
from pytest_simcore.helpers.faker_factories import random_project, random_user
from pytest_simcore.helpers.postgres_tools import sync_insert_and_get_row_lifespan
from pytest_simcore.helpers.storage import replace_storage_endpoint
from settings_library.s3 import S3Settings
from simcore_postgres_database.models.projects import projects
from simcore_postgres_database.models.users import users
from types_aiobotocore_s3 import S3Client
from yarl import URL

pytest_plugins = [
    "pytest_simcore.asyncio_event_loops",
    "pytest_simcore.logging",
    "pytest_simcore.postgres_service",
    "pytest_simcore.simcore_storage_service",
    "pytest_simcore.rabbit_service",
]


@pytest.fixture(scope="module")
def postgres_db(postgres_live_stack_db: sa.engine.Engine) -> sa.engine.Engine:
    """Shadows the template-clone `postgres_db` from `pytest_simcore.postgres_service`
    with the in-place + teardown-reset variant required by live-stack integration
    tests, see `pytest_simcore.postgres_live_stack_service`.
    """
    return postgres_live_stack_db


@pytest.fixture
def user_id(postgres_db: sa.engine.Engine) -> Iterable[UserID]:
    # inject user in db

    # NOTE: Ideally this (and next fixture) should be done via webserver API but at this point
    # in time, the webserver service would bring more dependencies to other services
    # which would turn this test too complex.

    # pylint: disable=no-value-for-parameter
    with sync_insert_and_get_row_lifespan(  # pylint:disable=contextmanager-generator-missing-cleanup
        postgres_db,
        table=users,
        values=random_user(
            name="test",
        ),
        pk_col=users.c.id,
    ) as user_row:
        yield user_row["id"]


@pytest.fixture
def project_id(user_id: UserID, postgres_db: sa.engine.Engine) -> Iterable[ProjectID]:
    # inject project for user in db. This will give user_id, the full project's ownership

    # pylint: disable=no-value-for-parameter
    stmt = projects.insert().values(**random_project(prj_owner=user_id)).returning(projects.c.uuid)
    with postgres_db.connect() as conn:
        result = conn.execute(stmt)
        row = result.first()
        assert row
        prj_uuid = row.uuid

    yield prj_uuid

    with postgres_db.connect() as conn:
        conn.execute(projects.delete().where(projects.c.uuid == prj_uuid))


@pytest.fixture
def simcore_storage_service(mocker: MockerFixture, storage_endpoint: URL) -> None:
    # NOTE: Mock to ensure container IP agrees with host IP when testing
    assert storage_endpoint.host
    assert storage_endpoint.port
    mocker.patch(
        "simcore_sdk.node_ports_common._filemanager_utils._get_https_link_if_storage_secure",
        replace_storage_endpoint(storage_endpoint.host, storage_endpoint.port),
    )


@pytest.fixture
def s3_settings(s3_storage_settings: S3Settings) -> S3Settings:
    """The live RustFS settings, the same the sidecar reads from its env"""
    return s3_storage_settings


@pytest.fixture
def bucket_name(s3_settings: S3Settings) -> S3BucketName:
    return TypeAdapter(S3BucketName).validate_python(s3_settings.S3_BUCKET_NAME)


@pytest.fixture
async def s3_client(s3_settings: S3Settings) -> AsyncIterable[S3Client]:
    session = aioboto3.Session()
    session_client = session.client(
        "s3",
        endpoint_url=f"{s3_settings.S3_ENDPOINT}",
        aws_access_key_id=s3_settings.S3_ACCESS_KEY.get_secret_value(),
        aws_secret_access_key=s3_settings.S3_SECRET_KEY.get_secret_value(),
        region_name=s3_settings.S3_REGION,
        config=Config(signature_version="s3v4"),
    )
    assert isinstance(session_client, ClientCreatorContext)  # nosec
    async with session_client as client:
        client = cast(S3Client, client)
        yield client
