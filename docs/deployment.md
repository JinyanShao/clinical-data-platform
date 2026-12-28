# Deployment guide

This guide describes how to run the API, Celery worker, PostgreSQL, Redis, and
optional Keycloak identity provider in local development or an internal
single-host environment using **synthetic data only**. It is not a certified
production or regulatory compliance runbook for real patient data.

## Implemented vs. external prerequisites

- **Implemented in this repository:** FastAPI service, Celery worker, Alembic
  migrations (`clinical_app` least-privilege grants and PostgreSQL RLS), OIDC
  JWT/JWKS verification, local Compose stacks, and optional local HL7 FHIR
  Validator integration.
- **Required from the operator outside local development:** TLS-terminating
  reverse proxy, managed secret storage, external/hardened Keycloak instance
  behind HTTPS, database backups/restore testing, encrypted storage, and
  monitoring/alerting.

## Prerequisites

- Docker Engine 26+ with Docker Compose v2
- For non-development deployments: a TLS reverse proxy fronting loopback port
  `127.0.0.1:8000`, an HTTPS Keycloak realm, and operator-managed secrets

Check the Compose installation:

```bash
docker compose version
docker compose config --quiet
```

## Local development environment

The base [`docker-compose.yml`](../docker-compose.yml) is configured for local
demonstrations only (`ENVIRONMENT=development`, `AUTH_MODE=api_key`, and
`ENABLE_DEMO_ADMIN_TOKEN=true` on `api` and `worker`):

```bash
docker compose up --build --wait
docker compose exec api python scripts/demo.py
docker compose exec api python scripts/verify_demo.py
```

If port `8000` is occupied, prefix the commands with `API_PORT=8001` (and
`API_URL=http://127.0.0.1:8001` for host-side calls).

Stop the local stack while keeping its volumes:

```bash
docker compose down
```

Discard the local PostgreSQL and Redis volumes as well:

```bash
docker compose down --volumes
```

## Environment contract

| Variable | Scope | Purpose |
| --- | --- | --- |
| `ENVIRONMENT` | `api`, `worker` | `development`, `staging`, or `production`; defaults to `production`. |
| `POSTGRES_DB` | `postgres` | Database name (default `clinical_data_platform`). |
| `POSTGRES_USER` | `postgres` | Database bootstrap / table-owner role (default `clinical`). |
| `POSTGRES_PASSWORD` | `postgres` | Password for `POSTGRES_USER`. |
| `MIGRATION_DATABASE_URL` | `migrate` / Alembic | Table-owner PostgreSQL URL used by Alembic (`alembic/env.py` prefers it over `DATABASE_URL`). |
| `DATABASE_URL` | `api`, `worker` | Runtime SQLAlchemy PostgreSQL URL. Outside local API-key demos, must connect as the non-owner `clinical_app` role. |
| `REDIS_URL` | `api`, `worker` | Celery broker and readiness dependency. |
| `AUTH_MODE` | `api`, `worker` | `oidc` (mandatory outside `development`) or `api_key` (`development` only). |
| `OIDC_ISSUER_URL` | `api`, `worker` (OIDC) | Keycloak realm issuer, e.g. `https://keycloak.example/realms/clinical`. |
| `OIDC_AUDIENCE` | `api`, `worker` (OIDC) | Expected JWT audience (default client ID `clinical-data-platform-api`). |
| `OIDC_JWKS_URL` | `api`, `worker` (OIDC, optional) | Explicit JWKS endpoint override (useful when container DNS differs from public issuer URL). |
| `ADMIN_API_KEY` | `api` (`development` `api_key` only) | Optional operator-supplied bootstrap token in development. |
| `ENABLE_DEMO_ADMIN_TOKEN` | `api` (`development` only) | Opt-in switch for the published local demo token; refused outside `development`. |
| `MAX_UPLOAD_BYTES` | `api` | Maximum HTTP request body size (default `10485760` = 10 MiB). |
| `FHIR_VALIDATOR_JAR` | `api`, `worker` (optional) | Read-only path to a vetted HL7 Validator JAR for reference FHIR validation. |
| `API_PORT` | Compose host | Host port mapped to API container port `8000` (default `8000`). |
| `KEYCLOAK_ADMIN_USERNAME`, `KEYCLOAK_ADMIN_PASSWORD`, `CLINICAL_APP_PASSWORD`, `KEYCLOAK_PORT` | `compose.identity.yml` | Local identity overlay credentials and port (stored in ignored `.env.identity.local`). |

Both `api` and `worker` run `Settings.validate()` at startup and fail fast if
`ENVIRONMENT` is invalid, `ENABLE_DEMO_ADMIN_TOKEN=true` is set outside
`development`, `AUTH_MODE=api_key` is set outside `development`, `DATABASE_URL`
is omitted outside `development`, or required OIDC settings are missing.

## Optional local Keycloak OIDC and non-owner RLS overlay

[`compose.identity.yml`](../compose.identity.yml) adds a local development
Keycloak instance importing [`deploy/keycloak/clinical-realm.json`](../deploy/keycloak/clinical-realm.json)
and switches `api` and `worker` to `AUTH_MODE=oidc` and the non-owner
`clinical_app` database role while keeping `migrate` on the table-owner role.

