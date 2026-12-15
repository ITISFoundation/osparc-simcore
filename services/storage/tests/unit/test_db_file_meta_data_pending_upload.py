# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument

import datetime as dt
from collections.abc import AsyncIterator, Awaitable, Callable
from uuid import uuid4

import pytest
import sqlalchemy as sa
from faker import Faker
from models_library.api_schemas_storage.storage_schemas import UNDEFINED_SIZE
from models_library.users import UserID
from simcore_postgres_database.storage_models import (
    file_meta_data,
    file_meta_data_pending_upload,
)
from simcore_service_storage.exceptions.errors import PendingUploadNotFoundError
from simcore_service_storage.models import FileMetaData, FileMetaDataAtDB
from simcore_service_storage.modules.db.file_meta_data import FileMetaDataRepository
from simcore_service_storage.modules.db.file_meta_data_pending_upload import (
    PendingUploadRepository,
)
from simcore_service_storage.simcore_s3_dsm import SimcoreS3DataManager
from sqlalchemy.ext.asyncio import AsyncEngine

pytest_simcore_core_services_selection = ["postgres"]


@pytest.fixture
def pending_upload_repository(sqlalchemy_async_engine: AsyncEngine) -> PendingUploadRepository:
    return PendingUploadRepository.instance(sqlalchemy_async_engine)


@pytest.fixture
async def create_file_meta_data_row(
    sqlalchemy_async_engine: AsyncEngine, other_user_id: UserID
) -> AsyncIterator[Callable[[], Awaitable[str]]]:
    # FileMetaDataAtDB validation in FileMetaDataRepository needs the full row
    created: list[str] = []

    async def _create() -> str:
        file_id = f"{uuid4()}/{uuid4()}/file.dat"
        fmd = FileMetaData.from_simcore_node(
            user_id=other_user_id,
            file_id=file_id,
            bucket="simcore-testing-bucket",
            location_id=SimcoreS3DataManager.get_location_id(),
            location_name=SimcoreS3DataManager.get_location_name(),
            sha256_checksum=None,
            file_size=UNDEFINED_SIZE,
            is_directory=False,
            project_id=None,
        )
        async with sqlalchemy_async_engine.begin() as conn:
            await conn.execute(file_meta_data.insert().values(**FileMetaDataAtDB.model_validate(fmd).model_dump()))
        created.append(file_id)
        return file_id

    yield _create

    async with sqlalchemy_async_engine.begin() as conn:
        await conn.execute(file_meta_data.delete().where(file_meta_data.c.file_id.in_(created)))


async def _count_pending_rows(repository: PendingUploadRepository, file_id: str) -> int:
    async with repository.db_engine.connect() as conn:
        return (
            await conn.scalar(
                sa.select(sa.func.count())
                .select_from(file_meta_data_pending_upload)
                .where(file_meta_data_pending_upload.c.file_id == file_id)
            )
            or 0
        )


async def test_upsert_then_get_returns_the_pending_upload(
    pending_upload_repository: PendingUploadRepository,
    create_file_meta_data_row: Callable[[], Awaitable[str]],
    faker: Faker,
):
    file_id = await create_file_meta_data_row()
    uploaded = await pending_upload_repository.upsert(
        file_id=file_id,
        upload_id=faker.uuid4(),
        expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(hours=1),
        sha256_checksum=faker.sha256(),
    )

    fetched = await pending_upload_repository.get(file_id=file_id)
    assert fetched == uploaded


