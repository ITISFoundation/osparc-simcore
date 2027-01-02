# pylint: disable=no-value-for-parameter
# pylint: disable=redefined-outer-name
# pylint: disable=too-many-arguments
# pylint: disable=too-many-positional-arguments
# pylint: disable=too-many-statements
# pylint: disable=unused-argument
# pylint: disable=unused-variable


import asyncio
import datetime
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterator
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, cast
from unittest import mock

import arrow
import distributed
import pytest
from aws_library.ec2 import EC2InstanceType, Resources, SimcoreEC2API
from aws_library.ec2._errors import (
    EC2InsufficientCapacityError,
    EC2SubnetsNotEnoughIPsError,
)
from dask_task_models_library.resource_constraints import (
    DASK_WORKER_THREAD_RESOURCE_NAME,
    create_ec2_resource_constraint_key,
    estimate_dask_worker_resources_from_ec2_instance,
)
from faker import Faker
from fastapi import FastAPI
from models_library.generated_models.docker_rest_api import (
    Availability,
    NodeState,
    NodeStatus,
)
from models_library.generated_models.docker_rest_api import Node as DockerNode
from models_library.rabbitmq_messages import LoggerRabbitMessage, RabbitAutoscalingStatusMessage
from models_library.services_metadata_runtime import (
    DOCKER_TASK_EC2_INSTANCE_TYPE_PLACEMENT_CONSTRAINT_KEY,
)
from pydantic import ByteSize, TypeAdapter
from pytest_mock import MockerFixture, MockType
from pytest_simcore.helpers.autoscaling import (
    assert_cluster_state,
    create_fake_association,
)
from pytest_simcore.helpers.aws_ec2 import assert_autoscaled_computational_ec2_instances
from pytest_simcore.helpers.monkeypatch_envs import EnvVarsDict, setenvs_from_dict
from simcore_service_autoscaling.core.settings import ApplicationSettings
from simcore_service_autoscaling.models import EC2InstanceData, InstanceToLaunch
from simcore_service_autoscaling.modules.cluster_scaling import _auto_scaling_core
from simcore_service_autoscaling.modules.cluster_scaling._auto_scaling_core import (
    _launch_instances,
    auto_scale_cluster,
)
from simcore_service_autoscaling.modules.cluster_scaling._provider_computational import (
    ComputationalAutoscalingProvider,
)
from simcore_service_autoscaling.modules.docker import get_docker_client
from simcore_service_autoscaling.modules.ec2 import get_ec2_client
from simcore_service_autoscaling.utils.utils_docker import (
    _OSPARC_NODE_EMPTY_DATETIME_LABEL_KEY,
    _OSPARC_NODE_TERMINATION_PROCESS_LABEL_KEY,
    _OSPARC_SERVICE_READY_LABEL_KEY,
    _OSPARC_SERVICES_READY_DATETIME_LABEL_KEY,
)
from types_aiobotocore_ec2.client import EC2Client
from types_aiobotocore_ec2.literals import InstanceTypeType

type _DaskResourceRequirements = dict[str, int | float | str]


@pytest.fixture
def local_dask_scheduler_server_envs(
    app_environment: EnvVarsDict,
    monkeypatch: pytest.MonkeyPatch,
    dask_spec_local_cluster: distributed.SpecCluster,
) -> EnvVarsDict:
    return app_environment | setenvs_from_dict(
        monkeypatch,
        {
            "DASK_MONITORING_URL": dask_spec_local_cluster.scheduler_address,
        },
    )


@pytest.fixture
def minimal_configuration(
    with_labelize_drain_nodes: EnvVarsDict,
    app_with_docker_join_drained: EnvVarsDict,
    docker_swarm: None,
    mocked_ec2_server_envs: EnvVarsDict,
    mocked_ssm_server_envs: EnvVarsDict,
    enabled_computational_mode: EnvVarsDict,
    local_dask_scheduler_server_envs: EnvVarsDict,
    mocked_ec2_instances_envs: EnvVarsDict,
    disabled_rabbitmq: None,
    disable_autoscaling_background_task: None,
    disable_buffers_pool_background_task: None,
    mocked_redis_server: None,
) -> None: ...


@pytest.fixture
def dask_workers_config() -> dict[str, Any]:
    # NOTE: we override here the config to get a "weak" cluster
    return {
        "weak-worker": {
            "cls": distributed.Worker,
            "options": {"nthreads": 2, "resources": {"CPU": 2, "RAM": 2e9}},
        }
    }


def _assert_rabbit_autoscaling_message_sent(
    mock_rabbitmq_post_message: mock.Mock,
    app_settings: ApplicationSettings,
    app: FastAPI,
    scheduler_address: str,
    **message_update_kwargs,
):
    default_message = RabbitAutoscalingStatusMessage(
        origin=f"computational:scheduler_url={scheduler_address}",
        nodes_total=0,
        nodes_active=0,
        nodes_drained=0,
        cluster_total_resources=Resources.create_as_empty().model_dump(),
        cluster_used_resources=Resources.create_as_empty().model_dump(),
        instances_pending=0,
        instances_running=0,
    )
    expected_message = default_message.model_copy(update=message_update_kwargs)
    # in this mock we get all kind of messages, we just want to assert one of them is the
    #  expected one and there is only one
    autoscaling_status_messages = [
        call_args.args[1]
        for call_args in mock_rabbitmq_post_message.call_args_list
        if isinstance(call_args.args[1], RabbitAutoscalingStatusMessage)
    ]
    assert len(autoscaling_status_messages) == 1, "too many messages sent"
    assert autoscaling_status_messages[0] == expected_message


def _get_rabbit_log_messages(mock_rabbitmq_post_message: mock.Mock) -> list[LoggerRabbitMessage]:
    return [
        call_args.args[1]
        for call_args in mock_rabbitmq_post_message.call_args_list
        if isinstance(call_args.args[1], LoggerRabbitMessage)
    ]


@pytest.fixture
def mock_docker_find_node_with_name_returns_fake_node(
    mocker: MockerFixture, fake_node: DockerNode
) -> Iterator[mock.Mock]:
    return mocker.patch(
        "simcore_service_autoscaling.modules.cluster_scaling._auto_scaling_core.utils_docker.find_node_with_name",
        autospec=True,
        return_value=fake_node,
    )


@pytest.fixture
def mock_docker_compute_node_used_resources(mocker: MockerFixture) -> mock.Mock:
    return mocker.patch(
        "simcore_service_autoscaling.modules.cluster_scaling._auto_scaling_core.utils_docker.compute_node_used_resources",
        autospec=True,
        return_value=Resources.create_as_empty(),
    )


@pytest.fixture
def mock_rabbitmq_post_message(mocker: MockerFixture) -> Iterator[mock.Mock]:
    return mocker.patch("simcore_service_autoscaling.utils.rabbitmq.post_message", autospec=True)


@pytest.fixture
def mock_terminate_instances(mocker: MockerFixture) -> Iterator[mock.Mock]:
    return mocker.patch(
        "simcore_service_autoscaling.modules.ec2.SimcoreEC2API.terminate_instances",
        autospec=True,
    )


@pytest.fixture
def mock_launch_instances(
    mocker: MockerFixture,
    aws_instance_private_dns: str,
    fake_ec2_instance_data: Callable[..., EC2InstanceData],
) -> Iterator[mock.Mock]:
    return mocker.patch(
        "simcore_service_autoscaling.modules.ec2.SimcoreEC2API.launch_instances",
        autospec=True,
        return_value=fake_ec2_instance_data(aws_private_dns=aws_instance_private_dns),
    )


@pytest.fixture
def ec2_instance_custom_tags(
    ec2_instance_custom_tags: dict[str, str],
    faker: Faker,
) -> dict[str, str]:
    # NOTE: we override here the config as the autoscaling in computational case is started with more custom tags
    return {
        **ec2_instance_custom_tags,
        "io.simcore.user_id": faker.word(),
        "io.simcore.wallet_id": faker.word(),
    }


@pytest.fixture
def create_dask_task_resources() -> Callable[[InstanceTypeType | None, Resources], _DaskResourceRequirements]:
    def _do(ec2_instance_type: InstanceTypeType | None, task_resource: Resources) -> _DaskResourceRequirements:
        resources = _dask_task_resources_from_resources(task_resource)
        if ec2_instance_type is not None:
            resources[create_ec2_resource_constraint_key(ec2_instance_type)] = 1
        return resources

    return _do


@pytest.fixture
def mock_dask_get_worker_has_results_in_memory(mocker: MockerFixture) -> mock.Mock:
    return mocker.patch(
        "simcore_service_autoscaling.modules.dask.get_worker_still_has_results_in_memory",
        return_value=0,
        autospec=True,
    )


@pytest.fixture
def mock_dask_get_worker_used_resources(mocker: MockerFixture) -> mock.Mock:
    return mocker.patch(
        "simcore_service_autoscaling.modules.dask.get_worker_used_resources",
        return_value=Resources.create_as_empty(),
        autospec=True,
    )


@pytest.fixture
def mock_dask_is_worker_connected(mocker: MockerFixture) -> mock.Mock:
    return mocker.patch(
        "simcore_service_autoscaling.modules.dask.is_worker_connected",
        return_value=True,
        autospec=True,
    )


