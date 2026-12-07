# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
"""What preparing and upserting the tasks of a project writes, and what it may hold across the calls

Only `comp_tasks` rows are written. The node rows and their pricing-unit links belong to the
web-server, which takes `lock_project_for_write` (`FOR NO KEY UPDATE` on the `projects` row) before
writing them. Writing those rows from either service while holding that lock is what deadlocked the
two (https://github.com/ITISFoundation/private-issues/issues/669).

director-v2 takes no lock of its own on the `projects` row. Every `comp_tasks` insert still takes the
`FOR KEY SHARE` that its foreign key to `projects` requires, and that mode does not conflict with
`FOR NO KEY UPDATE` (Table 13.3 of
https://www.postgresql.org/docs/current/explicit-locking.html#LOCKING-ROWS), so neither writer waits
behind the other on that row. Before, director-v2 took the same `FOR NO KEY UPDATE` as the web-server,
which made the two queue on the row for as long as the whole upsert ran.

The catalog and resource-usage-tracker calls take 500ms to 1.5s, so they run before the transaction
opens. Running them inside it would keep a pooled connection and the transaction open for the whole
of the wait (https://github.com/ITISFoundation/osparc-simcore/issues/9819).
"""

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import Annotated, Any, Final, NamedTuple, cast
from unittest import mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from annotated_types import doc
from models_library.api_schemas_catalog.services import ServiceGet
from models_library.api_schemas_directorv2.services import ServiceExtras
from models_library.api_schemas_resource_usage_tracker.pricing_plans import RutPricingUnitGet
from models_library.projects import ProjectAtDB, ProjectID
from models_library.projects_nodes_io import NodeID, NodeIDStr
from models_library.resource_tracker import HardwareInfo, UnitExtraInfoTier
from models_library.service_settings_labels import SimcoreServiceLabels
from models_library.services import ServiceKey, ServiceMetaDataPublished, ServiceVersion
from models_library.services_resources import (
    DEFAULT_SINGLE_SERVICE_NAME,
    BootMode,
    ServiceResourcesDict,
)
from models_library.users import UserID
from models_library.utils.fastapi_encoders import jsonable_encoder
from models_library.wallets import WalletInfo
from pydantic import ByteSize, TypeAdapter
from pytest_simcore.helpers.postgres_locks import TIMEOUT_S, wait_until
from simcore_postgres_database.utils_projects_nodes import ProjectNode, ProjectNodesRepo
from simcore_service_director_v2.models.comp_tasks import CompTaskAtDB
from simcore_service_director_v2.modules.catalog import CatalogClient
from simcore_service_director_v2.modules.comp_tasks_preparation import generate_tasks_list_from_project
from simcore_service_director_v2.modules.db.repositories.comp_tasks import CompTasksRepository
from simcore_service_director_v2.modules.db.repositories.comp_tasks._core import _nodes_in_write_order
from simcore_service_director_v2.modules.db.repositories.projects_nodes import (
    ProjectNodesWithPricing,
    ProjectsNodesRepository,
)
from simcore_service_director_v2.modules.resource_usage_tracker_client import ResourceUsageTrackerClient
from sqlalchemy.ext.asyncio import AsyncEngine

pytest_simcore_core_services_selection = ["postgres"]
pytest_simcore_ops_services_selection = ["adminer"]

_SERVICE_KEY: Final[ServiceKey] = TypeAdapter(ServiceKey).validate_python("simcore/services/comp/is4cpu")
_SERVICE_VERSION: Final[ServiceVersion] = TypeAdapter(ServiceVersion).validate_python("1.0.0")
_EC2_INSTANCE_TYPE: Final[str] = "c5.xlarge"

_PRICING_PLAN_ID: Final[Annotated[int, doc("the plan of the pricing unit both nodes are linked to")]] = 1
_PRICING_UNIT_ID: Final[
    Annotated[int, doc("the unit both nodes are linked to, whose machine is `_EC2_INSTANCE_TYPE`")]
] = 2

