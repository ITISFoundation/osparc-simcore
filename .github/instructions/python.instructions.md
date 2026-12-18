---
description: "Use when editing Python: tooling, typing, documentation, imports and logging, retries, and Pydantic conventions for the version in .python-version."
applyTo: "**/*.py"
---

# Python instructions

Target the Python version in `.python-version`.

## Tooling

- Use `uv`, never bare `pip` or `pip-compile`. See
  [Python Dependencies](../../requirements/python-dependencies.md).
- Check a change with `pre-commit run --files <changed files>`, then
  `make mypy` and `make pylint` in the project directory. pre-commit covers
  ruff, pyright and file hygiene, not mypy or pylint.
- Fix lint findings rather than suppressing them. Add `# noqa` or
  `# pylint: disable=` only where a fix is not possible.

## Typing

- Use PEP 695 syntax for new type aliases and generics:
  `type SortField = Literal["name", "email"]`, `class EnvelopeE[ErrorT](BaseModel)`.
  Keep assignment-based aliases when the alias must be callable at runtime
  or carries Pydantic metadata. For example, `ProductName(...)` requires a
  callable alias. A `type` statement creates a non-callable alias and can alter
  generated schemas.
- Do not rewrite existing code solely to modernize syntax.
- Fully annotate parameters and return types of all functions and methods,
  including private helpers. Annotate class attributes and non-obvious values.
  `test_*` functions and methods are the one exception; see
  [Python test instructions](python-tests.instructions.md).
- Return a `NamedTuple` rather than a raw `tuple` when a function returns more
  than one value: the field names say which element is which at the call site,
  and the declaration is one class.
- Declare module-level constants as `NAME: Final[T] = value` with an explicit
  type, including private ones and constants in test modules. Document
  non-obvious constant rationale with `Final[Annotated[T, doc(...)]]` instead
  of a preceding comment. A module-level `ContextVar` counts as one: its name is
  never rebound even though its value changes per context, so declare it as
  `Final[Annotated[ContextVar[T], doc(...)]]`.

  ```python
  # wrong: the rationale sits in a comment above the constant
  # per-request timeout
  _MGMT_API_TIMEOUT_S: Final[int] = 10

  # right: the rationale travels with the declaration
  _MGMT_API_TIMEOUT_S: Final[Annotated[int, doc("per-request timeout")]] = 10
  ```

  Import `doc` from `annotated_types` and `Annotated`/`Final` from `typing`.

## Documentation

- Use `Annotated[..., doc(...)]` for non-obvious parameter or return semantics.
  Import `doc` with `from annotated_types import doc`.

## Imports and logging

- Follow [Python Coding Conventions](../../docs/coding-conventions.md).
- Import at module scope. Import locally only to avoid a verified cycle or defer
  an optional or expensive dependency. Explain the reason briefly.
- Match the containing package's import style. Use relative imports within a
  package and absolute imports across packages or services.
- Use f-strings, except in logging, which defers formatting:
  `logger.info("Processed %d users for %s", count, project_id)`.
- Use logging, not `print()`. If `print()` is unavoidable, add `# noqa: T201`
  and a reason.

### Logging secrets and presigned links

A log store is a lower-trust boundary than the process writing to it, and
default log levels are INFO or DEBUG.

- Do not log a whole model, settings object, or container/task payload: a dump
  renders every field, including credentials substituted at runtime. Log an
  allow-list `model_dump(include={...}, mode="json")` of identity fields, or
  keys and presence flags instead of values.
- A presigned URL is self-authenticating: its query string is the credential.
  Log only `url.path`, never the full URL, at any level.
- User-visible channels — published task/sidecar logs, progress and log-publishing
  callbacks, WebSocket messages — are logs too: same rules.
- Keep credentials in `SecretStr`/`SecretBytes`, which mask in both `repr` and
  `model_dump_json`. `SecretStr` does not protect a plain `str` field on the
  same model, so an allow-list dump must still exclude it.
- Before trusting a mask, verify it for the exact call used:
  `repr(obj)`, `str(obj)`, `model_dump()`, `model_dump_json()`, and
  `f"{obj=}"`.
- For a log-safety fix, add a `caplog` regression test asserting the secret or
  presigned query is absent and the identity fields are present. Run it with the
  old logging restored and confirm it fails. See
  `services/dask-sidecar/tests/unit/test_worker_logs.py`.

### Logging when handling exceptions

These rules apply to `logging.WARNING` and above.

- Log once, at the boundary where the stack stops unwinding: the last
  handler before a value is returned, a message-consumer callback, a
  background task, or best-effort cleanup. Do not log and re-raise
  elsewhere: each nested handler that logs the event adds a record for
  the same failure, so its count in the aggregator stops meaning
  anything and the useful line gets buried.
- To add context while propagating, pack it into a new exception and
  re-raise with `raise ... from err`. `OsparcErrorMixin` stores the
  constructor keywords as fields, `error_context()` returns them, and
  `create_troubleshooting_log_kwargs(...)` serializes them, so the
  context survives until the boundary logs it.

  ```python
  # wrong: logs here and again at every handler above
  except ConversationErrorNotFoundError as err:
      _logger.warning("conversation gone: %s", err)
      raise ChatbotAnswerError(conversation_id=conversation_id) from err

  # right
  except ConversationErrorNotFoundError as err:
      raise ChatbotAnswerError(
          conversation_id=conversation_id,
          last_message_id=message_id,
      ) from err
  ```

