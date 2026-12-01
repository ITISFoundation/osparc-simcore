# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
"""The per-task INFO logs must carry identity only: task_parameters holds
substituted vendor/session secrets (envs) and presigned storage links
(input_data/output_data_keys/log_file_url), all rendered by a full dump."""

import logging
import uuid
from typing import Final
from unittest.mock import AsyncMock

import pytest
from dask_task_models_library.container_tasks.docker import DockerBasicAuth
from dask_task_models_library.container_tasks.encryption import JobEncryptionContext
from dask_task_models_library.container_tasks.io import (
    TaskInputData,
    TaskOutputDataSchema,
)
from dask_task_models_library.container_tasks.protocol import (
    ContainerTaskParameters,
    TaskOwner,
)
from models_library.services_resources import BootMode
from pydantic import AnyUrl
from pytest_mock import MockerFixture
from settings_library.s3 import S3Settings
from simcore_service_dask_sidecar.worker import _run_computational_sidecar_async

_SECRETS: Final[dict[str, str]] = {
    "VENDOR_API_TOKEN": "super-secret-vendor-token",
    "OSPARC_VARIABLE_API_KEY": "secret-api-key",
    "OSPARC_VARIABLE_API_SECRET": "secret-api-secret",
}
_INPUT_URL: Final[str] = "http://localhost:9001/input-bucket/presigned-input?X-Amz-Signature=deadbeef"
_OUTPUT_URL: Final[str] = "http://localhost:9001/output-bucket/presigned-output?X-Amz-Signature=cafebabe"
_LOG_FILE_URL: Final[str] = "http://localhost:9001/logs-bucket/task-logs.log?X-Amz-Signature=abcd0123"
_S3_ACCESS_KEY: Final[str] = "test-access-key"
_S3_SECRET_KEY: Final[str] = "test-secret-key"  # noqa: S105
_REGISTRY_PASSWORD: Final[str] = "registry-password"  # noqa: S105
_ENCRYPTED_ROOT_KEY: Final[str] = "QXZlcg=="


def _task_parameters() -> ContainerTaskParameters:
    return ContainerTaskParameters.model_construct(
        image="library/ubuntu",
        tag="1.0.0",
        command=["exit", "0"],
        envs=dict(_SECRETS),
        labels={},
        boot_mode=BootMode.CPU,
        input_data=TaskInputData.model_validate({"some_input": {"url": _INPUT_URL, "file_mapping": "input.dat"}}),
        output_data_keys=TaskOutputDataSchema.model_validate(
            {"some_output": {"required": True, "mapping": "output.dat", "url": _OUTPUT_URL}}
        ),
        task_owner=TaskOwner.model_validate(
            {
                "user_id": 7,
                "project_id": uuid.uuid4(),
                "node_id": uuid.uuid4(),
                "parent_project_id": None,
                "parent_node_id": None,
            }
        ),
    )


_FORBIDDEN_PAYLOADS: Final[tuple[str, ...]] = (
    *_SECRETS.values(),
    _INPUT_URL,
    _OUTPUT_URL,
    _LOG_FILE_URL,
    _S3_ACCESS_KEY,
    _S3_SECRET_KEY,
    _REGISTRY_PASSWORD,
    _ENCRYPTED_ROOT_KEY,
)


async def test_per_task_info_logs_do_not_leak_secrets(
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
):
    sidecar = mocker.MagicMock()
    sidecar.run = AsyncMock(return_value={})
    sidecar_cm = mocker.MagicMock()
    sidecar_cm.__aenter__ = AsyncMock(return_value=sidecar)
    sidecar_cm.__aexit__ = AsyncMock(return_value=None)
    mocker.patch("simcore_service_dask_sidecar.worker.ComputationalSidecar", return_value=sidecar_cm)

    abort_cm = mocker.MagicMock()
    abort_cm.__aenter__ = AsyncMock()
    abort_cm.__aexit__ = AsyncMock(return_value=None)
    mocker.patch("simcore_service_dask_sidecar.worker.monitor_task_abortion", return_value=abort_cm)

    mocker.patch("simcore_service_dask_sidecar.worker._resolve_encryption", new=AsyncMock(return_value=None))
    mocker.patch("simcore_service_dask_sidecar.worker.get_current_task_resources", return_value={})

    task_parameters = _task_parameters()
    docker_auth = DockerBasicAuth.model_validate(
        {"server_address": "registry.example.com", "username": "pusher", "password": _REGISTRY_PASSWORD}
    )
    s3_settings = S3Settings.model_construct(
        S3_ACCESS_KEY=_S3_ACCESS_KEY,
        S3_BUCKET_NAME="bucket",
        S3_ENDPOINT=None,
        S3_REGION="us-east-1",
        S3_SECRET_KEY=_S3_SECRET_KEY,
    )
    encryption = JobEncryptionContext.model_construct(encrypted_root_key=_ENCRYPTED_ROOT_KEY, input_port_to_file_id={})

    caplog.set_level(logging.INFO, logger="simcore_service_dask_sidecar.worker")

    await _run_computational_sidecar_async(
        task_parameters=task_parameters,
        docker_auth=docker_auth,
        log_file_url=AnyUrl(_LOG_FILE_URL),
        s3_settings=s3_settings,
        encryption=encryption,
    )

    assert caplog.records, "expected the per-task INFO records"
    for payload in _FORBIDDEN_PAYLOADS:
        assert payload not in caplog.text, f"{payload!r} leaked into INFO logs"

    # identity preserved
    assert task_parameters.image in caplog.text
    assert task_parameters.tag in caplog.text
    assert f"{task_parameters.task_owner.project_id}" in caplog.text
    assert f"{task_parameters.task_owner.node_id}" in caplog.text