_REQUESTED_CPUS: Final[Annotated[float, doc("the nodes' CPU limit")]] = 1.0
_REQUESTED_RAM: Final[Annotated[ByteSize, doc("the nodes' RAM limit")]] = TypeAdapter(ByteSize).validate_python("1GiB")
_RESERVED_RAM: Final[
    Annotated[ByteSize, doc("the RAM reservation stored in `_requested_resources`, which every task must ask for")]
] = TypeAdapter(ByteSize).validate_python("256MiB")

# the lock the webserver takes before it mutates the graph (see projects._projects_repository)
_LOCK_GRAPH_SQL: Final[str] = "SELECT uuid FROM projects WHERE uuid = :project_uuid FOR NO KEY UPDATE"

_HOW_LONG_A_BACKEND_CALL_MAY_STALL_A_NODE_WRITE: Final[
    Annotated[timedelta, doc("how long a node write may take before the test counts it as stalled")]
] = timedelta(seconds=5)

_logger = logging.getLogger(__name__)


async def _write_one_node_ui(
    engine: AsyncEngine, project_uuid: ProjectID, node_id: NodeID, ui: dict[str, Any]
) -> float:
    """what `PATCH /projects/{pid}/nodes/{node_id}` does for e.g. a dragged node, and how long it took

    The graph lock first, then the node row: the `projects_nodes_changed` trigger bumps the parent
    `projects` row, so this writer needs it too, and blocks while another session holds it.
    """
    started = time.monotonic()
    async with engine.connect() as conn, conn.begin():
        await conn.execute(sa.text(_LOCK_GRAPH_SQL), {"project_uuid": f"{project_uuid}"})
        await conn.execute(
            sa.text(
                "UPDATE projects_nodes SET modified = now(), ui = CAST(:ui AS JSONB) "
                "WHERE project_uuid = :project_uuid AND node_id = :node_id"
            ),
            {"ui": json.dumps(ui), "project_uuid": f"{project_uuid}", "node_id": f"{node_id}"},
        )
    return time.monotonic() - started


def _requested_resources() -> dict[str, Any]:
    """the resources of a single-container service, as stored in `projects_nodes`"""
    resources = TypeAdapter[ServiceResourcesDict](ServiceResourcesDict).validate_python(
        {
            DEFAULT_SINGLE_SERVICE_NAME: {
                "image": f"{_SERVICE_KEY}:{_SERVICE_VERSION}",
                "resources": {
                    "CPU": {"limit": _REQUESTED_CPUS, "reservation": 0.1},
                    "RAM": {"limit": _REQUESTED_RAM, "reservation": _RESERVED_RAM},
                },
                "boot_modes": [BootMode.CPU],
            }
        }
    )
    dumped: dict[str, Any] = TypeAdapter[ServiceResourcesDict](ServiceResourcesDict).dump_python(resources, mode="json")
    return dumped


class _Project(NamedTuple):
    engine: AsyncEngine
    project_row: ProjectAtDB
    project_nodes: ProjectNodesWithPricing
    node_ids: list[NodeID]
    user_id: UserID
    product_name: str

    @property
    def uuid(self) -> ProjectID:
        return self.project_row.uuid


@dataclass
class _CatalogGate:
    """A barrier inside the catalog call, the slowest of the backend calls the upsert makes

    `release` lets the test decide when the task creation may continue, i.e. how much time
    another client gets to change the project in between.
    """

    called: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)


@pytest.fixture
def catalog_gate() -> _CatalogGate:
    return _CatalogGate()


@pytest.fixture
def catalog_client(
    catalog_gate: _CatalogGate,
    fake_service_details: ServiceMetaDataPublished,
    fake_service_extras: ServiceExtras,
    fake_service_labels: dict[str, Any],
) -> CatalogClient:
    async def _get_service(
        user_id: UserID, service_key: ServiceKey, service_version: ServiceVersion, product_name: str
    ) -> dict[str, Any]:
        catalog_gate.called.set()
        await catalog_gate.release.wait()
        data_published = fake_service_details.model_copy(
            update={"key": service_key, "version": service_version}
        ).model_dump(by_alias=True)
        payload = ServiceGet.model_validate({**ServiceGet.model_json_schema()["examples"][0], **data_published})
        encoded: dict[str, Any] = jsonable_encoder(payload, by_alias=True)
        return encoded

    client = cast("mock.MagicMock", mock.create_autospec(CatalogClient, instance=True))
    client.get_service.side_effect = _get_service
    client.get_service_extras.return_value = fake_service_extras
    client.get_service_labels.return_value = SimcoreServiceLabels.model_validate(fake_service_labels)
    return cast("CatalogClient", client)


