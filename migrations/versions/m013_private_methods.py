"""Append-only private synthetic method versions, pilot evidence and decisions."""

from alembic import op

revision = "m013_private_methods"
down_revision = "m012_read_snapshots"
branch_labels = None
depends_on = None

TABLES = (
    "method_lab",
    "method_candidate",
    "method_history",
    "method_compile",
    "method_invocation",
    "method_result",
)


def upgrade() -> None:
    op.execute("""
        ALTER TABLE domain_event RENAME CONSTRAINT domain_event_event_type_check TO pre_method_event_types;
        DO $$ DECLARE previous text; BEGIN
            SELECT pg_get_expr(conbin,conrelid) INTO STRICT previous FROM pg_constraint
            WHERE conrelid='domain_event'::regclass AND conname='pre_method_event_types';
            EXECUTE format('ALTER TABLE domain_event ADD CONSTRAINT domain_event_event_type_check
                CHECK ((%s) OR event_type IN (%L,%L,%L,%L,%L))', previous,'Method.Proposed',
                'Method.TrialAdmitted','Method.TrialCompleted','Method.ValidationRecorded','Method.ActivationChanged');
            EXECUTE format('COMMENT ON CONSTRAINT domain_event_event_type_check ON domain_event IS %L',previous);
        END $$;
        ALTER TABLE domain_event DROP CONSTRAINT pre_method_event_types;
        CREATE TABLE method_lab (
            project_id uuid, goal_id uuid, phase text CHECK(phase IN ('pilot','formal')),
            template_id uuid NOT NULL, source_id uuid NOT NULL,
            PRIMARY KEY(project_id,goal_id,phase),
            FOREIGN KEY(project_id,goal_id) REFERENCES research_goal,
            FOREIGN KEY(project_id,template_id) REFERENCES research_template,
            FOREIGN KEY(project_id,source_id) REFERENCES artifact_version
        );
        CREATE TABLE method_candidate (
            project_id uuid, id uuid, method_id uuid NOT NULL, version integer NOT NULL CHECK(version>0),
            intent_id uuid NOT NULL, author uuid NOT NULL REFERENCES actor, policy_id uuid NOT NULL,
            proposal jsonb NOT NULL, spec jsonb NOT NULL, bundle jsonb NOT NULL,
            PRIMARY KEY(project_id,id), UNIQUE(project_id,method_id,version),
            FOREIGN KEY(project_id,intent_id) REFERENCES research_intent,
            FOREIGN KEY(project_id,policy_id) REFERENCES policy_version(project_id,id)
        );
        CREATE TABLE method_history (
            project_id uuid, version_id uuid, ordinal integer CHECK(ordinal>0),
            state text NOT NULL CHECK(state IN ('PROPOSED','SANDBOX_READY','TESTED','PILOT_APPROVED','FORMAL_APPROVED','REJECTED','REVOKED')),
            actor_id uuid NOT NULL REFERENCES actor, event_id uuid NOT NULL, record jsonb NOT NULL,
            PRIMARY KEY(project_id,version_id,ordinal), UNIQUE(project_id,event_id),
            FOREIGN KEY(project_id,version_id) REFERENCES method_candidate,
            FOREIGN KEY(project_id,event_id) REFERENCES domain_event(project_id,id)
        );
        CREATE TABLE method_compile (
            project_id uuid, version_id uuid, stage text, snapshot_key text, intent_id uuid NOT NULL,
            PRIMARY KEY(project_id,version_id,stage,snapshot_key), UNIQUE(project_id,intent_id),
            FOREIGN KEY(project_id,version_id) REFERENCES method_candidate,
            FOREIGN KEY(project_id,intent_id) REFERENCES research_intent
        );
        CREATE TABLE method_invocation (
            project_id uuid, run_id uuid, version_id uuid NOT NULL,
            PRIMARY KEY(project_id,run_id),
            FOREIGN KEY(project_id,run_id) REFERENCES run,
            FOREIGN KEY(project_id,version_id) REFERENCES method_candidate
        );
        CREATE TABLE method_result (
            project_id uuid, run_id uuid, output jsonb NOT NULL,
            PRIMARY KEY(project_id,run_id), FOREIGN KEY(project_id,run_id) REFERENCES method_invocation
        );
        CREATE FUNCTION method_meter_evidence(run_ref uuid,account_ref uuid,evidence uuid) RETURNS void
        LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog AS $$
            INSERT INTO public.meter_evidence
            SELECT i.project_id,evidence,i.run_id,b.id,i.run_id,'executed',1,
                encode(sha256(convert_to(row_to_json(i)::text,'UTF8')),'hex')
            FROM public.method_invocation i JOIN public.budget_ledger l USING(project_id,run_id)
            JOIN public.budget_account b ON (b.project_id,b.id)=(l.project_id,l.account_id)
            WHERE i.project_id=nullif(current_setting('eureka.project_id',true),'')::uuid
                AND i.run_id=run_ref AND b.id=account_ref AND l.kind='unknown' AND l.effect_id=i.run_id
                AND b.kind='resource' AND b.unit_ref='method_attempt'
        $$;
        REVOKE ALL ON FUNCTION method_meter_evidence(uuid,uuid,uuid) FROM PUBLIC;
        DO $$ BEGIN EXECUTE format('GRANT EXECUTE ON FUNCTION method_meter_evidence(uuid,uuid,uuid) TO %I',
            'eureka_kernel_' || (SELECT oid FROM pg_database WHERE datname=current_database())); END $$;
    """)
    for table in TABLES:
        privileges = "SELECT" if table == "method_lab" else "SELECT,INSERT"
        op.execute(f"""ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
            CREATE POLICY current_project ON {table}
            USING(project_id=nullif(current_setting('eureka.project_id',true),'')::uuid);
            DO $$ BEGIN EXECUTE format('GRANT {privileges} ON {table} TO %I','eureka_kernel_' ||
                (SELECT oid FROM pg_database WHERE datname=current_database())); END $$""")


def downgrade() -> None:
    op.execute(f"LOCK TABLE {','.join(TABLES)} IN ACCESS EXCLUSIVE MODE")
    exists = " OR ".join(f"EXISTS(SELECT FROM {table})" for table in TABLES)
    op.execute(f"""DO $$ BEGIN IF {exists} THEN RAISE EXCEPTION
        'Method configuration or history exists; retain it and forward-fix'; END IF; END $$""")
    op.execute("""DO $$ DECLARE previous text; BEGIN
        SELECT obj_description(oid,'pg_constraint') INTO STRICT previous FROM pg_constraint
        WHERE conrelid='domain_event'::regclass AND conname='domain_event_event_type_check';
        EXECUTE format('ALTER TABLE domain_event DROP CONSTRAINT domain_event_event_type_check,
            ADD CONSTRAINT domain_event_event_type_check CHECK (%s)',previous);
        END $$""")
    op.execute("DROP FUNCTION method_meter_evidence(uuid,uuid,uuid)")
    op.execute(f"DROP TABLE {','.join(reversed(TABLES))}")
