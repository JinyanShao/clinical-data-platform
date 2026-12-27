"""Integration coverage against the real production backends.

Everything else in the suite runs on SQLite with Celery in eager mode, so the
PostgreSQL-only paths (the JSONB variant on ``source_records.raw_data`` and
``audit_logs.before/after``, the psycopg driver, ``ondelete`` semantics) and
the Redis broker were never executed. These tests run only when
``TEST_DATABASE_URL`` / ``TEST_REDIS_URL`` point at real services, which CI
supplies via service containers.
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest
from alembic.config import Config
from clinical_data_platform import auth
from clinical_data_platform.celery_app import celery_app
from clinical_data_platform.config import settings
from clinical_data_platform.main import app
from clinical_data_platform.models import (
    AuditLog,
    Encounter,
    ImportJob,
    Observation,
    Patient,
    ResearchStudy,
    ResearchSubject,
    SourceRecord,
    StudyAccess,
    User,
)
from clinical_data_platform.models import (
    ImportError as ImportErrorRow,
)
from clinical_data_platform.services.csv_import import CSV_HEADERS, CsvImportService
from clinical_data_platform.services.import_pipeline import ImportPipelineService
from clinical_data_platform.session import get_session, set_rls_context
from clinical_data_platform.tasks import dispatch_import, process_import_job
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, ProgrammingError
from sqlalchemy.orm import Session, sessionmaker

from alembic import command

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[1]

DATABASE_URL = os.getenv("TEST_DATABASE_URL")
RUNTIME_DATABASE_URL = os.getenv("TEST_RUNTIME_DATABASE_URL")
REDIS_URL = os.getenv("TEST_REDIS_URL")

requires_postgres = pytest.mark.skipif(
    not DATABASE_URL or not DATABASE_URL.startswith("postgresql"),
    reason="TEST_DATABASE_URL must point at a PostgreSQL instance",
)
requires_redis = pytest.mark.skipif(not REDIS_URL, reason="TEST_REDIS_URL is not set")


def _csv_bytes(patient: str) -> bytes:
    row = {
        "patient_external_id": patient,
        "birth_date": "1980-01-01",
        "sex": "female",
        "encounter_external_id": f"{patient}-enc",
        "encounter_start": "2026-07-25T08:00:00+00:00",
        "encounter_end": "2026-07-25T09:00:00+00:00",
        "observation_external_id": f"{patient}-obs",
        "observation_code": "718-7",
        "observation_value": "5.2",
        "observation_unit": "mmol/L",
        "observed_at": "2026-07-25T08:30:00+00:00",
    }
    lines = [",".join(CSV_HEADERS), ",".join(row[header] for header in CSV_HEADERS)]
    return ("\r\n".join(lines) + "\r\n").encode()


def _alembic_config() -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", DATABASE_URL)
    return config


@pytest.fixture()
def pg_engine():
    """Create a fresh migrated schema for every integration test.

    A rollback cannot remove rows that a test deliberately commits. Recreating
    the public schema prevents those committed rows, sequences, and background
    worker results from leaking into the next test in the module.
    """
    engine = create_engine(DATABASE_URL, future=True)
    with engine.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))
    command.upgrade(_alembic_config(), "head")
    yield engine
    engine.dispose()


@pytest.fixture()
def pg_session(pg_engine):
    factory = sessionmaker(bind=pg_engine, expire_on_commit=False, future=True)
    with factory() as session:
        yield session
        session.rollback()


@pytest.fixture()
def clinical_app_engine(pg_engine):
    """Connect directly as the non-owner clinical_app runtime role."""
    if RUNTIME_DATABASE_URL:
        runtime_url = make_url(RUNTIME_DATABASE_URL)
        password = runtime_url.password or "clinical_app"
    else:
        password = "clinical_app_test_password"
        runtime_url = make_url(DATABASE_URL).set(username="clinical_app", password=password)

    with pg_engine.begin() as connection:
        connection.execute(text(f"ALTER ROLE clinical_app LOGIN PASSWORD '{password}'"))

    engine = create_engine(runtime_url, future=True)
    yield engine
    engine.dispose()


def _runtime_client(runtime_engine):
    factory = sessionmaker(bind=runtime_engine, expire_on_commit=False, future=True)

    def override_session():
        session = factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    app.dependency_overrides[get_session] = override_session
    return TestClient(app)


def _oidc_jwt(private_key, *, sub: str, username: str, roles: list[str]) -> str:
    return jwt.encode(
        {
            "sub": sub,
            "preferred_username": username,
            "iss": "https://keycloak.example/realms/clinical",
            "aud": "clinical-data-platform-api",
            "iat": 1_700_000_000,
            "exp": 2_000_000_000,
            "realm_access": {"roles": roles},
        },
        private_key,
        algorithm="RS256",
        headers={"kid": "integration-key"},
    )


@requires_postgres
def test_migrations_round_trip_on_postgresql(pg_engine) -> None:  # noqa: ARG001
    config = _alembic_config()
    command.upgrade(config, "head")
    command.downgrade(config, "base")
    command.upgrade(config, "head")


@requires_postgres
def test_upgrade_backfills_namespace_on_existing_patient(pg_engine) -> None:
    config = _alembic_config()
    command.downgrade(config, "20260725_0004")
    patient_id = uuid.uuid4()
    with pg_engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO patients (id, external_id, birth_date, sex) "
                "VALUES (:id, 'legacy-patient', '1980-01-01', 'female')"
            ),
            {"id": patient_id},
        )
    command.upgrade(config, "head")
    with pg_engine.connect() as connection:
        row = connection.execute(
            text("SELECT external_id, source_namespace FROM patients WHERE id = :id"),
            {"id": patient_id},
        ).one()
    assert row.external_id == "legacy-patient"
    assert row.source_namespace == "urn:cdp:default"


@requires_postgres
def test_jsonb_provenance_and_audit_payloads_round_trip(pg_session: Session) -> None:
    """raw_data / before / after use the JSONB variant only on PostgreSQL."""
    job = ImportPipelineService(pg_session).enqueue("csv", "labs.csv", _csv_bytes("pg-patient-1"))
    pg_session.commit()

    CsvImportService(pg_session).process(job)
    pg_session.commit()

    record = pg_session.scalar(
        select(SourceRecord).where(
            SourceRecord.import_job_id == job.id,
            SourceRecord.resource_type == "patient",
        )
    )
    assert record is not None
    assert record.raw_data["patient_external_id"] == "pg-patient-1"
    assert record.action == "created"

    pg_session.add(
        AuditLog(
            actor="integration",
            action="update",
            resource_type="Patient",
            resource_id=str(record.resource_id),
            before={"sex": "female", "tags": ["a", "b"]},
            after={"sex": "male", "tags": []},
        )
    )
    pg_session.commit()

    entry = pg_session.scalar(select(AuditLog).where(AuditLog.actor == "integration"))
    assert entry.before["tags"] == ["a", "b"]
    assert entry.after["tags"] == []


@requires_postgres
def test_namespaced_identity_is_enforced_by_postgresql(pg_session: Session) -> None:
    namespace_a = "urn:integration:site-a"
    namespace_b = "urn:integration:site-b"
    pg_session.add_all(
        [
            Patient(source_namespace=namespace_a, external_id="P001"),
            Patient(source_namespace=namespace_b, external_id="P001"),
        ]
    )
    pg_session.commit()

    count = pg_session.scalar(
        select(func.count()).select_from(Patient).where(Patient.external_id == "P001")
    )
    assert count == 2


@requires_postgres
def test_clinical_app_role_is_least_privilege_non_owner(pg_engine, clinical_app_engine) -> None:
    """clinical_app must remain non-owner, non-superuser, NOBYPASSRLS, and least-privilege."""
    with pg_engine.connect() as conn:
        role = conn.execute(
            text(
                "SELECT rolsuper, rolbypassrls, rolcreatedb, rolcreaterole "
                "FROM pg_roles WHERE rolname = 'clinical_app'"
            )
        ).one()
        assert role == (False, False, False, False)
        owned_tables = conn.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tableowner = 'clinical_app'")
        ).scalars().all()
        assert owned_tables == []

    # Seed one row per protected table as owner so denied DML tests target real rows.
    owner_factory = sessionmaker(bind=pg_engine, expire_on_commit=False, future=True)
    with owner_factory() as owner_session:
        user = User(username="priv-user", role="researcher", api_key_hash="p" * 64)
        study = ResearchStudy(title="Priv Study", status="active")
        patient = Patient(external_id="priv-patient")
        owner_session.add_all([user, study, patient])
        owner_session.flush()
        grant = StudyAccess(study_id=study.id, user_id=user.id)
        subject = ResearchSubject(study_id=study.id, patient_id=patient.id)
        job = ImportJob(source_type="csv", filename="priv.csv", status="completed")
        owner_session.add_all([grant, subject, job])
        owner_session.flush()
        err = ImportErrorRow(import_job_id=job.id, attempt=0, source_row=2, field="x", code="ERR", message="bad")
        src = SourceRecord(
            import_job_id=job.id,
            resource_type="patient",
            resource_id=patient.id,
            source_row=2,
            raw_data={"k": "v"},
            checksum="c" * 64,
            action="created",
        )
        audit = AuditLog(actor="owner", action="create", resource_type="Patient", resource_id=str(patient.id))
        owner_session.add_all([err, src, audit])
        owner_session.commit()
        ids = {
            "user_id": user.id,
            "grant_id": grant.id,
            "subject_id": subject.id,
            "job_id": job.id,
            "err_id": err.id,
            "src_id": src.id,
            "audit_id": audit.id,
        }

    denied_statements = [
        ("SELECT version_num FROM alembic_version", {}),
        ("CREATE TABLE public.should_fail (id int)", {}),
        ("UPDATE audit_logs SET action = 'tampered' WHERE id = :audit_id", ids),
        ("DELETE FROM audit_logs WHERE id = :audit_id", ids),
        ("DELETE FROM users WHERE id = :user_id", ids),
        ("DELETE FROM import_jobs WHERE id = :job_id", ids),
        ("UPDATE study_access SET user_id = :user_id WHERE id = :grant_id", ids),
        ("UPDATE research_subjects SET id = :subject_id WHERE id = :subject_id", ids),
        ("UPDATE import_errors SET message = 'tampered' WHERE id = :err_id", ids),
        ("UPDATE source_records SET action = 'reasserted' WHERE id = :src_id", ids),
    ]
    for sql, params in denied_statements:
        with clinical_app_engine.connect() as conn:
            trans = conn.begin()
            conn.execute(text("SELECT set_config('app.role', 'admin', true)"))
            with pytest.raises(ProgrammingError):
                conn.execute(text(sql), params)
            trans.rollback()


@requires_postgres
def test_postgresql_rls_enforces_role_boundaries_for_clinical_app(pg_session: Session, clinical_app_engine) -> None:
    """Direct SQL queries as clinical_app enforce study isolation and auditor clinical denial."""
    researcher = User(username="rls-researcher", oidc_subject="sub-res", role="researcher", api_key_hash="r" * 64)
    auditor = User(username="rls-auditor", oidc_subject="sub-aud", role="auditor", api_key_hash="a" * 64)
    authorized_study = ResearchStudy(title="Authorized", status="active")
    other_study = ResearchStudy(title="Other", status="active")
    authorized_patient = Patient(external_id="rls-authorized")
    other_patient = Patient(external_id="rls-other")
    pg_session.add_all([researcher, auditor, authorized_study, other_study, authorized_patient, other_patient])
    pg_session.flush()
    pg_session.add_all(
        [
            StudyAccess(study_id=authorized_study.id, user_id=researcher.id),
            # Deliberate stale grant for auditor to prove RLS checks app.role = 'researcher'.
            StudyAccess(study_id=authorized_study.id, user_id=auditor.id),
            ResearchSubject(study_id=authorized_study.id, patient_id=authorized_patient.id),
            ResearchSubject(study_id=other_study.id, patient_id=other_patient.id),
        ]
    )
    job_auth = ImportJob(source_type="csv", filename="auth.csv", study_id=authorized_study.id, status="completed")
    job_other = ImportJob(source_type="csv", filename="other.csv", study_id=other_study.id, status="completed")
    pg_session.add_all([job_auth, job_other])
    pg_session.flush()
    pg_session.add_all(
        [
            SourceRecord(
                import_job_id=job_auth.id,
                resource_type="patient",
                resource_id=authorized_patient.id,
                source_row=2,
                raw_data={"id": "rls-authorized"},
                checksum="1" * 64,
                action="created",
            ),
            SourceRecord(
                import_job_id=job_other.id,
                resource_type="patient",
                resource_id=other_patient.id,
                source_row=2,
                raw_data={"id": "rls-other"},
                checksum="2" * 64,
                action="created",
            ),
            ImportErrorRow(
                import_job_id=job_other.id, attempt=0, source_row=3, field="sex", code="INVALID_VALUE", message="bad"
            ),
            AuditLog(actor="admin", action="create", resource_type="Patient", resource_id=str(authorized_patient.id)),
        ]
    )
    pg_session.commit()

    runtime_factory = sessionmaker(bind=clinical_app_engine, expire_on_commit=False, future=True)

    # 1. Fail-closed when app.role is unset.
    with runtime_factory() as s:
        assert s.scalars(select(Patient.external_id)).all() == []
        assert s.scalars(select(AuditLog.id)).all() == []
        assert s.scalars(select(ImportJob.id)).all() == []
        assert s.scalars(select(SourceRecord.id)).all() == []

    # 2. Researcher sees only authorized study data + provenance; denied audit_logs, import_errors, and writes.
    with runtime_factory() as s:
        set_rls_context(s, researcher.id, "researcher")
        assert s.scalars(select(Patient.external_id)).all() == ["rls-authorized"]
        assert s.scalars(select(ResearchStudy.title)).all() == ["Authorized"]
        assert [r.resource_id for r in s.scalars(select(SourceRecord)).all()] == [authorized_patient.id]
        assert [j.filename for j in s.scalars(select(ImportJob)).all()] == ["auth.csv"]
        assert s.scalars(select(AuditLog.id)).all() == []
        assert s.scalars(select(ImportErrorRow.id)).all() == []
        # Researcher cannot escalate by inserting into study_access.
        s.add(StudyAccess(study_id=other_study.id, user_id=researcher.id))
        with pytest.raises(DBAPIError):
            s.flush()
        s.rollback()

    # 3. Auditor is denied clinical tables (even with a stale StudyAccess row) but reads audit/import/provenance.
    with runtime_factory() as s:
        set_rls_context(s, auditor.id, "auditor")
        assert s.scalars(select(Patient.external_id)).all() == []
        assert s.scalars(select(ResearchStudy.title)).all() == []
        assert s.scalars(select(StudyAccess.id)).all() == []
        assert s.scalars(select(ResearchSubject.id)).all() == []
        assert len(s.scalars(select(ImportJob.id)).all()) == 2
        assert len(s.scalars(select(SourceRecord.id)).all()) == 2
        assert len(s.scalars(select(ImportErrorRow.id)).all()) == 1
        assert len(s.scalars(select(AuditLog.id)).all()) == 1
        # Auditor cannot write audit logs.
        s.add(AuditLog(actor="auditor", action="forged", resource_type="Patient", resource_id="x"))
        with pytest.raises(DBAPIError):
            s.flush()
        s.rollback()


@requires_postgres
def test_end_to_end_oidc_and_import_workflows_under_clinical_app(
    clinical_app_engine, monkeypatch
) -> None:
    """Exercise full API, OIDC provisioning/login, imports, retries, provenance, and audit under clinical_app."""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(
        auth,
        "settings",
        replace(
            settings,
            auth_mode="oidc",
            oidc_issuer_url="https://keycloak.example/realms/clinical",
            oidc_audience="clinical-data-platform-api",
            oidc_jwks_url="https://jwks.example",
        ),
    )
    monkeypatch.setattr(
        auth,
        "_jwks_client",
        lambda url: SimpleNamespace(
            get_signing_key_from_jwt=lambda token: SimpleNamespace(key=private_key.public_key())
        ),
    )

    admin_token = _oidc_jwt(private_key, sub="oidc-admin-1", username="admin-user", roles=["admin"])
    researcher_token = _oidc_jwt(private_key, sub="oidc-res-1", username="res-user", roles=["researcher"])
    researcher_renamed_token = _oidc_jwt(
        private_key, sub="oidc-res-1", username="res-user-renamed", roles=["researcher"]
    )
    auditor_token = _oidc_jwt(private_key, sub="oidc-aud-1", username="aud-user", roles=["auditor"])

    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    researcher_headers = {"Authorization": f"Bearer {researcher_token}"}
    auditor_headers = {"Authorization": f"Bearer {auditor_token}"}

    previous_eager = celery_app.conf.task_always_eager
    celery_app.conf.task_always_eager = True
    try:
        with _runtime_client(clinical_app_engine) as client:
            # 1. OIDC user provisioning on first login for all three roles under clinical_app.
            study_a = client.post(
                "/api/v1/research-studies",
                json={"title": "Clinical App Study A", "status": "active"},
                headers=admin_headers,
            )
            assert study_a.status_code == 201, study_a.text
            study_a_id = study_a.json()["id"]

            study_b = client.post(
                "/api/v1/research-studies",
                json={"title": "Clinical App Study B", "status": "active"},
                headers=admin_headers,
            )
            assert study_b.status_code == 201
            study_b_id = study_b.json()["id"]

            # First login provisions researcher and auditor.
            assert client.get("/api/v1/research-studies", headers=researcher_headers).json() == []
            assert client.get("/api/v1/audit-logs", headers=auditor_headers).status_code == 200

            # Second login for existing OIDC researcher syncs mutable username in place.
            assert (
                client.get(
                    "/api/v1/research-studies",
                    headers={"Authorization": f"Bearer {researcher_renamed_token}"},
                ).status_code
                == 200
            )
            with Session(clinical_app_engine) as verify_session:
                provisioned_researcher = verify_session.scalar(
                    select(User).where(User.oidc_subject == "oidc-res-1")
                )
                assert provisioned_researcher is not None
                assert provisioned_researcher.username == "res-user-renamed"
                researcher_id = str(provisioned_researcher.id)

            # 2. Grant study access + import CSV into Study A and Study B (with partial error + retry).
            grant = client.post(
                f"/api/v1/research-studies/{study_a_id}/access/{researcher_id}",
                headers=admin_headers,
            )
            assert grant.status_code == 201, grant.text

            good_csv = _csv_bytes("app-p1")
            bad_row = _csv_bytes("app-p2").decode().splitlines()[1].replace("5.2", "NaN")
            partial_csv = (good_csv.decode() + bad_row + "\r\n").encode()
            job_a = client.post(
                "/api/v1/imports/csv",
                files={"file": ("study_a.csv", partial_csv, "text/csv")},
                data={"study_id": study_a_id},
                headers=admin_headers,
            )
            assert job_a.status_code == 202, job_a.text
            assert job_a.json()["status"] == "partial"
            assert len(job_a.json()["errors"]) == 1

            retried = client.post(
                f"/api/v1/import-jobs/{job_a.json()['id']}/retry",
                headers=admin_headers,
            )
            assert retried.status_code == 202, retried.text
            assert retried.json()["retry_count"] == 1

            job_b = client.post(
                "/api/v1/imports/csv",
                files={"file": ("study_b.csv", _csv_bytes("app-p-hidden"), "text/csv")},
                data={"study_id": study_b_id},
                headers=admin_headers,
            )
            assert job_b.status_code == 202
            assert job_b.json()["status"] == "completed"

            # FHIR Bundle import under clinical_app into Study A.
            fhir_bundle = {
                "resourceType": "Bundle",
                "type": "collection",
                "entry": [
                    {
                        "resource": {
                            "resourceType": "Patient",
                            "id": "app-fhir-p1",
                            "birthDate": "1985-05-05",
                            "gender": "male",
                        }
                    }
                ],
            }
            fhir_job = client.post(
                f"/api/v1/imports/fhir?study_id={study_a_id}",
                json=fhir_bundle,
                headers=admin_headers,
            )
            assert fhir_job.status_code == 202, fhir_job.text
            assert fhir_job.json()["status"] == "completed"

            # 3. Authorized clinical data access and provenance for researcher.
            res_patients = client.get("/api/v1/patients", headers=researcher_headers).json()
            assert sorted(p["external_id"] for p in res_patients) == ["app-fhir-p1", "app-p1"]
            patient_a_id = next(p["id"] for p in res_patients if p["external_id"] == "app-p1")
            assert len(client.get("/api/v1/encounters", headers=researcher_headers).json()) == 1
            assert len(client.get("/api/v1/observations", headers=researcher_headers).json()) == 1
            prov = client.get(f"/api/v1/provenance/patient/{patient_a_id}", headers=researcher_headers)
            assert prov.status_code == 200, prov.text
            assert prov.json()[0]["action"] == "created"
            assert client.get("/api/v1/audit-logs", headers=researcher_headers).status_code == 403
            assert client.get("/api/v1/import-jobs", headers=researcher_headers).status_code == 403

            # 4. Auditor boundaries: reads audit/import/provenance, denied clinical endpoints.
            assert client.get("/api/v1/patients", headers=auditor_headers).status_code == 403
            assert client.get("/api/v1/research-studies", headers=auditor_headers).status_code == 403
            assert len(client.get("/api/v1/import-jobs", headers=auditor_headers).json()) == 3
            assert len(client.get(f"/api/v1/import-jobs/{job_a.json()['id']}/errors", headers=auditor_headers).json()) == 2
            assert client.get(f"/api/v1/import-jobs/{job_a.json()['id']}/source-records", headers=auditor_headers).status_code == 200
            assert client.get(f"/api/v1/provenance/patient/{patient_a_id}", headers=auditor_headers).status_code == 200
            assert len(client.get("/api/v1/audit-logs", headers=auditor_headers).json()) >= 6

            # 5. Study deletion cascades to study_access & research_subjects cleanly under clinical_app.
            deleted = client.delete(f"/api/v1/research-studies/{study_a_id}", headers=admin_headers)
            assert deleted.status_code == 204, deleted.text
    finally:
        celery_app.conf.task_always_eager = previous_eager
        app.dependency_overrides.clear()


@requires_postgres
def test_api_key_user_login_and_worker_processing_under_clinical_app(
    clinical_app_engine, monkeypatch
) -> None:
    """Existing API-key login and direct worker process_import_job both run under clinical_app."""
    monkeypatch.setattr(
        auth,
        "settings",
        replace(settings, environment="development", auth_mode="api_key", admin_api_key="pg-admin-secret"),
    )
    admin_headers = {"Authorization": "Bearer pg-admin-secret"}
    try:
        with _runtime_client(clinical_app_engine) as client:
            created_user = client.post(
                "/api/v1/users",
                json={"username": "apikey-researcher", "role": "researcher"},
                headers=admin_headers,
            )
            assert created_user.status_code == 201, created_user.text
            api_key = created_user.json()["api_key"]
            user_id = created_user.json()["id"]

            study = client.post(
                "/api/v1/research-studies",
                json={"title": "Worker Study", "status": "active"},
                headers=admin_headers,
            ).json()
            assert (
                client.post(
                    f"/api/v1/research-studies/{study['id']}/access/{user_id}",
                    headers=admin_headers,
                ).status_code
                == 201
            )

            # Enqueue job via non-eager dispatch_import under clinical_app (verifying
            # post-commit RLS context restoration), then run process_import_job as worker.
            from clinical_data_platform import tasks as tasks_module

            class _FakeTask:
                id = "pg-task-1"

            previous_eager = celery_app.conf.task_always_eager
            celery_app.conf.task_always_eager = False
            monkeypatch.setattr(tasks_module.run_import, "delay", lambda _job_id: _FakeTask())
            try:
                queued = client.post(
                    "/api/v1/imports/csv",
                    files={"file": ("worker_direct.csv", _csv_bytes("worker-direct-p1"), "text/csv")},
                    data={"study_id": study["id"]},
                    headers=admin_headers,
                )
            finally:
                celery_app.conf.task_always_eager = previous_eager
            assert queued.status_code == 202, queued.text
            assert queued.json()["status"] == "pending"
            assert queued.json()["task_id"] == "pg-task-1"
            job_id = uuid.UUID(queued.json()["id"])

            runtime_factory = sessionmaker(bind=clinical_app_engine, expire_on_commit=False, future=True)
            with runtime_factory() as worker_session:
                processed = process_import_job(worker_session, job_id)
                assert processed.status == "completed"
                assert processed.successful_records == 1

            # Existing API-key user authenticates and reads the worker-imported patient under clinical_app.
            res_patients = client.get(
                "/api/v1/patients",
                headers={"Authorization": f"Bearer {api_key}"},
            )
            assert res_patients.status_code == 200, res_patients.text
            assert [p["external_id"] for p in res_patients.json()] == ["worker-direct-p1"]
    finally:
        app.dependency_overrides.clear()


@requires_postgres
def test_idempotency_key_allows_the_same_file_per_target(pg_session: Session) -> None:
    content = _csv_bytes("pg-patient-2")
    pipeline = ImportPipelineService(pg_session)

    first = pipeline.enqueue("csv", "labs.csv", content, None, "urn:integration:one")
    second = pipeline.enqueue("csv", "labs.csv", content, None, "urn:integration:two")
    repeat = pipeline.enqueue("csv", "labs.csv", content, None, "urn:integration:one")
    pg_session.commit()

    assert first.id != second.id
    assert first.id == repeat.id
    assert first.file_checksum == second.file_checksum
    assert (
        pg_session.scalar(
            select(func.count())
            .select_from(ImportJob)
            .where(ImportJob.file_checksum == first.file_checksum)
        )
        == 2
    )


@requires_postgres
def test_concurrent_uploads_share_one_idempotent_import_job(pg_engine) -> None:
    """Two real PostgreSQL transactions race on the same idempotency key.

    The barrier holds both sessions immediately after their initial empty
    lookup. One insert wins; the other must recover from PostgreSQL's unique
    constraint and return that same job rather than surface an IntegrityError.
    """
    factory = sessionmaker(bind=pg_engine, expire_on_commit=False, future=True)
    barrier = threading.Barrier(2)
    lock = threading.Lock()
    initial_lookups_remaining = 2

    @event.listens_for(pg_engine, "before_cursor_execute")
    def synchronise_initial_lookups(connection, cursor, statement, parameters, context, executemany):  # noqa: ARG001
        nonlocal initial_lookups_remaining
        normalized = statement.lower()
        if "from import_jobs" not in normalized or "idempotency_key" not in normalized:
            return
        with lock:
            if initial_lookups_remaining == 0:
                return
            initial_lookups_remaining -= 1
        barrier.wait(timeout=10)

    def enqueue_in_own_transaction():
        with factory() as session:
            job = ImportPipelineService(session).enqueue("csv", "concurrent.csv", _csv_bytes("concurrent-patient"))
            session.commit()
            return job.id

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            job_ids = list(executor.map(lambda _: enqueue_in_own_transaction(), range(2)))
    finally:
        event.remove(pg_engine, "before_cursor_execute", synchronise_initial_lookups)

    assert job_ids[0] == job_ids[1]
    with Session(pg_engine) as session:
        assert session.scalar(select(func.count()).select_from(ImportJob)) == 1


@requires_redis
def test_redis_broker_is_reachable() -> None:
    import redis

    client = redis.Redis.from_url(REDIS_URL, socket_connect_timeout=5, socket_timeout=5)
    assert client.ping() is True


@requires_postgres
@requires_redis
def test_celery_worker_processes_an_import(pg_session: Session) -> None:
    study = ResearchStudy(title="Celery Study", status="active")
    pg_session.add(study)
    pg_session.flush()
    job = ImportPipelineService(pg_session).enqueue(
        "csv", "worker.csv", _csv_bytes("celery-patient"), study_id=study.id
    )
    pg_session.commit()
    dispatch_import(pg_session, job)

    for _ in range(30):
        pg_session.expire_all()
        result = pg_session.get(ImportJob, job.id)
        if result and result.status in {"completed", "failed", "partial"}:
            break
        time.sleep(0.5)
    else:
        pytest.fail("Celery worker did not complete the queued import")

    assert result.status == "completed", result.failure_reason
    assert result.successful_records == 1
    assert pg_session.scalar(select(func.count()).select_from(ResearchSubject).where(ResearchSubject.study_id == study.id)) == 1
    assert pg_session.scalar(select(func.count()).select_from(Encounter)) == 1
    assert pg_session.scalar(select(func.count()).select_from(Observation)) == 1