- Where the `WARNING`+ record *is* the boundary, it must be enough to
  follow up on without opening the code. Ask what is known here that
  will matter later: the identifiers locating the row, message or user,
  the values the decision depended on, and what to check first. Put
  those in `error_context` and `tip`, and use
  `create_troubleshooting_log_kwargs(...)` by default: it adds the
  exception type, string and cause chain, plus the `log_uid` and
  `log_oec` fields to search on. A bare
  `_logger.warning(f"failed: {err}")` gives nothing to follow up on.
- `_logger.exception(...)` adds the traceback, so use it at a boundary
  handling an unexpected error. Use `_logger.warning(...)` when the case
  is expected and handled and the cause chain is enough.
- A guard that returns early because there is nothing to do is not a
  warning: log it at `DEBUG` or `INFO`. Reserve `WARNING`+ for states an
  operator would act on. `log_catch(logger, reraise=True)` logs and
  re-raises: use it where the exception is meant to end there, not in
  place of a plain `raise`.

## Retries and async file access

- Use the `tenacity` library wherever retries are needed. Do not hand-write
  retry loops with `sleep`. Reuse existing policies in
  `servicelib.retry_policies` before defining new ones.
- Bound every retry with `stop_after_attempt` or `stop_after_delay`.
  Use `wait_exponential` or `wait_random_exponential` for remote calls.
  Retry only specific exceptions with `retry_if_exception_type`.
  Log retries with `before_sleep_log`.
- Use `aiofiles` for file access inside `async` code instead of blocking
  calls to `open()`, `Path.read_*()`, or `write_*()`.

## Pydantic, serialization, and configuration

- Use only Pydantic v2 APIs, such as `model_dump`, `model_validate`, `model_copy`,
  and `ConfigDict`.
- Declare field metadata in the annotation with `Annotated`, e.g.
  `value: Annotated[list[int], Field(default_factory=list)]`, rather than
  assigning `Field(...)` as the default (`value: list[int] = Field(...)`).
  This keeps the type self-contained, composes with validators, and is required
  when the default is a sentinel such as `DEFAULT_FACTORY`.
- For JSON payloads, use `model_dump_json()` to serialize Pydantic models.
  Use `json_dumps` and `json_loads` from `common_library.json_serialization`
  for all other data. Never double-serialize framework responses.
- Keep credentials in `SecretStr` or `SecretBytes`. Unwrap them only where the
  code needs the raw value. Never log them.
- Use `exclude_none=True` to omit `None` fields only when the endpoint's OpenAPI
  schema or event schema marks the field as optional. Otherwise, emit `null`.
  If the schema is unclear, ask before choosing.
- Use the local `create_from_envs()` pattern for settings backed by environment
  variables.
- Re-exported public model APIs use a typed, alphabetized
  `__all__: tuple[str, ...]`. Do not add a re-export layer solely for this.

## HTTP-service architecture

These rules apply when modifying HTTP service application code.

- Limit handlers to validating input, calling the service layer, and converting
  the result to a response.
- Put business rules and orchestration in services, and database access in
  repositories whose outputs are not HTTP-aware types.
- Use the service's existing client or gateway for outbound HTTP and RPC calls.
- Do not add layers to small local code solely to satisfy this pattern.

## Errors and user messages

These rules apply to domain errors and text exposed to API clients or end users.

- Extend the existing domain exception hierarchy; do not create a new one for
  an isolated internal error.
- Use `OsparcErrorMixin` and `error_context()` for structured context.
  Map endpoint-facing exceptions with the service's `ExceptionToHttpErrorMap` and
  `exception_handling_decorator`.
- Use `user_message(...)` for end-user text. See the [translation
  pipeline](../../scripts/i18n/README.md). Copy `_version` usage from nearby
  calls. Keep stable error codes separate from display messages.
- Never localize logs, metrics, tracing attributes, identifiers, or
  developer-facing exception context.
- Use `create_troubleshooting_log_kwargs(...)` and `log_context(...)` where the
  service already does.

## SQLAlchemy

These rules apply when writing or changing queries.

- Follow the package's session, transaction, and repository patterns.
- Use `EXISTS` or `NOT EXISTS` for membership and access checks that need no
  related columns. Use `sa.literal(1)` in the subquery. Do not combine `JOIN`
  and `GROUP BY` to remove duplicates in an existence check.
- Comment non-obvious query shapes with their semantic or performance reason.
- Use `create_ordering_clauses()` for dynamic sorting where the package already
  does.

## FastAPI

These rules apply when modifying application lifecycle or instrumentation code.

- Use lifespan management, not startup or shutdown event handlers.
- Compose lifespans with the service's `LifespanManager` and
  `create_app_lifespan(...)`. Preserve acquisition and teardown order.
  Write lifecycle functions as
  `async def _my_lifespan(app: FastAPI) -> AsyncIterator[State]`.
- Use `initialize_prometheus_instrumentation`, not
  `setup_prometheus_instrumentation`.

## Suppressions

- Use `# type: ignore[code]` only for a narrow typing limitation, with the most
  specific code and a reason when non-obvious.
- A module that re-exports names only inside `__all__` strings needs
  `# nopycln: file`, or pycln deletes the imports behind them. Write it on the
  line that closes the tuple, as
  `services/director-v2/src/simcore_service_director_v2/modules/db/tables.py`
  does:

  ```python
  __all__: tuple[str, ...] = (
      "comp_tasks",
      "projects_nodes",
  )  # nopycln: file
  ```

  On a line of its own, ERA001 (`found commented-out code`) reports it and the
  line then needs `# noqa: ERA001` as well. Ruff selects ERA001 repo-wide and
  ignores it under `tests/` and `pytest_simcore/`, so it reports in the `src`
  trees where these modules live.
