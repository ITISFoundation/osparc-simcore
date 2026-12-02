# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable
# pylint: disable=too-many-arguments
# pylint: disable=protected-access

import asyncio
import contextlib
import random
import re
import textwrap
import uuid
from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterator,
)
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from typing import Any, Final
from unittest import mock
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
import redis.asyncio as aioredis
import sqlalchemy as sa
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from celery_library.async_jobs import (
    AsyncJobResultUpdate,
)
from faker import Faker
from models_library.api_schemas_async_jobs.async_jobs import AsyncJobStatus
from models_library.api_schemas_directorv2.dynamic_services import DynamicServiceGet
from models_library.api_schemas_resource_usage_tracker.pricing_plans import (
    RutPricingPlanGet,
    RutPricingUnitGet,
)
from models_library.notifications.rpc._message import SendMessageResponse
from models_library.products import ProductName
from models_library.progress_bar import ProgressReport
from models_library.services_enums import ServiceState
from models_library.users import UserID
from models_library.utils.fastapi_encoders import jsonable_encoder
from pydantic import ByteSize, TypeAdapter
from pytest_mock import MockerFixture, MockType
from pytest_simcore.aioresponses_mocker import AioResponsesMock
from pytest_simcore.helpers.faker_factories import random_product
from pytest_simcore.helpers.monkeypatch_envs import setenvs_from_dict
from pytest_simcore.helpers.postgres_tools import insert_and_get_row_lifespan
from pytest_simcore.helpers.project_nodes_pricing import (
    DEFAULT_PRICING_PLAN_ID,
    DEFAULT_PRICING_UNIT_ID,
    T3_MEDIUM_NAME,
    fake_compute_node_resources_for_hardware,
    make_pricing_unit,
    regex_for_rut_pricing_unit,
)
from pytest_simcore.helpers.typing_env import EnvVarsDict
from pytest_simcore.helpers.valkey_tools import flush_databases
from pytest_simcore.helpers.webserver_parametrizations import MockedStorageSubsystem
from pytest_simcore.helpers.webserver_projects import NewProject
from pytest_simcore.helpers.webserver_users import UserInfoDict
from servicelib import tracing
from servicelib.rabbitmq import RabbitMQRPCClient
from servicelib.rabbitmq.rpc_interfaces.webserver.v1 import WebServerRpcClient
from settings_library.rabbit import RabbitSettings
from settings_library.redis import RedisDatabase, RedisSettings
from simcore_postgres_database.models.groups import GroupType, groups
from simcore_postgres_database.models.groups_extra_properties import (
    groups_extra_properties,
)
from simcore_postgres_database.models.products import products
from simcore_postgres_database.models.products_prices import products_prices
from simcore_postgres_database.utils_products import (
    get_default_product_name,
    get_or_create_product_group,
)
from simcore_service_webserver.application import create_application
from simcore_service_webserver.application_settings import (
    get_application_settings,
)
from simcore_service_webserver.application_settings_utils import AppConfigDict
from simcore_service_webserver.constants import (
    INDEX_RESOURCE_NAME,
)
from simcore_service_webserver.db.plugin import get_asyncpg_engine
from simcore_service_webserver.director_v2 import director_v2_service
from simcore_service_webserver.notifications import _service
from simcore_service_webserver.products._application_keys import PRODUCTS_APPKEY
from simcore_service_webserver.projects import _projects_service
from simcore_service_webserver.projects.models import ProjectDict
from simcore_service_webserver.projects.utils import NodesMap
from simcore_service_webserver.resource_usage.settings import (
    get_plugin_settings as get_rut_plugin_settings,
)
from simcore_service_webserver.statics._constants import (
    FRONTEND_APP_DEFAULT,
    FRONTEND_APPS_AVAILABLE,
)
from sqlalchemy.ext.asyncio import AsyncEngine


