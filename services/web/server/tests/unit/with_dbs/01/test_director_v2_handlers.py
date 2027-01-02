# pylint:disable=unused-variable
# pylint:disable=unused-argument
# pylint:disable=redefined-outer-name
# pylint:disable=too-many-arguments


import base64
import re
import uuid as uuidlib
from collections.abc import AsyncIterator, Callable
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
import sqlalchemy as sa
from aiohttp import ClientConnectionError
from aiohttp.test_utils import TestClient
from faker import Faker
from models_library.api_schemas_directorv2.comp_runs import (
    ComputationCollectionRunRpcGet,
    ComputationCollectionRunRpcGetPage,
    ComputationCollectionRunTaskRpcGet,
    ComputationCollectionRunTaskRpcGetPage,
    ComputationRunRpcGet,
    ComputationRunRpcGetPage,
    ComputationTaskRpcGet,
    ComputationTaskRpcGetPage,
)
from models_library.api_schemas_directorv2.encryption import (
    KMS_CIPHERTEXT_MAX_BYTES,
    JobEncryptionContextMetadata,
)
from models_library.api_schemas_resource_usage_tracker.pricing_plans import (
    RutPricingPlanGet,
)
from models_library.api_schemas_webserver.computations import (
    ComputationCollectionRunRestGet,
    ComputationCollectionRunTaskRestGet,
    ComputationGet,
    ComputationRunRestGet,
    ComputationTaskRestGet,
)
from models_library.products import ProductName
from models_library.projects import ProjectID
from models_library.projects_nodes_io import NodeID
from models_library.users import UserID
from models_library.utils.fastapi_encoders import jsonable_encoder
from models_library.wallets import WalletID, WalletInfo
from pydantic import BaseModel
from pytest_mock import MockerFixture
from pytest_simcore.helpers.assert_checks import assert_status
from pytest_simcore.helpers.postgres_tools import insert_and_get_row_lifespan
from pytest_simcore.helpers.postgres_wallets import insert_and_get_wallet_lifespan
from pytest_simcore.helpers.project_nodes_pricing import (
    DEFAULT_PRICING_PLAN_ID,
    DEFAULT_PRICING_UNIT_ID,
    T3_MEDIUM_DASK_WORKER_CPUS,
    T3_MEDIUM_DASK_WORKER_RAM_BYTES,
    T3_MEDIUM_DYNAMIC_SIDECAR_CPUS,
    T3_MEDIUM_DYNAMIC_SIDECAR_RAM_BYTES,
    T3_MEDIUM_NAME,
    get_node_pricing_state,
    make_pricing_unit,
    multi_container_required_resources,
    set_node_required_resources,
)
from pytest_simcore.helpers.webserver_login import LoggedUser
from pytest_simcore.helpers.webserver_parametrizations import (
    ExpectedResponse,
    standard_role_response,
)
from pytest_simcore.helpers.webserver_projects import NewProject, create_project
from pytest_simcore.helpers.webserver_users import NewUser, UserInfoDict
from pytest_simcore.services_api_mocks_for_aiohttp_clients import AioResponsesMock
from servicelib.aiohttp import status
from servicelib.rest_constants import X_PRODUCT_NAME_HEADER
from simcore_postgres_database.models.comp_runs_collections import comp_runs_collections
from simcore_postgres_database.models.projects import projects
from simcore_postgres_database.models.projects_metadata import projects_metadata
from simcore_postgres_database.models.projects_to_wallet import projects_to_wallet
from simcore_postgres_database.models.workspaces import workspaces
from simcore_service_webserver.catalog._constants import MSG_CATALOG_SERVICE_UNAVAILABLE
from simcore_service_webserver.catalog.settings import (
    get_plugin_settings as get_catalog_plugin_settings,
)
from simcore_service_webserver.db.models import UserRole
from simcore_service_webserver.director_v2._client import DirectorV2RestClient
from simcore_service_webserver.groups.groups_service import auto_add_user_to_product_group
from simcore_service_webserver.products._application_keys import PRODUCTS_APPKEY
from simcore_service_webserver.products._service import load_products
from simcore_service_webserver.projects.models import ProjectDict
from simcore_service_webserver.resource_usage._constants import (
    MSG_RESOURCE_USAGE_TRACKER_SERVICE_UNAVAILABLE,
)
from simcore_service_webserver.resource_usage.settings import (
    get_plugin_settings as get_rut_plugin_settings,
)
from simcore_service_webserver.user_preferences import user_preferences_service
from simcore_service_webserver.user_preferences.models import PreferredWalletIdFrontendUserPreference
from sqlalchemy.ext.asyncio import AsyncEngine

pytest_simcore_core_services_selection = [
    "postgres",
    "redis",
    "rabbit",
]


def _first_schema_example(model_cls: type[BaseModel]) -> dict[str, Any]:
    """The first JSON-schema example of a model, as a fresh dict (test fixtures mutate it)."""
    examples: list[dict[str, Any]] = model_cls.model_json_schema()["examples"]
    return examples[0]


@pytest.fixture
def project_id(user_project: ProjectDict) -> ProjectID:
    # a real project row, owned by the logged user (computations handlers check
    # project access rights against the database)
    return ProjectID(user_project["uuid"])


@pytest.mark.parametrize(*standard_role_response(), ids=str)
async def test_start_computation(
    director_v2_service_mock: AioResponsesMock,
    client: TestClient,
    logged_user: LoggedUser,
    project_id: ProjectID,
    user_role: UserRole,
    expected: ExpectedResponse,
):
    assert client.app

    url = client.app.router["start_computation"].url_for(project_id=f"{project_id}")
    rsp = await client.post(f"{url}")
    data, error = await assert_status(
        rsp,
        status.HTTP_201_CREATED if user_role == UserRole.GUEST else expected.created,
    )

    if user_role != UserRole.ANONYMOUS:
        assert not error, f"error received: {error}"
    if data:
        assert "pipeline_id" in data
        assert data["pipeline_id"] == f"{project_id}", (
            f"received pipeline id: {data['pipeline_id']}, expected {project_id}"
        )


@pytest.mark.parametrize(*standard_role_response(), ids=str)
async def test_start_partial_computation(
    director_v2_service_mock: AioResponsesMock,
    client: TestClient,
    logged_user: LoggedUser,
    project_id: ProjectID,
    user_role: UserRole,
    expected: ExpectedResponse,
    faker: Faker,
):
    assert client.app

    url = client.app.router["start_computation"].url_for(project_id=f"{project_id}")
    rsp = await client.post(f"{url}", json={"subgraph": [faker.uuid4(), faker.uuid4(), faker.uuid4()]})
    data, error = await assert_status(
        rsp,
        status.HTTP_201_CREATED if user_role == UserRole.GUEST else expected.created,
    )

    if user_role != UserRole.ANONYMOUS:
        assert not error, f"error received: {error}"
    if data:
        assert "pipeline_id" in data
        assert data["pipeline_id"] == f"{project_id}", (
            f"received pipeline id: {data['pipeline_id']}, expected {project_id}"
        )


