"""Experiment sessions, isolated controlled worlds and immutable attempt receipts."""

from alembic import op

revision = "m008_sessions"
down_revision = "m007_decisions"
branch_labels = None
depends_on = None

PREVIOUS = """'Policy.Updated','GlobalGate.Changed','Project.Paused','Project.Resumed',
    'Authorization.Revoked','Workflow.Revised','Task.Created','Task.Ready','Task.Cancelled',
    'Task.Claimed','ResearchPermit.Closed','Budget.Changed','Budget.Exhausted',
    'Artifact.Submitted','Task.Submitted','Lease.Released','Lease.Expired','Task.RetryScheduled',
    'Task.Failed','Run.Closed','Goal.Created','ObservationWindow.Due','Proposal.Received',
    'Proposal.Decided','Hypothesis.Proposed','ResearchDecision.Committed','ResearchPermit.Issued',
    'Observation.Registered'"""
EVENTS = """'Task.Started','Session.Opened','Session.Stepped','Session.Interrupted','Session.Resumed',
    'Session.Closed','Action.IntentRegistered','Action.Committed','Action.NotExecuted',
    'Action.Uncertain','Action.Reconciled'"""
TABLES = (
    "session_plan",
    "experiment_session",
    "controlled_world",
    "experiment_action",
    "action_dispatch",
    "world_report",
    "world_report_checked",
    "world_dispute",
    "session_checkpoint_grant",
)


def events(values: str) -> None:
    op.execute(f"""ALTER TABLE domain_event DROP CONSTRAINT domain_event_event_type_check,
               ADD CONSTRAINT domain_event_event_type_check CHECK(event_type IN ({values}))""")