@pytest.fixture
def spy_dask_try_retire_nodes(mocker: MockerFixture) -> mock.Mock:
    from simcore_service_autoscaling.modules import dask  # noqa: PLC0415

    return mocker.spy(dask, "try_retire_nodes")


async def _create_task_with_resources(
    ec2_client: EC2Client,
    dask_task_imposed_ec2_type: InstanceTypeType | None,
    task_resources: Resources | None,
    create_dask_task_resources: Callable[[InstanceTypeType | None, Resources], _DaskResourceRequirements],
    create_dask_task: Callable[[_DaskResourceRequirements], distributed.Future],
) -> distributed.Future:
    if dask_task_imposed_ec2_type and not task_resources:
        instance_types = await ec2_client.describe_instance_types(InstanceTypes=[dask_task_imposed_ec2_type])

        assert instance_types
        assert "InstanceTypes" in instance_types
        assert instance_types["InstanceTypes"]
        assert "MemoryInfo" in instance_types["InstanceTypes"][0]
        assert "SizeInMiB" in instance_types["InstanceTypes"][0]["MemoryInfo"]
        ec2_ram = TypeAdapter(ByteSize).validate_python(
            f"{instance_types['InstanceTypes'][0]['MemoryInfo']['SizeInMiB']}MiB",
        )
        assert "VCpuInfo" in instance_types["InstanceTypes"][0]
        assert "DefaultVCpus" in instance_types["InstanceTypes"][0]["VCpuInfo"]
        ec2_cpus = instance_types["InstanceTypes"][0]["VCpuInfo"]["DefaultVCpus"]
        required_cpus, required_ram = estimate_dask_worker_resources_from_ec2_instance(ec2_cpus, ec2_ram)
        task_resources = Resources(
            cpus=required_cpus,
            ram=ByteSize(required_ram),
            generic_resources={DASK_WORKER_THREAD_RESOURCE_NAME: 1},
        )

    assert task_resources
    dask_task_resources = create_dask_task_resources(dask_task_imposed_ec2_type, task_resources)
    dask_future = create_dask_task(dask_task_resources)
    assert dask_future
    return dask_future


@dataclass(kw_only=True)
class _ScaleUpParams:
    imposed_instance_type: InstanceTypeType | None
    task_resources: Resources | None
    num_tasks: int
    expected_instance_type: InstanceTypeType
    expected_num_instances: int


def _dask_task_resources_from_resources(resources: Resources) -> _DaskResourceRequirements:
    return {
        "CPU": resources.cpus,
        "RAM": resources.ram,
        **dict(resources.generic_resources.items()),
    }


@pytest.fixture
async def create_tasks_batch(
    ec2_client: EC2Client,
    create_dask_task: Callable[[_DaskResourceRequirements], distributed.Future],
    create_dask_task_resources: Callable[[InstanceTypeType | None, Resources], _DaskResourceRequirements],
) -> Callable[[_ScaleUpParams], Awaitable[list[distributed.Future]]]:
    async def _(scale_up_params: _ScaleUpParams) -> list[distributed.Future]:
        return await asyncio.gather(
            *(
                _create_task_with_resources(
                    ec2_client,
                    scale_up_params.imposed_instance_type,
                    scale_up_params.task_resources,
                    create_dask_task_resources,
                    create_dask_task,
                )
                for _ in range(scale_up_params.num_tasks)
            )
        )

    return _


@pytest.mark.parametrize(
    # NOTE: only the main test test_cluster_scaling_up_and_down is run with all options
    "with_docker_join_drained",
    ["with_AUTOSCALING_DOCKER_JOIN_DRAINED"],
    indirect=True,
)
@pytest.mark.parametrize(
    # NOTE: only the main test test_cluster_scaling_up_and_down is run with all options
    "with_drain_nodes_labelled",
    ["without_AUTOSCALING_DRAIN_NODES_WITH_LABELS"],
    indirect=True,
)
async def test_cluster_scaling_with_no_tasks_does_nothing(
    minimal_configuration: None,
    with_disabled_hot_buffers: EnvVarsDict,
    app_settings: ApplicationSettings,
    initialized_app: FastAPI,
    mock_launch_instances: mock.Mock,
    mock_terminate_instances: mock.Mock,
    mock_rabbitmq_post_message: mock.Mock,
    dask_spec_local_cluster: distributed.SpecCluster,
):
    await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())
    mock_launch_instances.assert_not_called()
    mock_terminate_instances.assert_not_called()
    _assert_rabbit_autoscaling_message_sent(
        mock_rabbitmq_post_message,
        app_settings,
        initialized_app,
        dask_spec_local_cluster.scheduler_address,
    )


@pytest.mark.acceptance_test("Ensure this does not happen https://github.com/ITISFoundation/osparc-simcore/issues/6227")
@pytest.mark.parametrize(
    # NOTE: only the main test test_cluster_scaling_up_and_down is run with all options
    "with_docker_join_drained",
    ["with_AUTOSCALING_DOCKER_JOIN_DRAINED"],
    indirect=True,
)
@pytest.mark.parametrize(
    # NOTE: only the main test test_cluster_scaling_up_and_down is run with all options
    "with_drain_nodes_labelled",
    ["without_AUTOSCALING_DRAIN_NODES_WITH_LABELS"],
    indirect=True,
)
async def test_cluster_scaling_with_disabled_ssm_does_not_block_autoscaling(
    minimal_configuration: None,
    with_disabled_hot_buffers: EnvVarsDict,
    disabled_ssm: None,
    app_settings: ApplicationSettings,
    initialized_app: FastAPI,
    mock_launch_instances: mock.Mock,
    mock_terminate_instances: mock.Mock,
    mock_rabbitmq_post_message: mock.Mock,
    dask_spec_local_cluster: distributed.SpecCluster,
):
    await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())
    mock_launch_instances.assert_not_called()
    mock_terminate_instances.assert_not_called()
    _assert_rabbit_autoscaling_message_sent(
        mock_rabbitmq_post_message,
        app_settings,
        initialized_app,
        dask_spec_local_cluster.scheduler_address,
    )


@pytest.mark.parametrize(
    # NOTE: only the main test test_cluster_scaling_up_and_down is run with all options
    "with_docker_join_drained",
    ["with_AUTOSCALING_DOCKER_JOIN_DRAINED"],
    indirect=True,
)
@pytest.mark.parametrize(
    # NOTE: only the main test test_cluster_scaling_up_and_down is run with all options
    "with_drain_nodes_labelled",
    ["without_AUTOSCALING_DRAIN_NODES_WITH_LABELS"],
    indirect=True,
)
async def test_cluster_scaling_with_task_with_too_much_resources_starts_nothing(
    minimal_configuration: None,
    with_disabled_hot_buffers: EnvVarsDict,
    app_settings: ApplicationSettings,
    initialized_app: FastAPI,
    create_dask_task: Callable[[_DaskResourceRequirements], distributed.Future],
    mock_launch_instances: mock.Mock,
    mock_terminate_instances: mock.Mock,
    mock_rabbitmq_post_message: mock.Mock,
    dask_spec_local_cluster: distributed.SpecCluster,
):
    # create a task that needs too much power
    dask_future = create_dask_task({"RAM": int(TypeAdapter(ByteSize).validate_python("12800GiB"))})
    assert dask_future

    await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())
    mock_launch_instances.assert_not_called()
    mock_terminate_instances.assert_not_called()
    _assert_rabbit_autoscaling_message_sent(
        mock_rabbitmq_post_message,
        app_settings,
        initialized_app,
        dask_spec_local_cluster.scheduler_address,
    )


