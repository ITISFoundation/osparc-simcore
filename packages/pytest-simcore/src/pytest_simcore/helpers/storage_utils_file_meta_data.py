import datetime as dt
from typing import Any

import sqlalchemy as sa
from aws_library.s3 import UploadID
from models_library.basic_types import SHA256Str
from models_library.projects_nodes_io import StorageFileID
from simcore_postgres_database.storage_models import (
    file_meta_data,
    file_meta_data_pending_upload,
)
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncEngine


async def assert_file_meta_data_in_db(
    sqlalchemy_async_engine: AsyncEngine,
    *,
    file_id: StorageFileID,
    expected_entry_exists: bool,
    expected_file_size: int | None,
    expected_upload_id: bool | None,
    expected_upload_expiration_date: bool | None,
    expected_sha256_checksum: SHA256Str | None,
) -> UploadID | None:
    """Asserts the `file_meta_data` row of `file_id`

    The upload state of a file sits in `file_meta_data_pending_upload`, the one of a
    directory in `file_meta_data`, so both are looked at here.
    """
    if expected_entry_exists and expected_file_size is None:
        assert True, "Invalid usage of assertion, expected_file_size cannot be None"

    async with sqlalchemy_async_engine.connect() as conn:
        result = await conn.execute(file_meta_data.select().where(file_meta_data.c.file_id == f"{file_id}"))
        db_data = result.fetchall()
        assert db_data is not None
        assert len(db_data) == (1 if expected_entry_exists else 0), (
            f"{file_id} was not found!" if expected_entry_exists else f"{file_id} should not exist"
        )
        upload_id = None
        if expected_entry_exists:
            row = db_data[0]
            pending = (
                await conn.execute(
                    sa.select(file_meta_data_pending_upload).where(
                        file_meta_data_pending_upload.c.file_id == row.file_id
                    )
                )
            ).one_or_none()

            assert row.file_size == expected_file_size, (
                f"entry in file_meta_data was not initialized correctly, size should be set to {expected_file_size}"
            )
            upload_id = row.upload_id if row.upload_id is not None else (pending.upload_id if pending else None)
            upload_expires_at = (
                row.upload_expires_at
                if row.upload_expires_at is not None
                else (pending.expires_at if pending else None)
            )
            if expected_upload_id:
                assert upload_id is not None, "multipart upload shall have an upload_id, it is missing!"
            else:
                assert upload_id is None, "single file upload should not have an upload_id"
            if expected_upload_expiration_date:
                assert upload_expires_at, "no upload expiration date!"
            else:
                assert upload_expires_at is None, "expiration date should be NULL"
            if expected_sha256_checksum:
                assert row.sha256_checksum == expected_sha256_checksum, "invalid sha256_checksum"
            else:
                assert row.sha256_checksum is None, "expected sha256_checksum was None"
    return upload_id


async def get_pending_upload_in_db(
    sqlalchemy_async_engine: AsyncEngine,
    *,
    file_id: StorageFileID,
) -> Row[Any] | None:
    """Returns the `file_meta_data_pending_upload` row of `file_id`, None when it has none"""
    async with sqlalchemy_async_engine.connect() as conn:
        return (
            await conn.execute(
                sa.select(file_meta_data_pending_upload).where(file_meta_data_pending_upload.c.file_id == f"{file_id}")
            )
        ).one_or_none()


async def expire_pending_upload_in_db(
    sqlalchemy_async_engine: AsyncEngine,
    *,
    file_id: StorageFileID,
) -> None:
    """Moves the expiration of the pending upload of `file_id` into the past"""
    async with sqlalchemy_async_engine.begin() as conn:
        await conn.execute(
            file_meta_data_pending_upload.update()
            .where(file_meta_data_pending_upload.c.file_id == f"{file_id}")
            .values(expires_at=dt.datetime.now(dt.UTC))
        )
