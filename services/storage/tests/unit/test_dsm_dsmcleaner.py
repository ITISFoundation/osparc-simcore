# pylint: disable=no-member
# pylint: disable=no-name-in-module
# pylint: disable=redefined-outer-name
# pylint: disable=too-many-arguments
# pylint: disable=too-many-branches
# pylint: disable=unused-argument
# pylint: disable=unused-variable

import asyncio
import datetime as dt
import urllib.parse
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Final

import pytest
from aws_library.s3 import MultiPartUploadLinks, SimcoreS3API
from faker import Faker
from models_library.api_schemas_storage.storage_schemas import LinkType
from models_library.basic_types import SHA256Str
from models_library.projects_nodes_io import (
    LocationID,
    SimcoreS3DirectoryID,
    SimcoreS3FileID,
)
from models_library.users import UserID
from pydantic import ByteSize, TypeAdapter
from pytest_mock import MockerFixture
from pytest_simcore.helpers.faker_factories import deterministic_faker
from pytest_simcore.helpers.parametrizations import byte_size_ids
from pytest_simcore.helpers.s3 import upload_file_to_presigned_link
from pytest_simcore.helpers.storage_utils_file_meta_data import (
    expire_pending_upload_in_db,
    get_pending_upload_in_db,
)
from simcore_postgres_database.storage_models import (
    file_meta_data as file_meta_data_table,
)
from simcore_service_storage.exceptions.errors import (
    FileAccessRightError,
    FileMetaDataNotFoundError,
)
from simcore_service_storage.models import FileMetaData, FileMetaDataAtDB, S3BucketName, UploadID
from simcore_service_storage.modules.db.file_meta_data import FileMetaDataRepository
from simcore_service_storage.simcore_s3_dsm import SimcoreS3DataManager
from sqlalchemy.ext.asyncio import AsyncEngine

pytest_simcore_core_services_selection = ["postgres", "rabbit"]
pytest_simcore_ops_services_selection = ["adminer"]

_faker: Faker = Faker()

# fake values in @pytest.mark.parametrize must be worker-identical (see deterministic_faker)
_collection_faker: Faker = deterministic_faker()


@pytest.fixture
def simcore_directory_id(simcore_file_id: SimcoreS3FileID) -> SimcoreS3FileID:
    return TypeAdapter(SimcoreS3FileID).validate_python(SimcoreS3DirectoryID.from_simcore_s3_object(simcore_file_id))


@pytest.mark.parametrize(
    "file_size",
    [
        TypeAdapter(ByteSize).validate_python("1.5Mib"),
    ],
    ids=byte_size_ids,
)
@pytest.mark.parametrize(
    "link_type, is_directory",
    [
        # NOTE: directories are handled only as LinkType.S3
        (LinkType.S3, True),
        (LinkType.S3, False),
        (LinkType.PRESIGNED, False),
    ],
)
@pytest.mark.parametrize("checksum", [None, _collection_faker.sha256()], ids=str)
async def test_regression_collaborator_creates_file_upload_links(  # pylint:disable=too-many-positional-arguments
    disable_all_dsm_cleaner_tasks: None,
    sqlalchemy_async_engine: AsyncEngine,
    simcore_s3_dsm: SimcoreS3DataManager,
    simcore_file_id: SimcoreS3FileID,
    simcore_directory_id: SimcoreS3FileID,
    user_id: UserID,
    link_type: LinkType,
    file_size: ByteSize,
    is_directory: bool,
    storage_s3_client: SimcoreS3API,
    storage_s3_bucket: S3BucketName,
    checksum: SHA256Str | None,
    collaborator_id: UserID,
    share_with_collaborator: Callable[[], Awaitable[None]],
):
    file_or_directory_id = simcore_directory_id if is_directory else simcore_file_id

    await simcore_s3_dsm.create_file_upload_links(
        user_id,
        file_or_directory_id,
        link_type,
        file_size,
        sha256_checksum=checksum,
        is_directory=is_directory,
    )

    # collaborators don't have access
    with pytest.raises(FileAccessRightError):
        await simcore_s3_dsm.create_file_upload_links(
            collaborator_id,
            file_or_directory_id,
            link_type,
            file_size,
            sha256_checksum=checksum,
            is_directory=is_directory,
        )

    await share_with_collaborator()

    # collaborator have access
    await simcore_s3_dsm.create_file_upload_links(
        collaborator_id,
        file_or_directory_id,
        link_type,
        file_size,
        sha256_checksum=checksum,
        is_directory=is_directory,
    )


