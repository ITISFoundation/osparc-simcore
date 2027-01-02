import pytest
from simcore_service_director_v2.models.comp_runs import RunMetadataDict
from simcore_service_director_v2.modules.comp_scheduler._scheduler_base import (
    _get_service_additional_metadata,
)


@pytest.mark.parametrize(
    "run_metadata,expected",
    [
        pytest.param(
            RunMetadataDict(job_name="spinal cord model", group_name="batch 12"),
            {"job_name": "spinal cord model", "group_name": "batch 12"},
            id="both_names_present",
        ),
        pytest.param(
            RunMetadataDict(job_name="spinal cord model"),
            {"job_name": "spinal cord model"},
            id="only_job_name",
        ),
        pytest.param(
            RunMetadataDict(group_name="batch 12"),
            {"group_name": "batch 12"},
            id="only_group_name",
        ),
        pytest.param(
            RunMetadataDict(),
            {},
            id="no_name_published_as_empty_dict",
        ),
        pytest.param(
            RunMetadataDict(job_name="", group_name=""),
            {},
            id="empty_names_are_dropped",
        ),
        pytest.param(
            RunMetadataDict(project_name="a study", user_email="a@b.com"),
            {},
            id="other_metadata_is_not_snapshot",
        ),
    ],
)
def test_get_service_additional_metadata_snapshots_job_names(
    run_metadata: RunMetadataDict,
    expected: dict[str, str],
):
    assert _get_service_additional_metadata(run_metadata) == expected
