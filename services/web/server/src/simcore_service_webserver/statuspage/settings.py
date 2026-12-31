from aiohttp import web
from pydantic import AnyUrl, SecretStr
from settings_library.base import BaseCustomSettings

from ..application_keys import APP_SETTINGS_APPKEY


class StatuspageSettings(BaseCustomSettings):
    # org-level API token (https://manage.statuspage.io -> API info), shared by all pages
    STATUSPAGE_API_TOKEN: SecretStr
    STATUSPAGE_API_URL: AnyUrl = AnyUrl("https://api.statuspage.io/v1")


def get_plugin_settings(app: web.Application) -> StatuspageSettings:
    settings = app[APP_SETTINGS_APPKEY].WEBSERVER_STATUSPAGE
    assert settings, "plugin.setup_statuspage not called?"  # nosec
    assert isinstance(settings, StatuspageSettings)  # nosec
    return settings
