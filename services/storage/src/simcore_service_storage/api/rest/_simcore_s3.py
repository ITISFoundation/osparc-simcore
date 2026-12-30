import logging
from typing import Annotated, cast

from fastapi import APIRouter, Depends, Request
from models_library.api_schemas_storage.storage_schemas import (
    FileMetaDataGet,
)
from models_library.generics import Envelope

from ...dsm import get_dsm_provider
from ...models import (
    FileMetaData,
    SearchFilesQueryParams,
)
from ...simcore_s3_dsm import SimcoreS3DataManager

_logger = logging.getLogger(__name__)

router = APIRouter(
    tags=[
        "simcore-s3",
    ],
)


@router.post(
    "/simcore-s3/files/metadata:search",
    response_model=Envelope[list[FileMetaDataGet]],
)
async def search_files(query_params: Annotated[SearchFilesQueryParams, Depends()], request: Request):
    dsm = cast(
        SimcoreS3DataManager,
        get_dsm_provider(request.app).get(SimcoreS3DataManager.get_location_id()),
    )

    data: list[FileMetaData] = await dsm.search_owned_files(
        user_id=query_params.user_id,
        file_id_prefix=query_params.startswith,
        sha256_checksum=query_params.sha256_checksum,
        limit=query_params.limit,
        offset=query_params.offset,
    )
    _logger.debug(
        "Found %d files starting with '%s'",
        len(data),
        f"{query_params.startswith=}, {query_params.sha256_checksum=}",
    )
    return Envelope[list[FileMetaDataGet]](data=[FileMetaDataGet(**d.model_dump()) for d in data])
