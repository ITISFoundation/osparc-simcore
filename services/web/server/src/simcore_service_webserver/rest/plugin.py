"""Restful API

- Loads and validates openapi specifications (oas)
- Adds check and diagnostic routes
- Activates middlewares

"""

import logging

from aiohttp import web
from servicelib.aiohttp.rest_middlewares import (
    envelope_middleware_factory,
    error_middleware_factory,
)
from swagger_ui import api_doc  # type: ignore

from .._meta import API_VTAG
from ..application_setup import ModuleCategory, app_setup_func
from ..locale import locale_middleware
from ..security.plugin import setup_security
from . import _handlers
from ._handlers import _MAINTENANCE_CACHE_APPKEY, _MAINTENANCE_FETCH_LOCKS_APPKEY
from ._utils import get_openapi_specs_path
from .healthcheck import HEALTHCHECK_APPKEY, HealthCheck
from .settings import RestSettings, get_plugin_settings

_logger = logging.getLogger(__name__)


@app_setup_func(
    "simcore_service_webserver.rest",
    ModuleCategory.ADDON,
    settings_name="WEBSERVER_REST",
    logger=_logger,
)
def setup_rest(app: web.Application):
    settings: RestSettings = get_plugin_settings(app)

    setup_security(app)

    spec_path = get_openapi_specs_path(api_version_dir=API_VTAG)

    app[HEALTHCHECK_APPKEY] = HealthCheck(app)
    _logger.debug("Setup %s", f"{app[HEALTHCHECK_APPKEY]=}")

    # scheduled maintenance fetched from Statuspage, cached per page id
    app[_MAINTENANCE_CACHE_APPKEY] = {}
    app[_MAINTENANCE_FETCH_LOCKS_APPKEY] = {}

    # basic routes
    app.add_routes(_handlers.routes)

    # middlewares
    # NOTE: using safe get here since some tests use incomplete configs
    app.middlewares.extend(
        [
            error_middleware_factory(api_version=API_VTAG),
            envelope_middleware_factory(api_version=API_VTAG),
            locale_middleware,
        ]
    )

    # Adds swagger doc UI
    #  - API doc at /dev/doc (optional, e.g. for testing since it can be heavy)
    #  - NOTE: avoid /api/* since traeffik uses for it's own API
    #
    _logger.debug("OAS loaded from %s ", spec_path)
    if settings.REST_SWAGGER_API_DOC_ENABLED:
        api_doc(
            app=app,
            url_prefix="/dev/doc",
            config_path=str(spec_path),
            title="Web-API doc",
        )


__all__: tuple[str, ...] = ("setup_rest",)
