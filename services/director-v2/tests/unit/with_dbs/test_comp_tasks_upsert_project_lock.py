# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
"""Who holds the `projects` row lock in `upsert_tasks_from_project`: which order, and for how long

A single `projects` row is the choke point of a project: every node write reaches it, because the
`projects_nodes_changed` trigger bumps it and `comp_tasks` references it through a foreign key:

    Process 29198 (director-v2): UPDATE projects_nodes SET required_resources=$1::JSONB ...
    Process 25497 (webserver):   UPDATE projects_nodes SET modified=now(), input_nodes=$1 ...
    CONTEXT:  while updating tuple (1480,1) in relation "projects"
        SQL statement "UPDATE projects SET last_change_date = NOW() WHERE uuid = project_uuid"

ORDER. The webserver locks the `projects` row before it touches any node, so director-v2 has to take
it first as well, otherwise each waits for a lock the other holds. This deadlocked in production
twice (https://github.com/ITISFoundation/private-issues/issues/669): on 2026-10-09 with a graph
mutation, and on 2026-10-16 with the single-node `PATCH /projects/{id}/nodes/{node_id}`, which takes
the node row first and cannot do otherwise without locking the whole project per dragged node.

DURATION. The row is only worth holding while rows are actually written. Asking the catalog or the
resource-usage-tracker takes 500ms to 1.5s, so a transaction that holds that row for the whole of it
makes every webserver request writing a node of the same project queue behind those calls
(https://github.com/ITISFoundation/osparc-simcore/issues/9819). Keeping one connection of the
service's pool checked out for the same duration does the same to every other request.
"""

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Final, NamedTuple, cast
from unittest import mock

import pytest
import sqlalchemy as sa
from models_library.api_schemas_catalog.services import ServiceGet
from models_library.api_schemas_directorv2.services import ServiceExtras
from models_library.api_schemas_resource_usage_tracker.pricing_plans import RutPricingUnitGet
from models_library.projects import NodesDict, ProjectAtDB, ProjectID
from models_library.projects_nodes_io import NodeID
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
from pytest_simcore.helpers.postgres_locks import (
    DEADLOCK_SQLSTATE,
    TIMEOUT_S,
    count_lock_waiters,
    count_lock_waiters_behind,
    get_backend_pid,
    sqlstate,
    wait_until,
)
from simcore_postgres_database.utils_projects_nodes import ProjectNode, ProjectNodesRepo
from simcore_service_director_v2.models.comp_tasks import CompTaskAtDB
from simcore_service_director_v2.modules.catalog import CatalogClient
from simcore_service_director_v2.modules.db.repositories.comp_tasks import CompTasksRepository
from simcore_service_director_v2.modules.db.repositories.projects_nodes import ProjectsNodesRepository
from simcore_service_director_v2.modules.resource_usage_tracker_client import ResourceUsageTrackerClient
from sqlalchemy.ext.asyncio import AsyncEngine

pytest_simcore_core_services_selection = ["postgres"]
pytest_simcore_ops_services_selection = ["adminer"]

_SERVICE_KEY: Final[ServiceKey] = TypeAdapter(ServiceKey).validate_python("simcore/services/comp/is4cpu")
_SERVICE_VERSION: Final[ServiceVersion] = TypeAdapter(ServiceVersion).validate_python("1.0.0")
_EC2_INSTANCE_TYPE: Final[str] = "c5.xlarge"

# the unit both nodes are linked to, whose machine is `_EC2_INSTANCE_TYPE`
_PRICING_PLAN_ID: Final[int] = 1
_PRICING_UNIT_ID: Final[int] = 2

# what the nodes ask for, less than what the machine of the pricing unit offers
_REQUESTED_CPUS: Final[float] = 1.0
_REQUESTED_RAM: Final[int] = 1024 * 1024 * 1024