async def test_upsert_twice_keeps_one_row_with_the_second_values(
    pending_upload_repository: PendingUploadRepository,
    create_file_meta_data_row: Callable[[], Awaitable[str]],
    faker: Faker,
):
    file_id = await create_file_meta_data_row()
    first_expires_at = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
    await pending_upload_repository.upsert(
        file_id=file_id,
        upload_id=faker.uuid4(),
        expires_at=first_expires_at,
        sha256_checksum=faker.sha256(),
    )

    second_upload_id = faker.uuid4()
    second_expires_at = dt.datetime.now(dt.UTC) + dt.timedelta(hours=2)
    second_checksum = faker.sha256()
    second = await pending_upload_repository.upsert(
        file_id=file_id,
        upload_id=second_upload_id,
        expires_at=second_expires_at,
        sha256_checksum=second_checksum,
    )

    fetched = await pending_upload_repository.get(file_id=file_id)
    assert fetched == second
    assert fetched.upload_id == f"{second_upload_id}"
    assert fetched.expires_at == second_expires_at
    assert fetched.sha256_checksum == second_checksum
    assert await _count_pending_rows(pending_upload_repository, file_id) == 1


async def test_get_unknown_file_id_raises(
    pending_upload_repository: PendingUploadRepository,
):
    with pytest.raises(PendingUploadNotFoundError):
        await pending_upload_repository.get(file_id=f"{uuid4()}/{uuid4()}/file.dat")


async def test_delete_removes_the_pending_upload(
    pending_upload_repository: PendingUploadRepository,
    create_file_meta_data_row: Callable[[], Awaitable[str]],
    faker: Faker,
):
    file_id = await create_file_meta_data_row()
    await pending_upload_repository.upsert(
        file_id=file_id,
        upload_id=faker.uuid4(),
        expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(hours=1),
        sha256_checksum=None,
    )

    await pending_upload_repository.delete(file_id=file_id)

    with pytest.raises(PendingUploadNotFoundError):
        await pending_upload_repository.get(file_id=file_id)


async def test_delete_without_pending_upload_succeeds(
    pending_upload_repository: PendingUploadRepository,
):
    await pending_upload_repository.delete(file_id=f"{uuid4()}/{uuid4()}/file.dat")


async def test_list_expired_returns_only_rows_past_their_expires_at(
    pending_upload_repository: PendingUploadRepository,
    create_file_meta_data_row: Callable[[], Awaitable[str]],
    faker: Faker,
):
    now = dt.datetime.now(dt.UTC)
    expired_file_ids = set()
    for offset_s in (-2, -1):
        file_id = await create_file_meta_data_row()
        expired_file_ids.add(file_id)
        await pending_upload_repository.upsert(
            file_id=file_id,
            upload_id=None,
            expires_at=now + dt.timedelta(seconds=offset_s),
            sha256_checksum=None,
        )
    not_expired_file_id = await create_file_meta_data_row()
    await pending_upload_repository.upsert(
        file_id=not_expired_file_id,
        upload_id=faker.uuid4(),
        expires_at=now + dt.timedelta(hours=1),
        sha256_checksum=None,
    )
    # boundary: expires_at exactly equal to `now` is NOT expired (strict `<` in list_expired)
    boundary_file_id = await create_file_meta_data_row()
    await pending_upload_repository.upsert(
        file_id=boundary_file_id,
        upload_id=None,
        expires_at=now,
        sha256_checksum=None,
    )

    expired = await pending_upload_repository.list_expired(now=now)

    assert {row.file_id for row in expired} == expired_file_ids
    assert boundary_file_id not in {row.file_id for row in expired}


async def test_deleting_the_file_meta_data_row_deletes_the_pending_upload(
    sqlalchemy_async_engine: AsyncEngine,
    pending_upload_repository: PendingUploadRepository,
    create_file_meta_data_row: Callable[[], Awaitable[str]],
    faker: Faker,
):
    """The FK ON DELETE CASCADE removes the pending row with the committed row."""
    file_id = await create_file_meta_data_row()
    await pending_upload_repository.upsert(
        file_id=file_id,
        upload_id=faker.uuid4(),
        expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(hours=1),
        sha256_checksum=None,
    )

    deleted = await FileMetaDataRepository.instance(sqlalchemy_async_engine).delete(file_ids=[file_id], recursive=False)

    assert [fmd.file_id for fmd in deleted] == [file_id]
    with pytest.raises(PendingUploadNotFoundError):
        await pending_upload_repository.get(file_id=file_id)
