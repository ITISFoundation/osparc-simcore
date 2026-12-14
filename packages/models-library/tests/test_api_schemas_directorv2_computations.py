# pylint: disable=redefined-outer-name
from typing import Any

import pytest
from models_library.api_schemas_directorv2.computations import ComputationCreate

_BASE_CREATE: dict[str, Any] = {
    "user_id": 31,
    "project_id": "0d4f2b9e-0f1a-4a44-b8bb-1d0e4f5a6b7c",
    "start_pipeline": False,
    "product_name": "isolve",
    "product_api_base_url": "https://isolve.example.com",
    "simcore_user_agent": "is4l-desktop",
}


def test_job_name_and_group_name_are_carried():
    computation = ComputationCreate(**_BASE_CREATE, job_name="my study", group_name="batch 12")
    assert computation.job_name == "my study"
    assert computation.group_name == "batch 12"


def test_job_name_and_group_name_default_to_none():
    computation = ComputationCreate(**_BASE_CREATE)
    assert computation.job_name is None
    assert computation.group_name is None


@pytest.mark.parametrize(
    "excluded",
    [
        pytest.param("job_name", id="job_name"),
        pytest.param("group_name", id="group_name"),
    ],
)
def test_unset_job_fields_are_omitted_from_the_wire_body(excluded: str):
    # director-v2 sends the body with exclude_unset, so an unset field must not be
    # sent as null: older director-v2 instances reject unknown bodies
    body = ComputationCreate(**_BASE_CREATE).model_dump(mode="json", exclude_unset=True)
    assert excluded not in body


def test_set_job_fields_reach_the_wire_body():
    body = ComputationCreate(**_BASE_CREATE, job_name="my study", group_name="batch 12").model_dump(
        mode="json", exclude_unset=True
    )
    assert body["job_name"] == "my study"
    assert body["group_name"] == "batch 12"
