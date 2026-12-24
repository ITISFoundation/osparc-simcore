import contextlib
import datetime
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Annotated

import sqlalchemy as sa
from annotated_types import doc
from models_library.basic_types import SHA256Str
from models_library.products import ProductName
from models_library.projects import ProjectID
from models_library.projects_nodes_io import NodeID, SimcoreS3FileID
from models_library.users import UserID
from pydantic import BaseModel
from simcore_postgres_database.storage_models import file_meta_data
from simcore_postgres_database.utils_repos import (
    pass_or_acquire_connection,
    transaction_context,
)
from sqlalchemy import CursorResult, and_, literal_column
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import MultipleResultsFound
from sqlalchemy.ext.asyncio import AsyncConnection

from ...constants import S3_OBJECT_KEY_MAX_BYTES
from ...exceptions.errors import FileMetaDataNotFoundError
from ...models import (
    FileMetaData,
    FileMetaDataAtDB,
    GenericCursor,
    PathMetaData,
    UserOrProjectFilter,
)
from ._base import BaseRepository
from .access_layer import readable_project_ids_stmt

type TotalChildren = int


class _PathsCursorParameters(BaseModel):
    # NOTE: this is a cursor do not put things that can grow unbounded as this goes then through REST APIs or such
    offset: int
    file_prefix: Path | None
    partial: bool


def _init_pagination(
    cursor: GenericCursor | None,
    *,
    filter_by_file_prefix: Path | None,
    is_partial_prefix: bool,
) -> _PathsCursorParameters:
    if cursor:
        return _PathsCursorParameters.model_validate_json(cursor)
    return _PathsCursorParameters(
        offset=0,
        file_prefix=filter_by_file_prefix,
        partial=is_partial_prefix,
    )


def _create_next_cursor(
    total_count: TotalChildren, limit: int, cursor_params: _PathsCursorParameters
) -> GenericCursor | None:
    if cursor_params.offset + limit < total_count:
        return cursor_params.model_copy(update={"offset": cursor_params.offset + limit}).model_dump_json()
    return None


def _list_filter_with_partial_file_id_stmt(
    *,
    user_or_project_filter: UserOrProjectFilter,
    file_id_prefix: str | None,
    partial_file_id: str | None,
    sha256_checksum: SHA256Str | None,
    is_directory: bool | None,
    limit: int | None = None,
    offset: int | None = None,
):
    conditions: list[sa.ColumnElement[bool]] = []

    # Checks access rights (project can be owned or shared)
    user_id = user_or_project_filter.user_id
    if user_id is not None:
        project_ids = user_or_project_filter.project_ids
        conditions.append(
            sa.or_(
                file_meta_data.c.user_id == user_id,
                (file_meta_data.c.project_id.in_(f"{_}" for _ in project_ids) if project_ids else sa.false()),
            )
        )
    else:
        project_ids = user_or_project_filter.project_ids
        if len(project_ids) > 0:
            conditions.append(file_meta_data.c.project_id.in_(f"{_}" for _ in project_ids))

    # Optional filters
    if file_id_prefix:
        conditions.append(file_meta_data.c.file_id.startswith(file_id_prefix))
    if partial_file_id:
        conditions.append(file_meta_data.c.file_id.ilike(f"%{partial_file_id}%"))
    if is_directory is not None:
        conditions.append(file_meta_data.c.is_directory.is_(is_directory))
    if sha256_checksum:
        conditions.append(file_meta_data.c.sha256_checksum == sha256_checksum)

    return (
        sa.select(file_meta_data)
        .where(sa.and_(*conditions))
        .order_by(file_meta_data.c.created_at.asc())  # sorted as oldest first
        .offset(offset)
        .limit(limit)
    )


