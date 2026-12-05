"""Immutable confirmation plans, allocations, blinded scores and analysis versions."""

from alembic import op

revision = "m009_confirmation"
down_revision = "m008_sessions"
branch_labels = None
depends_on = None

BASE_EVENTS = """'Policy.Updated','GlobalGate.Changed','Project.Paused','Project.Resumed',
    'Authorization.Revoked','Workflow.Revised','Task.Created','Task.Ready','Task.Cancelled',
    'Task.Claimed','ResearchPermit.Closed','Budget.Changed','Budget.Exhausted',
    'Artifact.Submitted','Task.Submitted','Lease.Released','Lease.Expired','Task.RetryScheduled',
    'Task.Failed','Run.Closed','Goal.Created','ObservationWindow.Due','Proposal.Received',
    'Proposal.Decided','Hypothesis.Proposed','ResearchDecision.Committed','ResearchPermit.Issued',
    'Observation.Registered'"""
SESSION_EVENTS = """'Task.Started','Session.Opened','Session.Stepped','Session.Interrupted','Session.Resumed',
    'Session.Closed','Action.IntentRegistered','Action.Committed','Action.NotExecuted',
    'Action.Uncertain','Action.Reconciled'"""
CONFIG = ("confirmation_role", "confirmation_protocol", "confirmation_withdrawal")
HISTORY = (
    "frozen_snapshot",
    "confirmation_batch",
    "confirmation_sample",
    "sample_session",
    "sample_exposure",
    "confirmation_scores",
    "confirmation_analysis",
    "confirmed_unit",
    "confirmation_receipt",
    "sample_terminal",
    "analysis_access",
)


def events(values: str) -> None:
    op.execute(f"""ALTER TABLE domain_event DROP CONSTRAINT domain_event_event_type_check,
               ADD CONSTRAINT domain_event_event_type_check CHECK(event_type IN ({values}))""")