@pytest.mark.acceptance_test
@pytest.mark.parametrize(
    "scale_up_params",
    [
        pytest.param(
            _ScaleUpParams(
                imposed_instance_type=None,
                task_resources=Resources(cpus=1, ram=TypeAdapter(ByteSize).validate_python("115Gib")),
                num_tasks=1,
                expected_instance_type="r5n.4xlarge",
                expected_num_instances=1,
            ),
            id="No explicit instance defined",
        ),
        pytest.param(
            _ScaleUpParams(
                imposed_instance_type=None,
                task_resources=Resources(
                    cpus=1,
                    ram=TypeAdapter(ByteSize).validate_python("115Gib"),
                    generic_resources={
                        "GPU": 1,
                        "VRAM": TypeAdapter(ByteSize).validate_python("8Gib"),
                    },
                ),
                num_tasks=1,
                expected_instance_type="g4dn.8xlarge",
                expected_num_instances=1,
            ),
            id="No explicit instance defined but GPU requested",
        ),
        pytest.param(
            _ScaleUpParams(
                imposed_instance_type="g4dn.2xlarge",
                task_resources=None,
                num_tasks=1,
                expected_instance_type="g4dn.2xlarge",
                expected_num_instances=1,
            ),
            id="Explicitly ask for g4dn.2xlarge and use all the resources",
        ),
        pytest.param(
            _ScaleUpParams(
                imposed_instance_type="r5n.8xlarge",
                task_resources=Resources(cpus=1, ram=TypeAdapter(ByteSize).validate_python("115Gib")),
                num_tasks=1,
                expected_instance_type="r5n.8xlarge",
                expected_num_instances=1,
            ),
            id="Explicitly ask for r5n.8xlarge and set the resources",
        ),
        pytest.param(
            _ScaleUpParams(
                imposed_instance_type="r5n.8xlarge",
                task_resources=None,
                num_tasks=1,
                expected_instance_type="r5n.8xlarge",
                expected_num_instances=1,
            ),
            id="Explicitly ask for r5n.8xlarge and use all the resources",
        ),
    ],
)
async def test_cluster_scaling_up_and_down(  # noqa: PLR0915
    minimal_configuration: None,
    with_disabled_hot_buffers: EnvVarsDict,
    app_settings: ApplicationSettings,
    initialized_app: FastAPI,
    create_tasks_batch: Callable[[_ScaleUpParams], Awaitable[list[distributed.Future]]],
    ec2_client: EC2Client,
    mock_docker_tag_node: mock.Mock,
    fake_node: DockerNode,
    mock_rabbitmq_post_message: mock.Mock,
    mock_docker_find_node_with_name_returns_fake_node: mock.Mock,
    mock_docker_set_node_availability: mock.Mock,
    mock_docker_compute_node_used_resources: mock.Mock,
    mock_dask_get_worker_has_results_in_memory: mock.Mock,
    mock_dask_get_worker_used_resources: mock.Mock,
    mock_dask_is_worker_connected: mock.Mock,
    spy_dask_try_retire_nodes: mock.Mock,
    mocker: MockerFixture,
    dask_spec_local_cluster: distributed.SpecCluster,
    with_drain_nodes_labelled: bool,
    ec2_instance_custom_tags: dict[str, str],
    scale_up_params: _ScaleUpParams,
):
    # we have nothing running now
    all_instances = await ec2_client.describe_instances()
    assert not all_instances["Reservations"]

    # create a task that needs more power
    dask_futures = await create_tasks_batch(scale_up_params)
    assert dask_futures
    # this should trigger a scaling up as we have no nodes
    await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())

    # check the instance was started and we have exactly 1
    await assert_autoscaled_computational_ec2_instances(
        ec2_client,
        expected_num_reservations=1,
        expected_num_instances=scale_up_params.expected_num_instances,
        expected_instance_type=scale_up_params.expected_instance_type,
        expected_instance_state="running",
        expected_additional_tag_keys=list(ec2_instance_custom_tags),
    )

    # as the new node is already running, but is not yet connected, hence not tagged and drained
    mock_docker_find_node_with_name_returns_fake_node.assert_not_called()
    mock_docker_tag_node.assert_not_called()
    mock_docker_set_node_availability.assert_not_called()
    mock_docker_compute_node_used_resources.assert_not_called()
    mock_dask_get_worker_has_results_in_memory.assert_not_called()
    mock_dask_get_worker_used_resources.assert_not_called()
    mock_dask_is_worker_connected.assert_not_called()
    spy_dask_try_retire_nodes.assert_not_called()
    # check rabbit messages were sent
    _assert_rabbit_autoscaling_message_sent(
        mock_rabbitmq_post_message,
        app_settings,
        initialized_app,
        dask_spec_local_cluster.scheduler_address,
        instances_running=0,
        instances_pending=1,
    )
    mock_rabbitmq_post_message.reset_mock()

    # 2. running this again should not scale again, but tag the node and make it available
    await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())
    mock_dask_get_worker_has_results_in_memory.assert_called_once()
    mock_dask_get_worker_has_results_in_memory.reset_mock()
    mock_dask_get_worker_used_resources.assert_called_once()
    mock_dask_get_worker_used_resources.reset_mock()
    mock_dask_is_worker_connected.assert_not_called()
    spy_dask_try_retire_nodes.assert_not_called()
    instances = await assert_autoscaled_computational_ec2_instances(
        ec2_client,
        expected_num_reservations=1,
        expected_num_instances=scale_up_params.expected_num_instances,
        expected_instance_type=scale_up_params.expected_instance_type,
        expected_instance_state="running",
        expected_additional_tag_keys=list(ec2_instance_custom_tags),
    )
    assert len(instances) == 1
    assert "PrivateDnsName" in instances[0]
    internal_dns_name = instances[0]["PrivateDnsName"].removesuffix(".ec2.internal")

    # the node is attached first and then tagged and made active right away since we still have the pending task
    mock_docker_find_node_with_name_returns_fake_node.assert_called_once()
    mock_docker_find_node_with_name_returns_fake_node.reset_mock()
    assert app_settings.AUTOSCALING_EC2_INSTANCES
    expected_docker_node_tags = {
        DOCKER_TASK_EC2_INSTANCE_TYPE_PLACEMENT_CONSTRAINT_KEY: scale_up_params.expected_instance_type
    } | app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_ALLOWED_TYPES[
        scale_up_params.expected_instance_type
    ].custom_node_labels
    assert mock_docker_tag_node.call_count == 3
    assert fake_node.spec
    assert fake_node.spec.labels
    fake_attached_node = deepcopy(fake_node)
    assert fake_attached_node.spec
    fake_attached_node.spec.availability = Availability.active if with_drain_nodes_labelled else Availability.drain
    assert fake_attached_node.spec.labels
    fake_attached_node.spec.labels |= expected_docker_node_tags | {
        _OSPARC_SERVICE_READY_LABEL_KEY: "false",
    }
    # check attach call
    assert mock_docker_tag_node.call_args_list[0] == mock.call(
        get_docker_client(initialized_app),
        fake_node,
        tags=fake_node.spec.labels
        | expected_docker_node_tags
        | {
            _OSPARC_SERVICE_READY_LABEL_KEY: "false",
            _OSPARC_SERVICES_READY_DATETIME_LABEL_KEY: mock.ANY,
        },
        available=with_drain_nodes_labelled,
    )
    # update our fake node
    fake_attached_node.spec.labels[_OSPARC_SERVICES_READY_DATETIME_LABEL_KEY] = mock_docker_tag_node.call_args_list[0][
        1
    ]["tags"][_OSPARC_SERVICES_READY_DATETIME_LABEL_KEY]
    # check the activate time is later than attach time
    assert arrow.get(
        mock_docker_tag_node.call_args_list[1][1]["tags"][_OSPARC_SERVICES_READY_DATETIME_LABEL_KEY]
    ) > arrow.get(mock_docker_tag_node.call_args_list[0][1]["tags"][_OSPARC_SERVICES_READY_DATETIME_LABEL_KEY])

    # check activate call
    assert mock_docker_tag_node.call_args_list[1] == mock.call(
        get_docker_client(initialized_app),
        fake_attached_node,
        tags=fake_node.spec.labels
        | expected_docker_node_tags
        | {
            _OSPARC_SERVICE_READY_LABEL_KEY: "true",
            _OSPARC_SERVICES_READY_DATETIME_LABEL_KEY: mock.ANY,
        },
        available=True,
    )
    # update our fake node
    fake_attached_node.spec.labels[_OSPARC_SERVICES_READY_DATETIME_LABEL_KEY] = mock_docker_tag_node.call_args_list[1][
        1
    ]["tags"][_OSPARC_SERVICES_READY_DATETIME_LABEL_KEY]
    mock_docker_tag_node.reset_mock()
    mock_docker_set_node_availability.assert_not_called()
    assert mock_rabbitmq_post_message.call_count == 3
    mock_rabbitmq_post_message.reset_mock()

    # now we have 1 monitored node that needs to be mocked
    fake_attached_node.spec.labels[_OSPARC_SERVICE_READY_LABEL_KEY] = "true"
    fake_attached_node.status = NodeStatus(state=NodeState.ready, message=None, addr=None)
    fake_attached_node.spec.availability = Availability.active
    assert fake_attached_node.description
    fake_attached_node.description.hostname = internal_dns_name

    auto_scaling_mode = ComputationalAutoscalingProvider()
    mocker.patch.object(
        auto_scaling_mode,
        "get_monitored_nodes",
        autospec=True,
        return_value=[fake_attached_node],
    )

    # 3. calling this multiple times should do nothing
    num_useless_calls = 10
    for _ in range(num_useless_calls):
        await auto_scale_cluster(app=initialized_app, auto_scaling_mode=auto_scaling_mode)
    mock_dask_is_worker_connected.assert_called()
    assert mock_dask_is_worker_connected.call_count == num_useless_calls
    mock_dask_is_worker_connected.reset_mock()
    mock_dask_get_worker_has_results_in_memory.assert_called()
    assert mock_dask_get_worker_has_results_in_memory.call_count == 2 * num_useless_calls
    mock_dask_get_worker_has_results_in_memory.reset_mock()
    mock_dask_get_worker_used_resources.assert_called()
    assert mock_dask_get_worker_used_resources.call_count == 2 * num_useless_calls
    mock_dask_get_worker_used_resources.reset_mock()
    mock_docker_find_node_with_name_returns_fake_node.assert_not_called()
    assert mock_docker_tag_node.call_count == num_useless_calls
    mock_docker_tag_node.reset_mock()
    mock_docker_set_node_availability.assert_not_called()
    spy_dask_try_retire_nodes.assert_not_called()
    # check the number of instances did not change and is still running
    await assert_autoscaled_computational_ec2_instances(
        ec2_client,
        expected_num_reservations=1,
        expected_num_instances=scale_up_params.expected_num_instances,
        expected_instance_type=scale_up_params.expected_instance_type,
        expected_instance_state="running",
        expected_additional_tag_keys=list(ec2_instance_custom_tags),
    )

    # check rabbit messages were sent
    mock_rabbitmq_post_message.assert_called()
    assert mock_rabbitmq_post_message.call_count == num_useless_calls
    mock_rabbitmq_post_message.reset_mock()

    #
    # 4. now scaling down, as we deleted all the tasks
    #
    del dask_futures
    await auto_scale_cluster(app=initialized_app, auto_scaling_mode=auto_scaling_mode)
    mock_dask_is_worker_connected.assert_called_once()
    mock_dask_is_worker_connected.reset_mock()
    mock_dask_get_worker_has_results_in_memory.assert_called()
    assert mock_dask_get_worker_has_results_in_memory.call_count == 2
    mock_dask_get_worker_has_results_in_memory.reset_mock()
    mock_dask_get_worker_used_resources.assert_called()
    assert mock_dask_get_worker_used_resources.call_count == 2
    mock_dask_get_worker_used_resources.reset_mock()
    # the node shall be waiting before draining
    mock_docker_set_node_availability.assert_not_called()
    spy_dask_try_retire_nodes.assert_called_once()
    spy_dask_try_retire_nodes.reset_mock()
    mock_docker_tag_node.assert_called_once_with(
        get_docker_client(initialized_app),
        fake_attached_node,
        tags=fake_attached_node.spec.labels
        | {
            _OSPARC_NODE_EMPTY_DATETIME_LABEL_KEY: mock.ANY,
        },
        available=True,
    )
    mock_docker_tag_node.reset_mock()

    # now update the fake node to have the required label as expected
    assert app_settings.AUTOSCALING_EC2_INSTANCES
    fake_attached_node.spec.labels[_OSPARC_NODE_EMPTY_DATETIME_LABEL_KEY] = (
        arrow.utcnow()
        .shift(seconds=-app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_TIME_BEFORE_DRAINING.total_seconds() - 1)
        .datetime.isoformat()
    )

    # now it will drain
    await auto_scale_cluster(app=initialized_app, auto_scaling_mode=auto_scaling_mode)
    mock_dask_is_worker_connected.assert_called_once()
    mock_dask_is_worker_connected.reset_mock()
    mock_dask_get_worker_has_results_in_memory.assert_called()
    assert mock_dask_get_worker_has_results_in_memory.call_count == 2
    mock_dask_get_worker_has_results_in_memory.reset_mock()
    mock_dask_get_worker_used_resources.assert_called()
    assert mock_dask_get_worker_used_resources.call_count == 2
    mock_dask_get_worker_used_resources.reset_mock()
    # the node shall be set to drain, but not yet terminated
    mock_docker_set_node_availability.assert_not_called()
    spy_dask_try_retire_nodes.assert_called_once()
    spy_dask_try_retire_nodes.reset_mock()
    mock_docker_tag_node.assert_called_once_with(
        get_docker_client(initialized_app),
        fake_attached_node,
        tags=fake_attached_node.spec.labels
        | {
            _OSPARC_NODE_EMPTY_DATETIME_LABEL_KEY: mock.ANY,
            _OSPARC_SERVICE_READY_LABEL_KEY: "false",
            _OSPARC_SERVICES_READY_DATETIME_LABEL_KEY: mock.ANY,
        },
        available=with_drain_nodes_labelled,
    )
    # check the datetime was updated
    assert arrow.get(
        mock_docker_tag_node.call_args_list[0][1]["tags"][_OSPARC_SERVICES_READY_DATETIME_LABEL_KEY]
    ) > arrow.get(fake_attached_node.spec.labels[_OSPARC_SERVICES_READY_DATETIME_LABEL_KEY])
    mock_docker_tag_node.reset_mock()

    await assert_autoscaled_computational_ec2_instances(
        ec2_client,
        expected_num_reservations=1,
        expected_num_instances=scale_up_params.expected_num_instances,
        expected_instance_type=scale_up_params.expected_instance_type,
        expected_instance_state="running",
        expected_additional_tag_keys=list(ec2_instance_custom_tags),
    )

    # we artificially set the node to drain
    fake_attached_node.spec.availability = Availability.drain
    fake_attached_node.spec.labels[_OSPARC_SERVICE_READY_LABEL_KEY] = "false"
    fake_attached_node.spec.labels[_OSPARC_SERVICES_READY_DATETIME_LABEL_KEY] = datetime.datetime.now(
        tz=datetime.UTC
    ).isoformat()

    # the node will be not be terminated before the timeout triggers
    assert app_settings.AUTOSCALING_EC2_INSTANCES
    assert datetime.timedelta(seconds=5) < app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_TIME_BEFORE_TERMINATION
    mocked_docker_remove_node = mocker.patch(
        "simcore_service_autoscaling.modules.cluster_scaling._auto_scaling_core.utils_docker.remove_nodes",
        return_value=None,
        autospec=True,
    )
    await auto_scale_cluster(app=initialized_app, auto_scaling_mode=auto_scaling_mode)
    mocked_docker_remove_node.assert_not_called()
    await assert_autoscaled_computational_ec2_instances(
        ec2_client,
        expected_num_reservations=1,
        expected_num_instances=scale_up_params.expected_num_instances,
        expected_instance_type=scale_up_params.expected_instance_type,
        expected_instance_state="running",
        expected_additional_tag_keys=list(ec2_instance_custom_tags),
    )

    # now changing the last update timepoint will trigger the node removal and shutdown the ec2 instance
    fake_attached_node.spec.labels[_OSPARC_SERVICES_READY_DATETIME_LABEL_KEY] = (
        datetime.datetime.now(tz=datetime.UTC)
        - app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_TIME_BEFORE_TERMINATION
        - datetime.timedelta(seconds=1)
    ).isoformat()
    # first making sure the node is drained, then terminate it after a delay to let it drain
    await auto_scale_cluster(app=initialized_app, auto_scaling_mode=auto_scaling_mode)
    mocked_docker_remove_node.assert_not_called()
    await assert_autoscaled_computational_ec2_instances(
        ec2_client,
        expected_num_reservations=1,
        expected_num_instances=scale_up_params.expected_num_instances,
        expected_instance_type=scale_up_params.expected_instance_type,
        expected_instance_state="running",
        expected_additional_tag_keys=list(ec2_instance_custom_tags),
    )
    mock_docker_tag_node.assert_called_once_with(
        get_docker_client(initialized_app),
        fake_attached_node,
        tags=fake_attached_node.spec.labels
        | {
            _OSPARC_NODE_TERMINATION_PROCESS_LABEL_KEY: mock.ANY,
        },
        available=False,
    )
    mock_docker_tag_node.reset_mock()
    # set the fake node to drain
    fake_attached_node.spec.availability = Availability.drain
    fake_attached_node.spec.labels[_OSPARC_NODE_TERMINATION_PROCESS_LABEL_KEY] = (
        arrow.utcnow()
        .shift(
            seconds=-app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_TIME_BEFORE_FINAL_TERMINATION.total_seconds()
            - 1
        )
        .datetime.isoformat()
    )
    spy_dask_try_retire_nodes.assert_not_called()
    await auto_scale_cluster(app=initialized_app, auto_scaling_mode=auto_scaling_mode)
    mocked_docker_remove_node.assert_called_once_with(mock.ANY, nodes=[fake_attached_node], force=True)
    await assert_autoscaled_computational_ec2_instances(
        ec2_client,
        expected_num_reservations=1,
        expected_num_instances=scale_up_params.expected_num_instances,
        expected_instance_type=scale_up_params.expected_instance_type,
        expected_instance_state="terminated",
        expected_additional_tag_keys=list(ec2_instance_custom_tags),
    )
    spy_dask_try_retire_nodes.assert_not_called()
    # this call should never be used in computational mode
    mock_docker_compute_node_used_resources.assert_not_called()