@pytest.fixture(autouse=True)
def disable_swagger_doc_generation(monkeypatch: pytest.MonkeyPatch, osparc_simcore_root_dir: Path):
    """
    by not enabling the swagger documentation, 1.8s per test is gained
    """
    monkeypatch.setenv("REST_SWAGGER_API_DOC_ENABLED", "0")
    monkeypatch.setenv("WEBSERVER_GARBAGE_COLLECTOR", "null")


# WEB SERVER/CLIENT FIXTURES ------------------------------------------------


@pytest.fixture
def webserver_test_server_port(unused_tcp_port_factory: Callable):
    # used to create a TestServer that emulates web-server service
    return unused_tcp_port_factory()


@pytest.fixture
def storage_test_server_port(unused_tcp_port_factory: Callable, webserver_test_server_port: int):
    # used to create a TestServer that emulates storage service
    port = unused_tcp_port_factory()
    assert port != webserver_test_server_port
    return port


@pytest.fixture
def app_environment(
    monkeypatch: pytest.MonkeyPatch,
    default_app_cfg: AppConfigDict,
    mock_env_devel_environment: EnvVarsDict,
    storage_test_server_port: int,
    monkeypatch_setenv_from_app_config: Callable[[AppConfigDict], EnvVarsDict],
    service_name: str,
    postgres_env_vars_dict: EnvVarsDict,
    redis_service: RedisSettings,
    rabbit_service: RabbitSettings,
) -> EnvVarsDict:
    # WARNING: this fixture is commonly overridden. Check before renaming.
    """overridable fixture that defines the ENV for the webserver application
    based on legacy application config files.

    override like so:
    @pytest.fixture
    def app_environment(app_environment: EnvVarsDict, monkeypatch: pytest.MonkeyPatch) -> EnvVarsDict:
        monkeypatch.setenv("MODIFIED_ENV", "VALUE")
        return app_environment | {"MODIFIED_ENV":"VALUE"}
    """
    # NOTE: remains from from old cfg
    cfg = deepcopy(default_app_cfg)
    cfg["storage"]["port"] = storage_test_server_port
    envs_app_cfg = monkeypatch_setenv_from_app_config(cfg)

    # the legacy config hardcodes 127.0.0.1 with the fixed ports of the old docker-compose
    # file; the swarm stack publishes its ports dynamically, so the coordinates of the
    # deployed postgres/redis/rabbit services always win over it
    envs_core_services = setenvs_from_dict(
        monkeypatch,
        {
            **postgres_env_vars_dict,
            "REDIS_HOST": redis_service.REDIS_HOST,
            "REDIS_PORT": f"{redis_service.REDIS_PORT}",
            "REDIS_PASSWORD": redis_service.REDIS_PASSWORD.get_secret_value()
            if redis_service.REDIS_PASSWORD
            else "null",
            "REDIS_DB_OFFSET": f"{redis_service.REDIS_DB_OFFSET}",
            "RABBIT_HOST": rabbit_service.RABBIT_HOST,
            "RABBIT_PORT": f"{rabbit_service.RABBIT_PORT}",
            "RABBIT_USER": rabbit_service.RABBIT_USER,
            "RABBIT_SECURE": f"{rabbit_service.RABBIT_SECURE}",
            "RABBIT_PASSWORD": rabbit_service.RABBIT_PASSWORD.get_secret_value(),
            "RABBIT_VHOST": rabbit_service.RABBIT_VHOST,
        },
    )

    return (
        mock_env_devel_environment
        | envs_app_cfg
        | envs_core_services
        | setenvs_from_dict(
            monkeypatch,
            {
                # this emulates hostname: "wb-{{.Node.Hostname}}-{{.Task.Slot}}" in docker-compose that
                # affects PostgresSettings.POSTGRES_CLIENT_NAME
                "HOSTNAME": "wb-test_host.0",
                "WEBSERVER_RPC_NAMESPACE": service_name,
                # Explicitly disabled for tests (reenable specifically in tests that need it)
                "WEBSERVER_CHATBOT": "null",
                "WEBSERVER_FOGBUGZ": "null",
            },
        )
    )