@pytest.mark.parametrize(
    "file_size",
    [
        ByteSize(0),
        TypeAdapter(ByteSize).validate_python("103Mib"),
    ],
    ids=byte_size_ids,
)
@pytest.mark.parametrize(
    "link_type, is_directory",
    [
        # NOTE: directories are handled only as LinkType.S3
        (LinkType.S3, True),
        (LinkType.S3, False),
        (LinkType.PRESIGNED, False),
    ],
)
@pytest.mark.parametrize("checksum", [None, _collection_faker.sha256()])
async def test_clean_expired_uploads_deletes_expired_pending_uploads(
    disable_all_dsm_cleaner_tasks: None,
    sqlalchemy_async_engine: AsyncEngine,
    simcore_s3_dsm: SimcoreS3DataManager,
    simcore_file_id: SimcoreS3FileID,
    simcore_directory_id: SimcoreS3FileID,
    user_id: UserID,
    link_type: LinkType,
    file_size: ByteSize,
    is_directory: bool,
    storage_s3_client: SimcoreS3API,
    storage_s3_bucket: S3BucketName,
    checksum: SHA256Str | None,
):
    """In this test we create valid upload links and check that once
    expired they get properly deleted"""

    file_or_directory_id = simcore_directory_id if is_directory else simcore_file_id

    await simcore_s3_dsm.create_file_upload_links(
        user_id,
        file_or_directory_id,
        link_type,
        file_size,
        sha256_checksum=checksum,
        is_directory=is_directory,
    )
    # ensure the database is correctly set up
    file_meta_data_repo = FileMetaDataRepository.instance(sqlalchemy_async_engine)
    fmd = await file_meta_data_repo.get(file_id=file_or_directory_id)
    assert fmd
    pending_upload = await get_pending_upload_in_db(sqlalchemy_async_engine, file_id=file_or_directory_id)
    if is_directory:
        assert fmd.upload_expires_at
        assert pending_upload is None
    else:
        # a file upload keeps its in-flight state out of file_meta_data
        assert pending_upload is not None
        assert pending_upload.expires_at
        assert fmd.upload_id is None
        assert fmd.upload_expires_at is None
    upload_id = pending_upload.upload_id if pending_upload else fmd.upload_id

    # ensure we have now an upload id IF the link was presigned ONLY
    # NOTE: S3 uploads might create multipart uploads out of storage!!
    ongoing_uploads = await storage_s3_client.list_ongoing_multipart_uploads(bucket=storage_s3_bucket)
    if upload_id and link_type == LinkType.PRESIGNED:
        assert len(ongoing_uploads) == 1
    else:
        assert not ongoing_uploads
    # now run the cleaner, nothing should happen since the expiration was set to the default of 3600
    await simcore_s3_dsm.clean_expired_uploads()
    # check the entries are still the same
    assert await file_meta_data_repo.get(file_id=file_or_directory_id) == fmd
    assert await get_pending_upload_in_db(sqlalchemy_async_engine, file_id=file_or_directory_id) == pending_upload
    assert await storage_s3_client.list_ongoing_multipart_uploads(bucket=storage_s3_bucket) == ongoing_uploads

    # now expire the upload to simulate a client that never came back
    if is_directory:
        async with sqlalchemy_async_engine.begin() as conn:
            await conn.execute(
                file_meta_data_table.update()
                .where(file_meta_data_table.c.file_id == file_or_directory_id)
                .values(upload_expires_at=dt.datetime.now(dt.UTC))
            )
    else:
        await expire_pending_upload_in_db(sqlalchemy_async_engine, file_id=file_or_directory_id)
    await asyncio.sleep(5)
    await simcore_s3_dsm.clean_expired_uploads()

    # check the entries were removed
    if is_directory:
        # NOTE: an empty directory refreshes from S3 with size 0, so only its upload state is cleared
        cleaned_fmd = await file_meta_data_repo.get(file_id=file_or_directory_id)
        assert cleaned_fmd.upload_id is None
        assert cleaned_fmd.upload_expires_at is None
    else:
        with pytest.raises(FileMetaDataNotFoundError):
            await file_meta_data_repo.get(file_id=file_or_directory_id)
    assert await get_pending_upload_in_db(sqlalchemy_async_engine, file_id=file_or_directory_id) is None
    # since there is no entry waiting, this upload shall be cleaned up
    assert not await storage_s3_client.list_ongoing_multipart_uploads(bucket=storage_s3_bucket)


