# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable
from typing import Final

import pytest
from pytest_simcore.helpers.monkeypatch_envs import setenvs_from_dict
from pytest_simcore.helpers.typing_env import EnvVarsDict
from servicelib.aiohttp.application import create_safe_application
from servicelib.aiohttp.application_setup import is_setup_completed
from servicelib.tracing import TracingConfig
from simcore_service_webserver._meta import APP_NAME
from simcore_service_webserver.application import create_application
from simcore_service_webserver.application_settings import ApplicationSettings, setup_settings
from simcore_service_webserver.statuspage._client import (
    STATUSPAGE_CLIENT_APPKEY,
    StatuspageClient,
    cleanup_statuspage_client,
    setup_statuspage_client,
)
from simcore_service_webserver.statuspage.plugin import setup_statuspage

_STATUSPAGE_API_TOKEN: Final[str] = "synthetic-statuspage-token-do-not-log"  # noqa: S105


@pytest.fixture
def mock_env_statuspage(
    monkeypatch: pytest.MonkeyPatch,
    mock_webserver_service_environment: EnvVarsDict,
) -> EnvVarsDict:
    return mock_webserver_service_environment | setenvs_from_dict(
        monkeypatch,
        {"STATUSPAGE_API_TOKEN": _STATUSPAGE_API_TOKEN},
    )


def test_statuspage_addon_is_installed_by_the_application_factory(mock_env_statuspage: EnvVarsDict):
    # an add-on left out of create_application is never setup, and /scheduled_maintenance
    # would then always answer "no maintenance"
    settings = ApplicationSettings.create_from_envs()
    tracing_config = TracingConfig.create(service_name=APP_NAME, tracing_settings=settings.WEBSERVER_TRACING)
    app = create_application(tracing_config=tracing_config)

    assert is_setup_completed(setup_statuspage.metadata()["module_name"], app)


async def test_setup_statuspage_registers_lifecycle_hooks_and_client(
    mock_env_statuspage: EnvVarsDict,
):
    app = create_safe_application()
    setup_settings(app)
    setup_statuspage(app)

    assert is_setup_completed(setup_statuspage.metadata()["module_name"], app)
    assert setup_statuspage_client in app.on_startup
    assert cleanup_statuspage_client in app.on_cleanup

    await setup_statuspage_client(app)
    assert isinstance(app[STATUSPAGE_CLIENT_APPKEY], StatuspageClient)

    await cleanup_statuspage_client(app)
