# skilled

Skill-driven AI bot runtime that connects Telegram to an OpenAI-compatible LLM
through django-q2.

`skilled` provides the prompt library, inference configuration, concrete LLM
worker, and production runtime. Telegram transport and job orchestration come
from [`django-telegram-q2`](https://github.com/disafronov/django-telegram-q2).

> Skilled targets stable `django-telegram-q2==2.0.1` from PyPI.
> `django-telegram-q2` owns the compatibility constraints for the base stack
> (`django`, `django-q2`, `aiogram`, `cryptography`), so Skilled declares these
> packages as direct dependencies without duplicating their version ranges.

## Architecture

```text
Telegram → django-telegram-q2 → apps.inference → LLM
   ↑                                      │
   └──────────── response delivery ───────┘
```

The application-specific model is built from five concepts:

- **Skill** — reusable system-level instruction content.
- **Wrapper** — per-bot instruction wrapping its selected skill.
- **Provider** — OpenAI-compatible API endpoint and credentials.
- **Profile** — provider, model, temperature, and token settings.
- **Worker** — binds a Telegram bot to a profile and wrapper.

The external package owns `Bot`, `Job`, `IntakeBuffer`, webhook handling, Q2
schedules, processing lifecycle, and Telegram delivery. See its documentation
for pipeline behavior, retries, polling fallback, and package settings.

## Configuration

Copy `env.example` to `.env` and adjust it for the local environment. Important
application settings include:

| Variable | Default | Description |
| -------- | ------- | ----------- |
| `DJANGO_SECRET_KEY` | development value | Required strong secret in production |
| `FIELD_ENCRYPTION_KEY` | development value | AES-SIV key for encrypted credentials |
| `POLICY_FILE` | `policy.md` | Global system prompt appended to each request |
| `DATABASE_HOST` | `localhost` | PostgreSQL hostname |
| `DATABASE_NAME` | `database` | PostgreSQL database |
| `Q_WORKERS` | `2` | django-q2 worker count |

`env.example` documents the full runtime configuration, including settings
consumed by `django-telegram-q2`.

For `django-telegram-q2` 2.0.1, ACK reaction and intake debounce are
per-Bot settings (`Bot.ack_reaction`, `Bot.intake_debounce_seconds`), not
global environment variables. Existing installations should preserve their
previous global values (`🤔` and `10` seconds in Skilled defaults) on each Bot
after upgrade.

Providers, profiles, skills, wrappers, bots, and workers are configured through
the Django admin.

## Local development

```bash
# Start local PostgreSQL
docker compose up -d postgres

# Install dependencies and pre-commit hooks
make install

# Apply migrations
make migrate

# Run lint, tests, coverage, and dead-code checks
make all

# Start the development server and Q2 cluster
make run
```

`django-telegram-q2` is resolved from PyPI and pinned by `uv.lock`. TestPyPI
is not used currently; the commented-out TestPyPI index configuration in
`pyproject.toml` (`[tool.uv.sources]` + `[[tool.uv.index]]`) is kept for future
prerelease experiments.

Version constraints for the base stack (`django`, `django-q2`, `aiogram`,
`cryptography`) are delegated to `django-telegram-q2==2.0.1`, which declares
their compatible ranges. Skilled keeps these packages explicitly declared as
direct dependencies without its own version constraints, and `uv.lock` pins
the resolved versions. `aiogram` is declared because Skilled imports its public
API (`Update`, `SendMessage`/`SendDocument`, `BufferedInputFile`) directly.

## Docker

```bash
make docker-build
make docker-run
```

The production image runs migrations separately, then starts qcluster and
Gunicorn through `manage.py start`. Git remains available in the builder stage
for dependencies installed directly from Git repositories.
`compose.yml` supplies local infrastructure and is not a production deployment
definition.

## Health checks

| Endpoint | Purpose |
| -------- | ------- |
| `/health/liveness/` | Process is running |
| `/health/readiness/` | Process can reach the database |

The Docker image uses the readiness endpoint for `HEALTHCHECK`.

## Upgrading to django-telegram-q2 2.0.1

This is a breaking upstream migration. Before deploying code that uses
`django-telegram-q2==2.0.1`:

1. Quiesce intake and drain outstanding processing/delivery jobs.
2. Stop all application instances (web + qcluster).
3. Back up the database.
4. Archive or delete existing `telegram_job` and `telegram_intakebuffer`
   records. Upstream 2.0 migrations require empty pipeline tables for
   incompatible schema changes (native aiogram payloads, attachment/method
   output, subscriber FIFO fields, ACK/cleanup stages, bot identity fields).
5. Deploy the updated application and run Django migrations.
6. Configure per-Bot `ack_reaction` and `intake_debounce_seconds` in Django
   admin (Skilled previous defaults: `🤔`, `10`).
7. Start the application and allow upstream bot identity confirmation
   (`getMe`) to complete before expecting intake.

All existing application configuration/relationships are preserved (Bot, Worker,
Provider, Profile, Skill, Wrapper). No destructive Skilled migration deletes
those records.

Operational note: django-q2 task retry does not necessarily repeat the LLM call
after a Job has already reached a terminal processing state.

## Upgrading from the embedded engine

Earlier versions kept the Telegram pipeline under `engine/`. Migration
`apps.ops.0001_remove_legacy_engine_schedules` removes its obsolete managed Q2
schedules. `django-telegram-q2` creates its current schedules after migrations;
custom schedules are left intact.

## Project structure

```text
apps/
  inference/  — providers, profiles, concrete LLM worker and client
  library/    — skills and wrappers
  ops/        — health checks, process supervision and Q2 maintenance

config/       — Django settings, URLs and WSGI entrypoint
```

<!-- refactor: deps 3 -->
