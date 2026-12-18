# pylint:disable=unused-argument
# pylint:disable=redefined-outer-name

from typing import Any

import pytest
from faker import Faker
from pytest_simcore.helpers.monkeypatch_envs import setenvs_from_dict
from pytest_simcore.helpers.typing_env import EnvVarsDict
from settings_library.utils_session import DEFAULT_SESSION_COOKIE_NAME
from simcore_service_director_v2.core.dynamic_services_settings import DynamicServicesSettings
from simcore_service_director_v2.models.dynamic_services_scheduler import SchedulerData
from simcore_service_director_v2.modules.dynamic_sidecar.docker_service_specs import (
    get_dynamic_proxy_spec,
)


@pytest.fixture
def mock_env(
    monkeypatch: pytest.MonkeyPatch,
    mock_env: EnvVarsDict,
    faker: Faker,
) -> EnvVarsDict:
    """Adds the S3 envs the base mock_env omits, required by DynamicServicesSettings"""
    return setenvs_from_dict(
        monkeypatch,
        envs={
            "S3_ACCESS_KEY": faker.pystr(),
            "S3_SECRET_KEY": faker.pystr(),
            "S3_REGION": faker.pystr(),
            "S3_BUCKET_NAME": faker.pystr(),
            "S3_ENDPOINT": faker.url(),
        },
    )


def test_dynamic_proxy_spec_does_not_forward_session_cookie_to_user_service(
    mock_env: EnvVarsDict,
    scheduler_data: SchedulerData,
    faker: Faker,
):
    settings = DynamicServicesSettings.create_from_envs()
    spec: dict[str, Any] = get_dynamic_proxy_spec(
        scheduler_data=scheduler_data,
        dynamic_services_settings=settings,
        dynamic_sidecar_network_id=faker.uuid4(),
        swarm_network_id=faker.uuid4(),
        swarm_network_name=faker.pystr(),
    )

    labels = spec["labels"]
    forward_auth = f"traefik.http.middlewares.{scheduler_data.proxy_service_name}-auth.forwardauth."
    assert {k for k in labels if k.startswith(forward_auth)} == {
        # Traefik must only authenticate against the web-server, never copy its
        # auth response (which may carry the session cookie) onto the request
        # forwarded to the user service
        f"{forward_auth}address",
        f"{forward_auth}trustForwardHeader",
    }
    assert labels[f"{forward_auth}address"] == f"{settings.WEBSERVER_AUTH_SETTINGS.api_base_url}/auth:check"

    # the auth middleware must remain attached to the router, else authentication is off
    router_middlewares = labels[f"traefik.http.routers.{scheduler_data.proxy_service_name}.middlewares"].split(",")
    assert f"{scheduler_data.proxy_service_name}-auth" in router_middlewares

    # the session cookie identifies the user on the platform and must not reach
    # any label consumed by Traefik when proxying to the user service
    assert not any(DEFAULT_SESSION_COOKIE_NAME in value for value in labels.values())