@pytest.mark.parametrize(
    "location_id",
    [SimcoreS3DataManager.get_location_id()],
    ids=[SimcoreS3DataManager.get_location_name()],
    indirect=True,
)
@pytest.mark.parametrize(
    "file_size",
    [
        TypeAdapter(ByteSize).validate_python("13Mib"),
    ],
    ids=byte_size_ids,
)
@pytest.mark.parametrize("link_type", [LinkType.S3, LinkType.PRESIGNED])
@pytest.mark.parametrize("checksum", [_collection_faker.sha256(), None])
async def test_clean_expired_uploads_reverts_to_last_known_version_expired_pending_uploads(
    disable_all_dsm_cleaner_tasks: None,
    upload_file: Callable[
        ...,
        Awaitable[tuple[Path, SimcoreS3FileID]],
    ],
    sqlalchemy_async_engine: AsyncEngine,
    simcore_s3_dsm: SimcoreS3DataManager,
    user_id: UserID,
    link_type: LinkType,
    file_size: ByteSize,
    storage_s3_client: SimcoreS3API,
    storage_s3_bucket: S3BucketName,
    with_versioning_enabled: None,
    checksum: SHA256Str | None,
):
    """In this test we first upload a file to have a valid entry, then we trigger
    a new upload of the VERY SAME FILE, expire it, and make sure the cleaner keeps
    the last known version of the file"""
    _file, file_id = await upload_file(
        file_size=file_size,
        file_name=_faker.file_name(),
        file_id=None,
        sha256_checksum=checksum,
    )
    file_meta_data_repo = FileMetaDataRepository.instance(sqlalchemy_async_engine)
    original_fmd = await file_meta_data_repo.get(file_id=file_id)

    # now create a new link to the VERY SAME FILE UUID
    await simcore_s3_dsm.create_file_upload_links(
        user_id,
        file_id,
        link_type,
        file_size,
        sha256_checksum=checksum,
        is_directory=False,
    )
    # the re-upload is in flight: the entry still describes the uploaded version
    started_fmd = await file_meta_data_repo.get(file_id=file_id)
    assert started_fmd.model_dump() == original_fmd.model_dump()
    pending_upload = await get_pending_upload_in_db(sqlalchemy_async_engine, file_id=file_id)
    assert pending_upload is not None
    assert pending_upload.expires_at
    # ensure we have now an upload id IF the link was presigned ONLY
    # NOTE: S3 uploads might create multipart uploads out of storage!!
    ongoing_uploads = await storage_s3_client.list_ongoing_multipart_uploads(bucket=storage_s3_bucket)
    if pending_upload.upload_id and link_type == LinkType.PRESIGNED:
        assert len(ongoing_uploads) == 1
    else:
        assert not ongoing_uploads
    # now run the cleaner, nothing should happen since the expiration was set to the default of 3600
    await simcore_s3_dsm.clean_expired_uploads()
    # check the entries are still the same
    assert await file_meta_data_repo.get(file_id=file_id) == started_fmd
    assert await get_pending_upload_in_db(sqlalchemy_async_engine, file_id=file_id) == pending_upload
    assert await storage_s3_client.list_ongoing_multipart_uploads(bucket=storage_s3_bucket) == ongoing_uploads

    # now expire the pending upload
    await expire_pending_upload_in_db(sqlalchemy_async_engine, file_id=file_id)
    await asyncio.sleep(1)
    await simcore_s3_dsm.clean_expired_uploads()

    # check the entries were reverted
    reverted_fmd = await file_meta_data_repo.get(file_id=file_id)
    assert original_fmd.model_dump(exclude={"created_at"}) == reverted_fmd.model_dump(exclude={"created_at"})
    assert await get_pending_upload_in_db(sqlalchemy_async_engine, file_id=file_id) is None
    # check the S3 content is the old file
    s3_meta_data = await storage_s3_client.get_object_metadata(bucket=storage_s3_bucket, object_key=file_id)
    assert s3_meta_data.size == file_size
    # since there is no entry in the db, this upload shall be cleaned up
    assert not await storage_s3_client.list_ongoing_multipart_uploads(bucket=storage_s3_bucket)