@pytest.mark.parametrize(*standard_role_response(), ids=str)
async def test_start_computation_with_encryption(
    director_v2_service_mock: AioResponsesMock,
    mocker: MockerFixture,
    client: TestClient,
    logged_user: LoggedUser,
    project_id: ProjectID,
    user_role: UserRole,
    expected: ExpectedResponse,
):
    assert client.app

    # Spy on DirectorV2RestClient.start_computation to capture forwarded options
    original_start = DirectorV2RestClient.start_computation
    captured_options: list[dict] = []

    async def _spy_start(self, project_id_, user_id, product_name, product_api_base_url, **options):
        captured_options.append(options)
        return await original_start(self, project_id_, user_id, product_name, product_api_base_url, **options)

    mocker.patch.object(DirectorV2RestClient, "start_computation", new=_spy_start)

    encrypted_root_key = base64.b64encode(b"fake-kms-ciphertext-blob").decode("ascii")
    node_id = "3fa85f64-5717-4562-b3fc-2c963f66afa6"
    encryption_body = {
        "encrypted_root_key": encrypted_root_key,
        "input_port_to_file_id": {node_id: {"input_1": "input_1"}},
    }

    url = client.app.router["start_computation"].url_for(project_id=f"{project_id}")
    rsp = await client.post(f"{url}", json={"encryption": encryption_body})
    data, error = await assert_status(
        rsp,
        status.HTTP_201_CREATED if user_role == UserRole.GUEST else expected.created,
    )

    if user_role != UserRole.ANONYMOUS:
        assert not error, f"error received: {error}"
    if data:
        assert "pipeline_id" in data
        assert data["pipeline_id"] == f"{project_id}"

    # Verify encryption was forwarded to director-v2
    if user_role not in {UserRole.ANONYMOUS}:
        assert len(captured_options) == 1
        forwarded = captured_options[0]
        assert "encryption" in forwarded
        assert isinstance(forwarded["encryption"], JobEncryptionContextMetadata)
        assert forwarded["encryption"].encrypted_root_key.get_secret_value() == encrypted_root_key


@pytest.mark.parametrize(*standard_role_response(), ids=str)
@pytest.mark.parametrize(
    "invalid_encryption_body, expected_error_fragment",
    [
        pytest.param(
            {"encrypted_root_key": "not-valid-base64!!!", "input_port_to_file_id": {}},
            "encrypted_root_key must be valid base64",
            id="non_base64_encrypted_root_key",
        ),
        pytest.param(
            {
                "encrypted_root_key": base64.b64encode(b"").decode("ascii"),
                "input_port_to_file_id": {},
            },
            "encrypted_root_key must not decode to an empty ciphertext",
            id="empty_encrypted_root_key",
        ),
        pytest.param(
            {
                "encrypted_root_key": base64.b64encode(b"0" * (KMS_CIPHERTEXT_MAX_BYTES + 1)).decode("ascii"),
                "input_port_to_file_id": {},
            },
            f"encrypted_root_key ciphertext exceeds {KMS_CIPHERTEXT_MAX_BYTES} bytes",
            id="encrypted_root_key_too_large",
        ),
        pytest.param(
            {"input_port_to_file_id": {}},
            "encrypted_root_key",
            id="missing_encrypted_root_key",
        ),
        pytest.param(
            {
                "encrypted_root_key": base64.b64encode(b"fake-kms-ciphertext-blob").decode("ascii"),
                "input_port_to_file_id": {"not-a-uuid": {"input_1": "input_1"}},
            },
            "input_port_to_file_id",
            id="invalid_node_id_in_input_port_map",
        ),
    ],
)
async def test_start_computation_with_invalid_encryption(
    director_v2_service_mock: AioResponsesMock,
    client: TestClient,
    logged_user: LoggedUser,
    project_id: ProjectID,
    user_role: UserRole,
    expected: ExpectedResponse,
    invalid_encryption_body: dict,
    expected_error_fragment: str,
):
    assert client.app

    url = client.app.router["start_computation"].url_for(project_id=f"{project_id}")
    rsp = await client.post(f"{url}", json={"encryption": invalid_encryption_body})
    _, error = await assert_status(
        rsp, status.HTTP_422_UNPROCESSABLE_CONTENT if user_role == UserRole.GUEST else expected.unprocessable
    )
    if user_role not in {UserRole.ANONYMOUS}:
        assert expected_error_fragment in str(error)


_JOB_NAME = "spinal cord model"
_GROUP_NAME = "batch 12"


@pytest.fixture
async def user_project_with_custom_metadata(
    request: pytest.FixtureRequest,
    sqlalchemy_async_engine: AsyncEngine,
    user_project: ProjectDict,
) -> AsyncIterator[ProjectDict]:
    """user_project with the parametrized custom metadata attached"""
    # pylint: disable=contextmanager-generator-missing-cleanup
    async with insert_and_get_row_lifespan(
        sqlalchemy_async_engine,
        table=projects_metadata,
        values={"project_uuid": user_project["uuid"], "custom": request.param},
        pk_col=projects_metadata.c.project_uuid,
    ):
        yield user_project


def _capture_start_computation_options(mocker: MockerFixture) -> list[dict[str, Any]]:
    start_options: list[dict[str, Any]] = []
    original_start = DirectorV2RestClient.start_computation

    async def _spy_start(*args, **options: Any) -> tuple[str, int]:
        start_options.append(options)
        return await original_start(*args, **options)

    mocker.patch.object(DirectorV2RestClient, "start_computation", new=_spy_start)
    return start_options


@pytest.mark.parametrize(
    "user_project_with_custom_metadata, expected_job_metadata",
    [
        pytest.param(
            {"job_name": _JOB_NAME, "group_name": _GROUP_NAME},
            {"job_name": _JOB_NAME, "group_name": _GROUP_NAME},
            id="names_are_forwarded",
        ),
        pytest.param(
            {"job_name": 12, "group_name": 3.5},
            {"job_name": "12", "group_name": "3.5"},
            id="numbers_are_cast_to_strings",
        ),
        pytest.param({"job_name": "", "group_name": ""}, {}, id="empty_values_are_not_forwarded"),
    ],
    indirect=["user_project_with_custom_metadata"],
)
@pytest.mark.parametrize(*standard_role_response(), ids=str)
async def test_start_computation_forwards_job_name_and_group_name(
    director_v2_service_mock: AioResponsesMock,
    mocker: MockerFixture,
    client: TestClient,
    logged_user: LoggedUser,
    user_project_with_custom_metadata: ProjectDict,
    expected_job_metadata: dict[str, str],
    user_role: UserRole,
    expected: ExpectedResponse,
):
    assert client.app
    captured_options = _capture_start_computation_options(mocker)

    url = client.app.router["start_computation"].url_for(project_id=user_project_with_custom_metadata["uuid"])
    rsp = await client.post(f"{url}")
    await assert_status(rsp, status.HTTP_201_CREATED if user_role == UserRole.GUEST else expected.created)

    if user_role != UserRole.ANONYMOUS:
        assert len(captured_options) == 1
        forwarded = {name: value for name, value in captured_options[0].items() if name in ("job_name", "group_name")}
        assert forwarded == expected_job_metadata


