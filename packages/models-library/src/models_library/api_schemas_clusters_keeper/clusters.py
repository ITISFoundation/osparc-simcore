import datetime as dt
from enum import auto
from typing import Annotated, Self

from pydantic import AnyUrl, BaseModel, Field, model_validator

from ..clusters import ClusterAuthentication
from ..users import UserID
from ..utils.enums import StrAutoEnum
from ..wallets import WalletID


class ClusterState(StrAutoEnum):
    STARTED = auto()
    RUNNING = auto()
    STOPPED = auto()


class OnDemandCluster(BaseModel):
    endpoint: AnyUrl | None
    authentication: Annotated[ClusterAuthentication, Field(discriminator="type")]
    state: ClusterState
    user_id: UserID
    wallet_id: WalletID | None
    dask_scheduler_ready: bool
    eta: dt.timedelta

    @model_validator(mode="after")
    def _endpoint_when_ready(self) -> Self:
        if self.dask_scheduler_ready and self.endpoint is None:
            err_msg = "a ready on-demand cluster must have an endpoint"
            raise ValueError(err_msg)
        return self
