# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable

from typing import Any, Final, cast
from unittest import mock

import pytest
from faker import Faker
from models_library.api_schemas_clusters_keeper.clusters import ClusterState, OnDemandCluster
from models_library.clusters import BaseCluster, ClusterTypeInModel, NoAuthentication
from models_library.users import UserID
from models_library.wallets import WalletID
from pydantic import AnyUrl
from pytest_mock.plugin import MockerFixture
from servicelib.rabbitmq import RabbitMQRPCClient
from simcore_service_director_v2.core.errors import ComputationalBackendOnDemandNotReadyError
from simcore_service_director_v2.modules.clusters_keeper import get_or_create_on_demand_cluster

_USER_ID: Final[UserID] = UserID(1)
_WALLET_ID: Final[WalletID] = WalletID(1)
_SCHEDULER_ENDPOINT: Final[AnyUrl] = AnyUrl("tls://ip-10-0-0-1.ec2.internal:8786")


@pytest.fixture
def mocked_rpc_get_or_create_cluster(mocker: MockerFixture) -> mock.AsyncMock:
    return mocker.patch("simcore_service_director_v2.modules.clusters_keeper.get_or_create_cluster", autospec=True)


def _create_on_demand_cluster(faker: Faker, *, validate: bool = True, **overrides: Any) -> OnDemandCluster:
    params: dict[str, Any] = {
        "endpoint": _SCHEDULER_ENDPOINT,
        "authentication": NoAuthentication(),
        "state": ClusterState.RUNNING,
        "user_id": _USER_ID,
        "wallet_id": _WALLET_ID,
        "dask_scheduler_ready": True,
        "eta": faker.time_delta(),
    }
    params.update(overrides)
    if validate:
        return OnDemandCluster(**params)
    # the RPC transport pickles the model, so an invalid report from an older
    # clusters-keeper arrives without running the validators
    return OnDemandCluster.model_construct(**params)


async def test_get_or_create_on_demand_cluster(mocked_rpc_get_or_create_cluster: mock.AsyncMock, faker: Faker):
    mocked_rpc_get_or_create_cluster.return_value = _create_on_demand_cluster(faker)

    cluster = await get_or_create_on_demand_cluster(
        cast(RabbitMQRPCClient, mock.Mock()),
        product_name="osparc",
        user_id=_USER_ID,
        wallet_id=_WALLET_ID,
    )

    assert isinstance(cluster, BaseCluster)
    assert cluster.type == ClusterTypeInModel.ON_DEMAND
    assert cluster.endpoint == _SCHEDULER_ENDPOINT


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"endpoint": None, "dask_scheduler_ready": False}, id="no-endpoint"),
        # reported ready without an endpoint, e.g. by an older clusters-keeper
        pytest.param(
            {"endpoint": None, "dask_scheduler_ready": True, "validate": False},
            id="ready-without-endpoint",
        ),
        pytest.param({"dask_scheduler_ready": False}, id="scheduler-not-ready"),
        pytest.param({"state": ClusterState.STARTED}, id="cluster-not-running"),
    ],
)
async def test_get_or_create_on_demand_cluster_not_ready_raises(
    mocked_rpc_get_or_create_cluster: mock.AsyncMock,
    faker: Faker,
    overrides: dict[str, Any],
):
    mocked_rpc_get_or_create_cluster.return_value = _create_on_demand_cluster(faker, **overrides)

    with pytest.raises(ComputationalBackendOnDemandNotReadyError):
        await get_or_create_on_demand_cluster(
            cast(RabbitMQRPCClient, mock.Mock()),
            product_name="osparc",
            user_id=_USER_ID,
            wallet_id=_WALLET_ID,
        )
