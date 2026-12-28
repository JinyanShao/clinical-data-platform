# Security and data-use boundaries

## Intended use

This repository uses synthetic clinical records only. It is a backend engineering project and is not intended for diagnosis, treatment, clinical decision support, patient care, or storage of real protected health information.

The project does not claim medical certification, production readiness for clinical care, real clinical adoption, or compliance with HIPAA, GDPR, Swiss FADP, or any other healthcare or privacy regulation.

## Configuration is fail-closed

Missing configuration must never produce a permissive deployment, so defaults point to the stricter option:

- `ENVIRONMENT` defaults to `production`. Forgetting to set it yields the tightest validation rules rather than development defaults.
- `AUTH_MODE` defaults to `oidc` outside `development`. `AUTH_MODE=api_key` is rejected in `staging` and `production`.
- There is no fallback bootstrap token. Development bootstrap admin access exists only when an operator sets `ADMIN_API_KEY`, or when `ENABLE_DEMO_ADMIN_TOKEN=true` is explicitly combined with `ENVIRONMENT=development`. Enabling the demo token outside `development` aborts startup, as does supplying the published demo value as `ADMIN_API_KEY`.
- `DATABASE_URL` is mandatory outside `development`. The API and Celery worker refuse to start rather than fall back to a local SQLite file.
- `ContentSizeLimitMiddleware` enforces `MAX_UPLOAD_BYTES` (default 10 MiB) on both `Content-Length` and chunked request bodies.

These checks run at API startup and at Celery worker startup (`worker_init`), so a misconfigured process fails immediately instead of serving traffic.

`/ready` checks PostgreSQL, Redis, and a short-lived Redis heartbeat emitted by the worker. It does not issue Celery control broadcasts on every readiness request.

## Authentication

Two authentication modes are implemented:

1. **OIDC / Keycloak JWTs (`AUTH_MODE=oidc`, mandatory outside `development`):**
   - Validates Bearer JWTs locally against Keycloak's cached JWKS endpoint (`iss`, `aud`, `exp`, `iat`, `sub`, and asymmetric signature).
   - Requires exactly one application realm role in `realm_access.roles`: `admin`, `researcher`, or `auditor`.
   - Uses the immutable `sub` claim (`users.oidc_subject`) as the stable local identity and updates display `username` and `role` on subsequent logins.
2. **Development API keys (`AUTH_MODE=api_key`, `ENVIRONMENT=development` only):**
   - Stores only SHA-256 hashes in `users.api_key_hash`; generated keys are returned once on creation.
   - Optional bootstrap admin token via `ADMIN_API_KEY` or explicit `ENABLE_DEMO_ADMIN_TOKEN=true` for local demonstrations.

## Authorization model

Three identity roles exist (`admin`, `researcher`, `auditor`). API endpoints group them into four explicit dependency policies (`app/clinical_data_platform/api/v1.py`):

- **`admin`** (`admin` only): create/update clinical records, CRUD research studies, create users, grant study access, enroll subjects, enqueue/retry imports.
- **`clinical_reader`** (`admin`, `researcher` — an endpoint policy group, not a fourth identity role): read `patients`, `encounters`, `observations`, and `research_studies`.
- **`audit_reader`** (`admin`, `auditor`): read `import_jobs`, `import_errors`, `source_records` by job, and `audit_logs`.
- **`provenance_reader`** (`admin`, `researcher`, `auditor`): read `GET /api/v1/provenance/{resource_type}/{resource_id}`.

| Role | Clinical reads (`/patients`, `/encounters`, `/observations`, `/research-studies`) | Clinical & access writes | Import reports (`/import-jobs*`) & `/audit-logs` | Resource provenance (`/provenance/{type}/{id}`) |
| --- | --- | --- | --- | --- |
| `admin` | All studies | Allowed (audited) | All studies | All studies |
| `researcher` | Granted studies only (`StudyAccess` + `ResearchSubject`) | Denied (403 + RLS) | Denied (403 + RLS) | Granted studies only |
| `auditor` | Denied (403 + RLS, even with a stale `StudyAccess` row) | Denied (403 + RLS) | All studies (read-only) | All studies (read-only) |

Researcher isolation is enforced through `StudyAccess -> ResearchStudy -> ResearchSubject -> Patient`. Encounter and Observation access follows Patient ownership. External identifiers are namespaced pairs of `(source_namespace, external_id)`, so two sites that both number subjects `P001` produce two distinct `Patient` rows rather than merging into one shared record.