@pytest.fixture
def rut_client() -> ResourceUsageTrackerClient:
    """every node of the project is linked to the same unit, priced on `_EC2_INSTANCE_TYPE`"""
    client = cast("mock.MagicMock", mock.create_autospec(ResourceUsageTrackerClient, instance=True))
    client.get_pricing_unit.return_value = RutPricingUnitGet(
        pricing_unit_id=2,
        unit_name="SMALL",
        unit_extra_info=UnitExtraInfoTier(CPU=2, RAM=TypeAdapter(ByteSize).validate_python("4GiB"), VRAM=ByteSize(0)),
        current_cost_per_unit=Decimal(1),
        current_cost_per_unit_id=3,
        default=True,
        specific_info=HardwareInfo(aws_ec2_instances=[_EC2_INSTANCE_TYPE]),
    )
    return cast("ResourceUsageTrackerClient", client)


@pytest.fixture
async def project(
    sqlalchemy_async_engine: AsyncEngine,
    create_registered_user: Callable[..., dict[str, Any]],
    with_product: dict[str, Any],
    create_project: Callable[..., Awaitable[ProjectAtDB]],
    fake_workbench_without_outputs: dict[str, Any],
) -> _Project:
    """a project of two computational nodes asking for less than the priced machine offers

    Each node carries its own `required_resources` and is linked to the pricing unit, as the
    web-server leaves a project it just created.
    """
    user = create_registered_user()
    workbench = dict(sorted(fake_workbench_without_outputs.items())[:2])
    assert len(workbench) == 2

    created = await create_project(
        user,
        workbench=workbench,
        project_nodes_overrides={
            "key": _SERVICE_KEY,
            "version": _SERVICE_VERSION,
            "required_resources": _requested_resources(),
        },
    )
    async with sqlalchemy_async_engine.connect() as conn, conn.begin():
        project_nodes_repo = ProjectNodesRepo(project_uuid=created.uuid)
        for node_id in workbench:
            await project_nodes_repo.connect_pricing_unit_to_project_node(
                conn,
                node_uuid=NodeID(node_id),
                pricing_plan_id=_PRICING_PLAN_ID,
                pricing_unit_id=_PRICING_UNIT_ID,
            )

    project_nodes = await ProjectsNodesRepository(sqlalchemy_async_engine).list_all_with_resources_and_pricing_unit_ids(
        project_id=created.uuid
    )
    assert len(project_nodes.nodes) == 2
    assert len(project_nodes.pricing_unit_ids) == 2

    return _Project(
        engine=sqlalchemy_async_engine,
        project_row=created,
        project_nodes=project_nodes,
        node_ids=sorted(NodeID(node_id) for node_id in project_nodes.nodes),
        user_id=user["id"],
        product_name=f"{with_product['name']}",
    )


async def _get_node(engine: AsyncEngine, project_uuid: ProjectID, node_id: NodeID) -> ProjectNode:
    async with engine.connect() as conn:
        return await ProjectNodesRepo(project_uuid=project_uuid).get(conn, node_id=node_id)


async def _run_upsert(
    project: _Project,
    catalog_client: CatalogClient,
    rut_client: ResourceUsageTrackerClient,
    wallet_info: WalletInfo,
) -> tuple[list[CompTaskAtDB], bool]:
    """the route's path: prepare the tasks against the backends, then write them"""
    prepared_tasks, insufficient_credits = await generate_tasks_list_from_project(
        project=project.project_row,
        project_nodes_with_pricing=project.project_nodes,
        catalog_client=catalog_client,
        published_nodes=[],
        user_id=project.user_id,
        product_name=project.product_name,
        rut_client=rut_client,
        wallet_info=wallet_info,
    )
    tasks = await CompTasksRepository(project.engine).upsert_tasks(
        project=project.project_row,
        project_node_ids=set(project.project_nodes.nodes),
        prepared_tasks=prepared_tasks,
        published_nodes=[],
    )
    return tasks, insufficient_credits