def upgrade() -> None:
    events(BASE_EVENTS + "," + SESSION_EVENTS + ",'Snapshot.Frozen','Analysis.Recorded'")
    op.execute("""
        CREATE TABLE confirmation_role (
            project_id uuid, actor_id uuid REFERENCES actor, grant_id uuid NOT NULL, consent_version bigint NOT NULL,
            duty text NOT NULL CHECK(duty IN ('approve','generate','score','analyze')),
            team text NOT NULL CHECK(team<>''), implementation text NOT NULL CHECK(implementation<>''),
            PRIMARY KEY(project_id,actor_id), FOREIGN KEY(project_id,grant_id) REFERENCES grant_record(project_id,id)
        );
        CREATE TABLE confirmation_protocol (
            project_id uuid, id uuid, policy_id uuid NOT NULL, archive jsonb NOT NULL,
            sha256 text NOT NULL CHECK(sha256 ~ '^[a-f0-9]{64}$'), PRIMARY KEY(project_id,id),
            FOREIGN KEY(project_id,policy_id) REFERENCES policy_version(project_id,id)
        );
        CREATE TABLE confirmation_withdrawal (
            project_id uuid, protocol_id uuid, reason text NOT NULL, PRIMARY KEY(project_id,protocol_id),
            FOREIGN KEY(project_id,protocol_id) REFERENCES confirmation_protocol
        );
        CREATE TABLE frozen_snapshot (
            project_id uuid, id uuid, protocol_id uuid NOT NULL, basis_id uuid NOT NULL,
            package jsonb NOT NULL, archive jsonb NOT NULL, digest text NOT NULL,
            signer uuid NOT NULL REFERENCES actor, frozen_at timestamptz NOT NULL DEFAULT clock_timestamp(), replicates uuid,
            event_id uuid NOT NULL, PRIMARY KEY(project_id,id),
            FOREIGN KEY(project_id,basis_id) REFERENCES research_intent,
            FOREIGN KEY(project_id,protocol_id) REFERENCES confirmation_protocol,
            FOREIGN KEY(project_id,event_id) REFERENCES domain_event(project_id,id)
        );
        CREATE TABLE confirmation_batch (
            project_id uuid, id uuid, snapshot_id uuid NOT NULL,
            allocated_at timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY(project_id,id),
            UNIQUE(project_id,snapshot_id), FOREIGN KEY(project_id,snapshot_id) REFERENCES frozen_snapshot
        );
        CREATE TABLE confirmation_sample (
            project_id uuid, id uuid, batch_id uuid NOT NULL, ordinal integer NOT NULL,
            arm text NOT NULL CHECK(arm IN ('control','candidate')), unit_id uuid, source_id uuid NOT NULL,
            PRIMARY KEY(project_id,id), UNIQUE(project_id,batch_id,ordinal,arm),
            FOREIGN KEY(project_id,batch_id) REFERENCES confirmation_batch
        );
        CREATE TABLE sample_session (
            project_id uuid, session_id uuid, sample_id uuid NOT NULL, factors jsonb NOT NULL, PRIMARY KEY(project_id,session_id),
            run_id uuid NOT NULL, UNIQUE(project_id,sample_id,run_id), FOREIGN KEY(project_id,session_id) REFERENCES experiment_session,
            FOREIGN KEY(project_id,run_id) REFERENCES run,
            FOREIGN KEY(project_id,sample_id) REFERENCES confirmation_sample
        );
        CREATE TABLE sample_exposure (
            project_id uuid, id uuid, source_id uuid NOT NULL, unit_id uuid, actor_id uuid NOT NULL REFERENCES actor,
            purpose text NOT NULL CHECK(purpose IN ('selection','truth','blind_assignment','scoring')),
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY(project_id,id)
        );
        CREATE TABLE sample_terminal (
            project_id uuid, session_id uuid, completed boolean NOT NULL, reason text NOT NULL,
            PRIMARY KEY(project_id,session_id), FOREIGN KEY(project_id,session_id) REFERENCES sample_session
        );
        CREATE INDEX exposure_source ON sample_exposure(project_id,source_id);
        CREATE INDEX exposure_unit ON sample_exposure(project_id,unit_id);
        CREATE INDEX allocated_units ON confirmation_sample(project_id,unit_id);
        CREATE INDEX allocated_sources ON confirmation_sample(project_id,source_id);
        CREATE VIEW confirmation_admission WITH (security_invoker=true) AS
            SELECT a.project_id,a.id,a.batch_id,
                CASE WHEN a.unit_id IS NULL OR source->>'history'='unknown' THEN 'unverified_source'
                     WHEN source->>'history'='exposed' OR ledger->'sources' ? a.source_id::text
                       OR ledger->'units' ? a.unit_id::text OR EXISTS(SELECT FROM sample_exposure e
                         WHERE e.project_id=a.project_id AND (e.source_id=a.source_id OR e.unit_id=a.unit_id)
                         AND e.purpose IN ('selection','truth')) THEN 'exposed'
                     WHEN EXISTS(SELECT FROM confirmation_sample z JOIN confirmation_batch prior
                         ON (prior.project_id,prior.id)=(z.project_id,z.batch_id)
                         WHERE z.project_id=a.project_id AND (z.source_id=a.source_id OR z.unit_id=a.unit_id)
                         AND (prior.allocated_at,prior.id,z.ordinal)<(b.allocated_at,b.id,a.ordinal))
                         THEN 'reused_unit' END AS reason
            FROM confirmation_sample a JOIN confirmation_batch b ON (b.project_id,b.id)=(a.project_id,a.batch_id)
            JOIN frozen_snapshot f ON (f.project_id,f.id)=(b.project_id,b.snapshot_id)
            CROSS JOIN LATERAL (SELECT (f.archive->'objects'->(f.archive->'plan'->>'sampling_plan_ref'))->a.ordinal AS source,
                 f.archive->'objects'->(f.archive->'plan'->>'exposure_ledger_ref') AS ledger) cfg;
        CREATE TABLE confirmation_scores (
            project_id uuid, batch_id uuid, scorer uuid NOT NULL REFERENCES actor, inputs jsonb NOT NULL,
            scored_at timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY(project_id,batch_id),
            FOREIGN KEY(project_id,batch_id) REFERENCES confirmation_batch
        );
        CREATE TABLE confirmation_analysis (
            project_id uuid, id uuid, batch_id uuid NOT NULL, snapshot_id uuid NOT NULL, prior_id uuid,
            mode text NOT NULL CHECK(mode IN ('formal','recompute','post_hoc')), inputs jsonb NOT NULL,
            report jsonb NOT NULL, analyst uuid NOT NULL REFERENCES actor,
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY(project_id,id),
            CHECK((prior_id IS NULL)=(mode='formal')), FOREIGN KEY(project_id,batch_id) REFERENCES confirmation_scores,
            FOREIGN KEY(project_id,snapshot_id) REFERENCES frozen_snapshot,
            FOREIGN KEY(project_id,prior_id) REFERENCES confirmation_analysis
        );
        CREATE UNIQUE INDEX first_analysis ON confirmation_analysis(project_id,batch_id) WHERE mode='formal';
        ALTER TABLE frozen_snapshot ADD FOREIGN KEY(project_id,replicates) REFERENCES confirmation_analysis;
        CREATE TABLE confirmed_unit (
            project_id uuid, unit_id uuid, analysis_id uuid NOT NULL, source_id uuid NOT NULL,
            PRIMARY KEY(project_id,unit_id), UNIQUE(project_id,source_id),
            FOREIGN KEY(project_id,analysis_id) REFERENCES confirmation_analysis
        );
        CREATE TABLE confirmation_receipt (
            project_id uuid REFERENCES project, actor_id uuid REFERENCES actor, command_id uuid, result_id uuid NOT NULL,
            PRIMARY KEY(project_id,actor_id,command_id)
        );
        CREATE TABLE analysis_access (
            project_id uuid, id uuid, analysis_id uuid NOT NULL, viewer uuid NOT NULL REFERENCES actor,
            grant_id uuid NOT NULL, consent_version bigint NOT NULL, accessed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(project_id,id), FOREIGN KEY(project_id,analysis_id) REFERENCES confirmation_analysis,
            FOREIGN KEY(project_id,grant_id) REFERENCES grant_record(project_id,id)
        );
        CREATE FUNCTION confirmation_closed(batch uuid) RETURNS boolean LANGUAGE sql STABLE
            SECURITY DEFINER SET search_path=pg_catalog,public AS $$
            SELECT EXISTS(SELECT FROM public.confirmation_scores WHERE batch_id=batch
                AND project_id=nullif(current_setting('eureka.project_id',true),'')::uuid)
        $$;
        REVOKE ALL ON FUNCTION confirmation_closed(uuid) FROM PUBLIC;
    """)
    for table in (*CONFIG, *HISTORY):
        rights = "SELECT" if table in CONFIG else "SELECT,INSERT"
        op.execute(f"""ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
            CREATE POLICY current_project ON {table}
            USING(project_id=nullif(current_setting('eureka.project_id',true),'')::uuid);
            DO $$ BEGIN EXECUTE 'GRANT {rights} ON {table} TO ' || quote_ident('eureka_kernel_' ||
                (SELECT oid FROM pg_database WHERE datname=current_database())); END $$""")
    for table in ("confirmation_scores", "confirmation_analysis"):
        op.execute(f"""CREATE POLICY scientific_access ON {table} AS RESTRICTIVE USING(
            EXISTS(SELECT FROM confirmation_role c JOIN grant_record g
                ON (g.project_id,g.id,g.consent_version,g.actor_id)=(c.project_id,c.grant_id,c.consent_version,c.actor_id)
                WHERE c.project_id={table}.project_id AND c.actor_id=nullif(current_setting('eureka.actor_id',true),'')::uuid
                AND c.duty IN ('score','analyze','approve') AND NOT g.pending AND g.revoked_at IS NULL
                AND g.expires_at>clock_timestamp() AND 'project:read'=ANY(g.scopes)))""")
    op.execute("""DO $$ BEGIN EXECUTE 'GRANT EXECUTE ON FUNCTION confirmation_closed(uuid) TO ' ||
                quote_ident('eureka_kernel_' || (SELECT oid FROM pg_database WHERE datname=current_database()));
                EXECUTE 'GRANT SELECT ON confirmation_admission TO ' || quote_ident('eureka_kernel_' ||
                (SELECT oid FROM pg_database WHERE datname=current_database()));
                EXECUTE 'GRANT INSERT ON intent_freeze TO ' || quote_ident('eureka_kernel_' ||
                (SELECT oid FROM pg_database WHERE datname=current_database())); END $$""")


def downgrade() -> None:
    tables = ", ".join((*CONFIG, *HISTORY))
    present = " OR ".join(f"EXISTS(SELECT FROM {table})" for table in (*CONFIG, *HISTORY))
    op.execute(f"""LOCK TABLE {tables} IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN IF {present} THEN RAISE EXCEPTION 'M009 contains confirmation history; retain and forward-fix';
        END IF; END $$;
        DO $$ BEGIN EXECUTE 'REVOKE INSERT ON intent_freeze FROM ' || quote_ident('eureka_kernel_' ||
            (SELECT oid FROM pg_database WHERE datname=current_database()));
        END $$;
        DROP FUNCTION confirmation_closed(uuid);
        DROP VIEW confirmation_admission;
        DROP TABLE {tables}""")
    events(BASE_EVENTS + "," + SESSION_EVENTS)