@pytest.fixture
async def clean_login_throttle_state(redis_service: RedisSettings) -> AsyncIterator[None]:
    """Empties the login back-off database before and after the requesting test

    The back-off counters live in the LOGIN_THROTTLE database keyed by email digest and nothing
    else clears them, so they outlive the test that wrote them and reject the logins of whichever
    test draws the same email next (`faker` re-seeds its shared instance on every test, so two
    tests draw the same address). Request this fixture in every test that trips a back-off.
    """
    client: aioredis.Redis = aioredis.from_url(
        redis_service.build_redis_dsn(RedisDatabase.LOGIN_THROTTLE),
        encoding="utf-8",
        decode_responses=True,
    )
    try:
        await flush_databases(client)
        yield
    finally:
        await flush_databases(client)
        await client.aclose(close_connection_pool=True)


@pytest.fixture
async def pre_app_init() -> None:
    """Hook fixture to prepare state before the app starts.

    Test folders can override this fixture and declare dependencies that must
    run before ``create_application`` and startup callbacks are executed.
    """


@pytest_asyncio.fixture(loop_scope="function", scope="function")
async def web_server(
    app_environment: EnvVarsDict,
    pre_app_init: None,
    postgres_db: sa.engine.Engine,
    webserver_test_server_port: int,
    # tools
    aiohttp_server: Callable,
    disable_static_webserver: Callable,
) -> TestServer:
    assert app_environment

    # original APP
    tracing_config = tracing.TracingConfig.create(service_name="test-webserver", tracing_settings=None)
    app = create_application(tracing_config=tracing_config)

    disable_static_webserver(app)

    server = await aiohttp_server(app, port=webserver_test_server_port)

    assert isinstance(postgres_db, sa.engine.Engine)

    app_async_engine = get_asyncpg_engine(app)
    assert app_async_engine is not None
    assert str(app_async_engine.url.host) == str(postgres_db.url.host)
    assert app_async_engine.url.port == postgres_db.url.port
    assert app_async_engine.url.username == postgres_db.url.username

    return server


@pytest.fixture
async def client(
    aiohttp_client: Callable,
    web_server: TestServer,
    mock_orphaned_services,
    redis_client: aioredis.Redis,
) -> TestClient:
    """
    Deployed web-server + postgres + redis services
    client connect to web-server
    """
    # WARNING: this fixture is commonly overridden. Check before renaming.
    return await aiohttp_client(web_server)


@pytest.fixture
async def other_client(client: TestClient, aiohttp_client: Callable, web_server: TestServer) -> TestClient:
    """Creates another client connected to the same app as 'client' fixture
    This is convenient to login with multiple users in the same app instance
    without interfering with each other's session cookies
    """
    assert client.app
    client2 = await aiohttp_client(web_server)
    assert client2 != client
    return client2


@pytest.fixture
async def webserver_rpc_client(
    rabbitmq_rpc_client: Callable[[str], Awaitable[RabbitMQRPCClient]],
    client: TestClient,  # app started
) -> WebServerRpcClient:
    """Returns a web-server RPC client connected to the web-server service"""

    # ensure app is started
    app = client.app
    assert app
    assert client.server.started

    # get RPC namespace from settings
    settings = get_application_settings(app)  # nosec
    assert settings.WEBSERVER_RPC_NAMESPACE
    rpc_namespace = settings.WEBSERVER_RPC_NAMESPACE

    # Create the rabbit client
    rabbit_client = await rabbitmq_rpc_client(f"client-for-{rpc_namespace}")

    return WebServerRpcClient(rabbit_client, rpc_namespace)


@pytest.fixture(scope="session")
def osparc_product_name() -> str:
    return "osparc"


@pytest.fixture(scope="session")
def osparc_product_api_base_url() -> str:
    return "http://127.0.0.1/"


@pytest.fixture
async def default_product_name(client: TestClient) -> ProductName:
    assert client.app
    async with get_asyncpg_engine(client.app).connect() as conn:
        return await get_default_product_name(conn)


