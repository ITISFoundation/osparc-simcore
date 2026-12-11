from typing import Annotated

from _common import as_query
from fastapi import APIRouter, Depends, status
from fastapi_pagination import Page
from models_library.api_schemas_webserver.computations import (
    ComputationCollectionRunListQueryParams,
    ComputationCollectionRunPathParams,
    ComputationCollectionRunRestGet,
    ComputationCollectionRunTaskListQueryParams,
    ComputationCollectionRunTaskRestGet,
    ComputationGet,
    ComputationPathParams,
    ComputationRunIterationsLatestListQueryParams,
    ComputationRunIterationsListQueryParams,
    ComputationRunPathParams,
    ComputationRunRestGet,
    ComputationStart,
    ComputationStarted,
    ComputationTaskRestGet,
)
from models_library.generics import Envelope
from simcore_service_webserver._meta import API_VTAG
from simcore_service_webserver.director_v2._controller.computations_rest import (
    ComputationTaskListQueryParams,
    ComputationTaskPathParams,
)

router = APIRouter(
    prefix=f"/{API_VTAG}",
    tags=[
        "computations",
        "projects",
    ],
)


@router.get(
    "/computations/{project_id}",
    response_model=Envelope[ComputationGet],
    responses={
        status.HTTP_403_FORBIDDEN: {"description": "Insufficient access rights on the project"},
        status.HTTP_404_NOT_FOUND: {"description": "Project not found"},
    },
)
async def get_computation(_path: Annotated[ComputationPathParams, Depends()]): ...


@router.post(
    "/computations/{project_id}:start",
    response_model=Envelope[ComputationStarted],
    status_code=status.HTTP_201_CREATED,
    responses={
        status.HTTP_200_OK: {
            "description": "Pipeline is up-to-date, nothing was started",
            "model": Envelope[ComputationGet],
        },
        status.HTTP_402_PAYMENT_REQUIRED: {"description": "Insufficient credits to run computation"},
        status.HTTP_403_FORBIDDEN: {"description": "Insufficient access rights on the project"},
        status.HTTP_404_NOT_FOUND: {"description": "Project/wallet/pricing/cluster details were not found"},
        status.HTTP_409_CONFLICT: {"description": "Project already started or contains deprecated services"},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "description": "A node's pricing unit or required resources are invalid"
        },
        status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "Service not available or configuration error"},
    },
)
async def start_computation(
    _path: Annotated[ComputationPathParams, Depends()],
    _body: ComputationStart,
): ...


@router.post(
    "/computations/{project_id}:stop",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        status.HTTP_403_FORBIDDEN: {"description": "Insufficient access rights on the project"},
        status.HTTP_404_NOT_FOUND: {"description": "Project not found"},
    },
)
async def stop_computation(_path: Annotated[ComputationPathParams, Depends()]): ...


@router.get(
    "/computations/-/iterations/latest",
    response_model=Page[ComputationRunRestGet],
)
async def list_computations_latest_iteration(
    _query: Annotated[
        as_query(ComputationRunIterationsLatestListQueryParams),  # type: ignore[reportInvalidTypeForm]  # runtime-generated query model
        Depends(),
    ],
): ...


@router.get(
    "/computations/{project_id}/iterations",
    response_model=Page[ComputationRunRestGet],
)
async def list_computation_iterations(
    _query: Annotated[
        as_query(ComputationRunIterationsListQueryParams),  # type: ignore[reportInvalidTypeForm]  # runtime-generated query model
        Depends(),
    ],
    _path: Annotated[ComputationRunPathParams, Depends()],
): ...


@router.get(
    "/computations/{project_id}/iterations/latest/tasks",
    response_model=Page[ComputationTaskRestGet],
)
async def list_computations_latest_iteration_tasks(
    _query: Annotated[
        as_query(ComputationTaskListQueryParams),  # type: ignore[reportInvalidTypeForm]  # runtime-generated query model
        Depends(),
    ],
    _path: Annotated[ComputationTaskPathParams, Depends()],
): ...


@router.get(
    "/computation-collection-runs",
    response_model=Page[ComputationCollectionRunRestGet],
)
async def list_computation_collection_runs(
    _query: Annotated[
        as_query(ComputationCollectionRunListQueryParams),  # type: ignore[reportInvalidTypeForm]  # runtime-generated query model
        Depends(),
    ],
): ...


@router.get(
    "/computation-collection-runs/{collection_run_id}/tasks",
    response_model=Page[ComputationCollectionRunTaskRestGet],
)
async def list_computation_collection_run_tasks(
    _query: Annotated[
        as_query(ComputationCollectionRunTaskListQueryParams),  # type: ignore[reportInvalidTypeForm]  # runtime-generated query model
        Depends(),
    ],
    _path: Annotated[ComputationCollectionRunPathParams, Depends()],
): ...
