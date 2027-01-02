# pylint:disable=unused-variable
# pylint:disable=unused-argument
# pylint:disable=redefined-outer-name

from collections.abc import Iterator
from contextlib import ExitStack

import pytest
import sqlalchemy as sa
from models_library.rest_ordering import OrderBy, OrderDirection
from pytest_simcore.helpers.postgres_tools import sync_insert_and_get_row_lifespan
from simcore_postgres_database.models.resource_tracker_service_runs import (
    resource_tracker_service_runs,
)
from simcore_service_resource_usage_tracker.services.modules.db import (
    service_runs_db,
)

pytest_simcore_core_services_selection = [
    "postgres",
]

_USER_ID = 1
_RUN_WITH_JOB_METADATA = "12345"
_RUN_WITHOUT_JOB_METADATA = "54321"
_JOB_NAME = "aortic valve model"
_GROUP_NAME = "batch 1"
_PARENT_PROJECT_NAME = "mmm parent project"


@pytest.fixture
def resource_tracker_setup_db(
    postgres_db: sa.engine.Engine,
    random_resource_tracker_service_run,
) -> Iterator[None]:
    """Two runs of the same user: one snapshotted with job and group names, one without them."""
    with postgres_db.connect() as con:
        con.execute(resource_tracker_service_runs.delete())

    primary_keys = [
        resource_tracker_service_runs.c.product_name,
        resource_tracker_service_runs.c.service_run_id,
    ]
    with ExitStack() as stack:
        for run_id, metadata in (
            (_RUN_WITH_JOB_METADATA, {"job_name": _JOB_NAME, "group_name": _GROUP_NAME}),
            (_RUN_WITHOUT_JOB_METADATA, {}),
        ):
            stack.enter_context(
                sync_insert_and_get_row_lifespan(
                    postgres_db,
                    table=resource_tracker_service_runs,
                    values=random_resource_tracker_service_run(
                        user_id=_USER_ID,
                        product_name="osparc",
                        service_run_id=run_id,
                        root_parent_project_name=_PARENT_PROJECT_NAME,
                        service_additional_metadata=metadata,
                    ),
                    pk_cols=primary_keys,
                )
            )
        yield


def _export(postgres_db: sa.engine.Engine, query: sa.Select) -> tuple[list[str], list]:
    with postgres_db.connect() as con:
        result = con.execute(query)
        header = list(result.keys())
        rows = result.mappings().all()
    return header, rows


def test_export_names_the_displayed_name_project_name(
    postgres_db: sa.engine.Engine,
    resource_tracker_setup_db: None,
):
    # the CSV header comes from the statement's column names, so a displayed name column
    # next to `project_name` would end up in the file twice
    query = service_runs_db.build_export_service_runs_query(
        product_name="osparc",
        user_id=_USER_ID,
        wallet_id=None,
    )
    header, rows = _export(postgres_db, query)

    assert header.count("project_name") == 1
    assert "project_display_name" not in header
    assert {"job_name", "group_name"} <= set(header)

    by_run_id = {row["service_run_id"]: row for row in rows}
    # the job name wins over the parent project name
    assert by_run_id[_RUN_WITH_JOB_METADATA]["project_name"] == _JOB_NAME
    assert by_run_id[_RUN_WITH_JOB_METADATA]["group_name"] == _GROUP_NAME
    # a run recorded without job metadata keeps its parent project name
    assert by_run_id[_RUN_WITHOUT_JOB_METADATA]["project_name"] == _PARENT_PROJECT_NAME


def test_export_can_sort_by_the_displayed_name(
    postgres_db: sa.engine.Engine,
    resource_tracker_setup_db: None,
):
    query = service_runs_db.build_export_service_runs_query(
        product_name="osparc",
        user_id=_USER_ID,
        wallet_id=None,
        order_by=OrderBy(field="project_display_name", direction=OrderDirection.ASC),
    )
    _, rows = _export(postgres_db, query)

    served_names = [row["project_name"] for row in rows]
    # the job name sorts its run before the parent project name it would sort under otherwise
    assert served_names == [_JOB_NAME, _PARENT_PROJECT_NAME]
