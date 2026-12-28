# Clinical Data Platform

FHIR-oriented backend platform for validated clinical-data ingestion, provenance, controlled access, and asynchronous processing.

The repository is a working backend service for synthetic clinical-research data. It is not a FHIR server and makes no clinical-use or regulatory-compliance claim.

## What the platform handles

- **Studies** — research-study metadata, access grants, and subject enrolment.
- **Subjects and clinical records** — patients, encounters, and observations, identified by `(source_namespace, external_id)` rather than a bare source ID.
- **Ingestion and processing** — CSV and scoped FHIR Bundle imports run as idempotent background jobs with per-record results.
- **Provenance** — source rows are retained as append-only records of creation and re-assertion.
- **Access boundaries** — API roles and study assignments govern reads; PostgreSQL RLS provides a second boundary for runtime connections.

## System overview

```mermaid
flowchart LR
    Client["Client or data source"] --> API["FastAPI API"]
    API --> Auth["OIDC/JWKS or development API key"]
    API --> DB[("PostgreSQL")]
    API --> Queue[("Redis")]
    Queue --> Worker["Celery worker"]
    Worker --> Import["CSV / FHIR import pipeline"]
    Import --> DB
    DB --> Provenance["Source records and audit log"]
    Keycloak["Keycloak"] --> Auth
```

The API stores an import job before it is dispatched. The worker owns parsing and persistence, so an upload request does not need to remain open while records are processed.

## Core workflows

1. **Create a study.** An administrator creates a `ResearchStudy`, creates or binds users, grants study access, and enrols patients as research subjects.
2. **Import clinical data.** CSV or a FHIR Bundle is accepted as an `ImportJob`. The idempotency key incorporates payload, target study, and namespace.
3. **Validate and process.** CSV rows or supported FHIR resources are normalized. Invalid entries become import errors without discarding valid entries; jobs finish as `completed`, `partial`, or `failed`.
4. **Track provenance.** Each persisted resource is linked to a source row and import job. Re-importing a known resource records a re-assertion instead of overwriting history.
5. **Query or export.** The API exposes clinical resources, jobs, source records, provenance, and audit records within the caller's study boundary. This repository currently exposes query APIs; it does not provide a bulk export format.

## Data model

```mermaid
erDiagram
    RESEARCH_STUDY ||--o{ RESEARCH_SUBJECT : enrols
    PATIENT ||--o{ RESEARCH_SUBJECT : participates
    USER ||--o{ STUDY_ACCESS : receives
    RESEARCH_STUDY ||--o{ STUDY_ACCESS : grants
    PATIENT ||--o{ ENCOUNTER : has
    PATIENT ||--o{ OBSERVATION : has
    ENCOUNTER ||--o{ OBSERVATION : contextualises
    RESEARCH_STUDY ||--o{ IMPORT_JOB : targets
    IMPORT_JOB ||--o{ SOURCE_RECORD : records
    IMPORT_JOB ||--o{ IMPORT_ERROR : reports
```

`Patient`, `Encounter`, and `Observation` carry a namespaced source identity. `ResearchSubject` is the boundary between a patient and a study; it is intentionally separate from the patient record. `SourceRecord` preserves the source payload and its import context, while `AuditLog` records administrative and write actions.

## API and background processing

FastAPI serves the REST API and OpenAPI documentation at `/docs`. The main API groups are:

- clinical resources: patients, encounters, observations;
- research studies, subject enrolment, and access grants;
- CSV/FHIR import submission, import status, row errors, and source records;
- provenance, audit logs, liveness, and readiness.

Celery workers consume jobs through Redis. PostgreSQL stores domain records, job state, provenance, and audit data. Alembic owns schema migrations. Import processing uses transactional persistence and retry-aware job transitions.

## Security and isolation

