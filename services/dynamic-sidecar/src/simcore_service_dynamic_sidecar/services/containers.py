import logging
from typing import Any

from aiodocker import DockerError
from common_library.errors_classes import OsparcErrorMixin
from common_library.json_serialization import json_loads
from fastapi import FastAPI
from models_library.api_schemas_directorv2.dynamic_services import ContainersComposeSpec
from models_library.api_schemas_dynamic_sidecar.containers import (
    ActivityInfo,
    ActivityInfoOrNone,
)
from models_library.utils.docker_compose import mask_compose_spec_env
from pydantic import TypeAdapter, ValidationError
from servicelib.container_utils import (
    ContainerExecCommandFailedError,
    ContainerExecContainerNotFoundError,
    ContainerExecTimeoutError,
    run_command_in_container,
)

from ..core.docker_utils import docker_client
from ..core.settings import ApplicationSettings
from ..core.validation import (
    ComposeSpecValidation,
    get_and_validate_compose_spec,
    parse_compose_spec,
)
from ..models.shared_store import SharedStore
from ..modules.mounted_fs import MountedVolumes
from ..modules.user_services_tracing import is_user_services_tracing_enabled
from .container_restart_lock import container_restart_locked

_logger = logging.getLogger(__name__)


async def create_compose_spec(
    app: FastAPI,
    *,
    containers_compose_spec: ContainersComposeSpec,
) -> None:
    settings: ApplicationSettings = app.state.settings
    shared_store: SharedStore = app.state.shared_store
    mounted_volumes: MountedVolumes = app.state.mounted_volumes

    async with shared_store:
        compose_spec_validation: ComposeSpecValidation = await get_and_validate_compose_spec(
            settings=settings,
            compose_file_content=containers_compose_spec.docker_compose_yaml,
            mounted_volumes=mounted_volumes,
            is_user_services_tracing_enabled=is_user_services_tracing_enabled(app),
        )
        shared_store.compose_spec = compose_spec_validation.compose_spec
        shared_store.container_names = compose_spec_validation.current_container_names
        shared_store.original_to_container_names = compose_spec_validation.original_to_current_container_names

    assert shared_store.compose_spec  # nosec

    _logger.info("Validated compose-spec:\n%s", mask_compose_spec_env(shared_store.compose_spec))


def _format_result(container_inspect: dict[str, Any], *, only_status: bool) -> dict[str, Any]:
    if only_status:
        container_state = container_inspect.get("State", {})

        # pending is another fake state use to share more information with the frontend
        return {
            "Status": container_state.get("Status", "pending"),
            "Error": container_state.get("Error", ""),
        }

    return container_inspect


async def containers_docker_inspect(app: FastAPI, *, only_status: bool) -> dict[str, Any]:
    container_restart_lock = container_restart_locked(app)
    shared_store: SharedStore = app.state.shared_store

    async with container_restart_lock, docker_client() as docker:
        container_names = shared_store.container_names

        results = {}
        for container in container_names:
            container_instance = await docker.containers.get(container)
            container_inspect = await container_instance.show()
            results[container] = _format_result(container_inspect, only_status=only_status)

        return results


async def get_containers_activity(app: FastAPI) -> ActivityInfoOrNone:
    """Returns activity details, or ``None`` when inactivity detection is unavailable.

    Returning ``None`` is intentional: the caller (director-v2) interprets it as
    "service is inactive", so project auto-shutdown is not blocked. This fail-open
    behavior applies when activity cannot be determined (misconfiguration, command
    failure, or unparsable command output).
    """

    settings: ApplicationSettings = app.state.settings
    shared_store: SharedStore = app.state.shared_store

    inactivity_command = settings.DY_SIDECAR_CALLBACKS_MAPPING.inactivity
    if inactivity_command is None:
        return None

    container_name = inactivity_command.service

    resolved_container_name = shared_store.original_to_container_names.get(container_name)
    if resolved_container_name is None:
        # NOTE: guards against misconfigured services where inactivity.service
        # does not match any service in the compose spec (e.g. "container" used
        # instead of the actual compose service name). New services are caught
        # at publish time by ooil validation; this handles existing services.
        _logger.warning(
            "Inactivity command references service '%s' but it is not found "
            "in original_to_container_names=%s. Check metadata.",
            container_name,
            shared_store.original_to_container_names,
        )
        return None

    try:
        inactivity_response = await run_command_in_container(
            resolved_container_name,
            command=inactivity_command.command,
            timeout=inactivity_command.timeout,
        )
    except (
        ContainerExecContainerNotFoundError,
        ContainerExecCommandFailedError,
        ContainerExecTimeoutError,
        DockerError,
    ):
        _logger.warning(
            "Could not run inactivity command '%s' in container '%s' (resolved='%s')",
            inactivity_command.command,
            container_name,
            resolved_container_name,
            exc_info=True,
        )
        return None

    try:
        return TypeAdapter(ActivityInfo).validate_json(inactivity_response)
    except ValidationError:
        _logger.warning(
            "Could not parse command result '%s' as '%s'",
            inactivity_response,
            ActivityInfo.__name__,
            exc_info=True,
        )

    return None


class BaseGetNameError(OsparcErrorMixin, RuntimeError):
    pass


class InvalidFilterFormatError(BaseGetNameError):
    msg_template: str = "Provided filters, could not parsed {filters}"


class MissingDockerComposeDownSpecError(BaseGetNameError):
    msg_template: str = "No spec for docker compose down was found"


class ContainerNotFoundError(BaseGetNameError):
    msg_template: str = "No container found for network={network_name} and exclude={exclude}"


async def get_containers_name(app: FastAPI, *, filters: str) -> str | dict[str, Any]:
    """
    Searches for the container's name given the network
    on which the proxy communicates with it.
    Supported filters:
        network: matches against the exact network name
            assigned to the container; `will include`
            containers
        exclude: matches if contained in the name of the
            container; `will exclude` containers
    """
    shared_store: SharedStore = app.state.shared_store

    filters_dict: dict[str, str] = json_loads(filters)
    if not isinstance(filters_dict, dict):
        raise InvalidFilterFormatError(filters=filters_dict)
    network_name: str | None = filters_dict.get("network")
    exclude: str | None = filters_dict.get("exclude")

    stored_compose_content = shared_store.compose_spec
    if stored_compose_content is None:
        raise MissingDockerComposeDownSpecError

    compose_spec = parse_compose_spec(stored_compose_content)

    container_name = None

    spec_services = compose_spec["services"]
    for service in spec_services:
        service_content = spec_services[service]
        if network_name in service_content.get("networks", {}):
            if exclude is not None and exclude in service_content["container_name"]:
                # removing this container from results
                continue
            container_name = service_content["container_name"]
            break

    if container_name is None:
        raise ContainerNotFoundError(network_name=network_name, exclude=exclude)

    return f"{container_name}"


class ContainerIsMissingError(OsparcErrorMixin, RuntimeError):
    msg_template: str = "No container='{container_id}' was found in started_containers='{container_names}'"


async def inspect_container(
    app: FastAPI,
    *,
    container_id: str,
) -> dict[str, Any]:
    """Returns information about the container, like docker inspect command"""
    shared_store: SharedStore = app.state.shared_store

    container_names = shared_store.container_names
    if container_id not in container_names:
        _logger.warning(
            "No container='%s' was found in started_containers='%s'",
            container_id,
            container_names,
        )
        raise ContainerIsMissingError(container_id=container_id, container_names=container_names)

    async with docker_client() as docker:
        container_instance = await docker.containers.get(container_id)
        inspect_result: dict[str, Any] = await container_instance.show()
        return inspect_result
