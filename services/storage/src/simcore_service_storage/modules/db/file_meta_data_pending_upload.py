import datetime as dt

import sqlalchemy as sa
from aws_library.s3 import UploadID
from models_library.basic_types import SHA256Str
from models_library.projects_nodes_io import SimcoreS3FileID
from pydantic import BaseModel, ConfigDict
from simcore_postgres_database.storage_models import file_meta_data_pending_upload
from simcore_postgres_database.utils_repos import (
    pass_or_acquire_connection,
    transaction_context,
)
from sqlalchemy import literal_column
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from ...exceptions.errors import PendingUploadNotFoundError
from ._base import BaseRepository


class PendingUploadAtDB(BaseModel):
    file_id: SimcoreS3FileID
    upload_id: UploadID | None = None
    expires_at: dt.datetime
    sha256_checksum: SHA256Str | None = None

    model_config = ConfigDict(from_attributes=True, extra="forbid")


class PendingUploadRepository(BaseRepository):
    async def upsert(
        self,
        *,
        connection: AsyncConnection | None = None,
        file_id: SimcoreS3FileID,
        upload_id: UploadID | None,
        expires_at: dt.datetime,
        sha256_checksum: SHA256Str | None,
    ) -> PendingUploadAtDB:
        # a second start for the same file replaces the pending row (last writer wins)
        values = {
            "file_id": file_id,
            "upload_id": upload_id,
            "expires_at": expires_at,
            "sha256_checksum": sha256_checksum,
        }
        async with transaction_context(self.db_engine, connection) as conn:
            return PendingUploadAtDB.model_validate(
                (
                    await conn.execute(
                        pg_insert(file_meta_data_pending_upload)
                        .values(**values)
                        .on_conflict_do_update(
                            index_elements=[file_meta_data_pending_upload.c.file_id],
                            set_={k: v for k, v in values.items() if k != "file_id"},
                        )
                        .returning(literal_column("*"))
                    )
                ).one()
            )

    async def get(self, *, connection: AsyncConnection | None = None, file_id: SimcoreS3FileID) -> PendingUploadAtDB:
        async with pass_or_acquire_connection(self.db_engine, connection) as conn:
            result = await conn.execute(
                sa.select(file_meta_data_pending_upload).where(file_meta_data_pending_upload.c.file_id == file_id)
            )
        if row := result.one_or_none():
            return PendingUploadAtDB.model_validate(row)
        raise PendingUploadNotFoundError(file_id=file_id)

    async def delete(self, *, connection: AsyncConnection | None = None, file_id: SimcoreS3FileID) -> None:
        async with transaction_context(self.db_engine, connection) as conn:
            await conn.execute(
                file_meta_data_pending_upload.delete().where(file_meta_data_pending_upload.c.file_id == file_id)
            )

    async def list_expired(
        self, *, connection: AsyncConnection | None = None, now: dt.datetime
    ) -> list[PendingUploadAtDB]:
        async with pass_or_acquire_connection(self.db_engine, connection) as conn:
            return [
                PendingUploadAtDB.model_validate(row)
                async for row in await conn.stream(
                    sa.select(file_meta_data_pending_upload).where(file_meta_data_pending_upload.c.expires_at < now)
                )
            ]