@pytest.mark.parametrize(
    "file_size",
    [TypeAdapter(ByteSize).validate_python("100Mib")],
    ids=byte_size_ids,
)
@pytest.mark.parametrize("is_directory", [True, False])
@pytest.mark.parametrize("checksum", [_collection_faker.sha256(), None])
async def test_clean_expired_uploads_does_not_clean_multipart_upload_on_creation(
    disable_all_dsm_cleaner_tasks: None,
    sqlalchemy_async_engine: AsyncEngine,
    simcore_s3_dsm: SimcoreS3DataManager,
    simcore_file_id: SimcoreS3FileID,
    simcore_directory_id: SimcoreS3FileID,
    user_id: UserID,
    file_size: ByteSize,
    is_directory: bool,
    storage_s3_client: SimcoreS3API,
    storage_s3_bucket: S3BucketName,
    checksum: SHA256Str | None,
):
    """This test reproduces what create_file_upload_links in dsm does, but running
    the cleaner in between to ensure the cleaner does not break the mechanism"""

    file_or_directory_id = simcore_directory_id if is_directory else simcore_file_id
    later_than_now = dt.datetime.now(dt.UTC) + dt.timedelta(minutes=5)
    fmd = FileMetaData.from_simcore_node(
        user_id,
        file_or_directory_id,
        storage_s3_bucket,
        simcore_s3_dsm.location_id,
        simcore_s3_dsm.location_name,
        upload_expires_at=later_than_now,
        is_directory=is_directory,
        sha256_checksum=checksum,
    )
    # we create the entry in the db
    await FileMetaDataRepository.instance(sqlalchemy_async_engine).upsert(fmd=fmd)

    # ensure the database is correctly set up
    fmd_in_db = await FileMetaDataRepository.instance(sqlalchemy_async_engine).get(file_id=file_or_directory_id)
    assert fmd_in_db
    assert fmd_in_db.upload_expires_at
    # we create the multipart upload link

    # NOTE: generating more that 1 file since the previous implementation of the
    # _clean_dangling_multipart_uploads was working with 1 file in the directory,
    # adding multiple files broke it!
    FILES_IN_DIR: Final[int] = 5

    file_ids_to_upload: set[SimcoreS3FileID] = (
        {TypeAdapter(SimcoreS3FileID).validate_python(f"{file_or_directory_id}/file{x}") for x in range(FILES_IN_DIR)}
        if is_directory
        else {simcore_file_id}
    )

    upload_links_list: list[MultiPartUploadLinks] = [
        await storage_s3_client.create_multipart_upload_links(
            bucket=storage_s3_bucket,
            object_key=file_id,
            file_size=file_size,
            expiration_secs=3600,
            sha256_checksum=TypeAdapter(SHA256Str).validate_python(_faker.sha256()),
        )
        for file_id in file_ids_to_upload
    ]
    started_multipart_uploads_upload_id: set[str] = {x.upload_id for x in upload_links_list}
    assert len(started_multipart_uploads_upload_id) == len(file_ids_to_upload)

    # ensure we have now an upload id
    all_ongoing_uploads: list[
        tuple[UploadID, SimcoreS3FileID]
    ] = await storage_s3_client.list_ongoing_multipart_uploads(bucket=storage_s3_bucket)
    assert len(all_ongoing_uploads) == len(file_ids_to_upload)

    for ongoing_upload_id, ongoing_file_id in all_ongoing_uploads:
        assert ongoing_upload_id in started_multipart_uploads_upload_id
        assert urllib.parse.unquote(ongoing_file_id) in file_ids_to_upload

    # now cleanup, we do not have an explicit upload_id in the database yet
    await simcore_s3_dsm.clean_expired_uploads()

    # ensure we STILL have the same upload id
    all_ongoing_uploads_after_clean = await storage_s3_client.list_ongoing_multipart_uploads(bucket=storage_s3_bucket)
    assert len(all_ongoing_uploads_after_clean) == len(file_ids_to_upload)
    assert all_ongoing_uploads == all_ongoing_uploads_after_clean