# the lock the webserver takes before it mutates the graph (see projects._projects_repository)
_LOCK_GRAPH_SQL: Final[str] = "SELECT uuid FROM projects WHERE uuid = :project_uuid FOR NO KEY UPDATE"

_HOW_LONG_A_BACKEND_CALL_MAY_STALL_A_NODE_WRITE_S: Final[float] = 5.0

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
                    "RAM": {"limit": _REQUESTED_RAM, "reservation": 268435456},
                },
                "boot_modes": [BootMode.CPU],
            }
        }
    )
    dumped: dict[str, Any] = TypeAdapter[ServiceResourcesDict](ServiceResourcesDict).dump_python(resources, mode="json")
    return dumped


def _limits(required_resources: dict[str, Any]) -> tuple[float, int]:
    resources = TypeAdapter[ServiceResourcesDict](ServiceResourcesDict).validate_python(required_resources)
    container = resources[DEFAULT_SINGLE_SERVICE_NAME].resources
    return float(container["CPU"].limit), int(container["RAM"].limit)


class _Project(NamedTuple):
    engine: AsyncEngine
    project_row: ProjectAtDB
    project_nodes: NodesDict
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

    Each node carries its own `required_resources` and is linked to the pricing unit, exactly as the
    web-server leaves a project it just created: the upsert only reads both, it writes nothing back
    to `projects_nodes`.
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

    project_nodes = await ProjectsNodesRepository(sqlalchemy_async_engine).get_all(project_id=created.uuid)
    assert len(project_nodes) == 2

    return _Project(
        engine=sqlalchemy_async_engine,
        project_row=created,
        project_nodes=project_nodes,
        node_ids=sorted(NodeID(node_id) for node_id in project_nodes),
        user_id=user["id"],
        product_name=f"{with_product['name']}",
    )


async def _get_node(engine: AsyncEngine, project_uuid: ProjectID, node_id: NodeID) -> ProjectNode:
    async with engine.connect() as conn:
        return await ProjectNodesRepo(project_uuid=project_uuid).get(conn, node_id=node_id)


async def test_upsert_does_not_deadlock_with_a_concurrent_graph_mutation(
    project: _Project,
    catalog_gate: _CatalogGate,
    catalog_client: CatalogClient,
    rut_client: ResourceUsageTrackerClient,
    wallet_info: WalletInfo,
):
    graph_locked = asyncio.Event()

    async def _graph_mutation() -> None:
        # director-v2 is inside `upsert_tasks_from_project`, i.e. it read the project already
        await asyncio.wait_for(catalog_gate.called.wait(), timeout=TIMEOUT_S)
        projects_nodes_repo = ProjectNodesRepo(project_uuid=project.uuid)
        async with project.engine.connect() as conn, conn.begin():
            # what the webserver does before touching any node, see run_project_graph_mutation
            await conn.execute(sa.text(_LOCK_GRAPH_SQL), {"project_uuid": f"{project.uuid}"})
            graph_locked.set()

            # Hold the lock until director-v2 either finished, i.e. it had to wait for this lock
            # before writing anything, or is stuck behind it inside its own transaction.
            holder = await get_backend_pid(conn)

            async def _director_v2_is_done_or_blocked() -> bool:
                if upsert.done():
                    return True
                return await count_lock_waiters_behind(project.engine, holder) > 0

            await wait_until(_director_v2_is_done_or_blocked, "director-v2 neither finished nor waited")

            # the web-server writes the node rows while holding the project row, which is the row
            # director-v2 takes first when it writes the task rows
            for node_id in reversed(project.node_ids):
                await projects_nodes_repo.update(conn, node_id=node_id, inputs={"changed_by": "webserver"})

    async def _graph_mutation_is_locked_or_queued() -> bool:
        if graph_locked.is_set():
            return True
        return await count_lock_waiters(project.engine) > 0

    upsert = asyncio.create_task(
        CompTasksRepository(project.engine).upsert_tasks_from_project(
            project=project.project_row,
            project_nodes=project.project_nodes,
            catalog_client=catalog_client,
            published_nodes=[],
            user_id=project.user_id,
            product_name=project.product_name,
            rut_client=rut_client,
            wallet_info=wallet_info,
        )
    )
    mutation = asyncio.create_task(_graph_mutation())

    # the mutation either got the lock, or waits for director-v2 to release it: let the catalog
    # call return only then, so that director-v2 has to write the nodes while the mutation runs
    await asyncio.wait_for(catalog_gate.called.wait(), timeout=TIMEOUT_S)
    await wait_until(_graph_mutation_is_locked_or_queued, "the graph mutation neither locked nor queued")
    catalog_gate.release.set()

    # both run to the end, whichever way each of them ends, so that a deadlock shows up as a
    # failure of this test instead of cancelling the writer that survived it
    results = await asyncio.wait_for(asyncio.gather(upsert, mutation, return_exceptions=True), timeout=TIMEOUT_S)
    failures = [result for result in results if isinstance(result, BaseException)]
    deadlock = next((exc for exc in failures if sqlstate(exc) == DEADLOCK_SQLSTATE), None)
    assert deadlock is None, f"deadlocked with the graph mutation: {deadlock}"
    assert not failures, f"unexpected failure: {failures}"

    tasks, insufficient_credits = cast("tuple[list[CompTaskAtDB], bool]", results[0])
    assert not insufficient_credits
    assert len(tasks) == len(project.node_ids)

    # both writers got their write in, and director-v2 left the node's own columns to the webserver
    for node_id in project.node_ids:
        node = await _get_node(project.engine, project.uuid, node_id)
        assert node.inputs == {"changed_by": "webserver"}
        assert _limits(node.required_resources) == pytest.approx((_REQUESTED_CPUS, _REQUESTED_RAM), rel=1e-6)


