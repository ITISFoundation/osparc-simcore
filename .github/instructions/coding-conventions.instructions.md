---
description: "Use when editing any code file, for language-independent rules on naming, comments and documentation, and secrets. Complements the per-language instructions."
applyTo: "**/*.py,**/*.pyi,**/*.js,**/*.cjs,**/*.mjs,**/*.jsx,**/*.ts,**/*.tsx,**/*.json5,**/*.sql,**/*.html,**/*.css,**/*.sh,**/*.bash,**/*.go,**/*.rs,**/Dockerfile,**/Makefile,**/*.mk"
---

# Coding conventions

Language-independent rules for code files. Follow them together with the
per-language instructions; where those add language-specific detail, follow both:

- [Python](python.instructions.md)
- [JavaScript](javascript.instructions.md)
- [Shell scripts](shell.instructions.md)
- [Makefiles](makefiles.instructions.md)

## Naming and terminology

- Prefer clear names, types, and small functions over comments.
- Name things with the terms defined in [`GLOSSARY.md`](../../GLOSSARY.md):
  modules, classes, functions, parameters, docstrings, comments. A concept the
  glossary does not define is a gap — add the term there with a one or two
  sentence definition and its `_Avoid_` synonyms, then use that word here. Do
  not coin a synonym for a term it already defines.
- Optionally cite the section from the docstring of a public type whose
  meaning the glossary defines if it clarifies the context, e.g.
  `See GLOSSARY.md § Chatbot Support Conversation.`

## Comments and documentation

- Write code instead of a comment that repeats it. Where a comment is needed,
  state intent, a constraint, or non-obvious behavior in plain, specific
  language. Omit boilerplate and decorative headings.
- Document in docstrings only public or non-obvious behavior: contracts, side
  effects, invariants, concurrency constraints. Reserve the `Raises:` section
  for domain exceptions callers must handle.
- Rationale for a function, fixture, or test belongs in its docstring, not in
  a `# NOTE:` comment.
- Do not narrate bug history, incident stories, or step-by-step process in
  comments; a single factual sentence about the constraint is enough.
- Unslop every comment you add or touch before committing, per
  [`unslop`](../../.github/skills/unslop/SKILL.md): facts only, no evaluative
  adjectives, and no fact repeated between a header and an inline comment.
- Do not merge `TODO:` or `FIXME:` markers; the linters flag them (ruff
  `FIX002`). Record an accepted compromise in the wiki instead, per the
  project's general instructions.

## Secrets in code

- Do not add real secrets or credentials, including tokens and private keys,
  production endpoints, or environment-specific configuration to tracked files,
  fixtures, logs, or user-visible errors. Test fixtures may contain clearly
  synthetic credentials or credentials generated only for disposable local
  test resources. Never copy credentials from real environments into tests.
