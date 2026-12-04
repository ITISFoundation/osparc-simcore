from typing import Final

import yaml

from ..service_settings_labels import ComposeSpecLabelDict
from .string_substitution import SubstitutionsDict, TextTemplate

# Notes on below env var names:
# - SIMCORE_REGISTRY will be replaced by the url of the simcore docker registry
# deployed inside the platform
# - SERVICE_VERSION will be replaced by the version of the service
# to which this compos spec is attached
# Example usage in docker compose:
#   image: ${SIMCORE_REGISTRY}/${DOCKER_IMAGE_NAME}-dynamic-sidecar-compose-spec:${SERVICE_VERSION}

MATCH_SERVICE_VERSION = "${SERVICE_VERSION}"
MATCH_SIMCORE_REGISTRY = "${SIMCORE_REGISTRY}"
MATCH_IMAGE_START = f"{MATCH_SIMCORE_REGISTRY}/"
MATCH_IMAGE_END = f":{MATCH_SERVICE_VERSION}"


_MASKED_ENV_VALUE: Final[str] = "*******"


def mask_compose_spec_env(compose_spec_yaml: str) -> str:
    """Returns a copy of the compose spec safe for logging: every environment
    variable value is masked, keys are preserved. List-form entries without `=`
    reference the host environment and carry no value in the spec, so they are
    left unchanged.

    Compose specs sent to the dynamic-sidecar carry vendor secrets and per-node
    session variables (e.g. `OSPARC_API_KEY`) as literal environment values, so
    *all* env values must be masked: secret env names are operator-defined and
    cannot be detected by keyword heuristics.
    """
    try:
        spec: dict = yaml.safe_load(compose_spec_yaml)
    except yaml.YAMLError:
        # never echo back an unparsable (possibly secret-bearing) spec
        return _MASKED_ENV_VALUE

    if not isinstance(spec, dict):
        return _MASKED_ENV_VALUE

    services = spec.get("services")
    if not isinstance(services, dict):
        # unexpected shape: env locations are undefined, so fail closed
        return _MASKED_ENV_VALUE

    for service in services.values():
        if not isinstance(service, dict):
            continue
        environment = service.get("environment")
        if isinstance(environment, list):
            service["environment"] = [
                f"{key}={_MASKED_ENV_VALUE}"
                if isinstance(entry, str) and (key := entry.partition("=")[0]) != entry
                else entry
                for entry in environment
            ]
        elif isinstance(environment, dict):
            service["environment"] = {f"{key}": _MASKED_ENV_VALUE for key in environment}

    return yaml.safe_dump(spec)


def replace_env_vars_in_compose_spec(
    service_spec: ComposeSpecLabelDict,
    *,
    replace_simcore_registry: str,
    replace_service_version: str,
) -> str:
    """
    replaces all special env vars inside docker-compose spec
    returns a stringified version
    """

    content: str = yaml.safe_dump(service_spec)

    template = TextTemplate(content)
    substitutions = SubstitutionsDict(
        {
            "SERVICE_VERSION": replace_service_version,
            "SIMCORE_REGISTRY": replace_simcore_registry,
        }
    )
    resolved_content: str = template.safe_substitute(substitutions)

    return resolved_content
