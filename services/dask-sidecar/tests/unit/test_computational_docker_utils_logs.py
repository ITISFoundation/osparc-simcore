"""The container configuration DEBUG record must stay free of credentials: `envs` holds
vendor secrets and session variables already substituted by director-v2."""

import logging
from typing import Final

import pytest
from models_library.services_resources import BootMode
from simcore_service_dask_sidecar.computational_sidecar.docker_utils import (
    create_container_config,
)

_FAKE_VENDOR_ENV_VALUE: Final[str] = "super-secret-vendor-token"


async def test_create_container_config_debug_log_omits_env_values(
    caplog: pytest.LogCaptureFixture,
):
    with caplog.at_level(logging.DEBUG, logger="simcore_service_dask_sidecar.computational_sidecar.docker_utils"):
        await create_container_config(
            docker_registry="myregistry.local",
            image="myfake/image",
            tag="2.3.45",
            command=["sh", "-c", "some_app"],
            comp_volume_mount_point="/some/fake/entrypoint",
            boot_mode=BootMode.CPU,
            task_max_resources={},
            envs={"VENDOR_API_TOKEN": _FAKE_VENDOR_ENV_VALUE},
            labels={},
        )

    assert caplog.records, "expected the container configuration DEBUG record"
    assert _FAKE_VENDOR_ENV_VALUE not in caplog.text
