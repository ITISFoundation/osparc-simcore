import logging

from models_library.api_schemas_clusters_keeper.clusters import ClusterState
from models_library.clusters import BaseCluster, ClusterTypeInModel
from models_library.products import ProductName
from models_library.users import UserID
from models_library.wallets import WalletID
from servicelib.rabbitmq import (
    RabbitMQRPCClient,
    RemoteMethodNotRegisteredError,
    RPCServerError,
)
from servicelib.rabbitmq.rpc_interfaces.clusters_keeper.clusters import (
    get_or_create_cluster,
)
from servicelib.utils_formatting import timedelta_as_minute_second

from ..core.errors import (
    ClustersKeeperNotAvailableError,
    ComputationalBackendOnDemandNotReadyError,
)

_logger = logging.getLogger(__name__)


async def get_or_create_on_demand_cluster(
    rabbitmq_rpc_client: RabbitMQRPCClient,
    *,
    product_name: ProductName,
    user_id: UserID,
    wallet_id: WalletID | None,
) -> BaseCluster:
    try:
        returned_cluster = await get_or_create_cluster(
            rabbitmq_rpc_client,
            product_name=product_name,
            user_id=user_id,
            wallet_id=wallet_id,
        )
        _logger.debug("received cluster: %s", returned_cluster)
        if returned_cluster.state is not ClusterState.RUNNING:
            raise ComputationalBackendOnDemandNotReadyError(
                eta=timedelta_as_minute_second(returned_cluster.eta),
                user_id=user_id,
                wallet_id=wallet_id,
                cluster=returned_cluster,
            )
        # an endpoint is required to use the cluster, so a not-ready or endpoint-less report
        # (e.g. from an older clusters-keeper) must keep the caller retrying
        if not returned_cluster.dask_scheduler_ready or returned_cluster.endpoint is None:
            raise ComputationalBackendOnDemandNotReadyError(
                eta=timedelta_as_minute_second(returned_cluster.eta),
                user_id=user_id,
                wallet_id=wallet_id,
                cluster=returned_cluster,
            )

        return BaseCluster(
            name=f"{user_id=}on-demand-cluster",
            type=ClusterTypeInModel.ON_DEMAND,
            endpoint=returned_cluster.endpoint,
            authentication=returned_cluster.authentication,
        )
    except RemoteMethodNotRegisteredError as exc:
        # no clusters-keeper, that is not going to work!
        raise ClustersKeeperNotAvailableError from exc
    except RPCServerError as exc:
        raise ClustersKeeperNotAvailableError from exc