# SUBSYSTEM MOCKS FIXTURES ------------------------------------------------
#
# Mocks entirely or part of the calls to the web-server subsystems
#


@pytest.fixture
def catalog_subsystem_mock(
    mocker: MockerFixture,
) -> Iterator[Callable[[list[ProjectDict]], None]]:
    """
    Patches some API calls in the catalog plugin
    """
    services_in_project = []

    def _creator(projects: list[ProjectDict]) -> None:
        for proj in projects or []:
            services_in_project.extend(
                [{"key": s["key"], "version": s["version"]} for _, s in proj["workbench"].items()]
            )

    async def _mocked_get_services_for_user(*args, **kwargs):
        return services_in_project

    for namespace in (
        "simcore_service_webserver.projects._crud_api_read.catalog_service.get_services_for_user_in_product",
    ):
        mock = mocker.patch(
            namespace,
            autospec=True,
        )

        mock.side_effect = _mocked_get_services_for_user

    yield _creator

    services_in_project.clear()


@pytest.fixture
def disable_static_webserver(monkeypatch: pytest.MonkeyPatch) -> Callable:
    """
    Disables the static-webserver module
    Avoids fetching and caching index.html pages
    Mocking a response for all the services which expect it
    """

    async def fake_front_end_handler(request: web.Request) -> web.Response:
        """
        Emulates the reply of the '/' path when the static-webserver is disabled
        """
        html = textwrap.dedent(
            f"""\
            <!DOCTYPE html>
            <html>
            <body>
                <h1>OSPARC-SIMCORE</h1>
                    <p> This is a result of disable_static_webserver fixture for product OSPARC ({__name__})</p>
                <h2>Request info</h2>
                    <ul>
                        <li>{request.url=}</li>
                        <li>{request.headers=}</li>
                        <li>{request.content_length=}</li>
                    </ul>
            </body>
            </html>
            """
        )
        return web.Response(text=html)

    # mount and serve some static mocked content
    monkeypatch.setenv("WEBSERVER_STATICWEB", "null")

    def add_index_route(app: web.Application) -> None:
        app.router.add_get("/", fake_front_end_handler, name=INDEX_RESOURCE_NAME)

    return add_index_route


@pytest.fixture
async def storage_subsystem_mock(mocker: MockerFixture, faker: Faker) -> MockedStorageSubsystem:
    """
    Patches client calls to storage service

    Patched functions are exposed within projects but call storage subsystem
    """

    async def _mock_copy_data_from_project(
        app: web.Application,
        *,
        source_project: ProjectDict,
        destination_project: ProjectDict,
        nodes_map: NodesMap,
        user_id: UserID,
        product_name: str,
    ) -> AsyncGenerator[AsyncJobResultUpdate]:
        print(
            f"MOCK copying data project {source_project['uuid']} -> {destination_project['uuid']} "
            f"with {len(nodes_map)} s3 objects by user={user_id}"
        )

        yield AsyncJobResultUpdate(
            AsyncJobStatus(
                job_id=faker.uuid4(cast_to=None),
                progress=ProgressReport(actual_value=0),
                done=False,
            )
        )

        async def _mock_result() -> None:
            return None

        yield AsyncJobResultUpdate(
            AsyncJobStatus(
                job_id=faker.uuid4(cast_to=None),
                progress=ProgressReport(actual_value=1),
                done=True,
            ),
            _mock_result(),
        )

    mock = mocker.patch(
        "simcore_service_webserver.projects._crud_api_create.copy_data_folders_from_project",
        autospec=True,
        side_effect=_mock_copy_data_from_project,
    )

    async_mock = mocker.AsyncMock(return_value="")
    mock1 = mocker.patch(
        "simcore_service_webserver.projects._projects_service_delete.storage_service.delete_project_data_folders",
        autospec=True,
        side_effect=async_mock,
    )

    mock2 = mocker.patch(
        "simcore_service_webserver.projects._projects_service.storage_service.delete_project_node_data_folders",
        autospec=True,
        return_value=None,
    )

    mock3 = mocker.patch(
        "simcore_service_webserver.projects._crud_api_create.get_project_total_size_simcore_s3",
        autospec=True,
        return_value=TypeAdapter(ByteSize).validate_python("1Gib"),
    )

    return MockedStorageSubsystem(mock, mock1, mock2, mock3)