def upgrade() -> None:
    events(PREVIOUS + "," + EVENTS)
    op.execute("""
        CREATE TABLE session_plan (
            project_id uuid, policy_id uuid, template_ref text, world_ref text NOT NULL CHECK(world_ref='counter@1'),
            action_limit integer NOT NULL CHECK(action_limit>0), attempt_limit integer NOT NULL
            CHECK(attempt_limit BETWEEN 1 AND 8), PRIMARY KEY(project_id,policy_id,template_ref),
            FOREIGN KEY(project_id,policy_id) REFERENCES policy_version(project_id,id)
        );
        CREATE TABLE experiment_session (
            project_id uuid, id uuid, run_id uuid NOT NULL, world_id uuid NOT NULL UNIQUE,
            expires_at timestamptz NOT NULL, state text NOT NULL DEFAULT 'open'
                CHECK(state IN ('open','suspended','closed','expired')),
            last_seq integer NOT NULL DEFAULT 0 CHECK(last_seq>=0),
            world_version bigint NOT NULL CHECK(world_version>=0), observation bigint NOT NULL,
            action_limit integer NOT NULL CHECK(action_limit>0 AND last_seq<=action_limit),
            attempt_limit integer NOT NULL CHECK(attempt_limit BETWEEN 1 AND 8),
            version bigint NOT NULL DEFAULT 1 CHECK(version>0), suspension uuid, checkpoint uuid,
            PRIMARY KEY(project_id,id), FOREIGN KEY(project_id,run_id) REFERENCES run,
            CHECK((state='suspended')=(suspension IS NOT NULL))
        );
        CREATE UNIQUE INDEX live_session_run ON experiment_session(project_id,run_id)
            WHERE state IN ('open','suspended');
        CREATE TABLE controlled_world (
            project_id uuid, session_id uuid, version bigint NOT NULL CHECK(version>=0),
            position bigint NOT NULL, available boolean NOT NULL DEFAULT true,
            PRIMARY KEY(project_id,session_id), FOREIGN KEY(project_id,session_id) REFERENCES experiment_session
        );
        CREATE TABLE experiment_action (
            project_id uuid, id uuid UNIQUE, session_id uuid NOT NULL, seq integer NOT NULL CHECK(seq>0),
            digest text NOT NULL CHECK(digest ~ '^[a-f0-9]{64}$'),
            delta integer NOT NULL CHECK(delta IN (-1,1)), before_version bigint NOT NULL,
            attempt integer NOT NULL CHECK(attempt>0), version bigint NOT NULL CHECK(version>0),
            state text NOT NULL CHECK(state IN ('INTENT','UNKNOWN','NOT_EXECUTED','COMMITTED','ABANDONED')),
            receipt uuid, observation bigint,
            CHECK((state='COMMITTED')=(receipt IS NOT NULL) AND (receipt IS NULL)=(observation IS NULL)),
            PRIMARY KEY(project_id,id), UNIQUE(project_id,session_id,seq),
            UNIQUE(project_id,session_id,id), FOREIGN KEY(project_id,session_id) REFERENCES experiment_session
        );
        CREATE UNIQUE INDEX one_unresolved_action ON experiment_action(project_id,session_id)
            WHERE state IN ('INTENT','UNKNOWN','NOT_EXECUTED');
        CREATE TABLE session_checkpoint_grant (
            project_id uuid, action_id uuid, grant_id uuid, consent_version bigint CHECK(consent_version>0),
            PRIMARY KEY(project_id,action_id,grant_id,consent_version),
            FOREIGN KEY(project_id,action_id) REFERENCES experiment_action,
            FOREIGN KEY(project_id,grant_id) REFERENCES grant_record(project_id,id)
        );
        ALTER TABLE experiment_session ADD FOREIGN KEY(project_id,id,suspension)
            REFERENCES experiment_action(project_id,session_id,id),
            ADD FOREIGN KEY(project_id,checkpoint) REFERENCES experiment_action;
        CREATE TABLE action_dispatch (
            project_id uuid, action_id uuid, attempt integer CHECK(attempt>0), effect_id uuid NOT NULL UNIQUE,
            registered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(project_id,action_id,attempt), FOREIGN KEY(project_id,action_id) REFERENCES experiment_action
        );
        CREATE TABLE world_report (
            project_id uuid, id uuid, action_id uuid NOT NULL, attempt integer NOT NULL,
            executed boolean NOT NULL, fenced boolean NOT NULL, after_version bigint NOT NULL,
            observation bigint, ticks integer CHECK(ticks BETWEEN 0 AND 1),
            CHECK(executed=(observation IS NOT NULL)), PRIMARY KEY(project_id,id),
            FOREIGN KEY(project_id,action_id,attempt) REFERENCES action_dispatch
        );
        CREATE INDEX world_report_attempt ON world_report(project_id,action_id,attempt);
        CREATE TABLE world_report_checked (
            project_id uuid, report_id uuid, PRIMARY KEY(project_id,report_id),
            FOREIGN KEY(project_id,report_id) REFERENCES world_report
        );
        CREATE TABLE world_dispute (
            project_id uuid, session_id uuid, report_id uuid NOT NULL, reason text NOT NULL,
            PRIMARY KEY(project_id,session_id), FOREIGN KEY(project_id,session_id) REFERENCES experiment_session,
            FOREIGN KEY(project_id,report_id) REFERENCES world_report
        );
        CREATE FUNCTION session_meter_evidence(report uuid, account uuid, evidence uuid)
        RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
            INSERT INTO public.meter_evidence
            SELECT r.project_id,evidence,s.run_id,b.id,d.effect_id,
                CASE WHEN r.executed THEN 'executed' ELSE 'not_executed' END,
                CASE b.unit_ref WHEN 'action' THEN r.executed::integer ELSE r.ticks END,
                encode(sha256(convert_to(row_to_json(r)::text,'UTF8')),'hex')
            FROM public.world_report r JOIN public.action_dispatch d
                USING(project_id,action_id,attempt)
            JOIN public.experiment_action a ON (a.project_id,a.id)=(r.project_id,r.action_id)
            JOIN public.experiment_session s ON (s.project_id,s.id)=(a.project_id,a.session_id)
            JOIN public.budget_ledger l ON (l.project_id,l.run_id,l.effect_id)=(s.project_id,s.run_id,d.effect_id)
            JOIN public.budget_account b ON (b.project_id,b.id)=(l.project_id,l.account_id)
            WHERE r.project_id=nullif(current_setting('eureka.project_id',true),'')::uuid
                AND r.id=report AND b.id=account AND l.kind='unknown' AND (r.executed OR r.fenced)
                AND b.unit_ref IN ('action','world_tick')
        $$;
        REVOKE ALL ON FUNCTION session_meter_evidence(uuid,uuid,uuid) FROM PUBLIC;
        DO $$ DECLARE r text := quote_ident('eureka_kernel_' ||
            (SELECT oid FROM pg_database WHERE datname=current_database()));
        BEGIN
            EXECUTE 'GRANT SELECT ON session_plan,session_checkpoint_grant TO ' || r;
            EXECUTE 'GRANT SELECT,INSERT,UPDATE(state,last_seq,world_version,observation,version,suspension)
                ON experiment_session TO ' || r;
            EXECUTE 'GRANT SELECT,INSERT,UPDATE(version,position) ON controlled_world TO ' || r;
            EXECUTE 'GRANT SELECT,INSERT,UPDATE(attempt,state,version,receipt,observation)
                ON experiment_action TO ' || r;
            EXECUTE 'GRANT SELECT,INSERT ON action_dispatch,world_report,world_report_checked,world_dispute TO ' || r;
            EXECUTE 'GRANT EXECUTE ON FUNCTION session_meter_evidence(uuid,uuid,uuid) TO ' || r;
        END $$;
    """)
    for table in TABLES:
        op.execute(f"""ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
            CREATE POLICY current_project ON {table}
            USING (project_id=nullif(current_setting('eureka.project_id',true),'')::uuid)""")


def downgrade() -> None:
    op.execute("""
        LOCK TABLE session_plan,experiment_session IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN IF EXISTS(SELECT FROM experiment_session) OR EXISTS(SELECT FROM session_plan)
            THEN RAISE EXCEPTION 'M008 contains session history; retain it and forward-fix'; END IF;
        END $$;
        DROP FUNCTION session_meter_evidence(uuid,uuid,uuid);
        DROP TABLE session_checkpoint_grant,world_dispute,world_report_checked,world_report,action_dispatch,controlled_world,
                   experiment_action,experiment_session,session_plan;
    """)
    # A deployed ARP sibling can already have ordinary Task.Started history.
    has_arp = (
        op.get_bind()
        .exec_driver_sql("SELECT to_regclass('public.arp_attempt') IS NOT NULL")
        .scalar_one()
    )
    events(PREVIOUS + (",'Task.Started'" if has_arp else ""))
