---
description: "Use when editing the web server service in services/web/server: database access layering and validated identifiers."
applyTo: "**/services/web/server/**/*.py"
---

# Web-server instructions

## Related documents

- Read [DESIGN.md](../../services/web/server/docs/DESIGN.md) before designing
  endpoint structure, response models, or service composition. It defines the
  architecture, domain layers, and design invariants.
- Read [TESTS.md](../../services/web/server/docs/TESTS.md) before designing test
  fixtures or endpoint tests. It defines the testing invariants.

## Database access layering

- Database imports (`sqlalchemy`, `simcore_postgres_database`, and other
  DB-session details) belong only in the data-access layer
  (`_repository.py`, `db/` modules). The controller and service layers must not
  import them.
- The only database types a service layer may receive are `AsyncConnection` and
  `AsyncEngine`, passed in explicitly. Everything else about the database stays
  behind the repository.

## Validated identifiers

- Client-supplied identifiers must arrive as validated types
  (`ClientSessionID`, `ProjectID`, `UserID`, ... from `models_library` or the
  service's `models.py`), never as bare `str`: declare them so in request
  body/query/path models and in the socket handshake, and keep the validated
  type in the signatures the value flows through so it is never re-widened to
  `str`.
- Never interpolate an unvalidated client value into a composed key (Redis
  session keys, socket rooms, paths): a value holding the key separators
  (`:`/`=`) is written but cannot be decoded back.