@pytest.mark.parametrize(
    # NOTE: only the main test test_cluster_scaling_up_and_down is run with all options
    "with_docker_join_drained",
    ["with_AUTOSCALING_DOCKER_JOIN_DRAINED"],
    indirect=True,
)
@pytest.mark.parametrize(
    # NOTE: only the main test test_cluster_scaling_up_and_down is run with all options
    "with_drain_nodes_labelled",
    ["without_AUTOSCALING_DRAIN_NODES_WITH_LABELS"],
    indirect=True,
)
async def test_cluster_does_not_scale_up_if_defined_instance_is_not_allowed(
    minimal_configuration: None,
    with_disabled_hot_buffers: EnvVarsDict,
    app_settings: ApplicationSettings,
    initialized_app: FastAPI,
    create_dask_task: Callable[[_DaskResourceRequirements], distributed.Future],
    create_dask_task_resources: Callable[[InstanceTypeType | None, Resources], _DaskResourceRequirements],
    ec2_client: EC2Client,
    faker: Faker,
    caplog: pytest.LogCaptureFixture,
):
    # we have nothing running now
    all_instances = await ec2_client.describe_instances()
    assert not all_instances["Reservations"]

    # create a task that needs more power
    dask_task_resources = create_dask_task_resources(
        cast(InstanceTypeType, faker.pystr()),
        Resources(cpus=1, ram=TypeAdapter(ByteSize).validate_python("128GiB")),
    )
    dask_future = create_dask_task(dask_task_resources)
    assert dask_future

    # this should trigger a scaling up as we have no nodes
    await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())

    # nothing runs
    assert not all_instances["Reservations"]
    # check there is an error in the logs
    error_messages = [x.message for x in caplog.get_records("call") if x.levelno == logging.ERROR]
    assert len(error_messages) == 1
    assert "Unexpected error:" in error_messages[0]


