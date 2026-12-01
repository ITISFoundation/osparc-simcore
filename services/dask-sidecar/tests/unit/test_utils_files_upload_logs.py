# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
"""Upload log records must carry the destination path only: dst_url is a presigned
link whose query string is a credential, and log_publishing_cb reaches user-visible
sidecar logs."""

import logging
from pathlib import Path
from typing import Final
from unittest.mock import AsyncMock

import pytest
from pydantic import AnyUrl
from pytest_mock import MockerFixture
from simcore_service_dask_sidecar.utils.files import push_file_to_remote

_DST_URL: Final[str] = "s3://bucket/task-output.dat?X-Amz-Signature=abcd0123"
_AMZ_SIGNATURE: Final[str] = "X-Amz-Signature=abcd0123"


async def test_push_file_to_remote_logs_omit_presigned_query(
    mocker: MockerFixture,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    mocker.patch("simcore_service_dask_sidecar.utils.files._upload._copy_file", new=AsyncMock())
    log_publishing_cb = AsyncMock()
    src_path = tmp_path / "task-output.dat"
    src_path.write_bytes(b"payload")

    with caplog.at_level(logging.DEBUG, logger="simcore_service_dask_sidecar.utils.files._upload"):
        await push_file_to_remote(
            src_path,
            AnyUrl(_DST_URL),
            log_publishing_cb,
            None,
            None,
        )

    assert caplog.records, "expected the upload DEBUG record"
    assert "/task-output.dat" in caplog.text
    assert _AMZ_SIGNATURE not in caplog.text
    for call in log_publishing_cb.await_args_list:
        assert _AMZ_SIGNATURE not in f"{call}", "published sidecar log carries the presigned query"