@pytest.fixture
async def mocked_dynamic_services_interface(
    mocker: MockerFixture,
) -> dict[str, MagicMock]:
    mock = {}

    for func_name in (
        "list_dynamic_services",
        "get_dynamic_service",
        "run_dynamic_service",
        "stop_dynamic_service",
    ):
        name = f"dynamic_scheduler.api.{func_name}"
        mock[name] = mocker.patch(
            f"simcore_service_webserver.{name}",
            autospec=True,
            return_value={},
        )

    mock["director_v2.api.create_or_update_pipeline"] = mocker.patch(
        f"{director_v2_service.__name__}.create_or_update_pipeline",
        autospec=True,
        return_value=None,
    )
    mock["director_v2.api.delete_pipeline"] = mocker.patch(
        f"{director_v2_service.__name__}.delete_pipeline",
        autospec=True,
    )
    mock["director_v2.api.is_pipeline_running"] = mocker.patch(
        f"{director_v2_service.__name__}.is_pipeline_running",
        autospec=True,
        return_value=False,
    )
    mock["director_v2.api.get_computation_task"] = mocker.patch(
        f"{director_v2_service.__name__}.get_computation_task",
        autospec=True,
        return_value=None,
    )
    mock["director_v2.api.stop_pipeline"] = mocker.patch(
        f"{director_v2_service.__name__}.stop_pipeline",
        autospec=True,
    )
    return mock


@pytest.fixture
def create_dynamic_service_mock(
    client: TestClient, mocked_dynamic_services_interface: dict, faker: Faker
) -> Callable[..., Awaitable[DynamicServiceGet]]:
    services = []

    async def _create(**service_override_kwargs) -> DynamicServiceGet:
        SERVICE_KEY = "simcore/services/dynamic/3d-viewer"
        SERVICE_VERSION = "1.4.2"
        assert client.app

        service_config = {
            "published_port": faker.pyint(min_value=3000, max_value=60000),
            "service_uuid": faker.uuid4(cast_to=None),
            "service_key": SERVICE_KEY,
            "service_version": SERVICE_VERSION,
            "service_host": faker.url(),
            "service_port": faker.pyint(min_value=3000, max_value=60000),
            "service_state": random.choice(list(ServiceState)),  # noqa: S311
            "user_id": faker.pyint(min_value=1),
            "project_id": faker.uuid4(cast_to=None),
            "product_name": "osparc",
        } | service_override_kwargs

        running_service = TypeAdapter(DynamicServiceGet).validate_python(service_config)

        services.append(running_service)
        # reset the future or an invalidStateError will appear as set_result sets the future to done
        mocked_dynamic_services_interface["dynamic_scheduler.api.list_dynamic_services"].return_value = services

        return running_service

    return _create


# SOCKETS FIXTURES  --------------------------------------------------------
# Moved to packages/pytest-simcore/src/pytest_simcore/websocket_client.py


@pytest.fixture
def mock_dynamic_scheduler_rabbitmq(mocker: MockerFixture) -> None:
    mocker.patch(
        "simcore_service_webserver.dynamic_scheduler.api.get_rabbitmq_client",
        autospec=True,
        return_value=AsyncMock(),
    )


@pytest.fixture
def mocked_notifications_plugin(mocker: MockerFixture) -> dict[str, mock.Mock]:
    mocked_subscribe = mocker.patch(
        "simcore_service_webserver.notifications.project_logs.subscribe",
        autospec=True,
    )
    mocked_unsubscribe = mocker.patch(
        "simcore_service_webserver.notifications.project_logs.unsubscribe",
        autospec=True,
    )

    return {"subscribe": mocked_subscribe, "unsubscribe": mocked_unsubscribe}


