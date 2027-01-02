# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
"""The compose-spec dumps (INFO on submission, DEBUG around the compose CLI)
must never carry credential values: director-v2 substitutes vendor secrets and
per-node session variables as literal environment values before sending the spec."""

import logging
from pathlib import Path
from typing import Final

import pytest
import yaml
from fastapi import FastAPI
from models_library.api_schemas_directorv2.dynamic_services import ContainersComposeSpec
from models_library.api_schemas_dynamic_sidecar.containers import DockerComposeYamlStr
from pydantic import TypeAdapter
from pytest_mock import MockerFixture
from simcore_service_dynamic_sidecar.core.docker_compose_utils import docker_compose_config
from simcore_service_dynamic_sidecar.core.validation import ComposeSpecValidation
from simcore_service_dynamic_sidecar.models.shared_store import SharedStore
from simcore_service_dynamic_sidecar.services import containers as containers_service

_VENDOR_SECRET: Final[str] = "sup3r-v3ndor-s3cret"  # noqa: S105
_AUTH_TOKEN_A: Final[str] = "session-api-key-value"  # noqa: S105
_AUTH_TOKEN_B: Final[str] = "session-api-secret-value"  # noqa: S105

_SECRET_VALUES: Final[tuple[str, ...]] = (_VENDOR_SECRET, _AUTH_TOKEN_A, _AUTH_TOKEN_B)


@pytest.fixture
def spec_with_secrets() -> str:
    """Spec shape as delivered by director-v2 after secret substitution."""
    return yaml.safe_dump(
        {
            "version": "3.7",
            "services": {
                "vendor-app": {
                    "image": "busybox:latest",
                    "environment": {
                        "VENDOR_API_TOKEN": _VENDOR_SECRET,
                        "OSPARC_API_KEY": _AUTH_TOKEN_A,
                        "OSPARC_API_SECRET": _AUTH_TOKEN_B,
                    },
                },
            },
        }
    )


async def test_create_compose_spec_info_log_masks_env_values(
    app: FastAPI,
    mocker: MockerFixture,
    spec_with_secrets: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    shared_store = SharedStore()
    shared_store.post_init(tmp_path)
    app.state.shared_store = shared_store
    app.state.mounted_volumes = mocker.MagicMock()

    mocker.patch(
        "simcore_service_dynamic_sidecar.services.containers.get_and_validate_compose_spec",
        return_value=ComposeSpecValidation(
            compose_spec=TypeAdapter(DockerComposeYamlStr).validate_python(spec_with_secrets),
            current_container_names=["vendor-app"],
            original_to_current_container_names={"vendor-app": "vendor-app"},
        ),
    )

    caplog.set_level(logging.INFO, logger="simcore_service_dynamic_sidecar.services.containers")

    await containers_service.create_compose_spec(
        app,
        containers_compose_spec=ContainersComposeSpec(docker_compose_yaml=spec_with_secrets),
    )

    assert caplog.records, "expected the INFO compose-spec record"
    for secret in _SECRET_VALUES:
        assert secret not in caplog.text, f"{secret!r} leaked into INFO logs"
    # the summary stays useful: env keys and service structure preserved
    # (dict-form envs dump as `KEY: value`)
    assert "Validated compose-spec" in caplog.text
    assert "VENDOR_API_TOKEN:" in caplog.text
    assert "OSPARC_API_KEY:" in caplog.text


async def test_docker_compose_config_debug_logs_mask_env_values(
    spec_with_secrets: str,
    caplog: pytest.LogCaptureFixture,
):
    caplog.set_level(logging.DEBUG, logger="simcore_service_dynamic_sidecar.core.docker_compose_utils")

    result = await docker_compose_config(spec_with_secrets)
    assert result.success

    assert caplog.records, "expected the DEBUG compose-CLI records"
    for secret in _SECRET_VALUES:
        assert secret not in caplog.text, f"{secret!r} leaked into DEBUG logs"
    assert "VENDOR_API_TOKEN" in caplog.text