@pytest.mark.parametrize(
    "location_id",
    [SimcoreS3DataManager.get_location_id()],
    ids=[SimcoreS3DataManager.get_location_name()],
    indirect=True,
)
async def test_clean_expired_pending_multipart_upload_keeps_the_committed_file(
    disable_all_dsm_cleaner_tasks: None,
    upload_file: Callable[..., Awaitable[tuple[Path, SimcoreS3FileID]]],
    sqlalchemy_async_engine: AsyncEngine,
    simcore_s3_dsm: SimcoreS3DataManager,
    user_id: UserID,
    storage_s3_client: SimcoreS3API,
    storage_s3_bucket: S3BucketName,
    with_bucket_versioning: bool,
):
    """An abandoned multipart re-upload aborts its multipart upload and keeps the file"""
    file_size = TypeAdapter(ByteSize).validate_python("1Mib")
    multipart_file_size = TypeAdapter(ByteSize).validate_python("100Mib")
    _, file_id = await upload_file(file_size, _faker.file_name())
    file_meta_data_repo = FileMetaDataRepository.instance(sqlalchemy_async_engine)
    committed_fmd = await file_meta_data_repo.get(file_id=file_id)

    await simcore_s3_dsm.create_file_upload_links(
        user_id,
        file_id,
        LinkType.PRESIGNED,
        multipart_file_size,
        sha256_checksum=None,
        is_directory=False,
    )
    pending_upload = await get_pending_upload_in_db(sqlalchemy_async_engine, file_id=file_id)
    assert pending_upload is not None
    assert pending_upload.upload_id
    assert await storage_s3_client.list_ongoing_multipart_uploads(bucket=storage_s3_bucket)

    await expire_pending_upload_in_db(sqlalchemy_async_engine, file_id=file_id)
    await simcore_s3_dsm.clean_expired_uploads()

    assert not await storage_s3_client.list_ongoing_multipart_uploads(bucket=storage_s3_bucket)
    assert await get_pending_upload_in_db(sqlalchemy_async_engine, file_id=file_id) is None
    assert await file_meta_data_repo.get(file_id=file_id) == committed_fmd
    s3_metadata = await storage_s3_client.get_object_metadata(bucket=storage_s3_bucket, object_key=file_id)
    assert s3_metadata.size == file_size


@pytest.mark.parametrize(
    "location_id",
    [SimcoreS3DataManager.get_location_id()],
    ids=[SimcoreS3DataManager.get_location_name()],
    indirect=True,
)
@pytest.mark.parametrize(
    "with_committed_version",
    [True, False],
    ids=["reupload_of_a_committed_file", "first_upload"],
)
@pytest.mark.parametrize("checksum", [None, _collection_faker.sha256()], ids=str)
async def test_clean_expired_pending_upload_refreshes_from_a_landed_single_put(
    disable_all_dsm_cleaner_tasks: None,
    upload_file: Callable[..., Awaitable[tuple[Path, SimcoreS3FileID]]],
    sqlalchemy_async_engine: AsyncEngine,
    simcore_s3_dsm: SimcoreS3DataManager,
    user_id: UserID,
    storage_s3_client: SimcoreS3API,
    storage_s3_bucket: S3BucketName,
    create_file_of_size: Callable[[ByteSize, str | None], Path],
    simcore_file_id: SimcoreS3FileID,
    with_bucket_versioning: bool,
    with_committed_version: bool,
    checksum: SHA256Str | None,
):
    """A single PUT that landed in S3 without a completion notification refreshes the entry"""
    uploaded_file_size = TypeAdapter(ByteSize).validate_python("2Mib")
    if with_committed_version:
        _, file_id = await upload_file(TypeAdapter(ByteSize).validate_python("1Mib"), _faker.file_name())
    else:
        file_id = simcore_file_id

    await simcore_s3_dsm.create_file_upload_links(
        user_id,
        file_id,
        LinkType.PRESIGNED,
        uploaded_file_size,
        sha256_checksum=checksum,
        is_directory=False,
    )
    # the client pushes the new content and never notifies storage about it
    await storage_s3_client.upload_file(
        bucket=storage_s3_bucket,
        file=create_file_of_size(uploaded_file_size, _faker.file_name()),
        object_key=file_id,
        bytes_transferred_cb=None,
    )

    await expire_pending_upload_in_db(sqlalchemy_async_engine, file_id=file_id)
    await simcore_s3_dsm.clean_expired_uploads()

    fmd = await FileMetaDataRepository.instance(sqlalchemy_async_engine).get(file_id=file_id)
    s3_metadata = await storage_s3_client.get_object_metadata(bucket=storage_s3_bucket, object_key=file_id)
    assert fmd.file_size == uploaded_file_size
    assert fmd.entity_tag == s3_metadata.e_tag
    assert fmd.upload_id is None
    assert fmd.upload_expires_at is None
    assert fmd.sha256_checksum == checksum
    assert await get_pending_upload_in_db(sqlalchemy_async_engine, file_id=file_id) is None


