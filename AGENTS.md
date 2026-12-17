# Agent instructions

## General repository conventions

This repository is a monorepo of Python microservices and JavaScript frontends.
Use the Python version in the root [`.python-version`](.python-version) file.
Do not use syntax or standard-library features unavailable in that version.
Apply all instruction files whose `applyTo` patterns match the file you are
editing. Where matching instructions conflict, prefer the rule specific to
that file type or service over a general rule.

### Change discipline

- Keep changes focused on the requested behavior. Avoid unrelated refactors,
  formatting churn, or reordering.
- Change generated, vendored, or lock files only when the task requires it.
  Use the generation command documented in the file's header or the owning
  package or service's `README.md`.
- Do not add real secrets or credentials, including tokens and private keys,
  production endpoints, or environment-specific configuration to tracked files,
  fixtures, logs, or user-visible errors. Test fixtures may contain clearly
  synthetic credentials or credentials generated only for disposable local
  test resources. Never copy credentials from real environments into tests.

### Configuration

- Follow the [Environment Variables Guide](docs/env-vars.md) for
  configuration changes. Do not introduce ad hoc configuration mechanisms.
- When adding configuration, update validation, safe examples and defaults,
  deployment configuration, and tests as applicable.

### Tests and validation

- For behavior changes, add or update automated tests at the appropriate level.
  Use unit tests for pure logic, integration tests for database or service
  boundaries, API or contract tests for changed HTTP or message interfaces,
  component tests for frontend components, and end-to-end tests only for
  user-visible flows that span services. Prefer unit tests to slow integration
  or end-to-end tests.
- Prefer behavior-focused tests over tests coupled to private implementation.
  Avoid tautological assertions. Derive expected results from the required
  behavior or an independent reference, not by calling the implementation under
  test or copying its algorithm. Mock dependencies, not the behavior being
  tested. Checking only a mock's configured return value does not validate it.
- For a bug fix, add a regression test that fails before the fix and passes
  after it. If no such test is feasible, state the reason in the final chat
  response to the user under a heading named 'Validation'.
- Run the narrowest relevant validation available. Report which tests or checks
  you did not run and why.
- Before reporting validation, re-read every instruction file whose `applyTo`
  matches a file you changed and check its rules against the diff.
- Run `pre-commit run --files <changed files>` and fix all
  findings. Never commit with `--no-verify`. If a pre-commit hook fails, fix
  every finding; if a finding is in pre-existing code, follow the pre-existing
  violations rule below.
- If a hook fails on pre-existing violations in a touched file, verify that
  your diff introduces zero new violations (compare `ruff check` output
  against `git show HEAD:<file> | ruff check --stdin-filename <file> -`) and
  fix every newly introduced violation before committing.

### Writing

- Write in ASD-STE100 Simplified Technical English: short sentences, one idea
  each, active voice, no synonyms for variety, no idioms.
- Use the ubiquitous language of [`GLOSSARY.md`](GLOSSARY.md), in prose and in
  names. When a concept has no term there, add it with a definition first.
- Refer to a file that exists in this repository as a markdown link with its
  repo-root path. Keep globs, branch names, and paths that may not exist in
  backticks.

### Documentation

- [`GLOSSARY.md`](GLOSSARY.md) (repo root) is the domain glossary: terms, their
  definitions, and the synonyms to avoid, grouped by area. Definitions only, no
  implementation details.
- Prefer clear code over comments that repeat it. Write comments in plain,
  specific language about intent, constraints, or non-obvious behavior. Omit
  boilerplate, decorative headings, and step-by-step narration.
- Unslop every comment you add or touch before committing, per
  [`unslop`](.github/skills/unslop/SKILL.md): facts only, no evaluative adjectives,
  no narration, and no fact repeated between a header and an inline comment.
- Update docs when a change affects public APIs, configuration, developer
  workflows, deployment, or user-visible behavior.
- Keep docs concise. Link to existing explanations rather than copying them.
  Retain brief local context where needed to understand or use the code.

### Git workflow

- Commit locally and stop. Do not push, force-push, create pull requests, or
  resolve review threads unless explicitly asked.
- Address code-review comments in new commits prefixed with the reviewer's handle
  (e.g. `@<reviewer> review: fix ...`), never by amending the reviewed commit, so
  reviewers can see the incremental fix and identify responses to their reviews.
- Create pull requests as drafts unless explicitly told otherwise. If intent
  is unclear, ask.
- Never push to `renovate/*` branches. Fix a failing Renovate pull request as
  described in
  [docs/renovate.md](docs/renovate.md#fixing-a-failing-renovate-pull-request).
- Creating or updating a pull request, its title or its description: use the
  [`write-pull-request`](.github/skills/write-pull-request/SKILL.md) skill.

### Ordering

- Insert new entries into hand-maintained unordered lists in alphabetical
  position. Do not reorder existing entries. Preserve order that affects
  behavior, such as precedence, dependencies, registration, or initialization.
- Use the configured formatter, linter, or generator to sort entries only when
  it sorts without reordering existing entries; otherwise insert new entries
  manually in alphabetical position.

## Scoped Instructions

Detailed rules live in `.github/instructions/`, matched to files by `applyTo`
globs. Read every file whose `applyTo` pattern matches what you are editing:

- [Python instructions](.github/instructions/python.instructions.md)
- [Python test instructions](.github/instructions/python-tests.instructions.md)
- [aiohttp instructions](.github/instructions/aiohttp.instructions.md)
- [Frontend Node tests](.github/instructions/frontend-tests.instructions.md)
- [Web-server instructions](.github/instructions/services-webserver.instructions.md)
- [Web-server OpenAPI spec stubs](.github/instructions/web-server-openapi.instructions.md)
- [Requirements file conventions](.github/instructions/requirements.instructions.md)
- [Makefile authoring conventions](.github/instructions/makefiles.instructions.md)
- [GitHub workflow instructions](.github/instructions/github-workflows.instructions.md)
- [Helmfile Go templates](.github/instructions/helmfile-go-templates.instructions.md)
- [Simcore service chart](.github/instructions/simcore-service-chart.instructions.md)
- [Kubernetes (helmfile, values, kind)](.github/instructions/kubernetes.instructions.md)
- [JavaScript](.github/instructions/node.instructions.md)
- [Shell scripts](.github/instructions/shell.instructions.md)

## graphify

For any question about this repo's architecture, structure, components, or how
to add/modify/find code, your first action should be
`graphify query "<question>"` when `graphify-out/graph.json` exists. Use
`graphify path "<A>" "<B>"` for relationship questions and
`graphify explain "<concept>"` for focused-concept questions. These return a
scoped subgraph, usually much smaller than the full report or raw grep output.

Triggers: "how do I...", "where is...", "what does ... do",
"add/modify a `<component>`", "explain the architecture", or anything that
depends on how files or classes relate.

If `graphify-out/wiki/index.md` exists, use it for broad navigation. Read
`graphify-out/GRAPH_REPORT.md` only for broad architecture review or when
query/path/explain do not surface enough context. Only read source files when
(a) modifying/debugging specific code, (b) the graph lacks the needed detail,
or (c) the graph is missing or stale.

If `graphify-out/graph.json` is missing or stale, do not use graphify commands;
read the relevant source files directly and tell the user the graph needs to be
built or updated with `/graphify` in Copilot Chat.