- **Implemented authentication:** Local development supports API keys (`AUTH_MODE=api_key`) with an opt-in bootstrap token. Non-development environments require `AUTH_MODE=oidc`, validating Keycloak JWTs locally against cached JWKS keys with exactly one realm role (`admin`, `researcher`, or `auditor`) and syncing users by immutable `sub`.
- **Consistent authorization:** API routes group roles into `admin`, `clinical_reader` (`admin` + `researcher`), `audit_reader` (`admin` + `auditor`), and `provenance_reader` (all three). Researchers are study-scoped via `StudyAccess` and `ResearchSubject`; auditors read import reports, provenance, and audit logs platform-wide without write access and are denied direct clinical-table reads at the API, service, and PostgreSQL RLS layers.
- **Database role separation:** Schema migrations run as the table owner (`MIGRATION_DATABASE_URL`), while runtime API and worker processes connect as the non-owner `clinical_app` role (`DATABASE_URL`) with least-privilege table grants (append-only `audit_logs`, no access to `alembic_version`) and forced transaction-local PostgreSQL RLS.

RLS does not protect connections using a PostgreSQL superuser or table owner. See [Security](docs/security.md) for the complete permission matrix and [Deployment guide](docs/deployment.md) before configuring OIDC/RLS outside the local demo stack.

## Running locally

### Local development demo (`api_key` mode)

Docker Compose is the shortest path for a synthetic local demo:

```bash
docker compose up --build --wait
docker compose exec api python scripts/demo.py
docker compose exec api python scripts/verify_demo.py
```

Open [http://localhost:8000/docs](http://localhost:8000/docs). The default stack uses synthetic data and the development-only `demo-admin-token`. If port `8000` is occupied, set `API_PORT=8001`.

### Optional local Keycloak OIDC + `clinical_app` RLS stack

Follow the step-by-step sequence in [Deployment guide](docs/deployment.md) to run `compose.identity.yml` with an ignored `.env.identity.local`, enable `LOGIN` on `clinical_app` after migrations, and bind both API and Keycloak to `127.0.0.1`.

### Deployment prerequisites

`compose.production.yml` and `.env.production.example` illustrate credential separation (`POSTGRES_USER` / `MIGRATION_DATABASE_URL` vs. runtime `clinical_app` `DATABASE_URL`) and loopback-only API binding, but real deployments still require operator-managed TLS termination, hardened Keycloak, secret management, encrypted backups, and monitoring.

## Testing

The regular suite uses SQLite and eager Celery execution for fast unit and API coverage. It exercises imports, validation, authorization, job state transitions, and FHIR parsing.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -c requirements.lock -e '.[dev]'
.venv/bin/ruff check .
.venv/bin/pytest -q -m 'not integration'
```

Integration tests use Testcontainers to run PostgreSQL, Redis, and a Celery worker. They cover migrations, PostgreSQL constraints/JSONB, broker-backed imports, and RLS visibility under `clinical_app`.

```bash
.venv/bin/python -m pytest -q -m integration --with-containers
```

GitHub Actions runs linting, tests, migration checks, image builds, SBOM generation, and image vulnerability scanning.

## Current limitations

- The importer supports `Patient`, `Encounter`, `Observation`, and `ResearchStudy`, not the full FHIR resource model or FHIR REST/search surface.
- `fhir.resources` validates supported resource structure. The optional local HL7 Validator adapter is not a complete terminology service; profile and terminology policies remain operator responsibilities.
- Import payloads are stored in PostgreSQL and read into memory on upload; object storage, streaming uploads, retention workflows, and malware scanning are not implemented.
- OIDC, least-privilege `clinical_app` grants, and forced PostgreSQL RLS are implemented, but the checked-in Compose files remain reference/local configurations rather than a turnkey production deployment. Real environments require TLS, managed secrets, a hardened Keycloak deployment, backups, rate limiting, and operational monitoring.
- There is no bulk export API, web UI, clinical adoption, or regulatory/medical certification claim.

## Repository structure

```text
app/clinical_data_platform/  API, models, services, and Celery tasks
alembic/                     schema migrations
deploy/keycloak/             local Keycloak realm import
demo/                        synthetic CSV and FHIR data
docs/                        deployment, security, and domain notes
tests/                       unit, API, and integration coverage
```

## Licence

MIT. See [LICENSE](LICENSE).