@pytest.fixture
def mocked_conditionally_unsubscribe_project_logs(
    mocker: MockerFixture,
) -> MockType:
    return mocker.patch.object(
        _projects_service,
        "conditionally_unsubscribe_project_logs_across_replicas",
        autospec=True,
    )


#
# pricing/resources characterization helpers (shared by with_dbs/01 and 02)
#


@pytest.fixture
def clear_pricing_lookup_caches() -> None:
    """The pricing lookups in `_projects_service` are cached per process for
    `_TTL_CACHE_PRICING_LOOKUPS`. Empty them so one test's answers cannot serve another's.

    Request it in any test that answers the tracker with its own `aioresponses_mocker`
    registrations; `mock_rut_default_pricing_unit` requests it already.
    """
    for lookup in (
        _projects_service._get_default_pricing_and_hardware_info,  # noqa: SLF001
        _projects_service._aws_ec2_instances_of_pricing_link,  # noqa: SLF001
    ):
        asyncio.run(lookup.cache.clear())


@pytest.fixture
def mocked_director_v2_node_sizing(mocker: MockerFixture) -> mock.AsyncMock:
    """director-v2's sizing RPC answers with FIXED machine types (see
    `pytest_simcore.helpers.project_nodes_pricing`) so sizing assertions are
    deterministic. The real RPC implementation is pinned by director-v2's own tests."""

    mocked = mocker.patch(
        "servicelib.rabbitmq.rpc_interfaces.director_v2.resources.compute_node_resources_for_hardware",
        autospec=True,
    )
    mocked.side_effect = fake_compute_node_resources_for_hardware
    return mocked


@pytest.fixture
def create_billed_product(client: TestClient, osparc_product_name: ProductName) -> Callable[[], None]:
    """Marks the test's product as one that pays for the resources its nodes use, be they
    computational or dynamic.

    Only for such a product does the web-server take ownership of a node's pricing state
    (its pricing link and the sizing of its resources). Products are cached per app, so
    this also covers the code paths that run outside a request.
    """

    def _mark() -> None:
        assert client.app
        products = client.app[PRODUCTS_APPKEY]
        products[osparc_product_name] = products[osparc_product_name].model_copy(update={"is_payment_enabled": True})

    return _mark


@pytest.fixture
def with_billed_product(create_billed_product: Callable[[], None]) -> None:
    """Marks the test's product as one that pays for the resources its nodes use"""
    create_billed_product()


@pytest.fixture
def mock_rut_default_pricing_unit(
    client: TestClient,
    aioresponses_mocker: AioResponsesMock,
    clear_pricing_lookup_caches: None,
) -> RutPricingUnitGet:
    """The resource-usage-tracker's default plan/unit for the service is unit 1
    (t3.medium, non-zero cost)."""
    assert client.app
    settings = get_rut_plugin_settings(client.app)
    default_unit = make_pricing_unit(
        pricing_unit_id=DEFAULT_PRICING_UNIT_ID, default=True, aws_ec2_instance=T3_MEDIUM_NAME
    )
    default_plan = RutPricingPlanGet.model_validate(RutPricingPlanGet.model_json_schema()["examples"][0]).model_copy(
        update={"pricing_plan_id": DEFAULT_PRICING_PLAN_ID, "pricing_units": [default_unit]}
    )
    aioresponses_mocker.get(
        re.compile(rf"^{re.escape(f'{settings.api_base_url}')}/services/[^/]+/[^/]+/pricing-plan.*$"),
        payload=jsonable_encoder(default_plan),
        repeat=True,
    )
    aioresponses_mocker.get(
        regex_for_rut_pricing_unit(f"{settings.api_base_url}", DEFAULT_PRICING_PLAN_ID, DEFAULT_PRICING_UNIT_ID),
        payload=jsonable_encoder(default_unit),
        repeat=True,
    )
    return default_unit