async def _change_stamps(project: _Project) -> tuple[Any, dict[NodeID, Any]]:
    """the `projects` row's `last_change_date`, which the `projects_nodes_changed` trigger bumps
    on every node write, plus each node's own `modified`"""
    async with project.engine.connect() as conn:
        last_change_date = await conn.scalar(
            sa.text("SELECT last_change_date FROM projects WHERE uuid = :project_uuid"),
            {"project_uuid": f"{project.uuid}"},
        )
    nodes = {node_id: (await _get_node(project.engine, project.uuid, node_id)).modified for node_id in project.node_ids}
    return last_change_date, nodes


def test_nodes_are_written_in_id_order():
    """Why `upsert_tasks` writes by node id rather than in the order it was handed

    Postgres takes the `comp_tasks` row locks in the order the statements touch the rows, so two
    writers of one project deadlock only when they disagree on that order. Pruning shares the order
    because a stale read can make one writer prune a node the other is writing.
    """
    node_ids = sorted(NodeID(uuid4()) for _ in range(3))
    pruned_node_id, *written_node_ids = node_ids
    tasks_by_node_id: dict[NodeIDStr, CompTaskAtDB] = {
        f"{node_id}": CompTaskAtDB.model_construct(node_id=node_id) for node_id in reversed(written_node_ids)
    }

    ordered = _nodes_in_write_order({f"{pruned_node_id}"}, tasks_by_node_id)

    assert [node_id for node_id, _ in ordered] == [f"{node_id}" for node_id in node_ids]
    assert [task.node_id if task else None for _, task in ordered] == [None, *written_node_ids]


async def test_upsert_writes_no_projects_nodes_rows(
    project: _Project,
    catalog_gate: _CatalogGate,
    catalog_client: CatalogClient,
    rut_client: ResourceUsageTrackerClient,
    wallet_info: WalletInfo,
):
    """the upsert leaves the node rows, their `required_resources` and their pricing links alone

    The stamps below change through the `projects_nodes_changed` trigger, so this catches a rewrite
    even when the stored value does not change.
    """
    catalog_gate.release.set()

    before = await _change_stamps(project)
    tasks, insufficient_credits = await _run_upsert(project, catalog_client, rut_client, wallet_info)
    after = await _change_stamps(project)

    assert not insufficient_credits
    assert len(tasks) == len(project.node_ids)

    assert after[0] == before[0], "the upsert bumped the `projects` row through a write to a node"
    for node_id in project.node_ids:
        assert after[1][node_id] == before[1][node_id], f"the upsert rewrote node {node_id}"

    # the resources read from the nodes reach the tasks: each container asks for the reservation
    # stored in `_requested_resources`, not for the larger limit next to it
    for task in tasks:
        assert task.image.node_requirements is not None
        assert task.image.node_requirements.cpu == pytest.approx(0.1)
        assert task.image.node_requirements.ram == _RESERVED_RAM


async def test_upsert_asks_each_backend_once_per_service_and_unit(
    project: _Project,
    catalog_gate: _CatalogGate,
    catalog_client: CatalogClient,
    rut_client: ResourceUsageTrackerClient,
    wallet_info: WalletInfo,
):
    """both nodes run the same service and share one pricing unit, so each backend is asked once

    Every remote call adds to how long an upsert takes, so asking per node instead of per service
    and per pricing unit multiplies that wait -- and with it the time a pooled connection is checked
    out.
    """
    assert len(project.node_ids) == 2
    keys = {node.key for node in project.project_nodes.nodes.values()}
    assert keys == {_SERVICE_KEY}, "the fixture must hold two nodes of the same service"
    catalog_gate.release.set()

    tasks, insufficient_credits = await _run_upsert(project, catalog_client, rut_client, wallet_info)
    assert not insufficient_credits
    assert len(tasks) == len(project.node_ids)

    mocked_catalog = cast("mock.MagicMock", catalog_client)
    mocked_catalog.get_service.assert_called_once()
    mocked_catalog.get_service_extras.assert_called_once()
    mocked_catalog.get_service_labels.assert_called_once()
    mocked_catalog.get_service_resources.assert_not_called()  # the nodes carry their resources

    mocked_rut = cast("mock.MagicMock", rut_client)
    # the unit each node is priced on is read from the database, only its cost and machine come from
    # RUT, and both nodes share that one unit
    mocked_rut.get_pricing_unit.assert_called_once()


