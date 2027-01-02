---
description: "Use when changing aiohttp code in the web server or in packages/service-library: typed web.AppKey storage and the related aiohttp patterns."
applyTo: "**/packages/service-library/**/*.py,**/services/web/server/**/*.py"
---

# aiohttp instructions

These rules apply when modifying aiohttp code in the webserver or shared
service library.

- Use typed `web.AppKey` objects, not string keys, for application and request
  storage, with the most precise value type available:

  ```python
  SETTINGS_KEY: Final[web.AppKey[Settings]] = web.AppKey("settings", Settings)
  ```

- Follow the containing module's middleware, routing, and exception-handling
  patterns. Use `web.RouteTableDef()` where that is the local route convention.