@pytest.fixture
async def user_project(
    client: TestClient,
    fake_project: ProjectDict,
    logged_user: UserInfoDict,
    tests_data_dir: Path,
    osparc_product_name: ProductName,
) -> AsyncIterator[ProjectDict]:
    async with NewProject(
        fake_project,
        client.app,
        user_id=logged_user["id"],
        product_name=osparc_product_name,
        tests_data_dir=tests_data_dir,
    ) as project:
        print("-----> added project", project["name"])
        yield project
        print("<----- removed project", project["name"])


@pytest.fixture
async def with_permitted_override_services_specifications(
    sqlalchemy_async_engine: AsyncEngine,
) -> AsyncIterator[None]:
    old_value = False
    async with sqlalchemy_async_engine.connect() as conn:
        old_value = bool(
            (
                await conn.execute(
                    sa.select(groups_extra_properties.c.override_services_specifications).where(
                        groups_extra_properties.c.group_id == 1
                    )
                )
            ).scalar_one_or_none()
        )

    async with sqlalchemy_async_engine.begin() as conn:
        await conn.execute(
            groups_extra_properties.update()
            .where(groups_extra_properties.c.group_id == 1)
            .values(override_services_specifications=True)
        )

    yield

    async with sqlalchemy_async_engine.begin() as conn:
        await conn.execute(
            groups_extra_properties.update()
            .where(groups_extra_properties.c.group_id == 1)
            .values(override_services_specifications=old_value)
        )


# PRODUCT PRICES FIXTURES -------------------------------------------------------


@pytest.fixture
async def app_products_names(
    sqlalchemy_async_engine: AsyncEngine,
) -> AsyncIterable[list[ProductName]]:
    async with sqlalchemy_async_engine.connect() as conn:
        # default product
        result = await conn.execute(products.select().order_by(products.c.priority))
        rows = result.fetchall()
    assert rows
    assert len(rows) == 1
    osparc_product_row = rows[0]
    assert osparc_product_row.name == FRONTEND_APP_DEFAULT
    assert osparc_product_row.priority == 0

    # creates remaining products for front-end
    priority = 1
    for name in FRONTEND_APPS_AVAILABLE:
        if name != FRONTEND_APP_DEFAULT:
            async with sqlalchemy_async_engine.begin() as conn:
                result = await conn.execute(
                    products.insert().values(
                        random_product(
                            name=name,
                            priority=priority,
                            login_settings=osparc_product_row.login_settings,
                            group_id=None,
                        )
                    )
                )
                await get_or_create_product_group(conn, product_name=name)
            priority += 1

    async with sqlalchemy_async_engine.connect() as conn:
        # get all products
        result = await conn.execute(sa.select(products.c.name).order_by(products.c.priority))
        rows = result.fetchall()

    yield [r.name for r in rows]

    async with sqlalchemy_async_engine.begin() as conn:
        await conn.execute(products_prices.delete())
        await conn.execute(products.delete().where(products.c.name != FRONTEND_APP_DEFAULT))