@pytest.mark.parametrize(
    # NOTE: only the main test test_cluster_scaling_up_and_down is run with all options
    "with_docker_join_drained",
    ["with_AUTOSCALING_DOCKER_JOIN_DRAINED"],
    indirect=True,
)
@pytest.mark.parametrize(
    # NOTE: only the main test test_cluster_scaling_up_and_down is run with all options
    "with_drain_nodes_labelled",
    ["without_AUTOSCALING_DRAIN_NODES_WITH_LABELS"],
    indirect=True,
)
async def test_cluster_does_not_scale_up_if_defined_instance_is_not_fitting_resources(
    minimal_configuration: None,
    with_disabled_hot_buffers: EnvVarsDict,
    app_settings: ApplicationSettings,
    initialized_app: FastAPI,
    create_dask_task: Callable[[_DaskResourceRequirements], distributed.Future],
    create_dask_task_resources: Callable[[InstanceTypeType | None, Resources], _DaskResourceRequirements],
    ec2_client: EC2Client,
    caplog: pytest.LogCaptureFixture,
):
    # we have nothing running now
    all_instances = await ec2_client.describe_instances()
    assert not all_instances["Reservations"]

    # create a task that needs more power
    dask_task_resources = create_dask_task_resources(
        "t2.xlarge",
        Resources(cpus=1, ram=TypeAdapter(ByteSize).validate_python("128GiB")),
    )
    dask_future = create_dask_task(dask_task_resources)
    assert dask_future

    # this should trigger a scaling up as we have no nodes
    await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())

    # nothing runs
    assert not all_instances["Reservations"]
    # check there is an error in the logs
    error_messages = [x.message for x in caplog.get_records("call") if x.levelno == logging.ERROR]
    assert len(error_messages) == 1
    assert "Unexpected error:" in error_messages[0]


@pytest.mark.parametrize(
    # NOTE: only the main test test_cluster_scaling_up_and_down is run with all options
    "with_docker_join_drained",
    ["with_AUTOSCALING_DOCKER_JOIN_DRAINED"],
    indirect=True,
)
@pytest.mark.parametrize(
    # NOTE: only the main test test_cluster_scaling_up_and_down is run with all options
    "with_drain_nodes_labelled",
    ["without_AUTOSCALING_DRAIN_NODES_WITH_LABELS"],
    indirect=True,
)
@pytest.mark.parametrize(
    "scale_up_params",
    [
        pytest.param(
            _ScaleUpParams(
                imposed_instance_type=None,
                task_resources=Resources(cpus=5, ram=TypeAdapter(ByteSize).validate_python("36Gib")),
                num_tasks=10,
                expected_instance_type="r5n.4xlarge",  # 32 cpus, 128Gib
                expected_num_instances=4,
            ),
            id="isolve",
        )
    ],
)
async def test_cluster_scaling_up_starts_multiple_instances(
    patch_ec2_client_launch_instances_min_number_of_instances: mock.Mock,
    minimal_configuration: None,
    with_disabled_hot_buffers: EnvVarsDict,
    app_settings: ApplicationSettings,
    initialized_app: FastAPI,
    create_tasks_batch: Callable[[_ScaleUpParams], Awaitable[list[distributed.Future]]],
    ec2_client: EC2Client,
    mock_docker_tag_node: mock.Mock,
    scale_up_params: _ScaleUpParams,
    mock_rabbitmq_post_message: mock.Mock,
    mock_docker_find_node_with_name_returns_fake_node: mock.Mock,
    mock_docker_set_node_availability: mock.Mock,
    dask_spec_local_cluster: distributed.SpecCluster,
    ec2_instance_custom_tags: dict[str, str],
):
    # we have nothing running now
    all_instances = await ec2_client.describe_instances()
    assert not all_instances["Reservations"]

    # create several tasks that needs more power
    dask_futures = await create_tasks_batch(scale_up_params)
    assert dask_futures

    # run the code
    await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())

    # check the instances were started
    await assert_autoscaled_computational_ec2_instances(
        ec2_client,
        expected_num_reservations=1,
        expected_num_instances=scale_up_params.expected_num_instances,
        expected_instance_type=scale_up_params.expected_instance_type,
        expected_instance_state="running",
        expected_additional_tag_keys=list(ec2_instance_custom_tags),
    )

    # as the new node is already running, but is not yet connected, hence not tagged and drained
    mock_docker_find_node_with_name_returns_fake_node.assert_not_called()
    mock_docker_tag_node.assert_not_called()
    mock_docker_set_node_availability.assert_not_called()
    # check rabbit messages were sent
    _assert_rabbit_autoscaling_message_sent(
        mock_rabbitmq_post_message,
        app_settings,
        initialized_app,
        dask_spec_local_cluster.scheduler_address,
        instances_pending=scale_up_params.expected_num_instances,
    )
    mock_rabbitmq_post_message.reset_mock()


@pytest.mark.parametrize(
    # NOTE: only the main test test_cluster_scaling_up_and_down is run with all options
    "with_docker_join_drained",
    ["with_AUTOSCALING_DOCKER_JOIN_DRAINED"],
    indirect=True,
)
@pytest.mark.parametrize(
    # NOTE: only the main test test_cluster_scaling_up_and_down is run with all options
    "with_drain_nodes_labelled",
    ["without_AUTOSCALING_DRAIN_NODES_WITH_LABELS"],
    indirect=True,
)
@pytest.mark.parametrize(
    "scale_up_params",
    [
        pytest.param(
            _ScaleUpParams(
                imposed_instance_type="r5n.8xlarge",
                task_resources=None,
                num_tasks=1,
                expected_instance_type="r5n.8xlarge",
                expected_num_instances=1,
            ),
            id="Impose r5n.8xlarge without resources",
        ),
    ],
)
async def test_cluster_scaling_up_more_than_allowed_max_starts_max_instances_and_not_more(
    patch_ec2_client_launch_instances_min_number_of_instances: mock.Mock,
    minimal_configuration: None,
    with_disabled_hot_buffers: EnvVarsDict,
    app_settings: ApplicationSettings,
    initialized_app: FastAPI,
    create_tasks_batch: Callable[[_ScaleUpParams], Awaitable[list[distributed.Future]]],
    ec2_client: EC2Client,
    dask_spec_local_cluster: distributed.SpecCluster,
    mock_docker_tag_node: mock.Mock,
    mock_rabbitmq_post_message: mock.Mock,
    mock_docker_find_node_with_name_returns_fake_node: mock.Mock,
    mock_docker_set_node_availability: mock.Mock,
    mock_docker_compute_node_used_resources: mock.Mock,
    mock_dask_get_worker_has_results_in_memory: mock.Mock,
    mock_dask_get_worker_used_resources: mock.Mock,
    ec2_instance_custom_tags: dict[str, str],
    scale_up_params: _ScaleUpParams,
):
    # we have nothing running now
    all_instances = await ec2_client.describe_instances()
    assert not all_instances["Reservations"]
    assert app_settings.AUTOSCALING_EC2_INSTANCES
    assert app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_INSTANCES > 0
    # override the number of tasks
    scale_up_params.num_tasks = 3 * app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_INSTANCES
    scale_up_params.expected_num_instances = app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_INSTANCES

    # create the tasks
    task_futures = await create_tasks_batch(scale_up_params)
    assert all(task_futures)

    # this should trigger a scaling up as we have no nodes
    await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())
    await assert_autoscaled_computational_ec2_instances(
        ec2_client,
        expected_num_reservations=1,
        expected_num_instances=scale_up_params.expected_num_instances,
        expected_instance_type=scale_up_params.expected_instance_type,
        expected_instance_state="running",
        expected_additional_tag_keys=list(ec2_instance_custom_tags),
    )
    # as the new node is already running, but is not yet connected, hence not tagged and drained
    mock_docker_find_node_with_name_returns_fake_node.assert_not_called()
    mock_docker_tag_node.assert_not_called()
    mock_docker_set_node_availability.assert_not_called()
    mock_docker_compute_node_used_resources.assert_not_called()
    mock_dask_get_worker_has_results_in_memory.assert_not_called()
    mock_dask_get_worker_used_resources.assert_not_called()
    # check rabbit messages were sent
    _assert_rabbit_autoscaling_message_sent(
        mock_rabbitmq_post_message,
        app_settings,
        initialized_app,
        dask_spec_local_cluster.scheduler_address,
        instances_running=0,
        instances_pending=scale_up_params.expected_num_instances,
    )
    mock_rabbitmq_post_message.reset_mock()

    # 2. calling this multiple times should do nothing
    num_useless_calls = 10
    for _ in range(num_useless_calls):
        await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())
    await assert_autoscaled_computational_ec2_instances(
        ec2_client,
        expected_num_reservations=1,
        expected_num_instances=scale_up_params.expected_num_instances,
        expected_instance_type=scale_up_params.expected_instance_type,
        expected_instance_state="running",
        expected_additional_tag_keys=list(ec2_instance_custom_tags),
    )


