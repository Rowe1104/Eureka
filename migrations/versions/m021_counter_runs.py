"""Immutable meter receipts for the bounded offline intervention program."""

from alembic import op

revision = "m021_counter_runs"
down_revision = "m020_discovery_sources"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE counter_invocation (
            project_id uuid, run_id uuid, manifest_ref uuid NOT NULL,
            cohort text NOT NULL CHECK(cohort IN ('primary','replication')),
            PRIMARY KEY(project_id,run_id), UNIQUE(project_id,manifest_ref,cohort),
            FOREIGN KEY(project_id,run_id) REFERENCES run,
            FOREIGN KEY(project_id,manifest_ref) REFERENCES research_version(project_id,version_ref)
        );
        ALTER TABLE counter_invocation ENABLE ROW LEVEL SECURITY;
        CREATE POLICY current_project ON counter_invocation
        USING(project_id=nullif(current_setting('eureka.project_id',true),'')::uuid);
        CREATE TABLE counter_measurement (
            project_id uuid, run_id uuid, manifest_ref uuid NOT NULL,
            cohort text NOT NULL CHECK(cohort IN ('primary','replication')),
            calls integer NOT NULL CHECK(calls BETWEEN 1 AND 150),
            visits integer NOT NULL CHECK(visits BETWEEN 1 AND 9300),
            output jsonb NOT NULL CHECK(jsonb_typeof(output)='object'),
            PRIMARY KEY(project_id,run_id), UNIQUE(project_id,manifest_ref,cohort),
            FOREIGN KEY(project_id,run_id) REFERENCES counter_invocation,
            FOREIGN KEY(project_id,manifest_ref) REFERENCES research_version(project_id,version_ref)
        );
        ALTER TABLE counter_measurement ENABLE ROW LEVEL SECURITY;
        CREATE POLICY current_project ON counter_measurement
        USING(project_id=nullif(current_setting('eureka.project_id',true),'')::uuid);
        CREATE FUNCTION counter_meter_evidence(run_ref uuid,account_ref uuid,evidence uuid)
        RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog AS $$
            INSERT INTO public.meter_evidence
            SELECT c.project_id,evidence,c.run_id,a.id,c.run_id,'executed',
                CASE a.unit_ref WHEN 'action' THEN c.calls ELSE c.visits END,
                encode(sha256(convert_to(row_to_json(c)::text,'UTF8')),'hex')
            FROM public.counter_measurement c
            JOIN public.budget_ledger l USING(project_id,run_id)
            JOIN public.budget_account a ON (a.project_id,a.id)=(l.project_id,l.account_id)
            WHERE c.project_id=nullif(current_setting('eureka.project_id',true),'')::uuid
                AND c.run_id=run_ref AND a.id=account_ref AND l.kind='unknown'
                AND l.effect_id=c.run_id AND a.kind='resource' AND a.unit_ref IN ('action','world_tick')
        $$;
        REVOKE ALL ON FUNCTION counter_meter_evidence(uuid,uuid,uuid) FROM PUBLIC;
        DO $$ DECLARE r text := 'eureka_kernel_' || (SELECT oid FROM pg_database WHERE datname=current_database());
        BEGIN EXECUTE format('GRANT SELECT,INSERT ON counter_invocation,counter_measurement TO %I',r);
            EXECUTE format('GRANT EXECUTE ON FUNCTION counter_meter_evidence(uuid,uuid,uuid) TO %I',r);
        END $$;
    """)


def downgrade() -> None:
    op.execute("""LOCK TABLE counter_invocation,counter_measurement IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN IF EXISTS(SELECT FROM counter_invocation) THEN RAISE EXCEPTION
            'Counter measurement history exists; retain it and forward-fix'; END IF; END $$;
        DROP FUNCTION counter_meter_evidence(uuid,uuid,uuid);
        DROP TABLE counter_measurement,counter_invocation""")
