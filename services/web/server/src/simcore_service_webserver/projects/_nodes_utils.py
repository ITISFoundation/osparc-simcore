from models_library.services import ServiceKey
from models_library.services_constants import FRONTEND_SERVICE_KEY_PREFIX
from models_library.services_regex import COMPUTATIONAL_SERVICE_KEY_RE
from models_library.services_resources import ServiceResourcesDict

from .exceptions import (
    InvalidContainerInResourcesSpecsError,
    InvalidImageInResourcesSpecsError,
)


def is_node_computational(service_key: ServiceKey) -> bool:
    return bool(COMPUTATIONAL_SERVICE_KEY_RE.fullmatch(f"{service_key}"))


def is_node_dynamic(service_key: ServiceKey) -> bool:
    return "/dynamic/" in service_key


def is_node_frontend(service_key: ServiceKey) -> bool:
    return f"{service_key}".startswith(FRONTEND_SERVICE_KEY_PREFIX)


def validate_new_service_resources(resources: ServiceResourcesDict, *, new_resources: ServiceResourcesDict) -> None:
    """validate new_resources can be applied on resources

    Raises:
        ProjectNodeResourcesInvalidError
    """

    # NOTE: ServiceResourcesDict is made of either {"container": {"image": "simcore/services/...", "resources":{}}}
    # or {"jupyter-smash": {"image": "simcore/services/...", "resources": {}}}
    # the docker container entries shall be contained in the current resources
    for container_name, container_resources in new_resources.items():
        if container_name not in resources:
            raise InvalidContainerInResourcesSpecsError(
                container_name=container_name, resource_keys=tuple(resources.keys())
            )
        # now check the image names fit
        if container_resources.image != resources[container_name].image:
            raise InvalidImageInResourcesSpecsError(
                image_name=container_resources.image,
                container_name=container_name,
                expected_image=resources[container_name].image,
            )
