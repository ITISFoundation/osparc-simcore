from simcore_service_director_v2.models.comp_runs import RunMetadataDict
from simcore_service_director_v2.modules.comp_scheduler._scheduler_base import (
    _get_service_additional_metadata,
)


def test_both_names_are_snapshot():
    run_metadata = RunMetadataDict(job_name="spinal cord model", group_name="batch 12")
    assert _get_service_additional_metadata(run_metadata) == {
        "job_name": "spinal cord model",
        "group_name": "batch 12",
    }


def test_only_the_two_display_names_are_snapshot():
    # a run started from osparc has neither name, so the tracker gets an empty snapshot
    run_metadata = RunMetadataDict(project_name="a study", user_email="someone@example.com")
    assert _get_service_additional_metadata(run_metadata) == {}


def test_a_name_that_was_not_sent_is_left_out_rather_than_sent_empty():
    assert _get_service_additional_metadata(RunMetadataDict(job_name="spinal cord model")) == {
        "job_name": "spinal cord model"
    }
    assert _get_service_additional_metadata(RunMetadataDict(group_name="batch 12")) == {"group_name": "batch 12"}
    assert _get_service_additional_metadata(RunMetadataDict(job_name="", group_name="")) == {}