class FileMetaDataRepository(BaseRepository):
    async def exists(self, *, connection: AsyncConnection | None = None, file_id: SimcoreS3FileID) -> bool:
        async with pass_or_acquire_connection(self.db_engine, connection) as conn:
            return bool(
                await conn.scalar(
                    sa.select(sa.func.count()).select_from(file_meta_data).where(file_meta_data.c.file_id == file_id)
                )
                == 1
            )

    async def upsert(
        self,
        *,
        connection: AsyncConnection | None = None,
        fmd: FileMetaData | FileMetaDataAtDB,
    ) -> FileMetaDataAtDB:
        # NOTE: upsert file_meta_data, if the file already exists, we update the whole row
        # so we get the correct time stamps
        fmd_db = FileMetaDataAtDB.model_validate(fmd) if isinstance(fmd, FileMetaData) else fmd
        async with transaction_context(self.db_engine, connection) as conn:
            return FileMetaDataAtDB.model_validate(
                (
                    await conn.execute(
                        pg_insert(file_meta_data)
                        .values(**fmd_db.model_dump())
                        .on_conflict_do_update(index_elements=[file_meta_data.c.file_id], set_=fmd_db.model_dump())
                        .returning(literal_column("*"))
                    )
                ).one()
            )

    async def insert(self, *, connection: AsyncConnection | None = None, fmd: FileMetaData) -> FileMetaDataAtDB:
        fmd_db = FileMetaDataAtDB.model_validate(fmd)
        async with transaction_context(self.db_engine, connection) as conn:
            return FileMetaDataAtDB.model_validate(
                (
                    await conn.execute(
                        file_meta_data.insert().values(**fmd_db.model_dump()).returning(literal_column("*"))
                    )
                ).one()
            )

    async def get(self, *, connection: AsyncConnection | None = None, file_id: SimcoreS3FileID) -> FileMetaDataAtDB:
        async with pass_or_acquire_connection(self.db_engine, connection) as conn:
            result = await conn.execute(sa.select(file_meta_data).where(file_meta_data.c.file_id == file_id))
        if row := result.one_or_none():
            return FileMetaDataAtDB.model_validate(row)
        raise FileMetaDataNotFoundError(file_id=file_id)

    async def list_filter_with_partial_file_id(
        self,
        *,
        connection: AsyncConnection | None = None,
        user_or_project_filter: UserOrProjectFilter,
        file_id_prefix: str | None,
        partial_file_id: str | None,
        sha256_checksum: SHA256Str | None,
        is_directory: bool | None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> list[FileMetaDataAtDB]:
        stmt = _list_filter_with_partial_file_id_stmt(
            user_or_project_filter=user_or_project_filter,
            file_id_prefix=file_id_prefix,
            partial_file_id=partial_file_id,
            sha256_checksum=sha256_checksum,
            is_directory=is_directory,
            limit=limit,
            offset=offset,
        )
        async with pass_or_acquire_connection(self.db_engine, connection) as conn:
            return [FileMetaDataAtDB.model_validate(row) async for row in await conn.stream(stmt)]

    async def try_get_directory(
        self, *, connection: AsyncConnection | None = None, file_filter: Path
    ) -> FileMetaData | None:
        """Check if the given file filter is a directory or is inside a directory."""
        # an id longer than an S3 key is never stored, and walking the parents of
        # a deep path costs the square of its depth
        if len(f"{file_filter}".encode()) > S3_OBJECT_KEY_MAX_BYTES:
            return None

        # we might be exactly on a directory or inside it
        potential_directories = (file_filter, *file_filter.parents)
        with contextlib.suppress(MultipleResultsFound):
            async with pass_or_acquire_connection(self.db_engine, connection) as conn:
                for file_id in potential_directories:
                    # there should be only 1 entry if this is a directory
                    result = await conn.execute(
                        sa.select(file_meta_data).where(file_meta_data.c.file_id == f"{file_id}")
                    )
                    if row := result.one_or_none():
                        fmd = FileMetaDataAtDB.model_validate(row)
                        if fmd.is_directory:
                            return FileMetaData.from_db_model(fmd)
                        return None
        return None

    async def list_child_paths(
        self,
        *,
        connection: AsyncConnection | None = None,
        user_id: UserID,
        product_name: ProductName,
        filter_by_file_prefix: Path | None,
        cursor: GenericCursor | None,
        limit: int,
        is_partial_prefix: bool,
    ) -> tuple[list[PathMetaData], GenericCursor | None, TotalChildren]:
        readable_projects_filter = file_meta_data.c.project_id.in_(
            readable_project_ids_stmt(user_id=user_id, product_name=product_name)
        )

        cursor_params = _init_pagination(
            cursor,
            filter_by_file_prefix=filter_by_file_prefix,
            is_partial_prefix=is_partial_prefix,
        )

        if cursor_params.file_prefix:
            prefix_levels = len(cursor_params.file_prefix.parts) - 1
            search_prefix = (
                f"{cursor_params.file_prefix}%" if cursor_params.partial else f"{cursor_params.file_prefix / '%'}"
            )
            search_regex = rf"^[^/]+(?:/[^/]+){{{prefix_levels}}}{'' if cursor_params.partial else '/[^/]+'}"
            path_expression = sa.func.substring(file_meta_data.c.file_id, search_regex)
            ranked_files = (
                sa.select(
                    file_meta_data,
                    path_expression.label("path"),
                    sa.func.row_number()
                    .over(
                        partition_by=path_expression,
                        order_by=(file_meta_data.c.file_id.asc(),),
                    )
                    .label("row_num"),
                )
                .where(
                    and_(
                        file_meta_data.c.file_id.like(search_prefix),
                        readable_projects_filter,
                    )
                )
                .cte("ranked_files")
            )
        else:
            path_expression = sa.func.split_part(file_meta_data.c.file_id, "/", 1)
            ranked_files = (
                sa.select(
                    file_meta_data,
                    path_expression.label("path"),
                    sa.func.row_number()
                    .over(
                        partition_by=path_expression,
                        order_by=(file_meta_data.c.file_id.asc(),),
                    )
                    .label("row_num"),
                )
                .where(readable_projects_filter)
                .cte("ranked_files")
            )

        files_query = (
            sa.select(ranked_files, sa.func.count().over().label("total_count"))
            .where(ranked_files.c.row_num == 1)
            .order_by(ranked_files.c.file_id.asc())
            .limit(limit)
            .offset(cursor_params.offset)
        )
        async with pass_or_acquire_connection(self.db_engine, connection) as conn:
            total_count = 0
            items = []
            async for row in await conn.stream(files_query):
                total_count = row.total_count
                items.append(
                    PathMetaData(
                        path=row.path or row.file_id,  # NOTE: if path_prefix is partial then path is None
                        display_path=row.path or row.file_id,
                        location_id=row.location_id,
                        location=row.location,
                        bucket_name=row.bucket_name,
                        project_id=row.project_id,
                        node_id=row.node_id,
                        user_id=row.user_id,
                        created_at=row.created_at,
                        last_modified=row.last_modified,
                        file_meta_data=(
                            FileMetaData.from_db_model(FileMetaDataAtDB.model_validate(row))
                            if row.file_id == row.path and not row.is_directory
                            else None
                        ),
                    )
                )

            if not items:
                total_count = (
                    await conn.scalar(
                        sa.select(sa.func.count()).select_from(ranked_files).where(ranked_files.c.row_num == 1)
                    )
                ) or 0

        return (
            items,
            _create_next_cursor(total_count, limit, cursor_params),
            total_count,
        )

    async def list_fmds(
        self,
        *,
        connection: AsyncConnection | None = None,
        project_ids: list[ProjectID] | None = None,
        expired_after: datetime.datetime | None = None,
        file_id_prefix: str | None = None,
        created_before: datetime.datetime | None = None,
    ) -> AsyncGenerator[FileMetaDataAtDB]:
        stmt = sa.select(file_meta_data).where(
            and_(
                ((file_meta_data.c.project_id.in_([f"{p}" for p in project_ids])) if project_ids else sa.true()),
                ((file_meta_data.c.upload_expires_at < expired_after) if expired_after else sa.true()),
                (file_meta_data.c.file_id.startswith(file_id_prefix) if file_id_prefix else sa.true()),
                (file_meta_data.c.created_at < created_before if created_before else sa.true()),
            )
        )
        async with pass_or_acquire_connection(self.db_engine, connection) as conn:
            async for row in await conn.stream(stmt):
                yield FileMetaDataAtDB.model_validate(row)

    async def total(self, *, connection: AsyncConnection | None = None) -> int:
        """returns the number of uploaded file entries"""
        async with pass_or_acquire_connection(self.db_engine, connection) as conn:
            return await conn.scalar(sa.select(sa.func.count()).select_from(file_meta_data)) or 0

    async def list_valid_uploads(
        self,
        *,
        connection: AsyncConnection | None = None,
    ) -> AsyncGenerator[FileMetaDataAtDB]:
        """returns all the theoretically valid fmds (e.g. upload_expires_at column is null)"""
        async with pass_or_acquire_connection(self.db_engine, connection) as conn:
            async for row in await conn.stream(
                sa.select(file_meta_data).where(
                    file_meta_data.c.upload_expires_at.is_(None)  # lgtm [py/test-equals-none]
                )
            ):
                yield FileMetaDataAtDB.model_validate(row)

    async def delete(
        self,
        *,
        connection: AsyncConnection | None = None,
        file_ids: Annotated[list[SimcoreS3FileID], doc("file IDs to delete")],
        recursive: Annotated[bool, doc("if True, deletes all files that are children of the given file_ids")],
    ) -> list[FileMetaDataAtDB]:
        """Delete the files with `file_ids`."""
        if recursive:
            conditions = [
                sa.or_(
                    file_meta_data.c.file_id == file_id,
                    # autoescape so `_` and `%` in a folder id stay path characters
                    # and do not widen the cascade to LIKE-matching siblings
                    file_meta_data.c.file_id.startswith(f"{file_id}/", autoescape=True),
                )
                for file_id in file_ids
            ]
            delete_stmt = file_meta_data.delete().where(sa.or_(*conditions))
        else:
            delete_stmt = file_meta_data.delete().where(file_meta_data.c.file_id.in_(file_ids))

        async with transaction_context(self.db_engine, connection) as conn:
            deleted_rows: CursorResult = await conn.execute(delete_stmt.returning(sa.literal_column("*")))
            return [FileMetaDataAtDB.model_validate(x) for x in deleted_rows.all()]

    async def delete_all_from_project(
        self, *, connection: AsyncConnection | None = None, project_id: ProjectID
    ) -> None:
        async with transaction_context(self.db_engine, connection) as conn:
            await conn.execute(file_meta_data.delete().where(file_meta_data.c.project_id == f"{project_id}"))

    async def delete_all_from_node(
        self, *, connection: AsyncConnection | None = None, project_id: ProjectID, node_id: NodeID
    ) -> None:
        # NOTE: filtering by project_id too, since the caller only authorizes project_id
        async with transaction_context(self.db_engine, connection) as conn:
            await conn.execute(
                file_meta_data.delete().where(
                    (file_meta_data.c.project_id == f"{project_id}") & (file_meta_data.c.node_id == f"{node_id}")
                )
            )