1. Create an ignored `.env.identity.local` file (`chmod 600 .env.identity.local`)
   with `KEYCLOAK_ADMIN_USERNAME`, `KEYCLOAK_ADMIN_PASSWORD`, and
   `CLINICAL_APP_PASSWORD`.
2. Start PostgreSQL and run migrations as the table owner so `clinical_app`
   and its least-privilege grants/RLS policies exist:

```bash
docker compose --env-file .env.identity.local -f docker-compose.yml -f compose.identity.yml run --rm migrate
```

3. Enable `LOGIN` and set the password for `clinical_app` (matching
   `CLINICAL_APP_PASSWORD` in `.env.identity.local`) using the database owner:

```bash
docker compose --env-file .env.identity.local -f docker-compose.yml -f compose.identity.yml \
  exec -T postgres psql -U clinical -d clinical_data_platform \
  -c "ALTER ROLE clinical_app LOGIN PASSWORD 'replace-with-clinical-app-password'"
```

4. Start the full identity/RLS stack (API and Keycloak bind to `127.0.0.1` only):

```bash
docker compose --env-file .env.identity.local -f docker-compose.yml -f compose.identity.yml up -d --build --wait
```

The checked-in Keycloak realm is loopback-only HTTP for local evaluation. Do
not reuse `start-dev`, HTTP endpoints, or wildcard loopback redirect URIs in
any shared or external deployment.

## Production-oriented Compose overlay

[`compose.production.yml`](../compose.production.yml) removes published
PostgreSQL and Redis host ports (`!reset []`), overrides `api.ports`
(`!override`) to bind only `127.0.0.1:${API_PORT:-8000}:8000`, disables the
demo token, and separates credentials across all four responsibilities:

- `postgres`: database bootstrap/admin credentials (`POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`)
- `migrate`: `MIGRATION_DATABASE_URL` (table owner, isolated via `!override` with no OIDC or runtime variables)
- `api` and `worker`: `DATABASE_URL` (non-owner `clinical_app` role), `REDIS_URL`, and OIDC settings

Setup flow:

1. Copy [`.env.production.example`](../.env.production.example) to an ignored
   `.env` file, replace every placeholder (percent-encoding URL special
   characters in passwords), and run `chmod 600 .env`.
2. Validate the merged Compose configuration:

```bash
docker compose --env-file .env -f docker-compose.yml -f compose.production.yml config --quiet
```

3. Start PostgreSQL and run migrations using `MIGRATION_DATABASE_URL`, then
   enable `LOGIN` on `clinical_app` with the password configured in
   `DATABASE_URL`:

```bash
docker compose --env-file .env -f docker-compose.yml -f compose.production.yml up -d postgres redis
docker compose --env-file .env -f docker-compose.yml -f compose.production.yml run --rm migrate
# Connect as POSTGRES_USER and execute:
# ALTER ROLE clinical_app LOGIN PASSWORD '<runtime-password-from-DATABASE_URL>';
```

4. Start `api` and `worker`, then verify readiness behind your TLS proxy:

```bash
docker compose --env-file .env -f docker-compose.yml -f compose.production.yml up -d --build --wait
curl --fail --silent --show-error http://127.0.0.1:8000/ready
```

Never point `api` or `worker` `DATABASE_URL` at a PostgreSQL superuser or table
owner, because those roles bypass PostgreSQL RLS. See [Security](security.md)
for the complete permission matrix and remaining hardening requirements.

## Optional HL7 FHIR validation

The Python application validates supported R4B resources with `fhir.resources`.
To additionally run the official HL7 Validator JAR locally without sending
clinical payloads to external services, mount an operator-vetted,
checksum-pinned JAR read-only into `api` and `worker` via an operator-owned
Compose override and set `FHIR_VALIDATOR_JAR`:

```yaml
services:
  api:
    volumes: ["/srv/clinical/fhir-validator.jar:/opt/fhir-validator.jar:ro"]
  worker:
    volumes: ["/srv/clinical/fhir-validator.jar:/opt/fhir-validator.jar:ro"]
```

Error/fatal OperationOutcome issues become import row errors; warnings remain
review material in worker logs.

## Upgrade and rollback

1. Back up PostgreSQL and record the running image digest.
2. Build or pull the target image.
3. Run `docker compose --env-file .env -f docker-compose.yml -f compose.production.yml run --rm migrate`.
4. Start `api` and `worker` with `up -d --wait`, check `/ready`, and run a
   smoke check against a non-production study.
5. If rollback is required, stop `api` and `worker`, restore the PostgreSQL
   backup, and redeploy the previous image digest. Review migration side
   effects before running an automatic `alembic downgrade`.

## Operations checklist

- Monitor `/health` for process liveness and `/ready` for PostgreSQL, Redis,
  and worker heartbeat readiness.
- Retain structured JSON logs from API and worker and alert on failed or
  repeatedly retried import jobs.
- Enforce TLS, request-size caps, and rate limits at the reverse proxy.
- Use encrypted volumes, least-privilege network rules, managed secrets, and
  documented retention and incident-response procedures.
