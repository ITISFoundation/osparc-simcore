# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument

import traceback
from inspect import signature
from pathlib import Path

import pytest
from faker import Faker
from fastapi import FastAPI
from models_library.services_types import ServiceRunID
from pytest_mock import MockerFixture
from pytest_simcore.helpers.monkeypatch_envs import EnvVarsDict, setenvs_from_dict
from servicelib.docker_constants import DEFAULT_USER_SERVICES_NETWORK_NAME
from simcore_service_dynamic_sidecar.core.validation import (
    InvalidComposeSpecError,
    _connect_user_services_to_shared_network,
    get_and_validate_compose_spec,
    parse_compose_spec,
)
from simcore_service_dynamic_sidecar.modules.mounted_fs import MountedVolumes


@pytest.fixture
def incoming_iseg_compose_file_content() -> str:
    return """
networks:
  dy-sidecar_6f54ecb4-cac2-424a-8b72-ee9366026ff8:
    driver: overlay
    name: dy-sidecar_6f54ecb4-cac2-424a-8b72-ee9366026ff8
    external: true
services:
  iseg-app:
    image: registry.osparc.org/simcore/services/dynamic/iseg-app:1.0.7
  iseg-web:
    image: registry.osparc.org/simcore/services/dynamic/iseg-web:1.0.7
    networks:
      dy-sidecar_6f54ecb4-cac2-424a-8b72-ee9366026ff8:
version: \'3.7\'
    """


@pytest.fixture
def incoming_iseg_compose_file_content_missing_network() -> str:
    return """
networks:
services:
  iseg-app:
    image: registry.osparc.org/simcore/services/dynamic/iseg-app:1.0.7
  iseg-web:
    image: registry.osparc.org/simcore/services/dynamic/iseg-web:1.0.7
    networks:
      dy-sidecar_6f54ecb4-cac2-424a-8b72-ee9366026ff8:
version: \'3.7\'
    """


@pytest.fixture
def incoming_iseg_compose_file_content_missing_network_list() -> str:
    return """
networks:
services:
  iseg-app:
    image: registry.osparc.org/simcore/services/dynamic/iseg-app:1.0.7
  iseg-web:
    image: registry.osparc.org/simcore/services/dynamic/iseg-web:1.0.7
    networks:
      - dy-sidecar_6f54ecb4-cac2-424a-8b72-ee9366026ff8
version: \'3.7\'
    """


@pytest.fixture
def incoming_iseg_compose_file_content_no_networks() -> str:
    return """
services:
  iseg-app:
    image: registry.osparc.org/simcore/services/dynamic/iseg-app:1.0.7
  iseg-web:
    image: registry.osparc.org/simcore/services/dynamic/iseg-web:1.0.7
version: \'3.7\'
    """


@pytest.fixture(
    params=[
        "incoming_iseg_compose_file_content",
        "incoming_iseg_compose_file_content_missing_network",
        "incoming_iseg_compose_file_content_missing_network_list",
        "incoming_iseg_compose_file_content_no_networks",
    ]
)
def incoming_compose_file(
    request,
    incoming_iseg_compose_file_content: str,
    incoming_iseg_compose_file_content_missing_network: str,
    incoming_iseg_compose_file_content_missing_network_list: str,
    incoming_iseg_compose_file_content_no_networks: str,
) -> str:
    # check that fixture_name is present in this function's parameters
    fixture_name = request.param
    sig = signature(incoming_compose_file)
    assert fixture_name in sig.parameters, (
        f"Provided fixture name {fixture_name} was not found as a parameter in the signature {sig}"
    )

    # returns the parameter by name from the ones declared in the signature
    result: str = locals()[fixture_name]
    return result


@pytest.mark.parametrize(
    "networks",
    [
        pytest.param(None, id="no_networks"),
        pytest.param({}, id="empty_dict"),
        pytest.param({"a_network": None}, id="existing_network"),
    ],
)
@pytest.mark.parametrize("allow_internet_access", [True, False])
def test_inject_backend_networking(networks: dict | None, incoming_compose_file: str, allow_internet_access: bool):
    """
    NOTE: this goes with issue [https://github.com/ITISFoundation/osparc-simcore/issues/3261]
    """
    parsed_compose_spec = parse_compose_spec(incoming_compose_file)
    parsed_compose_spec["networks"] = networks
    _connect_user_services_to_shared_network(parsed_compose_spec, allow_internet_access=allow_internet_access)
    assert DEFAULT_USER_SERVICES_NETWORK_NAME in parsed_compose_spec["networks"]
    assert DEFAULT_USER_SERVICES_NETWORK_NAME in parsed_compose_spec["services"]["iseg-app"]["networks"]
    assert DEFAULT_USER_SERVICES_NETWORK_NAME in parsed_compose_spec["services"]["iseg-web"]["networks"]


