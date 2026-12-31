"""scheduled maintenance information sourced from Atlassian Statuspage"""

import logging

from aiohttp import web

from ..application_setup import ModuleCategory, app_setup_func
from ._client import cleanup_statuspage_client, setup_statuspage_client

_logger = logging.getLogger(__name__)


@app_setup_func(
    __name__,
    ModuleCategory.ADDON,
    settings_name="WEBSERVER_STATUSPAGE",
    logger=_logger,
)
def setup_statuspage(app: web.Application):
    app.on_startup.append(setup_statuspage_client)
    app.on_cleanup.append(cleanup_statuspage_client)