@pytest.mark.parametrize(
    # NOTE: only the main test test_cluster_scaling_up_and_down is run with all options
    "with_docker_join_drained",
    ["with_AUTOSCALING_DOCKER_JOIN_DRAINED"],
    indirect=True,
)
@pytest.mark.parametrize(
    # NOTE: only the main test test_cluster_scaling_up_and_down is run with all options
    "with_drain_nodes_labelled",
    ["without_AUTOSCALING_DRAIN_NODES_WITH_LABELS"],
    indirect=True,
)
async def test_cluster_scaling_up_more_than_allowed_with_multiple_types_max_starts_max_instances_and_not_more(
    patch_ec2_client_launch_instances_min_number_of_instances: mock.Mock,
    minimal_configuration: None,
    with_disabled_hot_buffers: EnvVarsDict,
    app_settings: ApplicationSettings,
    initialized_app: FastAPI,
    create_dask_task: Callable[[_DaskResourceRequirements], distributed.Future],
    ec2_client: EC2Client,
    dask_spec_local_cluster: distributed.SpecCluster,
    create_dask_task_resources: Callable[[InstanceTypeType | None, Resources], _DaskResourceRequirements],
    mock_docker_tag_node: mock.Mock,
    mock_rabbitmq_post_message: mock.Mock,
    mock_docker_find_node_with_name_returns_fake_node: mock.Mock,
    mock_docker_set_node_availability: mock.Mock,
    mock_docker_compute_node_used_resources: mock.Mock,
    mock_dask_get_worker_has_results_in_memory: mock.Mock,
    mock_dask_get_worker_used_resources: mock.Mock,
    aws_allowed_ec2_instance_type_names: list[InstanceTypeType],
):
    # we have nothing running now
    all_instances = await ec2_client.describe_instances()
    assert not all_instances["Reservations"]
    assert app_settings.AUTOSCALING_EC2_INSTANCES
    assert app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_INSTANCES > 0
    num_tasks = 3 * app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_INSTANCES

    # create the tasks
    task_futures = await asyncio.gather(
        *(
            _create_task_with_resources(
                ec2_client,
                ec2_instance_type,
                None,
                create_dask_task_resources,
                create_dask_task,
            )
            for ec2_instance_type in aws_allowed_ec2_instance_type_names
            for _ in range(num_tasks)
        )
    )
    assert all(task_futures)

    # this should trigger a scaling up as we have no nodes
    await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())

    # one of each type is created with some that will have 2 instances
    all_instances = await ec2_client.describe_instances()
    assert len(all_instances["Reservations"]) == len(aws_allowed_ec2_instance_type_names)
    instances_found = defaultdict(int)
    for reservation in all_instances["Reservations"]:
        assert "Instances" in reservation
        for instance in reservation["Instances"]:
            assert "InstanceType" in instance
            instance_type = instance["InstanceType"]
            instances_found[instance_type] += 1

    assert sorted(instances_found.keys()) == sorted(aws_allowed_ec2_instance_type_names)
    assert sum(instances_found.values()) == app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_INSTANCES

    # as the new node is already running, but is not yet connected, hence not tagged and drained
    mock_docker_find_node_with_name_returns_fake_node.assert_not_called()
    mock_docker_tag_node.assert_not_called()
    mock_docker_set_node_availability.assert_not_called()
    mock_docker_compute_node_used_resources.assert_not_called()
    mock_dask_get_worker_has_results_in_memory.assert_not_called()
    mock_dask_get_worker_used_resources.assert_not_called()
    # check rabbit messages were sent
    _assert_rabbit_autoscaling_message_sent(
        mock_rabbitmq_post_message,
        app_settings,
        initialized_app,
        dask_spec_local_cluster.scheduler_address,
        instances_running=0,
        instances_pending=app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_INSTANCES,
    )
    mock_rabbitmq_post_message.reset_mock()

    # 2. calling this multiple times should do nothing
    num_useless_calls = 10
    for _ in range(num_useless_calls):
        await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())
    all_instances = await ec2_client.describe_instances()
    assert len(all_instances["Reservations"]) == len(aws_allowed_ec2_instance_type_names)


@pytest.mark.parametrize(
    # NOTE: only the main test test_cluster_scaling_up_and_down is run with all options
    "with_docker_join_drained",
    ["with_AUTOSCALING_DOCKER_JOIN_DRAINED"],
    indirect=True,
)
@pytest.mark.parametrize(
    # NOTE: only the main test test_cluster_scaling_up_and_down is run with all options
    "with_drain_nodes_labelled",
    ["without_AUTOSCALING_DRAIN_NODES_WITH_LABELS"],
    indirect=True,
)
@pytest.mark.parametrize(
    "scale_up_params",
    [
        pytest.param(
            _ScaleUpParams(
                imposed_instance_type=None,
                task_resources=Resources(cpus=1, ram=TypeAdapter(ByteSize).validate_python("115Gib")),
                num_tasks=1,
                expected_instance_type="r5n.4xlarge",
                expected_num_instances=1,
            ),
            id="No explicit instance defined",
        ),
    ],
)
async def test_long_pending_ec2_is_detected_as_broken_terminated_and_restarted(
    with_short_ec2_instances_max_start_time: EnvVarsDict,
    minimal_configuration: None,
    with_disabled_hot_buffers: EnvVarsDict,
    app_settings: ApplicationSettings,
    initialized_app: FastAPI,
    create_tasks_batch: Callable[[_ScaleUpParams], Awaitable[list[distributed.Future]]],
    ec2_client: EC2Client,
    dask_spec_local_cluster: distributed.SpecCluster,
    mock_find_node_with_name_returns_none: mock.Mock,
    mock_docker_tag_node: mock.Mock,
    mock_rabbitmq_post_message: mock.Mock,
    short_ec2_instance_max_start_time: datetime.timedelta,
    ec2_instance_custom_tags: dict[str, str],
    scale_up_params: _ScaleUpParams,
):
    assert app_settings.AUTOSCALING_EC2_INSTANCES
    assert short_ec2_instance_max_start_time == app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_START_TIME
    # we have nothing running now
    all_instances = await ec2_client.describe_instances()
    assert not all_instances["Reservations"]
    # create a task that needs more power
    dask_futures = await create_tasks_batch(scale_up_params)
    assert dask_futures

    # this should trigger a scaling up as we have no nodes
    await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())

    # check the instance was started and we have exactly 1
    instances = await assert_autoscaled_computational_ec2_instances(
        ec2_client,
        expected_num_reservations=1,
        expected_num_instances=scale_up_params.expected_num_instances,
        expected_instance_type=scale_up_params.expected_instance_type,
        expected_instance_state="running",
        expected_additional_tag_keys=list(ec2_instance_custom_tags),
    )

    # as the new node is already running, but is not yet connected, hence not tagged and drained
    mock_find_node_with_name_returns_none.assert_not_called()
    mock_docker_tag_node.assert_not_called()
    # check rabbit messages were sent
    _assert_rabbit_autoscaling_message_sent(
        mock_rabbitmq_post_message,
        app_settings,
        initialized_app,
        dask_spec_local_cluster.scheduler_address,
        instances_running=0,
        instances_pending=1,
    )
    mock_rabbitmq_post_message.reset_mock()

    assert instances
    assert "LaunchTime" in instances[0]
    original_instance_launch_time: datetime.datetime = deepcopy(instances[0]["LaunchTime"])
    await asyncio.sleep(1)  # NOTE: we wait here since AWS does not keep microseconds
    now = arrow.utcnow().datetime

    assert now > original_instance_launch_time
    assert now < (original_instance_launch_time + app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_START_TIME)

    # 2. running again several times the autoscaler, the node does not join
    for i in range(7):
        await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())
        # there should be no scaling up, since there is already a pending instance
        instances = await assert_autoscaled_computational_ec2_instances(
            ec2_client,
            expected_num_reservations=1,
            expected_num_instances=scale_up_params.expected_num_instances,
            expected_instance_type=scale_up_params.expected_instance_type,
            expected_instance_state="running",
            expected_additional_tag_keys=list(ec2_instance_custom_tags),
        )
        assert mock_find_node_with_name_returns_none.call_count == i + 1
        mock_docker_tag_node.assert_not_called()
        _assert_rabbit_autoscaling_message_sent(
            mock_rabbitmq_post_message,
            app_settings,
            initialized_app,
            dask_spec_local_cluster.scheduler_address,
            instances_running=0,
            instances_pending=scale_up_params.expected_num_instances,
        )
        mock_rabbitmq_post_message.reset_mock()
        assert instances
        assert "LaunchTime" in instances[0]
        assert instances[0]["LaunchTime"] == original_instance_launch_time

    # 3. wait for the instance max start time and try again, shall terminate the instance
    now = arrow.utcnow().datetime
    sleep_time = (
        original_instance_launch_time + app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_START_TIME - now
    ).total_seconds() + 1
    print(f"--> waiting now for {sleep_time}s for the pending EC2 to be deemed as unworthy")
    await asyncio.sleep(sleep_time)
    now = arrow.utcnow().datetime
    assert now > (original_instance_launch_time + app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_START_TIME)
    # scaling now will terminate the broken ec2 that did not connect, and directly create a replacement
    await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())
    # we have therefore 2 reservations, first instance is terminated and a second one started
    all_instances = await ec2_client.describe_instances()
    assert len(all_instances["Reservations"]) == 2
    assert "Instances" in all_instances["Reservations"][0]
    assert len(all_instances["Reservations"][0]["Instances"]) == scale_up_params.expected_num_instances
    assert "State" in all_instances["Reservations"][0]["Instances"][0]
    assert "Name" in all_instances["Reservations"][0]["Instances"][0]["State"]
    assert all_instances["Reservations"][0]["Instances"][0]["State"]["Name"] == "terminated"

    assert "Instances" in all_instances["Reservations"][1]
    assert len(all_instances["Reservations"][1]["Instances"]) == scale_up_params.expected_num_instances
    assert "State" in all_instances["Reservations"][1]["Instances"][0]
    assert "Name" in all_instances["Reservations"][1]["Instances"][0]["State"]
    assert all_instances["Reservations"][1]["Instances"][0]["State"]["Name"] == "running"


