---
description: Use when editing container boot scripts or CI shell helpers.
applyTo: '**/*.sh,**/*.bash'
---

# Shell script instructions

## Environment variables

- Do not print the environment. In a container boot script
  (`services/**/docker/boot.sh`) or a CI shell helper (`ci/**/*.bash`),
  never run `printenv`, `env`, or interpolate `$(env)`.
- The environment carries deployment credentials. `settings-library`
  declares them as `SecretStr` (`POSTGRES_PASSWORD`, `S3_ACCESS_KEY`,
  `S3_SECRET_KEY`), so a dump writes them in plaintext to container and
  CI logs, where they are retained and replicated.
- A names-only listing is also out. Variable names disclose deployment
  details, and stripping values by parsing `printenv` is unreliable: a
  value containing a newline emits continuation lines, and a
  line-oriented `cut`/`sed` over `KEY=VALUE` passes them through.
- Read configuration directly (`${FOO:-}`) instead of echoing it. To
  debug configuration, log the service's settings model in Python, where
  `SecretStr` fields render masked.
