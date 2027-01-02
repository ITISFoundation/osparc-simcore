# pylint:disable=redefined-outer-name
# pylint:disable=unused-argument

import datetime as dt
from typing import Any

import pytest
from models_library.api_schemas_clusters_keeper.clusters import ClusterState, OnDemandCluster
from models_library.clusters import NoAuthentication
from models_library.users import UserID
from models_library.wallets import WalletID
from pydantic import AnyUrl, ValidationError

_SCHEDULER_ENDPOINT = AnyUrl("tls://ip-10-0-0-1.ec2.internal:8786")


def _create_on_demand_cluster(**overrides: Any) -> OnDemandCluster:
    params: dict[str, Any] = {
        "endpoint": _SCHEDULER_ENDPOINT,
        "authentication": NoAuthentication(),
        "state": ClusterState.RUNNING,
        "user_id": UserID(1),
        "wallet_id": WalletID(1),
        "dask_scheduler_ready": True,
        "eta": dt.timedelta(minutes=1),
    }
    return OnDemandCluster(**(params | overrides))


@pytest.mark.parametrize(
    "endpoint, dask_scheduler_ready",
    [
        pytest.param(None, False, id="not-ready-without-endpoint"),
        pytest.param(_SCHEDULER_ENDPOINT, False, id="not-ready-with-endpoint"),
        pytest.param(_SCHEDULER_ENDPOINT, True, id="ready-with-endpoint"),
    ],
)
def test_on_demand_cluster(endpoint: AnyUrl | None, dask_scheduler_ready: bool):
    cluster = _create_on_demand_cluster(endpoint=endpoint, dask_scheduler_ready=dask_scheduler_ready)
    assert cluster.endpoint == endpoint
    assert cluster.dask_scheduler_ready == dask_scheduler_ready


def test_on_demand_cluster_ready_requires_an_endpoint():
    with pytest.raises(ValidationError, match="a ready on-demand cluster must have an endpoint"):
        _create_on_demand_cluster(endpoint=None, dask_scheduler_ready=True)
