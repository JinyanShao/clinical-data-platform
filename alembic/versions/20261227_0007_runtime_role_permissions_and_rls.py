"""Grant least-privilege runtime permissions to clinical_app and align PostgreSQL RLS."""

from __future__ import annotations

from alembic import op

revision = "20261227_0007"
down_revision = "20260802_0006"
branch_labels = None
depends_on = None

CLINICAL_PATIENT_TABLES = {
    "patients": "rs.patient_id = patients.id",
    "encounters": "encounters.patient_id = rs.patient_id",
    "observations": "observations.patient_id = rs.patient_id",
}


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return

    op.execute("DO $$ BEGIN CREATE ROLE clinical_app NOLOGIN; EXCEPTION WHEN duplicate_object THEN NULL; END $$")

    # Least-privilege table permissions for the non-owner runtime role.
    # Clinical tables already received SELECT, INSERT, UPDATE, DELETE in 0006,
    # and research_subjects / study_access already received SELECT in 0006.
    # alembic_version intentionally remains inaccessible to clinical_app.
    op.execute("GRANT SELECT, INSERT, UPDATE ON users TO clinical_app")
    op.execute("GRANT INSERT, DELETE ON research_subjects, study_access TO clinical_app")
    op.execute("GRANT SELECT, INSERT, UPDATE ON import_jobs TO clinical_app")
    op.execute("GRANT SELECT, INSERT, DELETE ON import_errors, source_records TO clinical_app")
    # Audit logs are append-only for the runtime role: no UPDATE or DELETE.
    op.execute("GRANT SELECT, INSERT ON audit_logs TO clinical_app")

    # Align clinical-table SELECT policies with application authorization:
    # clinical_reader permits admin and study-scoped researcher; auditor is
    # denied direct clinical table reads while retaining cross-study access to
    # import reports, provenance, and audit logs.
    for table, patient_expression in CLINICAL_PATIENT_TABLES.items():
        op.execute(f"DROP POLICY IF EXISTS {table}_research_read ON {table}")
        op.execute(
            f"CREATE POLICY {table}_research_read ON {table} FOR SELECT TO clinical_app USING "
            "(current_setting('app.role', true) = 'admin' OR "
            "(current_setting('app.role', true) = 'researcher' AND EXISTS "
            "(SELECT 1 FROM research_subjects rs JOIN study_access sa ON sa.study_id = rs.study_id "
            f"WHERE {patient_expression} "
            "AND sa.user_id = NULLIF(current_setting('app.user_id', true), '')::uuid)))"
        )

    op.execute("DROP POLICY IF EXISTS research_studies_research_read ON research_studies")
    op.execute(
        "CREATE POLICY research_studies_research_read ON research_studies FOR SELECT TO clinical_app USING "
        "(current_setting('app.role', true) = 'admin' OR "
        "(current_setting('app.role', true) = 'researcher' AND EXISTS "
        "(SELECT 1 FROM study_access sa WHERE sa.study_id = research_studies.id "
        "AND sa.user_id = NULLIF(current_setting('app.user_id', true), '')::uuid)))"
    )

    # Protect study membership and access grants with RLS so granting INSERT /
    # DELETE to clinical_app cannot be abused by non-admin sessions to escalate
    # privileges and bypass clinical-table RLS.
    op.execute("ALTER TABLE study_access ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE study_access FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY study_access_read ON study_access FOR SELECT TO clinical_app USING "
        "(current_setting('app.role', true) = 'admin' OR "
        "(current_setting('app.role', true) = 'researcher' "
        "AND user_id = NULLIF(current_setting('app.user_id', true), '')::uuid))"
    )
    op.execute(
        "CREATE POLICY study_access_admin_write ON study_access FOR ALL TO clinical_app USING "
        "(current_setting('app.role', true) = 'admin') WITH CHECK "
        "(current_setting('app.role', true) = 'admin')"
    )

    op.execute("ALTER TABLE research_subjects ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE research_subjects FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY research_subjects_read ON research_subjects FOR SELECT TO clinical_app USING "
        "(current_setting('app.role', true) = 'admin' OR "
        "(current_setting('app.role', true) = 'researcher' AND EXISTS "
        "(SELECT 1 FROM study_access sa WHERE sa.study_id = research_subjects.study_id "
        "AND sa.user_id = NULLIF(current_setting('app.user_id', true), '')::uuid)))"
    )
    op.execute(
        "CREATE POLICY research_subjects_admin_write ON research_subjects FOR ALL TO clinical_app USING "
        "(current_setting('app.role', true) = 'admin') WITH CHECK "
        "(current_setting('app.role', true) = 'admin')"
    )

    # Audit logs: readable by admin and auditor; insertable only by admin.
    op.execute("ALTER TABLE audit_logs ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE audit_logs FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY audit_logs_read ON audit_logs FOR SELECT TO clinical_app USING "
        "(current_setting('app.role', true) IN ('admin', 'auditor'))"
    )
    op.execute(
        "CREATE POLICY audit_logs_admin_insert ON audit_logs FOR INSERT TO clinical_app WITH CHECK "
        "(current_setting('app.role', true) = 'admin')"
    )

    # Import errors: readable by admin and auditor; writable only by admin/worker.
    op.execute("ALTER TABLE import_errors ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE import_errors FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY import_errors_read ON import_errors FOR SELECT TO clinical_app USING "
        "(current_setting('app.role', true) IN ('admin', 'auditor'))"
    )
    op.execute(
        "CREATE POLICY import_errors_admin_write ON import_errors FOR ALL TO clinical_app USING "
        "(current_setting('app.role', true) = 'admin') WITH CHECK "
        "(current_setting('app.role', true) = 'admin')"
    )

    # Source records (provenance): platform-wide read for admin and auditor;
    # study-scoped read for researcher via clinical-table RLS; admin/worker write.
    op.execute("ALTER TABLE source_records ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE source_records FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY source_records_read ON source_records FOR SELECT TO clinical_app USING "
        "(current_setting('app.role', true) IN ('admin', 'auditor') OR "
        "(current_setting('app.role', true) = 'researcher' AND ("
        "(resource_type = 'patient' AND EXISTS (SELECT 1 FROM patients p WHERE p.id = source_records.resource_id)) OR "
        "(resource_type = 'encounter' AND EXISTS (SELECT 1 FROM encounters e WHERE e.id = source_records.resource_id)) OR "
        "(resource_type = 'observation' AND EXISTS (SELECT 1 FROM observations o WHERE o.id = source_records.resource_id)) OR "
        "(resource_type = 'research_study' AND EXISTS (SELECT 1 FROM research_studies s WHERE s.id = source_records.resource_id))"
        ")))"
    )
    op.execute(
        "CREATE POLICY source_records_admin_write ON source_records FOR ALL TO clinical_app USING "
        "(current_setting('app.role', true) = 'admin') WITH CHECK "
        "(current_setting('app.role', true) = 'admin')"
    )

    # Import jobs: platform-wide read for admin and auditor; researchers may
    # join only jobs backing provenance events they are authorized to read.
    op.execute("ALTER TABLE import_jobs ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE import_jobs FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY import_jobs_read ON import_jobs FOR SELECT TO clinical_app USING "
        "(current_setting('app.role', true) IN ('admin', 'auditor') OR "
        "(current_setting('app.role', true) = 'researcher' AND EXISTS "
        "(SELECT 1 FROM source_records sr WHERE sr.import_job_id = import_jobs.id)))"
    )
    op.execute(
        "CREATE POLICY import_jobs_admin_write ON import_jobs FOR ALL TO clinical_app USING "
        "(current_setting('app.role', true) = 'admin') WITH CHECK "
        "(current_setting('app.role', true) = 'admin')"
    )


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return

    for table, policies in (
        ("import_jobs", ("import_jobs_read", "import_jobs_admin_write")),
        ("source_records", ("source_records_read", "source_records_admin_write")),
        ("import_errors", ("import_errors_read", "import_errors_admin_write")),
        ("audit_logs", ("audit_logs_read", "audit_logs_admin_insert")),
        ("research_subjects", ("research_subjects_read", "research_subjects_admin_write")),
        ("study_access", ("study_access_read", "study_access_admin_write")),
    ):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
        for policy in policies:
            op.execute(f"DROP POLICY IF EXISTS {policy} ON {table}")

    for table, patient_expression in CLINICAL_PATIENT_TABLES.items():
        op.execute(f"DROP POLICY IF EXISTS {table}_research_read ON {table}")
        op.execute(
            f"CREATE POLICY {table}_research_read ON {table} FOR SELECT TO clinical_app USING "
            "(current_setting('app.role', true) IN ('admin', 'auditor') OR EXISTS "
            "(SELECT 1 FROM research_subjects rs JOIN study_access sa ON sa.study_id = rs.study_id "
            f"WHERE {patient_expression} "
            "AND sa.user_id = NULLIF(current_setting('app.user_id', true), '')::uuid))"
        )

    op.execute("DROP POLICY IF EXISTS research_studies_research_read ON research_studies")
    op.execute(
        "CREATE POLICY research_studies_research_read ON research_studies FOR SELECT TO clinical_app USING "
        "(current_setting('app.role', true) IN ('admin', 'auditor') OR EXISTS "
        "(SELECT 1 FROM study_access sa WHERE sa.study_id = research_studies.id "
        "AND sa.user_id = NULLIF(current_setting('app.user_id', true), '')::uuid))"
    )

    op.execute("REVOKE SELECT, INSERT ON audit_logs FROM clinical_app")
    op.execute("REVOKE SELECT, INSERT, DELETE ON import_errors, source_records FROM clinical_app")
    op.execute("REVOKE SELECT, INSERT, UPDATE ON import_jobs FROM clinical_app")
    op.execute("REVOKE INSERT, DELETE ON research_subjects, study_access FROM clinical_app")
    op.execute("REVOKE SELECT, INSERT, UPDATE ON users FROM clinical_app")