Auditors inspect import execution, provenance (`SourceRecord.raw_data`), and `AuditLog` snapshots across studies by design. Because those audit and provenance payloads intentionally contain source records and before/after snapshots for traceability, auditor accounts remain privileged oversight identities, while direct clinical-table reads are consistently blocked at the API layer, service layer (`StudyAccessService`), and PostgreSQL RLS layer.

## Database role separation and least-privilege matrix

Deployments separate database responsibilities into three distinct credentials:

1. **Database administration / bootstrap (`postgres`):** initializes the database and enables `LOGIN` + password on `clinical_app`.
2. **Schema migrations (`migrate` / `MIGRATION_DATABASE_URL`):** runs Alembic as the table owner.
3. **Application runtime (`api` and `worker` / `DATABASE_URL`):** connects as the non-owner `clinical_app` role (`NOSUPERUSER`, `NOCREATEDB`, `NOCREATEROLE`, `NOBYPASSRLS`).

After authenticating a request, the API binds transaction-local settings (`app.user_id`, `app.role`) via `set_config(..., true)`. Background import workers are trusted service actors that bind `app.role = 'admin'` transaction-locally per task transaction. Connections using a PostgreSQL superuser or table owner bypass RLS and must not be used for `api` or `worker`.

| Table | `clinical_app` table privileges | Denied privileges | PostgreSQL RLS (`ENABLE` + `FORCE`) |
| --- | --- | --- | --- |
| `patients`, `encounters`, `observations`, `research_studies` | `SELECT, INSERT, UPDATE, DELETE` | `TRUNCATE`, DDL | `SELECT`: `admin` or study-scoped `researcher` (`auditor` denied); writes: `admin` only |
| `study_access` | `SELECT, INSERT, DELETE` | `UPDATE`, `TRUNCATE`, DDL | `SELECT`: `admin` or `researcher` own rows; writes: `admin` only |
| `research_subjects` | `SELECT, INSERT, DELETE` | `UPDATE`, `TRUNCATE`, DDL | `SELECT`: `admin` or `researcher` granted studies; writes: `admin` only |
| `users` | `SELECT, INSERT, UPDATE` | `DELETE`, `TRUNCATE`, DDL | No RLS (must be queried and provisioned/synced during authentication before `app.role` is set) |
| `import_jobs` | `SELECT, INSERT, UPDATE` | `DELETE`, `TRUNCATE`, DDL | `SELECT`: `admin`, `auditor`, or `researcher` for jobs backing visible provenance; writes: `admin` only |
| `import_errors` | `SELECT, INSERT, DELETE` | `UPDATE`, `TRUNCATE`, DDL | `SELECT`: `admin`, `auditor`; writes: `admin` only |
| `source_records` | `SELECT, INSERT, DELETE` | `UPDATE`, `TRUNCATE`, DDL | `SELECT`: `admin`, `auditor`, or `researcher` for visible clinical resources; writes: `admin` only |
| `audit_logs` | `SELECT, INSERT` | `UPDATE`, `DELETE`, `TRUNCATE`, DDL | `SELECT`: `admin`, `auditor`; `INSERT`: `admin` only (append-only) |
| `alembic_version` | None | All | N/A (migration owner only) |

Note on `DELETE` on `import_errors` and `source_records`: `ImportPipelineService._reset_attempt` clears only the retried/redelivered job's own rows for idempotent re-execution while preserving prior `created` provenance actions; `audit_logs` has no `UPDATE` or `DELETE` grant at all.

## Audit and provenance

`AuditLog` records administrative writes, access grants, subject enrollment, import submission, and retries with actor, action, resource identity, before/after state, and microsecond-resolution timestamps ordered deterministically by `(timestamp, id)`. Routine reads are not audited.

`SourceRecord` is an append-only provenance history per resource: every import that creates or re-observes a resource appends an event carrying the raw input, source row, action (`created` or `reasserted`), and timestamp for `GET /api/v1/provenance/{resource_type}/{resource_id}`.

## Known limitations and hardening still required

- Centralized user deprovisioning and Keycloak realm lifecycle governance (beyond token validation and JIT sync)
- TLS termination at a reverse proxy and external secret management
- Encrypted database volumes, tested backup/restore drills, and operational monitoring/alerting
- API rate limiting and streaming upload processing (uploads are currently read into memory before persistence)
- Object storage, retention policies, and malware scanning for uploaded payloads (currently stored in PostgreSQL)
- Formal threat modeling, incident response, independent penetration testing, and jurisdiction-specific legal/privacy/regulatory review