@pytest.mark.parametrize(*standard_role_response(), ids=str)
async def test_start_computation_omits_job_metadata_of_a_project_without_it(
    director_v2_service_mock: AioResponsesMock,
    mocker: MockerFixture,
    client: TestClient,
    logged_user: LoggedUser,
    user_project: ProjectDict,
    user_role: UserRole,
    expected: ExpectedResponse,
):
    # a project with no custom metadata must not start a run carrying placeholder names
    assert client.app
    captured_options = _capture_start_computation_options(mocker)

    url = client.app.router["start_computation"].url_for(project_id=user_project["uuid"])
    rsp = await client.post(f"{url}")
    await assert_status(rsp, status.HTTP_201_CREATED if user_role == UserRole.GUEST else expected.created)

    if user_role != UserRole.ANONYMOUS:
        assert len(captured_options) == 1
        assert "job_name" not in captured_options[0]
        assert "group_name" not in captured_options[0]


@pytest.mark.parametrize(*standard_role_response(), ids=str)
async def test_get_computation(
    director_v2_service_mock: AioResponsesMock,
    client: TestClient,
    logged_user: LoggedUser,
    project_id: ProjectID,
    user_role: UserRole,
    expected: ExpectedResponse,
):
    assert client.app
    url = client.app.router["get_computation"].url_for(project_id=f"{project_id}")
    rsp = await client.get(f"{url}")
    await assert_status(rsp, status.HTTP_200_OK if user_role == UserRole.GUEST else expected.ok)


@pytest.mark.parametrize(*standard_role_response(), ids=str)
async def test_stop_computation(
    director_v2_service_mock: AioResponsesMock,
    client: TestClient,
    logged_user: LoggedUser,
    project_id: ProjectID,
    user_role: UserRole,
    expected: ExpectedResponse,
):
    assert client.app
    url = client.app.router["stop_computation"].url_for(project_id=f"{project_id}")
    rsp = await client.post(f"{url}")
    await assert_status(
        rsp,
        (status.HTTP_204_NO_CONTENT if user_role == UserRole.GUEST else expected.no_content),
    )


@pytest.fixture
async def foreign_project(
    client: TestClient,
    tests_data_dir: Path,
    osparc_product_name: ProductName,
) -> AsyncIterator[ProjectDict]:
    """project owned by another USER that the logged user has no access rights to"""
    assert client.app
    async with (
        NewUser(None, client.app) as other_user,
        NewProject(
            {},
            client.app,
            user_id=other_user["id"],
            product_name=osparc_product_name,
            tests_data_dir=tests_data_dir,
        ) as project,
    ):
        yield project


@pytest.fixture
async def foreign_workspace_project(
    client: TestClient,
    sqlalchemy_async_engine: AsyncEngine,
    tests_data_dir: Path,
    osparc_product_name: ProductName,
) -> AsyncIterator[ProjectDict]:
    """project inside a shared workspace owned by another user, invisible to the logged user"""
    assert client.app
    # pylint: disable=contextmanager-generator-missing-cleanup
    async with (
        NewUser(None, client.app) as other_user,
        insert_and_get_row_lifespan(
            sqlalchemy_async_engine,
            table=workspaces,
            values={
                "name": "foreign-workspace",
                "owner_primary_gid": int(other_user["primary_gid"]),
                "product_name": osparc_product_name,
            },
            pk_col=workspaces.c.workspace_id,
        ) as workspace,
        NewProject(
            {"workspace_id": workspace["workspace_id"]},
            client.app,
            user_id=other_user["id"],
            product_name=osparc_product_name,
            tests_data_dir=tests_data_dir,
        ) as project,
    ):
        yield project


@pytest.fixture
async def read_only_shared_project(
    client: TestClient,
    logged_user: UserInfoDict,
    tests_data_dir: Path,
    osparc_product_name: ProductName,
) -> AsyncIterator[ProjectDict]:
    """project owned by another USER, shared read-only with the logged user's personal group"""
    assert client.app
    async with (
        NewUser(None, client.app) as other_user,
        NewProject(
            {
                "access_rights": {
                    f"{logged_user['primary_gid']}": {"read": True, "write": False, "delete": False},
                },
            },
            client.app,
            user_id=other_user["id"],
            product_name=osparc_product_name,
            tests_data_dir=tests_data_dir,
        ) as project,
    ):
        yield project


@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_computations_are_denied_on_projects_without_access(
    director_v2_service_mock: AioResponsesMock,
    client: TestClient,
    logged_user: UserInfoDict,
    foreign_project: ProjectDict,
):
    assert client.app
    project_id = foreign_project["uuid"]

    url = client.app.router["get_computation"].url_for(project_id=project_id)
    rsp = await client.get(f"{url}")
    await assert_status(rsp, status.HTTP_403_FORBIDDEN)

    url = client.app.router["start_computation"].url_for(project_id=project_id)
    rsp = await client.post(f"{url}")
    await assert_status(rsp, status.HTTP_403_FORBIDDEN)

    url = client.app.router["stop_computation"].url_for(project_id=project_id)
    rsp = await client.post(f"{url}")
    await assert_status(rsp, status.HTTP_403_FORBIDDEN)