@pytest.mark.parametrize(
    "location_id",
    [SimcoreS3DataManager.get_location_id()],
    ids=[SimcoreS3DataManager.get_location_name()],
    indirect=True,
)
async def test_clean_expired_pending_upload_of_a_never_uploaded_file_removes_the_entry(
    disable_all_dsm_cleaner_tasks: None,
    sqlalchemy_async_engine: AsyncEngine,
    location_id: LocationID,
    simcore_s3_dsm: SimcoreS3DataManager,
    simcore_file_id: SimcoreS3FileID,
    user_id: UserID,
    storage_s3_client: SimcoreS3API,
    storage_s3_bucket: S3BucketName,
    with_bucket_versioning: bool,
):
    """An upload that never landed and has no committed version removes both entries"""
    await simcore_s3_dsm.create_file_upload_links(
        user_id,
        simcore_file_id,
        LinkType.PRESIGNED,
        TypeAdapter(ByteSize).validate_python("1Mib"),
        sha256_checksum=None,
        is_directory=False,
    )
    assert await get_pending_upload_in_db(sqlalchemy_async_engine, file_id=simcore_file_id) is not None

    await expire_pending_upload_in_db(sqlalchemy_async_engine, file_id=simcore_file_id)
    await simcore_s3_dsm.clean_expired_uploads()

    with pytest.raises(FileMetaDataNotFoundError):
        await FileMetaDataRepository.instance(sqlalchemy_async_engine).get(file_id=simcore_file_id)
    assert await get_pending_upload_in_db(sqlalchemy_async_engine, file_id=simcore_file_id) is None
    assert not await storage_s3_client.list_ongoing_multipart_uploads(bucket=storage_s3_bucket)