async def test_upsert_does_not_stall_a_node_write_while_calling_the_backends(
    project: _Project,
    catalog_gate: _CatalogGate,
    catalog_client: CatalogClient,
    rut_client: ResourceUsageTrackerClient,
    wallet_info: WalletInfo,
):
    """another session writing one node must not wait for director-v2's backend calls

    Dragging a node in the editor is exactly that write, and its wait is what a user feels. Nothing
    is published in this file's upserts, but the catalog and pricing calls they make are the ones a
    start makes too.
    """
    node_id = project.node_ids[0]
    upsert = asyncio.create_task(_run_upsert(project, catalog_client, rut_client, wallet_info))
    await asyncio.wait_for(catalog_gate.called.wait(), timeout=TIMEOUT_S)

    probe = asyncio.create_task(_write_one_node_ui(project.engine, project.uuid, node_id, {"probe": True}))
    done, _ = await asyncio.wait({probe}, timeout=_HOW_LONG_A_BACKEND_CALL_MAY_STALL_A_NODE_WRITE.total_seconds())

    if not done:
        # let the upsert finish to measure what the write waited for, and let both end on their own
        # so that a deadlock shows up as a failure of this test instead of cancelling a writer
        catalog_gate.release.set()
        results = await asyncio.wait_for(asyncio.gather(probe, upsert, return_exceptions=True), timeout=TIMEOUT_S)
        outcome = f"waited {results[0]:.3f}s" if isinstance(results[0], float) else f"failed with {results[0]!r}"
        pytest.fail(
            f"the node write {outcome}: director-v2 holds a lock on the `projects` row that the "
            "web-server's `FOR NO KEY UPDATE` waits for, so every node write of the project is unavailable"
        )

    catalog_gate.release.set()
    tasks, insufficient_credits = await asyncio.wait_for(upsert, timeout=TIMEOUT_S)
    assert not insufficient_credits
    assert len(tasks) == len(project.node_ids)

    node = await _get_node(project.engine, project.uuid, node_id)
    assert node.ui == {"probe": True}, "the node write did not land"

    _logger.info(
        "a node write from another session took %.3fs while director-v2 was still stalled inside its "
        "catalog call, i.e. the foreign key's `FOR KEY SHARE` did not hold off the web-server's write",
        probe.result(),
    )


async def test_upsert_does_not_keep_a_pooled_connection_while_calling_the_backends(
    project: _Project,
    catalog_gate: _CatalogGate,
    catalog_client: CatalogClient,
    rut_client: ResourceUsageTrackerClient,
    wallet_info: WalletInfo,
):
    """the backend calls must not occupy a connection of the service's pool

    Every request director-v2 serves takes its connection from the same pool, so a start holding one
    across a backend call takes it away from the others.
    """
    pool = project.engine.pool

    def _checked_out() -> int:
        # `Pool.checkedout()` is documented by SQLAlchemy but missing from its type stubs
        return pool.checkedout()  # type: ignore[attr-defined]  # connections in use

    baseline = _checked_out()

    async def _no_connection_left_checked_out() -> bool:
        return _checked_out() == baseline

    upsert = asyncio.create_task(_run_upsert(project, catalog_client, rut_client, wallet_info))
    await asyncio.wait_for(catalog_gate.called.wait(), timeout=TIMEOUT_S)
    try:
        await wait_until(
            _no_connection_left_checked_out,
            f"the upsert keeps a pooled connection checked out while it waits on the catalog: {pool.status()}",
            timeout_s=1.0,
        )
    finally:
        catalog_gate.release.set()
        tasks, insufficient_credits = await asyncio.wait_for(upsert, timeout=TIMEOUT_S)
        assert not insufficient_credits
        assert len(tasks) == len(project.node_ids)
