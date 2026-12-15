import datetime
from enum import auto
from typing import Annotated

from pydantic import AnyUrl, BaseModel, Field

from ..clusters import ClusterAuthentication
from ..users import UserID
from ..utils.enums import StrAutoEnum
from ..wallets import WalletID


class ClusterState(StrAutoEnum):
    STARTED = auto()
    RUNNING = auto()
    STOPPED = auto()


class OnDemandCluster(BaseModel):
    endpoint: Annotated[
        AnyUrl | None,
        Field(
            description="None while the cluster cannot serve a scheduler yet, i.e. until AWS"
            " assigned a private DNS name to its instance"
        ),
    ]
    authentication: Annotated[ClusterAuthentication, Field(discriminator="type")]
    state: ClusterState
    user_id: UserID
    wallet_id: WalletID | None
    dask_scheduler_ready: bool
    eta: datetime.timedelta