@pytest.mark.parametrize(
    "location_id",
    [SimcoreS3DataManager.get_location_id()],
    ids=[SimcoreS3DataManager.get_location_name()],
    indirect=True,
)
async def test_clean_expired_pending_upload_gets_retried_after_a_failure(
    disable_all_dsm_cleaner_tasks: None,
    upload_file: Callable[..., Awaitable[tuple[Path, SimcoreS3FileID]]],
    sqlalchemy_async_engine: AsyncEngine,
    simcore_s3_dsm: SimcoreS3DataManager,
    user_id: UserID,
    storage_s3_client: SimcoreS3API,
    storage_s3_bucket: S3BucketName,
    create_file_of_size: Callable[[ByteSize, str | None], Path],
    with_bucket_versioning: bool,
    mocker: MockerFixture,
):
    """A failed cleaning keeps the pending upload so that the next run picks it up again"""
    uploaded_file_size = TypeAdapter(ByteSize).validate_python("2Mib")
    _, file_id = await upload_file(TypeAdapter(ByteSize).validate_python("1Mib"), _faker.file_name())
    file_meta_data_repo = FileMetaDataRepository.instance(sqlalchemy_async_engine)
    committed_fmd = await file_meta_data_repo.get(file_id=file_id)

    await simcore_s3_dsm.create_file_upload_links(
        user_id,
        file_id,
        LinkType.PRESIGNED,
        uploaded_file_size,
        sha256_checksum=None,
        is_directory=False,
    )
    # the client pushes the new content and never notifies storage about it
    await storage_s3_client.upload_file(
        bucket=storage_s3_bucket,
        file=create_file_of_size(uploaded_file_size, _faker.file_name()),
        object_key=file_id,
        bytes_transferred_cb=None,
    )
    await expire_pending_upload_in_db(sqlalchemy_async_engine, file_id=file_id)

    get_object_metadata = storage_s3_client.get_object_metadata
    calls = 0

    async def _get_object_metadata_failing_once(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            msg = "mocked S3 failure"
            raise RuntimeError(msg)
        return await get_object_metadata(*args, **kwargs)

    mocker.patch.object(type(storage_s3_client), "get_object_metadata", new=_get_object_metadata_failing_once)

    await simcore_s3_dsm.clean_expired_uploads()

    # the failure left everything in place for a retry
    assert await file_meta_data_repo.get(file_id=file_id) == committed_fmd
    assert await get_pending_upload_in_db(sqlalchemy_async_engine, file_id=file_id) is not None

    await simcore_s3_dsm.clean_expired_uploads()

    fmd = await file_meta_data_repo.get(file_id=file_id)
    s3_metadata = await get_object_metadata(bucket=storage_s3_bucket, object_key=file_id)
    assert fmd.file_size == uploaded_file_size
    assert fmd.entity_tag == s3_metadata.e_tag
    assert await get_pending_upload_in_db(sqlalchemy_async_engine, file_id=file_id) is None


async def _start_legacy_style_multipart_upload(
    sqlalchemy_async_engine: AsyncEngine,
    storage_s3_client: SimcoreS3API,
    storage_s3_bucket: S3BucketName,
    *,
    user_id: UserID,
    file_id: SimcoreS3FileID,
    file_size: ByteSize,
    simcore_s3_dsm: SimcoreS3DataManager,
    base_fmd: FileMetaData | FileMetaDataAtDB | None = None,
) -> MultiPartUploadLinks:
    """Puts `file_id` in the state the previous storage version wrote when it started a
    multipart upload: upload state in the `file_meta_data` row and no pending row"""
    multipart_links = await storage_s3_client.create_multipart_upload_links(
        bucket=storage_s3_bucket,
        object_key=file_id,
        file_size=file_size,
        expiration_secs=3600,
        sha256_checksum=None,
    )
    file_meta_data_repo = FileMetaDataRepository.instance(sqlalchemy_async_engine)
    if base_fmd is None:
        base_fmd = FileMetaData.from_simcore_node(
            user_id,
            file_id,
            storage_s3_bucket,
            simcore_s3_dsm.location_id,
            simcore_s3_dsm.location_name,
            sha256_checksum=None,
        )
    await file_meta_data_repo.upsert(
        fmd=base_fmd.model_copy(
            update={
                "upload_id": multipart_links.upload_id,
                "upload_expires_at": dt.datetime.now(dt.UTC) + dt.timedelta(seconds=3600),
            }
        )
    )
    assert await get_pending_upload_in_db(sqlalchemy_async_engine, file_id=file_id) is None
    return multipart_links


@pytest.mark.parametrize(
    "location_id",
    [SimcoreS3DataManager.get_location_id()],
    ids=[SimcoreS3DataManager.get_location_name()],
    indirect=True,
)
async def test_complete_file_upload_of_a_legacy_multipart_row_completes_and_refreshes_it(
    disable_all_dsm_cleaner_tasks: None,
    sqlalchemy_async_engine: AsyncEngine,
    simcore_s3_dsm: SimcoreS3DataManager,
    simcore_file_id: SimcoreS3FileID,
    user_id: UserID,
    location_id: LocationID,
    storage_s3_client: SimcoreS3API,
    storage_s3_bucket: S3BucketName,
    create_file_of_size: Callable[[ByteSize, str | None], Path],
):
    """Completing a multipart upload started by an older storage version (no pending
    row, upload state in `file_meta_data`) completes it and clears that upload state"""
    file_size = TypeAdapter(ByteSize).validate_python("100Mib")
    multipart_links = await _start_legacy_style_multipart_upload(
        sqlalchemy_async_engine,
        storage_s3_client,
        storage_s3_bucket,
        user_id=user_id,
        file_id=simcore_file_id,
        file_size=file_size,
        simcore_s3_dsm=simcore_s3_dsm,
    )

    file = create_file_of_size(file_size, _faker.file_name())
    uploaded_parts = await upload_file_to_presigned_link(file, multipart_links)

    completed_fmd = await simcore_s3_dsm.complete_file_upload(simcore_file_id, user_id, uploaded_parts)

    assert completed_fmd.file_size == file_size
    assert completed_fmd.upload_id is None
    assert completed_fmd.upload_expires_at is None
    file_meta_data_repo = FileMetaDataRepository.instance(sqlalchemy_async_engine)
    fmd = await file_meta_data_repo.get(file_id=simcore_file_id)
    assert fmd.upload_id is None
    assert fmd.upload_expires_at is None
    assert fmd.file_size == file_size
    assert await get_pending_upload_in_db(sqlalchemy_async_engine, file_id=simcore_file_id) is None
    s3_metadata = await storage_s3_client.get_object_metadata(bucket=storage_s3_bucket, object_key=simcore_file_id)
    assert s3_metadata.size == file_size
    assert fmd.entity_tag == s3_metadata.e_tag
    assert not await storage_s3_client.list_ongoing_multipart_uploads(bucket=storage_s3_bucket)


@pytest.mark.parametrize(
    "location_id",
    [SimcoreS3DataManager.get_location_id()],
    ids=[SimcoreS3DataManager.get_location_name()],
    indirect=True,
)
async def test_abort_file_upload_of_a_legacy_multipart_row_aborts_the_multipart_upload(
    disable_all_dsm_cleaner_tasks: None,
    upload_file: Callable[..., Awaitable[tuple[Path, SimcoreS3FileID]]],
    sqlalchemy_async_engine: AsyncEngine,
    simcore_s3_dsm: SimcoreS3DataManager,
    user_id: UserID,
    storage_s3_client: SimcoreS3API,
    storage_s3_bucket: S3BucketName,
):
    """Aborting a re-upload started by an older storage version (no pending row) aborts
    its multipart upload and reverts the row to the committed version"""
    file_size = TypeAdapter(ByteSize).validate_python("1Mib")
    _, file_id = await upload_file(file_size, _faker.file_name())
    file_meta_data_repo = FileMetaDataRepository.instance(sqlalchemy_async_engine)
    committed_fmd = await file_meta_data_repo.get(file_id=file_id)

    multipart_links = await _start_legacy_style_multipart_upload(
        sqlalchemy_async_engine,
        storage_s3_client,
        storage_s3_bucket,
        user_id=user_id,
        file_id=file_id,
        file_size=TypeAdapter(ByteSize).validate_python("100Mib"),
        simcore_s3_dsm=simcore_s3_dsm,
        base_fmd=committed_fmd,
    )
    ongoing_uploads = await storage_s3_client.list_ongoing_multipart_uploads(bucket=storage_s3_bucket)
    assert [upload_id for upload_id, _ in ongoing_uploads] == [multipart_links.upload_id]

    await simcore_s3_dsm.abort_file_upload(user_id, file_id)

    assert not await storage_s3_client.list_ongoing_multipart_uploads(bucket=storage_s3_bucket)
    assert await get_pending_upload_in_db(sqlalchemy_async_engine, file_id=file_id) is None
    aborted_fmd = await file_meta_data_repo.get(file_id=file_id)
    assert aborted_fmd.upload_id is None
    assert aborted_fmd.upload_expires_at is None
    assert aborted_fmd.file_size == file_size
    assert aborted_fmd.entity_tag == committed_fmd.entity_tag


@pytest.mark.parametrize(
    "location_id",
    [SimcoreS3DataManager.get_location_id()],
    ids=[SimcoreS3DataManager.get_location_name()],
    indirect=True,
)
async def test_cleaner_reclaims_an_expired_legacy_file_row_without_a_pending_row(
    disable_all_dsm_cleaner_tasks: None,
    sqlalchemy_async_engine: AsyncEngine,
    simcore_s3_dsm: SimcoreS3DataManager,
    simcore_file_id: SimcoreS3FileID,
    user_id: UserID,
    location_id: LocationID,
    storage_s3_client: SimcoreS3API,
    storage_s3_bucket: S3BucketName,
):
    """The legacy branch of the cleaner still reclaims an expired file row written by an
    older storage version: multipart aborted, row removed when nothing landed"""
    multipart_links = await _start_legacy_style_multipart_upload(
        sqlalchemy_async_engine,
        storage_s3_client,
        storage_s3_bucket,
        user_id=user_id,
        file_id=simcore_file_id,
        file_size=TypeAdapter(ByteSize).validate_python("100Mib"),
        simcore_s3_dsm=simcore_s3_dsm,
    )
    ongoing_uploads = await storage_s3_client.list_ongoing_multipart_uploads(bucket=storage_s3_bucket)
    assert [upload_id for upload_id, _ in ongoing_uploads] == [multipart_links.upload_id]

    # expire the row the way the previous storage version's expiration would expire
    async with sqlalchemy_async_engine.begin() as conn:
        await conn.execute(
            file_meta_data_table.update()
            .where(file_meta_data_table.c.file_id == simcore_file_id)
            .values(upload_expires_at=dt.datetime.now(dt.UTC))
        )
    await asyncio.sleep(5)
    await simcore_s3_dsm.clean_expired_uploads()

    with pytest.raises(FileMetaDataNotFoundError):
        await FileMetaDataRepository.instance(sqlalchemy_async_engine).get(file_id=simcore_file_id)
    assert await get_pending_upload_in_db(sqlalchemy_async_engine, file_id=simcore_file_id) is None
    assert not await storage_s3_client.list_ongoing_multipart_uploads(bucket=storage_s3_bucket)
