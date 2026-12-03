import asyncio
import logging
from decimal import Decimal
from typing import Annotated, Any, Final

import arrow
from annotated_types import doc
from dask_task_models_library.container_tasks.protocol import ContainerEnvsDict
from models_library.api_schemas_catalog.services import ServiceGet
from models_library.api_schemas_directorv2.services import (
    NodeRequirements,
    ServiceExtras,
)
from models_library.api_schemas_resource_usage_tracker.pricing_plans import (
    RutPricingUnitGet,
)
from models_library.function_services_catalog import iter_service_docker_data
from models_library.projects import NodesDict, ProjectAtDB, ProjectID
from models_library.projects_nodes import Node
from models_library.projects_nodes_io import NodeID
from models_library.projects_state import RunningState
from models_library.resource_tracker import (
    HardwareInfo,
    PricingPlanAndUnitIdsTuple,
)
from models_library.service_settings_labels import (
    SimcoreServiceLabels,
)
from models_library.services import (
    ServiceKey,
    ServiceKeyVersion,
    ServiceMetaDataPublished,
)
from models_library.services_resources import BootMode, ServiceResourcesDict
from models_library.users import UserID
from models_library.wallets import ZERO_CREDITS, WalletInfo
from pydantic import TypeAdapter
from servicelib.utils import limited_gather

from .....core.errors import PricingPlanUnitNotFoundError
from .....models.comp_tasks import CompTaskAtDB, Image, NodeSchema
from .....models.pricing import PricingInfo
from .....modules.resource_usage_tracker_client import ResourceUsageTrackerClient
from .....utils.computations import to_node_class
from ....catalog import CatalogClient
from ....comp_scheduler._utils import COMPLETED_STATES
from ...tables import NodeClass

_logger = logging.getLogger(__name__)

#
# This is a catalog of front-end services that are translated as tasks
#
# The evaluation of this task is already done in the front-end
# The front-end sets the outputs in the node payload and therefore
# no evaluation is expected in the backend.
#
# Examples are nodes like file-picker or parameter/*
#
_FRONTEND_SERVICES_CATALOG: dict[str, ServiceMetaDataPublished] = {
    meta.key: meta for meta in iter_service_docker_data()
}

_MAX_CONCURRENT_CATALOG_CALLS: Final[
    Annotated[
        int,
        doc(
            "The catalog answers one call per distinct service of the project, run concurrently but "
            "bounded: a large project would otherwise open one call per node at once."
        ),
    ]
] = 10


async def _get_service_details(
    catalog_client: CatalogClient,
    user_id: UserID,
    product_name: str,
    node: ServiceKeyVersion,
) -> ServiceMetaDataPublished:
    service_details = await catalog_client.get_service(
        user_id,
        node.key,
        node.version,
        product_name,
    )
    obj: ServiceMetaDataPublished = ServiceGet(**service_details)
    return obj


def _compute_node_requirements(
    node_resources: ServiceResourcesDict,
) -> NodeRequirements:
    node_defined_resources: dict[str, Any] = {}

    for image_data in node_resources.values():
        for resource_name, resource_value in image_data.resources.items():
            node_defined_resources[resource_name] = node_defined_resources.get(resource_name, 0) + min(
                resource_value.limit, resource_value.reservation
            )
    return NodeRequirements(**node_defined_resources)


def _compute_node_boot_mode(node_resources: ServiceResourcesDict) -> BootMode:
    for image_data in node_resources.values():
        return image_data.boot_modes[0]
    msg = "No BootMode"
    raise RuntimeError(msg)


_VALID_ENV_VALUE_NUM_PARTS: Final[int] = 2


def _compute_node_envs(node_labels: SimcoreServiceLabels) -> ContainerEnvsDict:
    node_envs = {}
    for service_setting in node_labels.settings:
        if service_setting.name == "env":
            for complete_env in service_setting.value:
                parts = complete_env.split("=")
                if len(parts) == _VALID_ENV_VALUE_NUM_PARTS:
                    node_envs[parts[0]] = parts[1]

    return node_envs


async def _get_node_infos(
    catalog_client: CatalogClient,
    user_id: UserID,
    product_name: str,
    node: ServiceKeyVersion,
) -> tuple[ServiceMetaDataPublished | None, ServiceExtras | None, SimcoreServiceLabels | None]:
    if to_node_class(node.key) == NodeClass.FRONTEND:
        return (
            _FRONTEND_SERVICES_CATALOG.get(node.key),
            None,
            None,
        )

    result: tuple[ServiceMetaDataPublished, ServiceExtras, SimcoreServiceLabels] = await asyncio.gather(
        _get_service_details(catalog_client, user_id, product_name, node),
        catalog_client.get_service_extras(node.key, node.version),
        catalog_client.get_service_labels(node.key, node.version),
    )
    return result


