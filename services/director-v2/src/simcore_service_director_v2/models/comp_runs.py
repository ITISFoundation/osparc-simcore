import datetime
from contextlib import suppress
from typing import (  # https://docs.pydantic.dev/latest/api/standard_library_types/#typeddict
    NewType,
    TypedDict,
    cast,
)

import networkx as nx
from models_library.api_schemas_directorv2.encryption import FileIDStr
from models_library.projects import ProjectID
from models_library.projects_nodes_io import NodeID
from models_library.projects_state import RunningState
from models_library.services_types import ServicePortKey
from models_library.users import UserID
from models_library.wallets import WalletID
from pydantic import BaseModel, ConfigDict, PositiveInt, field_validator
from simcore_postgres_database.models.comp_pipeline import StateType

from ..utils.db import DB_TO_RUNNING_STATE


class ProjectMetadataDict(TypedDict, total=False):
    parent_node_id: NodeID
    parent_node_name: str
    parent_project_id: ProjectID
    parent_project_name: str
    root_parent_project_id: ProjectID
    root_parent_project_name: str
    root_parent_node_id: NodeID
    root_parent_node_name: str


class JobEncryptionRunMetadataDict(TypedDict):
    # storage form of models_library JobEncryptionContextMetadata
    encrypted_root_key: str  # base64-encoded AWS KMS ciphertext blob wrapping the AES-256 root key
    input_port_to_file_id: dict[NodeID, dict[ServicePortKey, FileIDStr]]


class RunMetadataDict(TypedDict, total=False):
    node_id_names_map: dict[NodeID, str]
    project_name: str
    product_name: str
    product_api_base_url: str
    simcore_user_agent: str
    user_email: str
    wallet_id: WalletID | None
    wallet_name: str | None
    project_metadata: ProjectMetadataDict
    job_name: str
    group_name: str
    encryption: JobEncryptionRunMetadataDict


type _IterationInt = PositiveInt
type _RunIDInt = PositiveInt
Iteration = NewType("Iteration", _IterationInt)
RunID = NewType("RunID", _RunIDInt)


class CompRunsAtDB(BaseModel):
    run_id: RunID
    project_uuid: ProjectID
    user_id: UserID
    iteration: Iteration
    result: RunningState
    created: datetime.datetime
    modified: datetime.datetime
    started: datetime.datetime | None
    ended: datetime.datetime | None
    cancelled: datetime.datetime | None
    metadata: RunMetadataDict = RunMetadataDict()
    use_on_demand_clusters: bool
    scheduled: datetime.datetime | None
    processed: datetime.datetime | None
    dag_adjacency_list: dict[str, list[str]]
    last_result_changed: datetime.datetime | None

    @field_validator("result", mode="before")
    @classmethod
    def convert_result_from_state_type_enum_if_needed(cls, v):
        if isinstance(v, str):
            # try to convert to a StateType, if it fails the validations will continue
            # and pydantic will try to convert it to a RunningState later on
            with suppress(ValueError):
                v = StateType(v)
        if isinstance(v, StateType):
            return RunningState(DB_TO_RUNNING_STATE[StateType(v)])
        return v

    @field_validator("created", "modified", "started", "ended", "last_result_changed")
    @classmethod
    def ensure_utc(cls, v: datetime.datetime | None) -> datetime.datetime | None:
        if v is not None and v.tzinfo is None:
            v = v.replace(tzinfo=datetime.UTC)
        return v

    @field_validator("metadata", mode="before")
    @classmethod
    def convert_null_to_empty_metadata(cls, v):
        if v is None:
            v = RunMetadataDict()
        return v

    def get_graph(self) -> nx.DiGraph:
        return cast(
            nx.DiGraph,
            nx.convert.from_dict_of_lists(
                self.dag_adjacency_list,  # type: ignore[arg-type] # list is an Iterable but dict is Invariant
                create_using=nx.DiGraph,
            ),
        )

    model_config = ConfigDict(
        from_attributes=True,
        json_schema_extra={
            "examples": [
                # DB model
                {
                    "run_id": 432,
                    "project_uuid": "65fee9d2-e030-452c-a29c-45d288577ca5",
                    "user_id": 132,
                    "iteration": 42,
                    "result": "UNKNOWN",
                    "started": None,
                    "ended": None,
                    "created": "2021-03-01T13:07:34.191610",
                    "modified": "2021-03-01T13:07:34.191610",
                    "cancelled": None,
                    "use_on_demand_clusters": False,
                    "scheduled": None,
                    "processed": None,
                    "dag_adjacency_list": {},
                    "last_result_changed": "2021-03-01T13:07:34.191610",
                },
                {
                    "run_id": 432,
                    "project_uuid": "65fee9d2-e030-452c-a29c-45d288577ca5",
                    "user_id": 132,
                    "iteration": 42,
                    "result": "NOT_STARTED",
                    "started": None,
                    "ended": None,
                    "created": "2021-03-01T13:07:34.191610",
                    "modified": "2021-03-01T13:07:34.191610",
                    "cancelled": None,
                    "use_on_demand_clusters": False,
                    "scheduled": None,
                    "processed": None,
                    "dag_adjacency_list": {},
                    "last_result_changed": "2021-03-01T13:07:34.191610",
                },
                {
                    "run_id": 43243,
                    "project_uuid": "65fee9d2-e030-452c-a29c-45d288577ca5",
                    "user_id": 132,
                    "iteration": 12,
                    "result": "SUCCESS",
                    "created": "2021-03-01T13:07:34.191610",
                    "modified": "2021-03-01T13:07:34.191610",
                    "started": "2021-03-01T08:07:34.191610",
                    "ended": "2021-03-01T13:07:34.10",
                    "cancelled": None,
                    "metadata": {
                        "node_id_names_map": {},
                        "product_name": "osparc",
                        "project_name": "my awesome project",
                        "simcore_user_agent": "undefined",
                        "some-other-metadata-which-is-an-array": [1, 3, 4],
                    },
                    "use_on_demand_clusters": False,
                    "scheduled": None,
                    "processed": None,
                    "dag_adjacency_list": {"4f15c166-cd27-5d7b-8277-af5ad6e0a7e1": []},
                    "last_result_changed": "2021-03-01T13:07:34.191610",
                },
                {
                    "run_id": 43243,
                    "project_uuid": "65fee9d2-e030-452c-a29c-45d288577ca5",
                    "user_id": 132,
                    "iteration": 12,
                    "result": "SUCCESS",
                    "created": "2021-03-01T13:07:34.191610",
                    "modified": "2021-03-01T13:07:34.191610",
                    "started": "2021-03-01T08:07:34.191610",
                    "ended": "2021-03-01T13:07:34.10",
                    "cancelled": None,
                    "metadata": None,
                    "use_on_demand_clusters": False,
                    "scheduled": None,
                    "processed": None,
                    "dag_adjacency_list": {
                        "901b3ad0-4dc2-4f97-94c2-07621d862baa": [],
                        "5e463365-2f8e-4b74-883e-97b0a1ae7798": [],
                    },
                    "last_result_changed": "2021-03-01T13:07:34.191610",
                },
            ]
        },
    )