async def _delete_product_group(engine: AsyncEngine, product_name: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(sa.delete(groups).where(groups.c.name == product_name, groups.c.type == GroupType.STANDARD))


@pytest.fixture
async def new_product(
    create_product: Callable[..., Awaitable[dict[str, Any]]],
    sqlalchemy_async_engine: AsyncEngine,
) -> AsyncIterator[Callable[..., Awaitable[ProductName]]]:
    stack = contextlib.AsyncExitStack()

    async def _create(name: str, **overrides) -> ProductName:
        stack.push_async_callback(_delete_product_group, sqlalchemy_async_engine, name)
        await create_product(
            name=name,
            host_regex="pytest",  # never matches the test client host, so requests
            # without an explicit x-product-name header keep resolving the default product
            base_url="https://pytest.com",
            display_name=name,
            **overrides,
        )
        return ProductName(name)

    try:
        yield _create
    finally:
        await stack.aclose()


S4L_PRODUCT_NAME: Final[ProductName] = ProductName("s4l")


@pytest.fixture
async def s4l_products_db(new_product: Callable[..., Awaitable[ProductName]]) -> ProductName:
    """A second product, distinct from the default one, for product-binding tests

    A product's name must be one of `FRONTEND_APPS_AVAILABLE` for the web-server to load it,
    and its group id is stamped and cached on startup, so a test that needs `products_service`
    to know this product has to pull it in through `pre_app_init`.
    """
    return await new_product(S4L_PRODUCT_NAME)


@pytest.fixture
async def product_support_group_before_app_starts(
    osparc_product_name: str,
    sqlalchemy_async_engine: AsyncEngine,
) -> AsyncIterator[dict[str, Any]]:
    """An empty support group assigned to the default product before the app starts

    `support_standard_group_id` enters the app through the product cache built on
    startup, so a test that needs it must pull this in through `pre_app_init`.
    """
    # pylint: disable=contextmanager-generator-missing-cleanup
    async with insert_and_get_row_lifespan(
        sqlalchemy_async_engine,
        table=groups,
        values={
            "name": f"{osparc_product_name}-support-under-test",
            "description": "support group of the default product",
            "type": GroupType.STANDARD,
        },
        pk_col=groups.c.gid,
    ) as support_group:
        # the row's lifespan deletes the group, and the product's reference follows it
        # through the ON DELETE SET NULL foreign key
        async with sqlalchemy_async_engine.begin() as conn:
            await conn.execute(
                sa.update(products)
                .where(products.c.name == osparc_product_name)
                .values(support_standard_group_id=support_group["gid"])
            )
        yield support_group


@pytest.fixture
async def all_product_prices(
    sqlalchemy_async_engine: AsyncEngine,
    app_products_names: list[ProductName],
    faker: Faker,
) -> dict[ProductName, Decimal | None]:
    """Initial list of prices for all products"""

    # initial list of prices
    product_price = {
        "osparc": Decimal(0),  # free of charge
        "tis": Decimal(5),
        "tiplite": Decimal(5),
        "s4l": Decimal(9),
        "s4llite": Decimal(0),  # free of charge
        "s4lacad": Decimal("1.1"),
    }

    result = {}
    for product_name in app_products_names:
        usd_or_none = product_price.get(product_name)
        if usd_or_none is not None:
            async with sqlalchemy_async_engine.begin() as conn:
                await conn.execute(
                    products_prices.insert().values(
                        product_name=product_name,
                        usd_per_credit=usd_or_none,
                        comment=faker.sentence(),
                        min_payment_amount_usd=10,
                        stripe_price_id=faker.pystr(),
                        stripe_tax_rate_id=faker.pystr(),
                    )
                )

        result[product_name] = usd_or_none

    return result


@pytest.fixture
async def latest_osparc_price(
    all_product_prices: dict[ProductName, Decimal],
    sqlalchemy_async_engine: AsyncEngine,
) -> Decimal:
    """This inserts a new price for osparc in the history
    (i.e. the old price of osparc is still in the database)
    """
    async with sqlalchemy_async_engine.begin() as conn:
        usd = await conn.scalar(
            products_prices.insert()
            .values(
                product_name="osparc",
                usd_per_credit=all_product_prices["osparc"] + 5,
                comment="New price for osparc",
                stripe_price_id="stripe-price-id",
                stripe_tax_rate_id="stripe-tax-rate-id",
            )
            .returning(products_prices.c.usd_per_credit)
        )
    assert usd is not None
    assert usd != all_product_prices["osparc"]
    return Decimal(usd)


@pytest.fixture
def mocked_send_message_from_template_rpc(
    mocker: MockerFixture,
) -> SendMessageResponse:
    fake_response = SendMessageResponse(
        task_or_group_uuid=uuid.uuid4(),
        task_name="send_message_from_template",
    )
    mocker.patch(
        f"{_service.__name__}.remote_send_message_from_template",
        autospec=True,
        return_value=fake_response,
    )
    return fake_response