async def _generate_task_image(
    *,
    catalog_client: CatalogClient,
    user_id: UserID,
    product_name: str,
    node: Node,
    node_extras: ServiceExtras | None,
    node_labels: SimcoreServiceLabels | None,
    node_required_resources: dict[str, Any],
    service_resources_cache: dict[ServiceKeyVersion, ServiceResourcesDict],
) -> Image:
    # aggregates node_details and node_extras into Image
    data: dict[str, Any] = {
        "name": node.key,
        "tag": node.version,
    }
    node_resources = TypeAdapter[ServiceResourcesDict](ServiceResourcesDict).validate_python(node_required_resources)
    if not node_resources:
        # all the nodes of the same service ask the catalog for the very same resources
        key_version = ServiceKeyVersion(key=node.key, version=node.version)
        if key_version not in service_resources_cache:
            service_resources_cache[key_version] = await catalog_client.get_service_resources(
                user_id, node.key, node.version, product_name
            )
        node_resources = service_resources_cache[key_version]

    if node_resources:
        data.update(node_requirements=_compute_node_requirements(node_resources))
        data.update(boot_mode=_compute_node_boot_mode(node_resources))
    if node_labels:
        data.update(envs=_compute_node_envs(node_labels))
    if node_extras and node_extras.container_spec:
        data.update(command=node_extras.container_spec.command)
    return Image(**data)


async def _get_pricing_and_hardware_infos(
    rut_client: ResourceUsageTrackerClient,
    *,
    is_wallet: bool,
    project_id: ProjectID,
    node_id: NodeID,
    product_name: str,
    node_key: ServiceKey,
    node_pricing_unit_ids: dict[NodeID, PricingPlanAndUnitIdsTuple],
    pricing_unit_cache: dict[PricingPlanAndUnitIdsTuple, RutPricingUnitGet],
) -> tuple[PricingInfo | None, HardwareInfo]:
    if not is_wallet or to_node_class(node_key) != NodeClass.COMPUTATIONAL:
        # frontend services have no pricing plans, and dynamic services are priced by the web-server
        # when they start: neither needs anything from RUT here
        return None, HardwareInfo(aws_ec2_instances=[])

    try:
        unit_ids = node_pricing_unit_ids[node_id]
    except KeyError as exc:
        # the web-server links every node of a billed project at creation and repairs the links
        # before it forwards a start, so a node without one means unscheduled billing
        msg = f"node {node_id} of project {project_id} has no pricing unit linked, cannot price the service {node_key}"
        raise PricingPlanUnitNotFoundError(msg=msg) from exc

    # nodes sharing a pricing unit share its cost and hardware, so RUT is asked once per unit;
    # only the RUT response is cached, the derived infos are cheap to rebuild
    pricing_unit_get = pricing_unit_cache.get(unit_ids)
    if pricing_unit_get is None:
        pricing_unit_get = await rut_client.get_pricing_unit(
            product_name, unit_ids.pricing_plan_id, unit_ids.pricing_unit_id
        )
        pricing_unit_cache[unit_ids] = pricing_unit_get
    pricing_info = PricingInfo(
        pricing_plan_id=unit_ids.pricing_plan_id,
        pricing_unit_id=unit_ids.pricing_unit_id,
        pricing_unit_cost_id=pricing_unit_get.current_cost_per_unit_id,
        pricing_unit_cost=pricing_unit_get.current_cost_per_unit,
    )
    hardware_info = HardwareInfo(aws_ec2_instances=pricing_unit_get.specific_info.aws_ec2_instances)
    return pricing_info, hardware_info


def _has_insufficient_credits(
    task_state: RunningState,
    wallet_info: WalletInfo | None,
    pricing_info: PricingInfo | None,
) -> bool:
    return bool(
        task_state == RunningState.PUBLISHED
        and wallet_info
        and pricing_info
        and pricing_info.pricing_unit_cost > Decimal(0)
        and wallet_info.wallet_credit_amount <= ZERO_CREDITS
    )


def _abort_published_tasks(list_comp_tasks: list[CompTaskAtDB]) -> None:
    # If any published node had insufficient credits, abort ALL published nodes
    for task in list_comp_tasks:
        if task.state == RunningState.PUBLISHED:
            task.state = RunningState.ABORTED


