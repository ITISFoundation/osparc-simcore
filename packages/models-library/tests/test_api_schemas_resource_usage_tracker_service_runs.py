# pylint: disable=redefined-outer-name
import pytest
from models_library.api_schemas_resource_usage_tracker.service_runs import (
    ServiceRunGet as RutServiceRunGet,
)
from models_library.api_schemas_webserver.resource_usage import (
    ServiceRunGet as WebserverServiceRunGet,
)
from models_library.services_types import ServiceRunID

_BASE_SERVICE_RUN: dict[str, object] = {
    "service_run_id": ServiceRunID("comp_31_project_node_1"),
    "wallet_id": 1,
    "wallet_name": "default",
    "user_id": 31,
    "user_email": "student.example.com",
    "project_id": "0d4f2b9e-0f1a-4a44-b8bb-1d0e4f5a6b7c",
    "project_name": "Sim4Life-6.1.0",
    "project_tags": [],
    "node_id": "0f619e3f-6df4-4a7e-9dd0-3ca4b9dc0b70",
    "node_name": "sim4life",
    "root_parent_project_id": "0d4f2b9e-0f1a-4a44-b8bb-1d0e4f5a6b7c",
    "root_parent_project_name": "Sim4Life-6.1.0",
    "service_key": "simcore/services/comp/itis/s4l-layer",
    "service_version": "6.1.0",
    "service_type": "COMPUTATIONAL",
    "started_at": "2026-12-14T10:00:00Z",
    "stopped_at": None,
    "service_run_status": "RUNNING",
    "credit_cost": None,
    "transaction_status": None,
}


@pytest.fixture(
    params=[
        pytest.param(RutServiceRunGet, id="resource-usage-tracker"),
        pytest.param(WebserverServiceRunGet, id="webserver"),
    ],
    name="service_run_get_cls",
)
def fixture_service_run_get_cls(request: pytest.FixtureRequest):
    return request.param


def test_service_run_get_serves_job_name_and_group_name(service_run_get_cls):
    run = service_run_get_cls.model_validate(_BASE_SERVICE_RUN | {"job_name": "my study", "group_name": "batch 12"})
    assert run.job_name == "my study"
    assert run.group_name == "batch 12"


def test_service_run_get_without_job_metadata_service_runs(service_run_get_cls):
    # rows recorded before the snapshot existed have neither key
    run = service_run_get_cls.model_validate(_BASE_SERVICE_RUN)
    assert run.job_name is None
    assert run.group_name is None