@pytest.mark.parametrize(
    # NOTE: only the main test test_cluster_scaling_up_and_down is run with all options
    "with_docker_join_drained",
    ["with_AUTOSCALING_DOCKER_JOIN_DRAINED"],
    indirect=True,
)
@pytest.mark.parametrize(
    # NOTE: only the main test test_cluster_scaling_up_and_down is run with all options
    "with_drain_nodes_labelled",
    ["without_AUTOSCALING_DRAIN_NODES_WITH_LABELS"],
    indirect=True,
)
@pytest.mark.parametrize(
    "scale_up_params1, scale_up_params2",
    [
        pytest.param(
            _ScaleUpParams(
                imposed_instance_type="g4dn.2xlarge",  # 1 GPU, 8 CPUs, 32GiB
                task_resources=Resources(cpus=7.9, ram=TypeAdapter(ByteSize).validate_python("15Gib")),
                num_tasks=12,
                expected_instance_type="g4dn.2xlarge",  # 1 GPU, 8 CPUs, 32GiB
                expected_num_instances=10,
            ),
            _ScaleUpParams(
                imposed_instance_type="g4dn.8xlarge",  # 32CPUs, 128GiB
                task_resources=Resources(cpus=31.9, ram=TypeAdapter(ByteSize).validate_python("20480MB")),
                num_tasks=7,
                expected_instance_type="g4dn.8xlarge",  # 32CPUs, 128GiB
                expected_num_instances=7,
            ),
            id="A batch of services requiring g4dn.2xlarge and a batch requiring g4dn.8xlarge",
        ),
    ],
)
async def test_cluster_adapts_machines_on_the_fly(  # noqa: PLR0915
    patch_ec2_client_launch_instances_min_number_of_instances: mock.Mock,
    minimal_configuration: None,
    with_disabled_hot_buffers: EnvVarsDict,
    with_10_max_instances: EnvVarsDict,
    ec2_client: EC2Client,
    initialized_app: FastAPI,
    app_settings: ApplicationSettings,
    create_tasks_batch: Callable[[_ScaleUpParams], Awaitable[list[distributed.Future]]],
    ec2_instance_custom_tags: dict[str, str],
    scale_up_params1: _ScaleUpParams,
    scale_up_params2: _ScaleUpParams,
    mocked_associate_ec2_instances_with_nodes: mock.Mock,
    mock_docker_set_node_availability: mock.Mock,
    mock_dask_is_worker_connected: mock.Mock,
    create_fake_node: Callable[..., DockerNode],
    mock_docker_tag_node: mock.Mock,
    spied_cluster_analysis: MockType,
    mocker: MockerFixture,
):
    # pre-requisites
    assert app_settings.AUTOSCALING_EC2_INSTANCES
    assert app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_INSTANCES > 0
    assert scale_up_params1.num_tasks >= app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_INSTANCES, (
        "this test requires to run a first batch of more services than the maximum number of instances allowed"
    )
    # we have nothing running now
    all_instances = await ec2_client.describe_instances()
    assert not all_instances["Reservations"]

    #
    # 1. create the first batch of services requiring the initial machines
    first_batch_tasks = await create_tasks_batch(scale_up_params1)
    assert first_batch_tasks

    # it will only scale once and do nothing else
    await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())
    await assert_autoscaled_computational_ec2_instances(
        ec2_client,
        expected_num_reservations=1,
        expected_num_instances=scale_up_params1.expected_num_instances,
        expected_instance_type=scale_up_params1.expected_instance_type,
        expected_instance_state="running",
        expected_additional_tag_keys=list(ec2_instance_custom_tags),
    )

    assert_cluster_state(
        spied_cluster_analysis,
        expected_calls=1,
        expected_num_machines=0,
    )
    mocked_associate_ec2_instances_with_nodes.assert_called_once_with([], [])
    mocked_associate_ec2_instances_with_nodes.reset_mock()
    mocked_associate_ec2_instances_with_nodes.side_effect = create_fake_association(create_fake_node, None, None)
    mock_docker_tag_node.assert_not_called()
    mock_dask_is_worker_connected.assert_not_called()

    #
    # 2. now the machines are associated
    await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())
    analyzed_cluster = assert_cluster_state(
        spied_cluster_analysis,
        expected_calls=1,
        expected_num_machines=app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_INSTANCES,
    )
    mocked_associate_ec2_instances_with_nodes.assert_called_once()
    mock_docker_tag_node.assert_called()
    assert mock_docker_tag_node.call_count == app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_INSTANCES
    assert analyzed_cluster.active_nodes

    #
    # 3. now we start the second batch of services requiring a different type of machines
    second_batch_tasks = await create_tasks_batch(scale_up_params2)
    assert second_batch_tasks

    # scaling will do nothing since we have hit the maximum number of machines
    for _ in range(3):
        await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())
        await assert_autoscaled_computational_ec2_instances(
            ec2_client,
            expected_num_reservations=1,
            expected_num_instances=scale_up_params1.expected_num_instances,
            expected_instance_type=scale_up_params1.expected_instance_type,
            expected_instance_state="running",
            expected_additional_tag_keys=list(ec2_instance_custom_tags),
        )
    analyzed_cluster = assert_cluster_state(
        spied_cluster_analysis,
        expected_calls=3,
        expected_num_machines=app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_INSTANCES,
    )
    assert analyzed_cluster.active_nodes
    assert not analyzed_cluster.drained_nodes

    #
    # 4.now we simulate that some of the services in the 1st batch have completed and that we are 1 below the max
    # a machine should switch off and another type should be started (just pop the future out of scope)
    for _ in range(scale_up_params1.num_tasks - app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_INSTANCES + 1):
        first_batch_tasks.pop()

    # first call to auto_scale_cluster will mark 1 node as empty
    with mock.patch(
        "simcore_service_autoscaling.modules.cluster_scaling._auto_scaling_core.utils_docker.set_node_found_empty",
        autospec=True,
    ) as mock_docker_set_node_found_empty:
        await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())
    analyzed_cluster = assert_cluster_state(
        spied_cluster_analysis,
        expected_calls=1,
        expected_num_machines=app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_INSTANCES,
    )
    assert analyzed_cluster.active_nodes
    assert not analyzed_cluster.drained_nodes
    # the last machine is found empty
    mock_docker_set_node_found_empty.assert_called_with(
        mock.ANY,
        analyzed_cluster.active_nodes[-1].node,
        empty=True,
    )

    # now we mock the get_node_found_empty so the next call will actually drain the machine
    with mock.patch(
        "simcore_service_autoscaling.modules.cluster_scaling._auto_scaling_core.utils_docker.get_node_empty_since",
        autospec=True,
        return_value=arrow.utcnow().datetime
        - 1.5 * app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_TIME_BEFORE_DRAINING,
    ) as mocked_get_node_empty_since:
        await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())
    mocked_get_node_empty_since.assert_called_once()
    analyzed_cluster = assert_cluster_state(
        spied_cluster_analysis,
        expected_calls=1,
        expected_num_machines=app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_INSTANCES,
    )
    assert analyzed_cluster.active_nodes
    assert not analyzed_cluster.drained_nodes
    # now scaling again should find the drained machine
    drained_machine_instance_id = analyzed_cluster.active_nodes[-1].ec2_instance.id
    mocked_associate_ec2_instances_with_nodes.side_effect = create_fake_association(
        create_fake_node, drained_machine_instance_id, None
    )
    await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())
    analyzed_cluster = assert_cluster_state(
        spied_cluster_analysis,
        expected_calls=1,
        expected_num_machines=app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_INSTANCES,
    )
    assert analyzed_cluster.active_nodes
    assert analyzed_cluster.drained_nodes

    # this will initiate termination now
    with mock.patch(
        "simcore_service_autoscaling.modules.cluster_scaling._auto_scaling_core.utils_docker.get_node_last_readiness_update",
        autospec=True,
        return_value=arrow.utcnow().datetime
        - 1.5 * app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_TIME_BEFORE_TERMINATION,
    ):
        mock_docker_tag_node.reset_mock()
        await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())
    analyzed_cluster = assert_cluster_state(
        spied_cluster_analysis,
        expected_calls=1,
        expected_num_machines=app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_INSTANCES,
    )
    mock_docker_tag_node.assert_called_with(
        mock.ANY,
        analyzed_cluster.drained_nodes[-1].node,
        tags=mock.ANY,
        available=False,
    )

    # scaling again should find the terminating machine
    mocked_associate_ec2_instances_with_nodes.side_effect = create_fake_association(
        create_fake_node, drained_machine_instance_id, drained_machine_instance_id
    )
    await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())
    analyzed_cluster = assert_cluster_state(
        spied_cluster_analysis,
        expected_calls=1,
        expected_num_machines=app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_INSTANCES,
    )
    assert analyzed_cluster.active_nodes
    assert not analyzed_cluster.drained_nodes
    assert analyzed_cluster.terminating_nodes

    # now this will terminate it and straight away start a new machine type
    with mock.patch(
        "simcore_service_autoscaling.modules.cluster_scaling._auto_scaling_core.utils_docker.get_node_termination_started_since",
        autospec=True,
        return_value=arrow.utcnow().datetime
        - 1.5 * app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_TIME_BEFORE_TERMINATION,
    ):
        mocked_docker_remove_node = mocker.patch(
            "simcore_service_autoscaling.modules.cluster_scaling._auto_scaling_core.utils_docker.remove_nodes",
            return_value=None,
            autospec=True,
        )
        await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())
        mocked_docker_remove_node.assert_called_once()

    # now let's check what we have
    all_instances = await ec2_client.describe_instances()
    assert len(all_instances["Reservations"]) == 2, "there should be 2 Reservations"
    reservation1 = all_instances["Reservations"][0]
    assert "Instances" in reservation1
    assert len(reservation1["Instances"]) == (app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_INSTANCES), (
        f"expected {app_settings.AUTOSCALING_EC2_INSTANCES.EC2_INSTANCES_MAX_INSTANCES} EC2 instances, "
        f"found {len(reservation1['Instances'])}"
    )
    for instance in reservation1["Instances"]:
        assert "InstanceType" in instance
        assert instance["InstanceType"] == scale_up_params1.expected_instance_type
        assert "InstanceId" in instance
        assert "State" in instance
        assert "Name" in instance["State"]
        if instance["InstanceId"] == drained_machine_instance_id:
            assert instance["State"]["Name"] == "terminated"
        else:
            assert instance["State"]["Name"] == "running"

    reservation2 = all_instances["Reservations"][1]
    assert "Instances" in reservation2
    assert len(reservation2["Instances"]) == 1, f"expected 1 EC2 instances, found {len(reservation2['Instances'])}"
    for instance in reservation2["Instances"]:
        assert "InstanceType" in instance
        assert instance["InstanceType"] == scale_up_params2.expected_instance_type