async def generate_tasks_list_from_project(
    *,
    project: ProjectAtDB,
    project_nodes: NodesDict,
    catalog_client: CatalogClient,
    published_nodes: list[NodeID],
    user_id: UserID,
    product_name: str,
    rut_client: ResourceUsageTrackerClient,
    wallet_info: WalletInfo | None,
    node_required_resources: dict[NodeID, dict[str, Any]],
    node_pricing_unit_ids: dict[NodeID, PricingPlanAndUnitIdsTuple],
) -> tuple[list[CompTaskAtDB], bool]:
    """Returns (tasks_list, insufficient_credits).

    If insufficient_credits is True, affected published nodes were set to ABORTED.

    This reads no table and writes none: the caller fetches the `projects_nodes` columns it needs
    beforehand and upserts the tasks in one short transaction afterwards, so that neither a row lock
    nor a pooled connection is held while the calls below run.
    """
    list_comp_tasks = []
    insufficient_credits = False
    is_wallet = bool(wallet_info)

    unique_service_key_versions: set[ServiceKeyVersion] = {
        ServiceKeyVersion(key=node.key, version=node.version)  # pyright: ignore[reportUnhashable]  # frozen, hence hashable
        for node in project_nodes.values()
    }

    # ask the catalog once per distinct service of the project, not once per node, and run those
    # calls concurrently but bounded
    sorted_key_versions = sorted(unique_service_key_versions, key=lambda kv: (f"{kv.key}", f"{kv.version}"))
    list_node_infos = await limited_gather(
        *(_get_node_infos(catalog_client, user_id, product_name, key_version) for key_version in sorted_key_versions),
        limit=_MAX_CONCURRENT_CATALOG_CALLS,
        log=_logger,
    )
    key_version_to_node_infos: dict[
        ServiceKeyVersion, tuple[ServiceMetaDataPublished | None, ServiceExtras | None, SimcoreServiceLabels | None]
    ] = dict(zip(sorted_key_versions, list_node_infos, strict=True))

    # the same answers are requested over and over within one project: keep them per call,
    # since a later call must not miss a change made in the meantime
    pricing_unit_cache: dict[PricingPlanAndUnitIdsTuple, RutPricingUnitGet] = {}
    service_resources_cache: dict[ServiceKeyVersion, ServiceResourcesDict] = {}

    for internal_id, node_id in enumerate(project_nodes, 1):
        node: Node = project_nodes[node_id]
        node_key_version = ServiceKeyVersion(key=node.key, version=node.version)
        node_details, node_extras, node_labels = key_version_to_node_infos.get(
            node_key_version,
            (None, None, None),
        )

        if not node_details:
            _logger.warning(
                "Skipping node %s (%s:%s) in project %s: "
                "service not found in catalog. No comp_tasks entry will be created.",
                node_id,
                node.key,
                node.version,
                project.uuid,
            )
            continue

        assert node.state is not None  # nosec
        task_state = node.state.current_status
        task_progress = None
        if task_state in COMPLETED_STATES:
            task_progress = node.state.progress
        if NodeID(node_id) in published_nodes and to_node_class(node.key) == NodeClass.COMPUTATIONAL:
            task_state = RunningState.PUBLISHED

        pricing_info, hardware_info = await _get_pricing_and_hardware_infos(
            rut_client,
            is_wallet=is_wallet,
            project_id=project.uuid,
            node_id=NodeID(node_id),
            product_name=product_name,
            node_key=node.key,
            node_pricing_unit_ids=node_pricing_unit_ids,
            pricing_unit_cache=pricing_unit_cache,
        )

        # Check credits for published nodes with non-zero cost
        insufficient_credits |= _has_insufficient_credits(task_state, wallet_info, pricing_info)

        image = await _generate_task_image(
            catalog_client=catalog_client,
            user_id=user_id,
            product_name=product_name,
            node=node,
            node_extras=node_extras,
            node_labels=node_labels,
            node_required_resources=node_required_resources[NodeID(node_id)],
            service_resources_cache=service_resources_cache,
        )

        list_comp_tasks.append(
            CompTaskAtDB(
                project_id=project.uuid,
                node_id=NodeID(node_id),
                schema=NodeSchema(
                    **node_details.model_dump(exclude_unset=True, by_alias=True, include={"inputs", "outputs"})
                ),
                inputs=node.inputs,
                outputs=node.outputs,
                image=image,
                state=task_state,
                internal_id=internal_id,
                node_class=to_node_class(node.key),
                progress=task_progress,
                last_heartbeat=None,
                created=arrow.utcnow().datetime,
                modified=arrow.utcnow().datetime,
                pricing_info=pricing_info.model_dump(exclude={"pricing_unit_cost"}) if pricing_info else None,
                hardware_info=hardware_info,
            )
        )

    if insufficient_credits:
        _abort_published_tasks(list_comp_tasks)

    return list_comp_tasks, insufficient_credits