async def _run_upsert(
    project: _Project,
    catalog_client: CatalogClient,
    rut_client: ResourceUsageTrackerClient,
    wallet_info: WalletInfo,
) -> tuple[list[CompTaskAtDB], bool]:
    return await CompTasksRepository(project.engine).upsert_tasks_from_project(
        project=project.project_row,
        project_nodes=project.project_nodes,
        catalog_client=catalog_client,
        published_nodes=[],
        user_id=project.user_id,
        product_name=project.product_name,
        rut_client=rut_client,
        wallet_info=wallet_info,
    )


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


async def test_upsert_writes_no_projects_nodes_rows(
    project: _Project,
    catalog_gate: _CatalogGate,
    catalog_client: CatalogClient,
    rut_client: ResourceUsageTrackerClient,
    wallet_info: WalletInfo,
):
    """the upsert must leave the node rows to the web-server

    On 2026-10-16 production deadlocked again, with the web-server losing against a director-v2 that
    was rewriting `required_resources` to the very value that was already stored. Each of those
    writes also updates the parent `projects` row through the `projects_nodes_changed` trigger, the
    row the web-server locks first, so not writing nodes at all removes that second writer.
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


async def test_upsert_prices_from_the_link_that_is_stored_when_it_writes(
    project: _Project,
    catalog_gate: _CatalogGate,
    catalog_client: CatalogClient,
    rut_client: ResourceUsageTrackerClient,
    wallet_info: WalletInfo,
):
    """a link the web-server changes during the backend calls must win over the earlier read

    The tasks are built from a read done before the catalog and resource-usage-tracker calls and
    written after them, and a pricing link sits on a table the `projects` row lock does not cover,
    so the transaction reads the links again before it writes.
    """
    relinked_unit_id = 99
    node_id = project.node_ids[0]

    upsert = asyncio.create_task(_run_upsert(project, catalog_client, rut_client, wallet_info))
    await asyncio.wait_for(catalog_gate.called.wait(), timeout=TIMEOUT_S)

    async with project.engine.connect() as conn, conn.begin():
        await ProjectNodesRepo(project_uuid=project.uuid).connect_pricing_unit_to_project_node(
            conn,
            node_uuid=node_id,
            pricing_plan_id=_PRICING_PLAN_ID,
            pricing_unit_id=relinked_unit_id,
        )
    catalog_gate.release.set()

    tasks, insufficient_credits = await asyncio.wait_for(upsert, timeout=TIMEOUT_S)
    assert not insufficient_credits

    pricing_by_node = {task.node_id: task.pricing_info for task in tasks}
    relinked = pricing_by_node[node_id]
    assert relinked is not None
    assert relinked["pricing_unit_id"] == relinked_unit_id
    for other_node_id in project.node_ids[1:]:
        other_pricing = pricing_by_node[other_node_id]
        assert other_pricing is not None
        assert other_pricing["pricing_unit_id"] == _PRICING_UNIT_ID


async def test_upsert_does_not_deadlock_with_a_concurrent_single_node_update(
    project: _Project,
    catalog_gate: _CatalogGate,
    catalog_client: CatalogClient,
    rut_client: ResourceUsageTrackerClient,
    wallet_info: WalletInfo,
):
    """a single-node update the way the webserver does it must not deadlock with the upsert

    `PATCH /projects/{id}/nodes/{node_id}` for e.g. `ui.position` takes no project lock: it locks
    the node row and then bumps the parent `projects` row through the trigger, i.e. the opposite
    order of director-v2's, which takes the project row before it writes any task.
    """
    node_id = project.node_ids[0]
    ui_payload = {"position": [1.0, 2.0]}
    update_pid: dict[str, int] = {}
    update_started = asyncio.Event()

    async def _single_node_update() -> None:
        async with project.engine.connect() as conn, conn.begin():
            # what the webserver's `_projects_nodes_repository.update` does: node row first,
            # the parent `projects` row second, through the `projects_nodes_changed` trigger
            update_pid["pid"] = int(await conn.scalar(sa.text("SELECT pg_backend_pid()")))
            update_started.set()
            await conn.execute(
                sa.text(
                    "UPDATE projects_nodes SET modified = now(), ui = CAST(:ui AS JSONB) "
                    "WHERE project_uuid = :project_uuid AND node_id = :node_id"
                ),
                {"ui": json.dumps(ui_payload), "project_uuid": f"{project.uuid}", "node_id": f"{node_id}"},
            )

    # start the upsert anew and hold it in the catalog call, i.e. before it opens its transaction
    catalog_gate.called.clear()
    catalog_gate.release.clear()
    upsert: asyncio.Task[tuple[list[CompTaskAtDB], bool]] = asyncio.create_task(
        _run_upsert(project, catalog_client, rut_client, wallet_info)
    )
    await asyncio.wait_for(catalog_gate.called.wait(), timeout=TIMEOUT_S)

    update = asyncio.create_task(_single_node_update())
    await asyncio.wait_for(update_started.wait(), timeout=TIMEOUT_S)

    # the update takes the node row, then bumps the parent `projects` row through the trigger: that
    # is the one row director-v2 holds while it writes the tasks, and the only one the two can fight
    # over. Whether it got through or had to wait, neither may end up waiting on the backend calls
    async def _update_is_done_or_queued() -> bool:
        if update.done():
            return True
        async with project.engine.connect() as probe:
            waiting = await probe.scalar(
                sa.text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE pid = :pid AND wait_event_type = 'Lock' AND wait_event = 'transactionid'"
                ),
                {"pid": update_pid["pid"]},
            )
            return bool(waiting)

    await wait_until(_update_is_done_or_queued, "the single node update neither finished nor waited")
    catalog_gate.release.set()

    results = await asyncio.wait_for(asyncio.gather(upsert, update, return_exceptions=True), timeout=TIMEOUT_S)
    failures = [result for result in results if isinstance(result, BaseException)]
    deadlock = next((exc for exc in failures if sqlstate(exc) == DEADLOCK_SQLSTATE), None)
    assert deadlock is None, f"deadlocked with a single node update: {deadlock}"
    assert not failures, f"unexpected failure: {failures}"

    tasks, insufficient_credits = cast("tuple[list[CompTaskAtDB], bool]", results[0])
    assert not insufficient_credits
    assert len(tasks) == len(project.node_ids)
    node = await _get_node(project.engine, project.uuid, node_id)
    assert node.ui == ui_payload


async def test_upsert_asks_each_backend_once_per_service(
    project: _Project,
    catalog_gate: _CatalogGate,
    catalog_client: CatalogClient,
    rut_client: ResourceUsageTrackerClient,
    wallet_info: WalletInfo,
):
    """both nodes of the project run the same service, so every backend is asked once for it

    Every remote call adds to how long starting a computation takes, so asking per node instead of
    per service multiplies that wait -- and with it the time the `projects` row stays locked.
    """
    assert len(project.node_ids) == 2
    keys = {node.key for node in project.project_nodes.values()}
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
    mocked_rut.get_default_pricing_and_hardware_info.assert_not_called()
    mocked_rut.get_pricing_unit.assert_called_once()


async def test_upsert_does_not_lock_the_project_row_while_calling_the_backends(
    project: _Project,
    catalog_gate: _CatalogGate,
    catalog_client: CatalogClient,
    rut_client: ResourceUsageTrackerClient,
    wallet_info: WalletInfo,
):
    """another session writing one node must not wait for director-v2's backend calls

    The calls to the catalog and the resource-usage-tracker take 500ms to 1.5s (issue
    https://github.com/ITISFoundation/osparc-simcore/issues/9819). Dragging a node while a
    computation starts is exactly the write above, and a user feels that wait as the editor freezing.
    """
    node_id = project.node_ids[0]
    upsert = asyncio.create_task(_run_upsert(project, catalog_client, rut_client, wallet_info))
    await asyncio.wait_for(catalog_gate.called.wait(), timeout=TIMEOUT_S)

    probe = asyncio.create_task(_write_one_node_ui(project.engine, project.uuid, node_id, {"probe": True}))
    done, _ = await asyncio.wait({probe}, timeout=_HOW_LONG_A_BACKEND_CALL_MAY_STALL_A_NODE_WRITE_S)

    if not done:
        # let the upsert finish to measure what the write waited for, and let both end on their own
        # so that a deadlock shows up as a failure of this test instead of cancelling a writer
        catalog_gate.release.set()
        results = await asyncio.wait_for(asyncio.gather(probe, upsert, return_exceptions=True), timeout=TIMEOUT_S)
        outcome = f"waited {results[0]:.3f}s" if isinstance(results[0], float) else f"failed with {results[0]!r}"
        pytest.fail(
            f"the node write {outcome}: director-v2 holds the `projects` row for as long as it asks "
            "the backends, so that row -- and with it every node write of the project -- is unavailable"
        )

    catalog_gate.release.set()
    tasks, insufficient_credits = await asyncio.wait_for(upsert, timeout=TIMEOUT_S)
    assert not insufficient_credits
    assert len(tasks) == len(project.node_ids)

    node = await _get_node(project.engine, project.uuid, node_id)
    assert node.ui == {"probe": True}, "the node write did not land"

    _logger.info(
        "a node write from another session took %.3fs while director-v2 was still stalled inside its "
        "catalog call, i.e. the `projects` row stayed free across the backend calls",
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

    Every request director-v2 serves takes its connection from the same pool, so a task that keeps one
    checked out for the whole of a backend call takes it away from all the others; a handful of
    concurrent starts then drains the pool and the service stops answering anything at all.
    """
    pool = project.engine.pool

    def _checked_out() -> int:
        # `Pool.checkedout()` is documented by SQLAlchemy but missing from its type stubs
        return pool.checkedout()  # type: ignore # connections in use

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