@pytest.mark.parametrize(
    "compose_file_content,canary",
    [
        pytest.param("- app\n- VENDOR_API_TOKEN=s3cr3t-v4lue\n", "s3cr3t-v4lue", id="non_mapping_spec"),
        pytest.param(
            "services:\n  app:\n    environment:\n      VENDOR_API_TOKEN: [oops\n",
            "oops",
            id="yaml_error_on_env_line",
        ),
        pytest.param("networks: {}\nversion: '3.7'\n", "", id="missing_services_key"),
    ],
)
def test_parse_compose_spec_errors_never_echo_spec_values(compose_file_content: str, canary: str):
    """The message reaches the log store through the unhandled-exception traceback,
    so it must not carry substituted env values from the spec.
    """
    with pytest.raises(InvalidComposeSpecError) as raises_info:
        parse_compose_spec(compose_file_content)

    message = f"{raises_info.value}"
    rendered_traceback = "".join(traceback.format_exception(raises_info.value))
    if canary:
        assert canary not in message
        assert canary not in rendered_traceback
    assert "Provided yaml is not valid!" in message


@pytest.fixture
def mock_get_volume_by_label(mocker: MockerFixture) -> None:
    mocker.patch(
        "simcore_service_dynamic_sidecar.modules.mounted_fs.get_volume_by_label",
        autospec=True,
        return_value={"Mountpoint": "/fake/mount"},
    )


@pytest.fixture(params=[True, False], ids=["tracing_enabled", "tracing_disabled"])
def is_user_services_tracing_enabled(request: pytest.FixtureRequest) -> bool:
    return request.param  # type: ignore[no-any-return]


@pytest.fixture
def mock_environment(
    mock_environment: EnvVarsDict,
    monkeypatch: pytest.MonkeyPatch,
    is_user_services_tracing_enabled: bool,
) -> EnvVarsDict:
    if is_user_services_tracing_enabled:
        tracing_vars = {
            "DYNAMIC_SIDECAR_TRACING": "{}",
            "TRACING_OPENTELEMETRY_COLLECTOR_ENDPOINT": "http://jaeger",
            "TRACING_OPENTELEMETRY_COLLECTOR_PORT": "4318",
            "TRACING_OPENTELEMETRY_SAMPLING_PROBABILITY": "1.0",
            "TRACING_OPENTELEMETRY_COLLECTOR_IMAGE_VERSION": "0.144.0",
        }
        setenvs_from_dict(monkeypatch, tracing_vars)
        return {**mock_environment, **tracing_vars}
    return mock_environment


@pytest.fixture
def no_internet_spec(project_tests_dir: Path) -> str:
    no_intenret_file = project_tests_dir / "mocks" / "internet_blocked_spec.yaml"
    return no_intenret_file.read_text()


@pytest.fixture
def fake_mounted_volumes(faker: Faker) -> MountedVolumes:
    return MountedVolumes(
        service_run_id=ServiceRunID.get_resource_tracking_run_id_for_dynamic(),
        node_id=faker.uuid4(cast_to=None),
        inputs_path=Path("/"),
        outputs_path=Path("/"),
        user_preferences_path=None,
        state_paths=[],
        state_exclude=set(),
        compose_namespace="",
        dy_volumes=Path("/"),
    )


async def test_regression_validate_compose_spec(
    mock_get_volume_by_label: None,
    app: FastAPI,
    is_user_services_tracing_enabled: bool,
    no_internet_spec: str,
    fake_mounted_volumes: MountedVolumes,
):
    await get_and_validate_compose_spec(
        app.state.settings,
        no_internet_spec,
        fake_mounted_volumes,
        is_user_services_tracing_enabled=is_user_services_tracing_enabled,
    )
