# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable
# pylint: disable=too-many-arguments


import pytest
import yaml
from models_library.service_settings_labels import ComposeSpecLabelDict
from models_library.utils.docker_compose import (
    MATCH_SERVICE_VERSION,
    MATCH_SIMCORE_REGISTRY,
    mask_compose_spec_env,
    replace_env_vars_in_compose_spec,
)


@pytest.fixture()
def docker_compose_spec() -> ComposeSpecLabelDict:
    return {
        "version": "2.3",
        "services": {
            "rt-web": {
                "image": "${SIMCORE_REGISTRY}/simcore/services/dynamic/sim4life:${SERVICE_VERSION}",
                "init": True,
                "depends_on": ["s4l-core"],
            },
            "s4l-core": {
                "image": "${SIMCORE_REGISTRY}/simcore/services/dynamic/s4l-core:${SERVICE_VERSION}",
                "runtime": "nvidia",
                "init": True,
                "environment": ["DISPLAY=${DISPLAY}"],
                "volumes": ["/tmp/.X11-unix:/tmp/.X11-unix"],  # noqa: S108
            },
        },
    }


@pytest.fixture()
def simcore_registry() -> str:
    return "mock_docker_registry_base_name"


@pytest.fixture()
def service_version() -> str:
    return "1.2.3"


def test_replace_env_vars_in_compose_spec(
    docker_compose_spec: ComposeSpecLabelDict,
    simcore_registry: str,
    service_version: str,
) -> None:
    stringified_service_spec: str = replace_env_vars_in_compose_spec(
        docker_compose_spec,
        replace_simcore_registry=simcore_registry,
        replace_service_version=service_version,
    )

    test_replaced_spec = (
        yaml.safe_dump(docker_compose_spec)
        .replace(MATCH_SERVICE_VERSION, service_version)
        .replace(MATCH_SIMCORE_REGISTRY, simcore_registry)
    )

    assert stringified_service_spec == test_replaced_spec


def test_mask_compose_spec_env_masks_list_and_dict_envs():
    compose_spec = yaml.safe_dump(
        {
            "services": {
                "app": {
                    "image": "registry/simcore/services/dynamic/app:1.0.0",
                    "environment": [
                        "VENDOR_SECRET_TOKEN=sup3r-s3cret",
                        "OSPARC_API_KEY=***",
                        "OSPARC_API_SECRET=***",
                        "DISPLAY=:7",
                        "NO_EQUALS_ENTRY",
                    ],
                },
                "core": {
                    "image": "registry/simcore/services/dynamic/core:1.0.0",
                    "environment": {"DATABASE_URL": "postgresql://user:pw@host/db"},
                },
            }
        }
    )

    masked = mask_compose_spec_env(compose_spec)

    assert "sup3r-s3cret" not in masked
    assert "abc123def456" not in masked
    assert "xyz789secret" not in masked
    assert "pw@host" not in masked
    # keys are preserved so the logs stay useful (dict-form envs dump as `KEY: value`)
    assert "VENDOR_SECRET_TOKEN=" in masked
    assert "OSPARC_API_KEY=" in masked
    assert "OSPARC_API_SECRET=" in masked
    assert "DATABASE_URL:" in masked
    assert "DISPLAY=" in masked
    # spec structure survives: same images and service names
    reparsed = yaml.safe_load(masked)
    assert set(reparsed["services"]) == {"app", "core"}
    assert reparsed["services"]["app"]["image"] == "registry/simcore/services/dynamic/app:1.0.0"
    # a list-form entry without `=` has no value in the spec: left unchanged
    assert "NO_EQUALS_ENTRY" in reparsed["services"]["app"]["environment"]


def test_mask_compose_spec_env_keeps_specs_without_env_unchanged_in_content():
    compose_spec = yaml.safe_dump(
        {"services": {"solo-box": {"image": "busybox:latest", "init": True}}, "version": "3.7"}
    )
    masked = mask_compose_spec_env(compose_spec)
    reparsed = yaml.safe_load(masked)
    assert reparsed["services"]["solo-box"]["image"] == "busybox:latest"
    assert reparsed["services"]["solo-box"]["init"] is True


def test_mask_compose_spec_env_never_echoes_unparsable_spec():
    unparsable_with_canary = "services: [unclosed\n  value: canary-9f8e7d"
    masked = mask_compose_spec_env(unparsable_with_canary)
    assert "canary-9f8e7d" not in masked
    assert masked == "*******"


def test_mask_compose_spec_env_fails_closed_on_unexpected_services_shape():
    """Masking runs before structural validation, so a mapping whose `services`
    value is not a compose-services mapping has unknown env locations.
    """
    assert mask_compose_spec_env("services: canary-9f8e7d\n") == "*******"
    assert mask_compose_spec_env("networks: {}\nversion: '3.7'\n") == "*******"


def test_mask_compose_spec_env_masks_values_inside_nested_strings_with_secret_keys():
    # env values that themselves contain '=' keep only the key name
    compose_spec = yaml.safe_dump(
        {"services": {"app": {"environment": ["PG_URI=postgresql://u:topsecret@h:5432/db?opt=1"]}}}
    )
    masked = mask_compose_spec_env(compose_spec)
    assert "topsecret" not in masked
    assert masked.count("PG_URI=*******") == 1
