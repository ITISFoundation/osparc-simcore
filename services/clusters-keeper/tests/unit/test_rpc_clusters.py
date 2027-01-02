# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable


import asyncio
import datetime as dt
from dataclasses import dataclass
from unittest.mock import MagicMock

import arrow
import pytest
from faker import Faker
from fastapi import FastAPI
from models_library.api_schemas_clusters_keeper.clusters import ClusterState, OnDemandCluster
from models_library.products import ProductName
from models_library.users import UserID
from models_library.wallets import WalletID
from pytest_mock.plugin import MockerFixture
from pytest_simcore.helpers.typing_env import EnvVarsDict
from servicelib.rabbitmq import RabbitMQRPCClient
from servicelib.rabbitmq.rpc_interfaces.clusters_keeper.clusters import (
    get_or_create_cluster,
)
from simcore_service_clusters_keeper.constants import HEARTBEAT_TAG_KEY
from simcore_service_clusters_keeper.modules.ec2 import get_ec2_client
from types_aiobotocore_ec2 import EC2Client
from types_aiobotocore_ec2.literals import InstanceStateNameType
from types_aiobotocore_ec2.type_defs import DescribeInstancesResultTypeDef

pytest_simcore_core_services_selection = [
    "rabbit",
]

pytest_simcore_ops_services_selection = []


@pytest.fixture
def wallet_id(faker: Faker) -> WalletID:
    return WalletID(faker.pyint(min_value=1))


@pytest.fixture
def _base_configuration(
    docker_swarm: None,
    enabled_rabbitmq: None,
    mocked_redis_server: None,
    mocked_ec2_server_envs: EnvVarsDict,
    mocked_primary_ec2_instances_envs: EnvVarsDict,
    mocked_ssm_server_envs: EnvVarsDict,
    initialized_app: FastAPI,
    ensure_run_in_sequence_context_is_empty: None,
) -> None: ...


async def _assert_cluster_instance_created(ec2_client: EC2Client) -> None:
    instances = await ec2_client.describe_instances()
    assert len(instances["Reservations"]) == 1
    assert "Instances" in instances["Reservations"][0]
    assert len(instances["Reservations"][0]["Instances"]) == 1


async def _assert_cluster_heartbeat_on_instance(
    ec2_client: EC2Client,
) -> dt.datetime:
    instances = await ec2_client.describe_instances()
    assert len(instances["Reservations"]) == 1
    assert "Instances" in instances["Reservations"][0]
    assert len(instances["Reservations"][0]["Instances"]) == 1
    assert "Tags" in instances["Reservations"][0]["Instances"][0]
    instance_tags = instances["Reservations"][0]["Instances"][0]["Tags"]
    assert all("Key" in x for x in instance_tags)
    list_of_heartbeats = list(
        filter(lambda x: x["Key"] == HEARTBEAT_TAG_KEY, instance_tags)  # type:ignore
    )
    assert len(list_of_heartbeats) == 1
    assert "Value" in list_of_heartbeats[0]
    this_heartbeat_time = arrow.get(list_of_heartbeats[0]["Value"]).datetime
    assert this_heartbeat_time
    return this_heartbeat_time


async def _assert_no_cluster_heartbeat_on_instance(ec2_client: EC2Client) -> None:
    instances = await ec2_client.describe_instances()
    assert "Instances" in instances["Reservations"][0]
    assert "Tags" in instances["Reservations"][0]["Instances"][0]
    instance_tags = instances["Reservations"][0]["Instances"][0]["Tags"]
    assert not [tag for tag in instance_tags if tag.get("Key") == HEARTBEAT_TAG_KEY]


def _assert_cluster_is_not_reachable(cluster: OnDemandCluster, expected_state: ClusterState) -> None:
    assert cluster.endpoint is None
    assert cluster.dask_scheduler_ready is False
    assert cluster.state == expected_state
    assert cluster.eta > dt.timedelta(0)


@dataclass
class MockedEC2Boot:
    """how the EC2 API reports the instances it is asked about"""

    private_dns_assigned: bool = True
    state_name: InstanceStateNameType | None = None


@pytest.fixture
def mocked_ec2_boot(initialized_app: FastAPI, mocker: MockerFixture) -> MockedEC2Boot:
    """lets the tests decide what EC2 reports for the instances it is asked about

    EC2 fills PrivateDnsName some time after launching an instance, which moto never does,
    so this reproduces an instance that is up but has no hostname yet.
    """
    ec2_api = get_ec2_client(initialized_app)
    describe_instances = ec2_api.client.describe_instances
    boot = MockedEC2Boot()

    async def _describe_instances(*args, **kwargs) -> DescribeInstancesResultTypeDef:
        response: DescribeInstancesResultTypeDef = await describe_instances(*args, **kwargs)
        for reservation in response["Reservations"]:
            for instance in reservation.get("Instances", []):
                if not boot.private_dns_assigned:
                    instance["PrivateDnsName"] = ""
                if boot.state_name is not None:
                    instance["State"] = {"Name": boot.state_name}
        return response

    mocker.patch.object(ec2_api.client, "describe_instances", side_effect=_describe_instances)
    return boot


@dataclass
class MockedDaskModule:
    ping_scheduler: MagicMock


@pytest.fixture
def mocked_dask_ping_scheduler(mocker: MockerFixture) -> MockedDaskModule:
    return MockedDaskModule(
        ping_scheduler=mocker.patch(
            "simcore_service_clusters_keeper.rpc.clusters.ping_scheduler",
            autospec=True,
            return_value=True,
        ),
    )