@pytest.mark.parametrize(
    "with_docker_join_drained",
    ["with_AUTOSCALING_DOCKER_JOIN_DRAINED"],
    indirect=True,
)
@pytest.mark.parametrize(
    "with_drain_nodes_labelled",
    ["without_AUTOSCALING_DRAIN_NODES_WITH_LABELS"],
    indirect=True,
)
@pytest.mark.parametrize(
    "ec2_launch_error,expected_message,expected_level,unexpected_message",
    [
        pytest.param(
            EC2InsufficientCapacityError(availability_zones="us-east-1a", instance_type="r5n.4xlarge"),
            "Required machine is currently not available. Your task will automatically start "
            "when a machine becomes available.",
            logging.INFO,
            "Unexpected issues detected",
            id="AWS has no capacity",
        ),
        pytest.param(
            EC2SubnetsNotEnoughIPsError(
                subnet_ids=["subnet-not-enough-free-ips"],
                instance_type="r5n.4xlarge",
                available_ips=0,
            ),
            "Unexpected issues detected, probably due to high load, please contact support",
            logging.ERROR,
            "Required machine is currently not available",
            id="subnets have no free IPs",
        ),
    ],
)
@pytest.mark.parametrize(
    "scale_up_params",
    [
        pytest.param(
            _ScaleUpParams(
                imposed_instance_type=None,
                task_resources=Resources(cpus=1, ram=TypeAdapter(ByteSize).validate_python("115Gib")),
                num_tasks=1,
                expected_instance_type="r5n.4xlarge",
                expected_num_instances=1,
            ),
            id="No explicit instance defined",
        )
    ],
)
async def test_cluster_scaling_up_reports_launch_errors(
    minimal_configuration: None,
    with_disabled_hot_buffers: EnvVarsDict,
    app_settings: ApplicationSettings,
    initialized_app: FastAPI,
    create_tasks_batch: Callable[[_ScaleUpParams], Awaitable[list[distributed.Future]]],
    ec2_client: EC2Client,
    ec2_launch_error: Exception,
    expected_message: str,
    expected_level: int,
    unexpected_message: str,
    scale_up_params: _ScaleUpParams,
    mock_rabbitmq_post_message: mock.Mock,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    dask_spec_local_cluster: distributed.SpecCluster,
):
    """Distinguish insufficient EC2 capacity from subnet IP exhaustion."""
    mocker.patch.object(
        get_ec2_client(initialized_app),
        "launch_instances",
        autospec=True,
        side_effect=ec2_launch_error,
    )

    dask_futures = await create_tasks_batch(scale_up_params)
    assert dask_futures

    await auto_scale_cluster(app=initialized_app, auto_scaling_mode=ComputationalAutoscalingProvider())

    assert not (await ec2_client.describe_instances())["Reservations"]
    assert all(not future.done() for future in dask_futures)
    _assert_rabbit_autoscaling_message_sent(
        mock_rabbitmq_post_message,
        app_settings,
        initialized_app,
        dask_spec_local_cluster.scheduler_address,
    )

    log_messages = _get_rabbit_log_messages(mock_rabbitmq_post_message)
    matching_messages = [msg for msg in log_messages if f"[cluster] {expected_message}" in msg.messages]
    assert matching_messages, f"expected {expected_message!r} in {log_messages}"
    assert all(msg.log_level == expected_level for msg in matching_messages)
    assert not any(unexpected_message in message for msg in log_messages for message in msg.messages)
    assert any(record.levelno >= logging.ERROR and str(ec2_launch_error) in record.message for record in caplog.records)
    assert not any("new machines launched" in message for msg in log_messages for message in msg.messages), (
        f"nothing was launched but {log_messages} announces it"
    )


@pytest.mark.parametrize(
    "error,expected_message,expected_level",
    [
        pytest.param(
            EC2InsufficientCapacityError(availability_zones="us-east-1a", instance_type="r5n.4xlarge"),
            "Your task will automatically start when a machine becomes available.",
            logging.INFO,
            id="insufficient-capacity",
        ),
        pytest.param(
            EC2SubnetsNotEnoughIPsError(
                subnet_ids=["subnet-not-enough-free-ips"],
                instance_type="r5n.4xlarge",
                available_ips=0,
            ),
            "Unexpected issues detected",
            logging.ERROR,
            id="subnet-ip-exhaustion",
        ),
    ],
)
async def test_launch_errors_are_reported_separately(
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    expected_message: str,
    expected_level: int,
):
    app = FastAPI()
    app.state.settings = mocker.MagicMock()
    ec2_client = mocker.create_autospec(SimcoreEC2API, instance=True)
    app.state.ec2_client = ec2_client
    ec2_client.launch_instances.side_effect = error
    instance = InstanceToLaunch(
        instance_type=EC2InstanceType(name="r5n.4xlarge", resources=Resources.create_as_empty()),
        node_labels={},
    )
    instances = {instance: 1}
    mocker.patch.object(_auto_scaling_core, "cap_needed_instances", return_value=instances)
    mocker.patch.object(_auto_scaling_core, "ec2_startup_script", return_value="")
    post_log = mocker.patch.object(_auto_scaling_core, "post_tasks_log_message")
    provider = mocker.create_autospec(ComputationalAutoscalingProvider, instance=True)
    provider.get_ec2_tags.return_value = {}

    launched = await _launch_instances(app, instances, [], provider)

    assert not launched
    post_log.assert_awaited_once()
    call = post_log.await_args
    assert call is not None
    assert expected_message in call.kwargs["message"]
    assert call.kwargs["level"] == expected_level
    assert any(record.levelno >= logging.ERROR and str(error) in record.message for record in caplog.records)
