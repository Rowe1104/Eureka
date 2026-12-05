"""Private, administrator-staged executor inputs for the isolated DEV-010 slice."""

from alembic import op

revision = "m004_executors"
down_revision = "m004_artifacts"
branch_labels = None
depends_on = None

TABLES = (
    "executor_profile",
    "executor_limit",
    "execution_plan",
    "plan_bound",
    "executor_offer",
    "run_executor",
)


def upgrade() -> None:
    op.execute("""
        CREATE TABLE executor_profile (
            project_id uuid, grant_id uuid, consent_version bigint CHECK(consent_version>0),
            kind text NOT NULL CHECK(kind IN ('simulated','controlled_program')),
            attestation uuid NOT NULL, online boolean NOT NULL,
            verified text[] NOT NULL, authorized text[] NOT NULL,
            conditions jsonb NOT NULL CHECK(jsonb_typeof(conditions)='object'),
            max_seconds integer CHECK(max_seconds>0),
            PRIMARY KEY(project_id,grant_id,consent_version),
            FOREIGN KEY(project_id,grant_id) REFERENCES grant_record(project_id,id)
        );
        CREATE TABLE executor_limit (
            project_id uuid, grant_id uuid, consent_version bigint, unit_ref text CHECK(length(unit_ref) BETWEEN 1 AND 128),
            maximum bigint NOT NULL CHECK(maximum>=0),
            PRIMARY KEY(project_id,grant_id,consent_version,unit_ref),
            FOREIGN KEY(project_id,grant_id,consent_version) REFERENCES executor_profile
        );
        CREATE TABLE execution_plan (
            project_id uuid, task_id uuid, intent_ref uuid NOT NULL, cap_id uuid NOT NULL,
            template_ref text NOT NULL CHECK(length(template_ref) BETWEEN 1 AND 128),
            template_seconds integer CHECK(template_seconds>0), intent_seconds integer CHECK(intent_seconds>0),
            required text[] NOT NULL, permitted text[] NOT NULL, controlled_only boolean NOT NULL,
            keep_conditions jsonb NOT NULL CHECK(jsonb_typeof(keep_conditions)='object'),
            independent_conditions jsonb NOT NULL CHECK(jsonb_typeof(independent_conditions)='object'),
            PRIMARY KEY(project_id,task_id), FOREIGN KEY(project_id,task_id) REFERENCES task,
            FOREIGN KEY(project_id,cap_id) REFERENCES cost_cap
        );
        CREATE TABLE plan_bound (
            project_id uuid, task_id uuid, unit_ref text CHECK(length(unit_ref) BETWEEN 1 AND 128),
            template_max bigint CHECK(template_max>=0), intent_max bigint CHECK(intent_max>=0),
            estimate bigint CHECK(estimate>=0),
            PRIMARY KEY(project_id,task_id,unit_ref), FOREIGN KEY(project_id,task_id) REFERENCES execution_plan
        );
        CREATE TABLE executor_offer (
            project_id uuid, grant_id uuid, consent_version bigint, task_id uuid,
            PRIMARY KEY(project_id,grant_id,consent_version,task_id),
            FOREIGN KEY(project_id,grant_id,consent_version) REFERENCES executor_profile,
            FOREIGN KEY(project_id,task_id) REFERENCES execution_plan
        );
        CREATE TABLE run_executor (
            project_id uuid, run_id uuid, kind text NOT NULL, attestation uuid NOT NULL,
            PRIMARY KEY(project_id,run_id), FOREIGN KEY(project_id,run_id) REFERENCES run DEFERRABLE INITIALLY DEFERRED
        );
        DO $m$ DECLARE r text := quote_ident('eureka_kernel_' ||
            (SELECT oid FROM pg_database WHERE datname=current_database()));
        BEGIN
            EXECUTE 'GRANT SELECT ON executor_profile,executor_limit,execution_plan,plan_bound,executor_offer,run_executor TO ' || r;
            EXECUTE 'GRANT INSERT ON run_executor TO ' || r;
        END $m$;
    """)
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"""CREATE POLICY current_project ON {table}
            USING(project_id=nullif(current_setting('eureka.project_id',true),'')::uuid)""")


def downgrade() -> None:
    tables = ",".join(TABLES)
    op.execute(f"LOCK TABLE {tables} IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS(SELECT FROM run_executor) OR EXISTS(SELECT FROM execution_plan)
           OR EXISTS(SELECT FROM executor_profile) THEN
            RAISE EXCEPTION 'M004 contains executor facts; retain it and forward-fix';
        END IF;
    END $$""")
    op.execute(f"DROP TABLE {tables}")