@pytest.fixture
def disable_get_or_create_cluster_caching(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIOCACHE_DISABLE", "1")


@pytest.mark.parametrize("use_wallet_id", [True, False])
async def test_get_or_create_cluster(
    disable_get_or_create_cluster_caching: None,
    _base_configuration: None,
    clusters_keeper_rabbitmq_rpc_client: RabbitMQRPCClient,
    ec2_client: EC2Client,
    product_name: ProductName,
    user_id: UserID,
    wallet_id: WalletID,
    use_wallet_id: bool,
    mocked_dask_ping_scheduler: MockedDaskModule,
):
    # send rabbitmq rpc to create_cluster

    rpc_response = await get_or_create_cluster(
        clusters_keeper_rabbitmq_rpc_client,
        product_name=product_name,
        user_id=user_id,
        wallet_id=wallet_id if use_wallet_id else None,
    )
    assert rpc_response
    assert isinstance(rpc_response, OnDemandCluster)
    created_cluster = rpc_response
    # check we do have a new machine in AWS
    await _assert_cluster_instance_created(ec2_client)
    # it is called once as moto server creates instances instantly
    mocked_dask_ping_scheduler.ping_scheduler.assert_called_once()
    mocked_dask_ping_scheduler.ping_scheduler.reset_mock()

    # calling it again returns the existing cluster
    rpc_response = await get_or_create_cluster(
        clusters_keeper_rabbitmq_rpc_client,
        product_name=product_name,
        user_id=user_id,
        wallet_id=wallet_id if use_wallet_id else None,
    )
    assert rpc_response
    assert isinstance(rpc_response, OnDemandCluster)
    returned_cluster = rpc_response
    # check we still have only 1 instance
    await _assert_cluster_heartbeat_on_instance(ec2_client)
    mocked_dask_ping_scheduler.ping_scheduler.assert_called_once()

    assert created_cluster == returned_cluster


@pytest.mark.parametrize(
    "ec2_state_while_booting, expected_cluster_state",
    [("pending", ClusterState.STARTED), ("running", ClusterState.RUNNING)],
)
async def test_get_or_create_cluster_waits_for_the_ec2_private_dns_name(
    disable_get_or_create_cluster_caching: None,
    _base_configuration: None,
    clusters_keeper_rabbitmq_rpc_client: RabbitMQRPCClient,
    ec2_client: EC2Client,
    product_name: ProductName,
    user_id: UserID,
    wallet_id: WalletID,
    mocked_dask_ping_scheduler: MockedDaskModule,
    mocked_ec2_boot: MockedEC2Boot,
    ec2_state_while_booting: InstanceStateNameType,
    expected_cluster_state: ClusterState,
):
    mocked_ec2_boot.private_dns_assigned = False
    mocked_ec2_boot.state_name = ec2_state_while_booting

    # the cluster is created here
    rpc_response = await get_or_create_cluster(
        clusters_keeper_rabbitmq_rpc_client,
        product_name=product_name,
        user_id=user_id,
        wallet_id=wallet_id,
    )
    assert isinstance(rpc_response, OnDemandCluster)
    created_cluster = rpc_response
    _assert_cluster_is_not_reachable(created_cluster, expected_cluster_state)
    await _assert_cluster_instance_created(ec2_client)
    await _assert_no_cluster_heartbeat_on_instance(ec2_client)
    mocked_dask_ping_scheduler.ping_scheduler.assert_not_called()

    # the existing cluster is returned the same way
    rpc_response = await get_or_create_cluster(
        clusters_keeper_rabbitmq_rpc_client,
        product_name=product_name,
        user_id=user_id,
        wallet_id=wallet_id,
    )
    assert isinstance(rpc_response, OnDemandCluster)
    _assert_cluster_is_not_reachable(rpc_response, expected_cluster_state)
    assert rpc_response.endpoint == created_cluster.endpoint
    mocked_dask_ping_scheduler.ping_scheduler.assert_not_called()

    # EC2 assigns the private DNS name, moto reports the instance as running
    mocked_ec2_boot.private_dns_assigned = True
    mocked_ec2_boot.state_name = None

    rpc_response = await get_or_create_cluster(
        clusters_keeper_rabbitmq_rpc_client,
        product_name=product_name,
        user_id=user_id,
        wallet_id=wallet_id,
    )
    assert isinstance(rpc_response, OnDemandCluster)
    assert rpc_response.endpoint is not None
    assert rpc_response.dask_scheduler_ready
    assert rpc_response.state == ClusterState.RUNNING
    assert rpc_response.eta == dt.timedelta(0)
    mocked_dask_ping_scheduler.ping_scheduler.assert_called_once()
    await _assert_cluster_heartbeat_on_instance(ec2_client)


async def test_get_or_create_cluster_massive_calls(
    _base_configuration: None,
    clusters_keeper_rabbitmq_rpc_client: RabbitMQRPCClient,
    ec2_client: EC2Client,
    product_name: ProductName,
    user_id: UserID,
    wallet_id: WalletID,
    mocked_dask_ping_scheduler: MockedDaskModule,
):
    # NOTE: when a user starts many computational jobs in parallel
    # the get_or_create_cluster is flooded with a lot of calls for the
    # very same cluster (user_id/wallet_id) (e.g. for 256 jobs, that means 256 calls every 5 seconds)
    # that means locking the distributed lock 256 times, then calling AWS API 256 times for the very same information
    # therefore these calls are sequentialized *and* cached! Just sequentializing would make the call last
    # forever otherwise. In effect this creates a rate limiter on this call.
    num_calls = 2000
    results = await asyncio.gather(
        *(
            get_or_create_cluster(
                clusters_keeper_rabbitmq_rpc_client,
                product_name=product_name,
                user_id=user_id,
                wallet_id=wallet_id,
            )
            for i in range(num_calls)
        )
    )

    assert results
    assert all(isinstance(response, OnDemandCluster) for response in results)
    mocked_dask_ping_scheduler.ping_scheduler.assert_called_once()