@pytest.fixture
def app_environment(app_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    # wallet connection in get_wallet_info is gated on this flag; products stay
    # payment-disabled per test, so other tests are unaffected
    monkeypatch.setenv("WEBSERVER_CREDIT_COMPUTATION_ENABLED", "1")
    return app_environment | {"WEBSERVER_CREDIT_COMPUTATION_ENABLED": "1"}


@pytest.fixture
def billed_product(client: TestClient, osparc_product_name: ProductName) -> None:
    """marks the product as payment-enabled (products are read per request from the
    app-cached dictionary)"""
    assert client.app
    products = client.app[PRODUCTS_APPKEY]
    products[osparc_product_name] = products[osparc_product_name].model_copy(update={"is_payment_enabled": True})


@pytest.fixture
async def logged_user_default_wallet(
    client: TestClient,
    logged_user: UserInfoDict,
    osparc_product_name: ProductName,
    sqlalchemy_async_engine: AsyncEngine,
) -> AsyncIterator[WalletID]:
    """wallet owned by the logged user, set as their default preference"""
    assert client.app
    async with insert_and_get_wallet_lifespan(
        sqlalchemy_async_engine,
        product_name=osparc_product_name,
        user_group_id=int(logged_user["primary_gid"]),
        name="logged-user-default-wallet",
    ) as wallet:
        await user_preferences_service.set_frontend_user_preference(
            client.app,
            user_id=UserID(logged_user["id"]),
            product_name=osparc_product_name,
            frontend_preference_identifier=PreferredWalletIdFrontendUserPreference().preference_identifier,
            value=wallet["wallet_id"],
        )
        yield WalletID(wallet["wallet_id"])


@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_computation_start_does_not_link_wallet_of_foreign_project(
    director_v2_service_mock: AioResponsesMock,
    client: TestClient,
    logged_user: UserInfoDict,
    foreign_project: ProjectDict,
    sqlalchemy_async_engine: AsyncEngine,
    billed_product: None,
    logged_user_default_wallet: WalletID,
):
    """a denied start must not connect the attacker's wallet to the foreign project"""
    assert client.app

    url = client.app.router["start_computation"].url_for(project_id=foreign_project["uuid"])
    rsp = await client.post(f"{url}")
    await assert_status(rsp, status.HTTP_403_FORBIDDEN)

    async with sqlalchemy_async_engine.connect() as conn:
        count = (
            await conn.execute(
                sa.select(sa.func.count())
                .select_from(projects_to_wallet)
                .where(projects_to_wallet.c.project_uuid == foreign_project["uuid"])
            )
        ).scalar_one()
    assert count == 0


@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_read_only_collaborator_can_get_but_not_run_computation(
    director_v2_service_mock: AioResponsesMock,
    client: TestClient,
    logged_user: UserInfoDict,
    read_only_shared_project: ProjectDict,
):
    assert client.app
    project_id = read_only_shared_project["uuid"]

    url = client.app.router["get_computation"].url_for(project_id=project_id)
    rsp = await client.get(f"{url}")
    data, _ = await assert_status(rsp, status.HTTP_200_OK)
    assert data
    assert ComputationGet.model_validate(data[0])

    url = client.app.router["start_computation"].url_for(project_id=project_id)
    rsp = await client.post(f"{url}")
    await assert_status(rsp, status.HTTP_403_FORBIDDEN)

    url = client.app.router["stop_computation"].url_for(project_id=project_id)
    rsp = await client.post(f"{url}")
    await assert_status(rsp, status.HTTP_403_FORBIDDEN)


@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_computations_on_unknown_project_are_not_found(
    director_v2_service_mock: AioResponsesMock,
    client: TestClient,
    logged_user: UserInfoDict,
    faker: Faker,
):
    assert client.app
    project_id = f"{faker.uuid4()}"

    url = client.app.router["get_computation"].url_for(project_id=project_id)
    rsp = await client.get(f"{url}")
    await assert_status(rsp, status.HTTP_404_NOT_FOUND)

    url = client.app.router["start_computation"].url_for(project_id=project_id)
    rsp = await client.post(f"{url}")
    await assert_status(rsp, status.HTTP_404_NOT_FOUND)

    url = client.app.router["stop_computation"].url_for(project_id=project_id)
    rsp = await client.post(f"{url}")
    await assert_status(rsp, status.HTTP_404_NOT_FOUND)


@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_computations_on_project_in_inaccessible_workspace_are_forbidden(
    director_v2_service_mock: AioResponsesMock,
    client: TestClient,
    logged_user: UserInfoDict,
    foreign_workspace_project: ProjectDict,
):
    """workspace-access denial must surface as 403, not 500"""
    assert client.app
    project_id = foreign_workspace_project["uuid"]

    url = client.app.router["get_computation"].url_for(project_id=project_id)
    rsp = await client.get(f"{url}")
    await assert_status(rsp, status.HTTP_403_FORBIDDEN)

    url = client.app.router["start_computation"].url_for(project_id=project_id)
    rsp = await client.post(f"{url}")
    await assert_status(rsp, status.HTTP_403_FORBIDDEN)

    url = client.app.router["stop_computation"].url_for(project_id=project_id)
    rsp = await client.post(f"{url}")
    await assert_status(rsp, status.HTTP_403_FORBIDDEN)


@pytest.fixture
async def published_foreign_project(
    client: TestClient,
    fake_project: ProjectDict,
    tests_data_dir: Path,
    osparc_product_name: ProductName,
) -> AsyncIterator[ProjectDict]:
    """template owned by another user, published so that everyone (incl. GUESTs) has read access"""
    assert client.app
    async with NewUser(None, client.app) as other_user:
        project_data = deepcopy(fake_project)
        project_data["name"] = "Published template"
        project_data["published"] = True
        project_data["access_rights"] = {
            # everyone HAS read access
            "1": {"read": True, "write": False, "delete": False},
        }
        async with NewProject(
            project_data,
            client.app,
            user_id=other_user["id"],
            as_template=True,
            product_name=osparc_product_name,
            tests_data_dir=tests_data_dir,
        ) as template_project:
            yield template_project


@pytest.mark.parametrize("user_role", [UserRole.GUEST])
async def test_guest_can_read_published_project_but_not_run_computation(
    director_v2_service_mock: AioResponsesMock,
    client: TestClient,
    logged_user: UserInfoDict,
    published_foreign_project: ProjectDict,
):
    """a GUEST keeps read-only access to published templates: get is served, run is refused
    (running on a project the guest owns is covered by the GUEST cases in test_start/get/stop_computation)"""
    assert client.app
    project_id = published_foreign_project["uuid"]

    url = client.app.router["get_computation"].url_for(project_id=project_id)
    rsp = await client.get(f"{url}")
    data, _ = await assert_status(rsp, status.HTTP_200_OK)
    assert data
    assert ComputationGet.model_validate(data[0])

    url = client.app.router["start_computation"].url_for(project_id=project_id)
    rsp = await client.post(f"{url}")
    await assert_status(rsp, status.HTTP_403_FORBIDDEN)

    url = client.app.router["stop_computation"].url_for(project_id=project_id)
    rsp = await client.post(f"{url}")
    await assert_status(rsp, status.HTTP_403_FORBIDDEN)


@pytest.fixture
def mock_rpc_list_computations_latest_iteration_tasks(
    mocker: MockerFixture,
    user_project: ProjectDict,
) -> ComputationRunRpcGetPage:
    project_uuid = user_project["uuid"]
    example = _first_schema_example(ComputationRunRpcGet)
    example["project_uuid"] = project_uuid
    example["info"]["project_metadata"]["root_parent_project_id"] = project_uuid

    return mocker.patch(
        "simcore_service_webserver.director_v2._computations_service.computations.list_computations_latest_iteration_page",
        spec=True,
        return_value=ComputationRunRpcGetPage(
            items=[ComputationRunRpcGet.model_validate(example)],
            total=1,
        ),
    )


@pytest.fixture
def mock_rpc_list_computation_iterations(
    mocker: MockerFixture,
    user_project: ProjectDict,
) -> ComputationRunRpcGetPage:
    project_uuid = user_project["uuid"]
    example_1 = _first_schema_example(ComputationRunRpcGet)
    example_1["project_uuid"] = project_uuid
    example_2 = _first_schema_example(ComputationRunRpcGet)
    example_2["project_uuid"] = project_uuid
    example_2["iteration"] = 2

    return mocker.patch(
        "simcore_service_webserver.director_v2._computations_service.computations.list_computations_iterations_page",
        spec=True,
        return_value=ComputationRunRpcGetPage(
            items=[
                ComputationRunRpcGet.model_validate(example_1),
                ComputationRunRpcGet.model_validate(example_2),
            ],
            total=2,
        ),
    )


@pytest.fixture
def mock_rpc_list_computations_latest_iteration_tasks_page(
    mocker: MockerFixture,
    user_project: ProjectDict,
) -> ComputationTaskRpcGetPage:
    project_uuid = user_project["uuid"]
    workbench_ids = list(user_project["workbench"].keys())
    example = _first_schema_example(ComputationTaskRpcGet)
    example["node_id"] = workbench_ids[0]
    example["project_uuid"] = project_uuid

    return mocker.patch(
        "simcore_service_webserver.director_v2._computations_service.computations.list_computations_latest_iteration_tasks_page",
        spec=True,
        return_value=ComputationTaskRpcGetPage(
            items=[ComputationTaskRpcGet.model_validate(example)],
            total=1,
        ),
    )


@pytest.mark.parametrize(*standard_role_response(), ids=str)
async def test_list_computations_latest_iteration(
    director_v2_service_mock: AioResponsesMock,
    user_project: ProjectDict,
    client: TestClient,
    logged_user: LoggedUser,
    user_role: UserRole,
    expected: ExpectedResponse,
    mock_rpc_list_computations_latest_iteration_tasks: None,
    mock_rpc_list_computations_latest_iteration_tasks_page: None,
    mock_rpc_list_computation_iterations: None,
):
    assert client.app
    url = client.app.router["list_computations_latest_iteration"].url_for()
    resp = await client.get(f"{url}")
    data, _ = await assert_status(resp, status.HTTP_200_OK if user_role == UserRole.GUEST else expected.ok)
    if user_role != UserRole.ANONYMOUS:
        assert ComputationRunRestGet.model_validate(data[0])
        assert data[0]["rootProjectName"] == user_project["name"]

    url = client.app.router["list_computation_iterations"].url_for(project_id=f"{user_project['uuid']}")
    resp = await client.get(f"{url}")
    data, _ = await assert_status(resp, status.HTTP_200_OK if user_role == UserRole.GUEST else expected.ok)
    if user_role != UserRole.ANONYMOUS:
        assert ComputationRunRestGet.model_validate(data[0])
        assert len(data) == 2
        assert data[0]["rootProjectName"] == user_project["name"]
        assert data[1]["rootProjectName"] == user_project["name"]

    url = client.app.router["list_computations_latest_iteration_tasks"].url_for(project_id=f"{user_project['uuid']}")
    resp = await client.get(f"{url}")
    data, _ = await assert_status(resp, status.HTTP_200_OK if user_role == UserRole.GUEST else expected.ok)
    if user_role != UserRole.ANONYMOUS:
        assert ComputationTaskRestGet.model_validate(data[0])


@pytest.fixture
def mock_rpc_list_computation_collection_runs_page(
    mocker: MockerFixture,
    user_project: ProjectDict,
) -> ComputationCollectionRunRpcGetPage:
    project_uuid = user_project["uuid"]
    example = _first_schema_example(ComputationCollectionRunRpcGet)
    example["project_ids"] = [project_uuid]
    example["info"]["project_metadata"]["root_parent_project_id"] = project_uuid

    return mocker.patch(
        "simcore_service_webserver.director_v2._computations_service.computations.list_computation_collection_runs_page",
        spec=True,
        return_value=ComputationCollectionRunRpcGetPage(
            items=[ComputationCollectionRunRpcGet.model_validate(example)],
            total=1,
        ),
    )


@pytest.fixture
def mock_rpc_list_computation_collection_run_tasks_page(
    mocker: MockerFixture,
    user_project: ProjectDict,
) -> str:
    project_uuid = user_project["uuid"]
    workbench_ids = list(user_project["workbench"].keys())
    example = _first_schema_example(ComputationCollectionRunTaskRpcGet)
    example["node_id"] = workbench_ids[0]
    example["project_uuid"] = project_uuid

    mocker.patch(
        "simcore_service_webserver.director_v2._computations_service.computations.list_computation_collection_run_tasks_page",
        spec=True,
        return_value=ComputationCollectionRunTaskRpcGetPage(
            items=[ComputationCollectionRunTaskRpcGet.model_validate(example)],
            total=1,
        ),
    )

    return workbench_ids[0]


@pytest.mark.parametrize(*standard_role_response(), ids=str)
async def test_list_computation_collection_runs_and_tasks(
    director_v2_service_mock: AioResponsesMock,
    user_project: ProjectDict,
    client: TestClient,
    logged_user: LoggedUser,
    user_role: UserRole,
    expected: ExpectedResponse,
    mock_rpc_list_computation_collection_runs_page: None,
    mock_rpc_list_computation_collection_run_tasks_page: str,
    faker: Faker,
):
    assert client.app
    url = client.app.router["list_computation_collection_runs"].url_for()
    resp = await client.get(f"{url}")
    data, _ = await assert_status(resp, status.HTTP_200_OK if user_role == UserRole.GUEST else expected.ok)
    if user_role != UserRole.ANONYMOUS:
        assert ComputationCollectionRunRestGet.model_validate(data[0])
        assert data[0]["name"] == user_project["name"]

    url = client.app.router["list_computation_collection_run_tasks"].url_for(collection_run_id=faker.uuid4())
    resp = await client.get(f"{url}")
    data, _ = await assert_status(resp, status.HTTP_200_OK if user_role == UserRole.GUEST else expected.ok)
    if user_role != UserRole.ANONYMOUS:
        assert ComputationCollectionRunTaskRestGet.model_validate(data[0])
        assert len(data) == 1
        assert (
            data[0]["name"] == user_project["workbench"][mock_rpc_list_computation_collection_run_tasks_page]["label"]
        )


@pytest.fixture
async def populated_comp_run_collection(
    client: TestClient,
    postgres_db: sa.engine.Engine,
):
    assert client.app
    example = _first_schema_example(ComputationCollectionRunRpcGet)
    collection_run_id = example["collection_run_id"]

    with postgres_db.connect() as con:
        con.execute(
            comp_runs_collections.insert()
            .values(
                collection_run_id=collection_run_id,
                client_or_system_generated_id=collection_run_id,
                client_or_system_generated_display_name="My Collection Run",
                is_generated_by_system=False,
                created=sa.func.now(),  # pylint: disable=not-callable
                modified=sa.func.now(),  # pylint: disable=not-callable
            )
            .returning(comp_runs_collections.c.collection_run_id)
        )
        yield
        con.execute(comp_runs_collections.delete())


@pytest.mark.parametrize(*standard_role_response(), ids=str)
async def test_list_computation_collection_runs_with_client_defined_name(
    director_v2_service_mock: AioResponsesMock,
    user_project: ProjectDict,
    client: TestClient,
    logged_user: LoggedUser,
    user_role: UserRole,
    expected: ExpectedResponse,
    populated_comp_run_collection: None,
    mock_rpc_list_computation_collection_runs_page: None,
):
    assert client.app
    url = client.app.router["list_computation_collection_runs"].url_for()
    resp = await client.get(f"{url}")
    data, _ = await assert_status(resp, status.HTTP_200_OK if user_role == UserRole.GUEST else expected.ok)
    if user_role != UserRole.ANONYMOUS:
        assert ComputationCollectionRunRestGet.model_validate(data[0])
        assert data[0]["name"] == "My Collection Run"


@pytest.mark.parametrize(*standard_role_response(), ids=str)
async def test_list_computation_collection_runs_with_filter_only_running(
    director_v2_service_mock: AioResponsesMock,
    user_project: ProjectDict,
    client: TestClient,
    logged_user: LoggedUser,
    user_role: UserRole,
    expected: ExpectedResponse,
    populated_comp_run_collection: None,
    mock_rpc_list_computation_collection_runs_page: None,
):
    assert client.app
    url = client.app.router["list_computation_collection_runs"].url_for()
    query_parameters = {"filter_only_running": "true"}
    url_with_query = url.with_query(**query_parameters)
    resp = await client.get(f"{url_with_query}")
    data, _ = await assert_status(resp, status.HTTP_200_OK if user_role == UserRole.GUEST else expected.ok)
    if user_role != UserRole.ANONYMOUS:
        assert ComputationCollectionRunRestGet.model_validate(data[0])


@pytest.mark.parametrize(*standard_role_response(), ids=str)
async def test_list_computation_collection_runs_with_filter_root_project(
    director_v2_service_mock: AioResponsesMock,
    user_project: ProjectDict,
    client: TestClient,
    logged_user: LoggedUser,
    user_role: UserRole,
    expected: ExpectedResponse,
    populated_comp_run_collection: None,
    mock_rpc_list_computation_collection_runs_page: None,
):
    assert client.app
    url = client.app.router["list_computation_collection_runs"].url_for()
    query_parameters = {"filter_by_root_project_id": user_project["uuid"]}
    url_with_query = url.with_query(**query_parameters)
    resp = await client.get(f"{url_with_query}")
    data, _ = await assert_status(resp, status.HTTP_200_OK if user_role == UserRole.GUEST else expected.ok)
    if user_role != UserRole.ANONYMOUS:
        assert ComputationCollectionRunRestGet.model_validate(data[0])


@pytest.fixture
async def populated_project_metadata(
    client: TestClient,
    logged_user: LoggedUser,
    user_project: ProjectDict,
    postgres_db: sa.engine.Engine,
):
    assert client.app
    project_uuid = user_project["uuid"]
    with postgres_db.connect() as con:
        con.execute(projects_metadata.insert().values(project_uuid=project_uuid, custom={"job_name": "My Job Name"}))
        yield
        con.execute(projects_metadata.delete())


@pytest.mark.parametrize(*standard_role_response(), ids=str)
async def test_list_computation_collection_runs_tasks_with_different_names(
    director_v2_service_mock: AioResponsesMock,
    user_project: ProjectDict,
    client: TestClient,
    logged_user: LoggedUser,
    user_role: UserRole,
    expected: ExpectedResponse,
    populated_project_metadata: None,
    mock_rpc_list_computation_collection_run_tasks_page: str,
    faker: Faker,
):
    assert client.app
    url = client.app.router["list_computation_collection_run_tasks"].url_for(collection_run_id=faker.uuid4())
    resp = await client.get(f"{url}")
    data, _ = await assert_status(resp, status.HTTP_200_OK if user_role == UserRole.GUEST else expected.ok)
    if user_role != UserRole.ANONYMOUS:
        assert ComputationCollectionRunTaskRestGet.model_validate(data[0])
        assert data[0]["name"] == "My Job Name"


#
# CHARACTERIZATION TESTS (pin the state of the DB, not the code that produces it)
#


@pytest.mark.parametrize("user_role", [UserRole.USER])
@pytest.mark.parametrize(
    "wallet_info_expected",
    [
        pytest.param(
            WalletInfo(wallet_id=WalletID(1), wallet_name="Test Wallet", wallet_credit_amount=Decimal(100)), id="billed"
        ),
        pytest.param(None, id="not_billed"),
    ],
)
async def test_start_computation_forwards_wallet_info_and_repairs_pricing_when_billed(
    director_v2_service_mock: AioResponsesMock,
    client: TestClient,
    logged_user: LoggedUser,
    user_project: ProjectDict,
    mocker: MockerFixture,
    sqlalchemy_async_engine: AsyncEngine,
    wallet_info_expected: WalletInfo | None,
    mock_rut_default_pricing_unit: None,
    mocked_director_v2_node_sizing: mock.AsyncMock,
    create_billed_product: Callable[[], None],
):
    """A run fetches the requester's wallet when it has billable services, and repairs
    the nodes' pricing state only when the product pays for them.

    Frontend nodes are never linked. `assert_called_once` pins the number of wallet
    fetches per run. Expected sizings are the named t3.medium constants.
    """
    assert client.app

    mocked_get_wallet_info = mocker.patch(
        "simcore_service_webserver.director_v2._controller.rest._director_v2_service.get_wallet_info",
        autospec=True,
        return_value=wallet_info_expected,
    )
    mocked_start = mocker.patch.object(
        DirectorV2RestClient,
        "start_computation",
        autospec=True,
        return_value=(user_project["uuid"], status.HTTP_201_CREATED),
    )

    if wallet_info_expected is not None:
        # a product takes ownership of its nodes' pricing state only when it says so
        create_billed_product()

    state_before = await get_node_pricing_state(sqlalchemy_async_engine, user_project["uuid"])
    assert state_before, "the test project must have nodes"
    assert all(node_state.pricing_unit_id is None for node_state in state_before.values())

    url = client.app.router["start_computation"].url_for(project_id=user_project["uuid"])
    rsp = await client.post(f"{url}")
    data, _ = await assert_status(rsp, status.HTTP_201_CREATED)
    assert data["pipeline_id"] == user_project["uuid"]

    # the wallet was resolved by the web-server and forwarded verbatim
    mocked_get_wallet_info.assert_called_once()
    assert mocked_start.call_count == 1
    assert mocked_start.call_args.kwargs["wallet_info"] == wallet_info_expected

    state_after = await get_node_pricing_state(sqlalchemy_async_engine, user_project["uuid"])

    if wallet_info_expected is None:
        # not billed: the web-server wrote nothing to the nodes' pricing state
        assert state_after == state_before
        assert all(node_state.pricing_unit_id is None for node_state in state_after.values())
        mocked_director_v2_node_sizing.assert_not_called()
        return

    # billed: computational and dynamic nodes are linked to the default unit and
    # sized for its machine, frontend nodes are untouched
    comp_node_id = next(
        NodeID(node_id) for node_id, node in user_project["workbench"].items() if "/comp/" in node["key"]
    )
    dynamic_node_id = next(
        NodeID(node_id) for node_id, node in user_project["workbench"].items() if "/dynamic/" in node["key"]
    )
    for node_id in (comp_node_id, dynamic_node_id):
        assert state_after[node_id].pricing_plan_id == DEFAULT_PRICING_PLAN_ID
        assert state_after[node_id].pricing_unit_id == DEFAULT_PRICING_UNIT_ID

    comp_node_resources = state_after[comp_node_id].required_resources
    assert comp_node_resources
    comp_resources = comp_node_resources["container"]["resources"]
    assert comp_resources["CPU"]["limit"] == pytest.approx(T3_MEDIUM_DASK_WORKER_CPUS)
    assert comp_resources["RAM"]["limit"] == T3_MEDIUM_DASK_WORKER_RAM_BYTES

    dynamic_node_resources = state_after[dynamic_node_id].required_resources
    assert dynamic_node_resources
    dynamic_resources = dynamic_node_resources["container"]["resources"]
    assert dynamic_resources["CPU"]["limit"] == pytest.approx(T3_MEDIUM_DYNAMIC_SIDECAR_CPUS)
    assert dynamic_resources["RAM"]["limit"] == T3_MEDIUM_DYNAMIC_SIDECAR_RAM_BYTES

    for node_id, node_state in state_after.items():
        if node_id not in (comp_node_id, dynamic_node_id):
            assert node_state == state_before[node_id]

    assert mocked_director_v2_node_sizing.call_count == 2


@pytest.mark.parametrize("user_role", [UserRole.USER])
@pytest.mark.parametrize(
    "pricing_failure,expected_status,expected_msg",
    [
        pytest.param(
            "sizing_unavailable",
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "The clusters-keeper service is currently unavailable.",
            id="director-v2-unreachable",
        ),
        pytest.param(
            "no_default_unit",
            status.HTTP_404_NOT_FOUND,
            "The default pricing unit could not be found.",
            id="no-default-pricing-unit",
        ),
        pytest.param(
            "tracker_unreachable",
            status.HTTP_503_SERVICE_UNAVAILABLE,
            MSG_RESOURCE_USAGE_TRACKER_SERVICE_UNAVAILABLE,
            id="resource-usage-tracker-unreachable",
        ),
    ],
)
async def test_start_computation_is_not_forwarded_when_a_node_cannot_be_priced(
    director_v2_service_mock: AioResponsesMock,
    client: TestClient,
    logged_user: LoggedUser,
    user_project: ProjectDict,
    mocker: MockerFixture,
    aioresponses_mocker: AioResponsesMock,
    clear_pricing_lookup_caches: None,
    mocked_director_v2_node_sizing: mock.AsyncMock,
    with_billed_product: None,
    pricing_failure: str,
    expected_status: int,
    expected_msg: str,
):
    """A node whose pricing cannot be brought up to date fails the start instead of
    forwarding it, so the run never starts unbilled.

    `expected_status`/`expected_msg` are what the web-server answers for the reason the node
    cannot be priced: 503 when director-v2 (and with it clusters-keeper) or the
    resource-usage-tracker is unreachable, 404 when the product has no DEFAULT pricing unit
    for the service.
    """
    assert client.app
    mocked_start = mocker.patch.object(
        DirectorV2RestClient,
        "start_computation",
        autospec=True,
        return_value=(user_project["uuid"], status.HTTP_201_CREATED),
    )
    # the wallet is resolved before the pricing repair, so it must not be what fails here
    mocker.patch(
        "simcore_service_webserver.director_v2._controller.rest._director_v2_service.get_wallet_info",
        autospec=True,
        return_value=WalletInfo(wallet_id=WalletID(1), wallet_name="Test Wallet", wallet_credit_amount=Decimal(100)),
    )
    unit = make_pricing_unit(
        pricing_unit_id=1,
        default=pricing_failure != "no_default_unit",
        aws_ec2_instance=T3_MEDIUM_NAME,
    )
    plan = RutPricingPlanGet.model_validate(RutPricingPlanGet.model_json_schema()["examples"][0]).model_copy(
        update={"pricing_plan_id": 1, "pricing_units": [unit]}
    )
    settings = get_rut_plugin_settings(client.app)
    pricing_plan_url = re.compile(rf"^{re.escape(f'{settings.api_base_url}')}/services/[^/]+/[^/]+/pricing-plan.*$")
    if pricing_failure == "tracker_unreachable":
        # the client turns a connection error into web.HTTPServiceUnavailable, which the repair raises as
        # ResourceUsageTrackerNotAvailableError
        aioresponses_mocker.get(
            pricing_plan_url, exception=ClientConnectionError("resource usage tracker unreachable"), repeat=True
        )
    else:
        aioresponses_mocker.get(pricing_plan_url, payload=jsonable_encoder(plan), repeat=True)
    if pricing_failure == "sizing_unavailable":
        mocked_director_v2_node_sizing.side_effect = TimeoutError("clusters-keeper unreachable")

    url = client.app.router["start_computation"].url_for(project_id=user_project["uuid"])
    rsp = await client.post(f"{url}")
    _, error = await assert_status(rsp, expected_status)

    # not just any 404/503: the one of the node that could not be priced
    assert error["message"] == expected_msg
    mocked_start.assert_not_called()


@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_start_computation_is_not_forwarded_when_a_node_cannot_be_sized(
    director_v2_service_mock: AioResponsesMock,
    client: TestClient,
    logged_user: LoggedUser,
    user_project: ProjectDict,
    mocker: MockerFixture,
    sqlalchemy_async_engine: AsyncEngine,
    mock_rut_default_pricing_unit: None,
    mocked_director_v2_node_sizing: mock.AsyncMock,
    with_billed_product: None,
):
    """A multi-container computational node cannot be sized for a machine, so its resources
    cannot describe the machine of its pricing unit: the start fails with 422 rather than
    running an analysis that would be billed for a machine it does not run on.
    """
    assert client.app
    mocked_start = mocker.patch.object(
        DirectorV2RestClient,
        "start_computation",
        autospec=True,
        return_value=(user_project["uuid"], status.HTTP_201_CREATED),
    )
    mocker.patch(
        "simcore_service_webserver.director_v2._controller.rest._director_v2_service.get_wallet_info",
        autospec=True,
        return_value=WalletInfo(wallet_id=WalletID(1), wallet_name="Test Wallet", wallet_credit_amount=Decimal(100)),
    )

    comp_node_id = next(
        NodeID(node_id) for node_id, node in user_project["workbench"].items() if "/comp/" in node["key"]
    )
    comp_node_key = user_project["workbench"][f"{comp_node_id}"]["key"]
    await set_node_required_resources(
        sqlalchemy_async_engine,
        user_project["uuid"],
        comp_node_id,
        multi_container_required_resources(f"{comp_node_key}:1.0.0", ["model", "worker"]),
    )

    url = client.app.router["start_computation"].url_for(project_id=user_project["uuid"])
    rsp = await client.post(f"{url}")
    _, error = await assert_status(rsp, status.HTTP_422_UNPROCESSABLE_CONTENT)

    assert error["message"] == (
        f"The resources of node '{comp_node_id}' in project '{user_project['uuid']}' cannot be sized "
        "for the machine of its pricing unit"
    )
    mocked_start.assert_not_called()


@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_start_computation_is_not_forwarded_when_the_catalog_cannot_answer_for_a_node(
    director_v2_service_mock: AioResponsesMock,
    client: TestClient,
    logged_user: LoggedUser,
    user_project: ProjectDict,
    mocker: MockerFixture,
    sqlalchemy_async_engine: AsyncEngine,
    aioresponses_mocker: AioResponsesMock,
    mock_rut_default_pricing_unit: None,
    mocked_director_v2_node_sizing: mock.AsyncMock,
    with_billed_product: None,
):
    """Sizing a node that has no `required_resources` asks the catalog for the service's
    defaults. When the catalog cannot answer, the start answers 503 like every other
    unreachable dependency does, and is not forwarded.
    """
    assert client.app
    mocked_start = mocker.patch.object(
        DirectorV2RestClient,
        "start_computation",
        autospec=True,
        return_value=(user_project["uuid"], status.HTTP_201_CREATED),
    )
    mocker.patch(
        "simcore_service_webserver.director_v2._controller.rest._director_v2_service.get_wallet_info",
        autospec=True,
        return_value=WalletInfo(wallet_id=WalletID(1), wallet_name="Test Wallet", wallet_credit_amount=Decimal(100)),
    )

    comp_node_id = next(
        NodeID(node_id) for node_id, node in user_project["workbench"].items() if "/comp/" in node["key"]
    )
    await set_node_required_resources(sqlalchemy_async_engine, user_project["uuid"], comp_node_id, {})

    catalog_settings = get_catalog_plugin_settings(client.app)
    catalog_resources_url = re.compile(
        rf"^{re.escape(f'{catalog_settings.api_base_url}/services')}/[^/]+/[^/]+/resources.*$"
    )
    aioresponses_mocker.get(catalog_resources_url, exception=ClientConnectionError("catalog unreachable"), repeat=True)

    url = client.app.router["start_computation"].url_for(project_id=user_project["uuid"])
    rsp = await client.post(f"{url}")
    _, error = await assert_status(rsp, status.HTTP_503_SERVICE_UNAVAILABLE)

    assert error["message"] == MSG_CATALOG_SERVICE_UNAVAILABLE
    mocked_start.assert_not_called()


@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_start_computation_forwards_every_runnable_project(
    director_v2_service_mock: AioResponsesMock,
    client: TestClient,
    logged_user: LoggedUser,
    user_project: ProjectDict,
    mocker: MockerFixture,
    faker: Faker,
):
    """When the product's run policy returns several runnable projects (e.g. a project
    that must be forked per variant), the web-server forwards one start request to
    director-v2 per project, all of them with the same `wallet_info`, and still answers with
    the pipeline_id of the project the user started.

    The pricing repair before forwarding writes nothing here: this test's product does not
    bill for resources.
    """
    assert client.app

    wallet = WalletInfo(wallet_id=WalletID(1), wallet_name="Test Wallet", wallet_credit_amount=Decimal(100))
    mocker.patch(
        "simcore_service_webserver.director_v2._controller.rest._director_v2_service.get_wallet_info",
        autospec=True,
        return_value=wallet,
    )

    # the run policy yields 2 runnable variants: the caller project and a fork
    # (a run policy always answers with ProjectIDs, which is what the repair below receives)
    forked_project_id = ProjectID(f"{faker.uuid4()}")
    runnable_project_ids: list[ProjectID] = [ProjectID(user_project["uuid"]), forked_project_id]
    run_policy = mocker.Mock()
    run_policy.get_or_create_runnable_projects = mocker.AsyncMock(return_value=(runnable_project_ids, []))
    mocker.patch(
        "simcore_service_webserver.director_v2._controller.rest.get_project_run_policy",
        autospec=True,
        return_value=run_policy,
    )

    async def _fake_start(self, project_id, *_args, **_kwargs):
        return (f"{project_id}", status.HTTP_201_CREATED)

    mocked_start = mocker.patch.object(
        DirectorV2RestClient, "start_computation", autospec=True, side_effect=_fake_start
    )

    url = client.app.router["start_computation"].url_for(project_id=user_project["uuid"])
    rsp = await client.post(f"{url}")
    data, _ = await assert_status(rsp, status.HTTP_201_CREATED)
    assert data["pipeline_id"] == user_project["uuid"]

    # one forwarded start per runnable project, all carrying the same wallet_info
    assert mocked_start.call_count == len(runnable_project_ids)
    forwarded_project_ids = {call.args[1] for call in mocked_start.call_args_list}
    assert forwarded_project_ids == set(runnable_project_ids)
    for call in mocked_start.call_args_list:
        assert call.kwargs["wallet_info"] == wallet


# --- computations are bound to the project's product (see project:clone guard) ---


@pytest.fixture
async def project_in_second_product(
    client: TestClient,
    logged_user: UserInfoDict,
    postgres_db: sa.engine.Engine,
    s4l_products_db: ProductName,
) -> AsyncIterator[ProjectID]:
    """A project owned by the logged user in the s4l product.

    The app caches products at startup, so the product map is reloaded to make
    the newly inserted product discoverable.
    """
    assert client.app
    await auto_add_user_to_product_group(client.app, user_id=UserID(logged_user["id"]), product_name=s4l_products_db)
    client.app[PRODUCTS_APPKEY] = {product.name: product for product in await load_products(client.app)}
    project = await create_project(
        client.app,
        params_override={"uuid": f"{uuidlib.uuid4()}", "name": "project in second product"},
        user_id=logged_user["id"],
        product_name=s4l_products_db,
    )
    project_id = ProjectID(project["uuid"])
    yield project_id
    with postgres_db.connect() as conn:
        conn.execute(projects.delete().where(projects.c.uuid == f"{project_id}"))


@pytest.mark.parametrize("user_role", [UserRole.USER])
async def test_computation_ops_denied_when_claimed_product_mismatches_project_product(
    director_v2_service_mock: AioResponsesMock,
    client: TestClient,
    logged_user: UserInfoDict,
    project_in_second_product: ProjectID,
    osparc_product_name: ProductName,
):
    """Endpoints must refuse to act on a project of another product (money-path binding)."""
    assert client.app
    headers = {X_PRODUCT_NAME_HEADER: osparc_product_name}

    url = client.app.router["start_computation"].url_for(project_id=f"{project_in_second_product}")
    rsp = await client.post(f"{url}", headers=headers)
    await assert_status(rsp, status.HTTP_400_BAD_REQUEST)

    url = client.app.router["stop_computation"].url_for(project_id=f"{project_in_second_product}")
    rsp = await client.post(f"{url}", headers=headers)
    await assert_status(rsp, status.HTTP_400_BAD_REQUEST)

    url = client.app.router["get_computation"].url_for(project_id=f"{project_in_second_product}")
    rsp = await client.get(f"{url}", headers=headers)
    await assert_status(rsp, status.HTTP_400_BAD_REQUEST)
