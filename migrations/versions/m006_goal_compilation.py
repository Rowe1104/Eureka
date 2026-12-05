"""Private S2 research configuration, goal coverage and immutable candidate records."""

from alembic import op

revision = "m006_goal_compilation"
down_revision = "m004_scan_token"
branch_labels = None
depends_on = None

PREVIOUS = """'Policy.Updated','GlobalGate.Changed','Project.Paused','Project.Resumed',
    'Authorization.Revoked','Workflow.Revised','Task.Created','Task.Ready','Task.Cancelled',
    'Task.Claimed','ResearchPermit.Closed','Budget.Changed','Budget.Exhausted',
    'Artifact.Submitted','Task.Submitted','Lease.Released','Lease.Expired','Task.RetryScheduled',
    'Task.Failed','Run.Closed'"""
EVENTS = """'Goal.Created','ObservationWindow.Due','Proposal.Received','Proposal.Decided',
    'Hypothesis.Proposed'"""
CONFIG = ("research_pack", "research_template", "approved_method", "intent_freeze")
HISTORY = (
    "research_decision_head",
    "research_goal",
    "planned_window",
    "due_window",
    "research_proposal",
    "proposed_lead",
    "lead_competition",
    "research_intent",
    "proposal_step",
)


def _events(values: str) -> None:
    op.execute(f"""ALTER TABLE domain_event DROP CONSTRAINT domain_event_event_type_check,
        ADD CONSTRAINT domain_event_event_type_check CHECK(event_type IN ({values}))""")


def upgrade() -> None:
    _events(PREVIOUS + "," + EVENTS)
    op.execute("""
        CREATE TABLE research_pack (
            project_id uuid, id uuid, policy_id uuid NOT NULL, protocol text NOT NULL,
            profile jsonb NOT NULL, baseline_type text NOT NULL, output_schema text NOT NULL,
            max_seconds integer NOT NULL CHECK(max_seconds>0), caps jsonb NOT NULL,
            derivation_limit integer NOT NULL CHECK(derivation_limit BETWEEN 0 AND 10000),
            PRIMARY KEY(project_id,id), FOREIGN KEY(project_id,policy_id) REFERENCES policy_version(project_id,id)
        );
        CREATE TABLE approved_method (
            project_id uuid, id uuid, policy_id uuid NOT NULL, protocol text NOT NULL,
            phase text NOT NULL CHECK(phase IN ('pilot','formal')), output_schema text NOT NULL,
            spec_sha256 text NOT NULL CHECK(spec_sha256 ~ '^[a-f0-9]{64}$'),
            PRIMARY KEY(project_id,id), FOREIGN KEY(project_id,policy_id) REFERENCES policy_version(project_id,id)
        );
        CREATE TABLE research_template (
            project_id uuid, id uuid, policy_id uuid NOT NULL, protocol text NOT NULL,
            task_type text NOT NULL, phase text NOT NULL CHECK(phase IN ('pilot','formal')),
            output_schema text NOT NULL, method_id uuid, requirements jsonb NOT NULL,
            max_seconds integer NOT NULL CHECK(max_seconds>0), caps jsonb NOT NULL,
            PRIMARY KEY(project_id,id), UNIQUE(project_id,policy_id,protocol,task_type,phase),
            FOREIGN KEY(project_id,method_id) REFERENCES approved_method,
            FOREIGN KEY(project_id,policy_id) REFERENCES policy_version(project_id,id)
        );
        CREATE TABLE research_decision_head (
            project_id uuid PRIMARY KEY REFERENCES project, version bigint NOT NULL DEFAULT 0 CHECK(version>=0)
        );
        CREATE TABLE research_goal (
            project_id uuid, id uuid, workflow_id uuid NOT NULL, pack_id uuid NOT NULL,
            question text NOT NULL, created_event uuid NOT NULL,
            created_xid xid8 NOT NULL DEFAULT pg_current_xact_id(),
            PRIMARY KEY(project_id,id), UNIQUE(project_id,workflow_id), UNIQUE(project_id,id,workflow_id),
            FOREIGN KEY(project_id) REFERENCES research_decision_head,
            FOREIGN KEY(project_id,workflow_id) REFERENCES workflow,
            FOREIGN KEY(project_id,pack_id) REFERENCES research_pack,
            FOREIGN KEY(project_id,created_event) REFERENCES domain_event(project_id,id)
        );
        CREATE TABLE intent_freeze (
            project_id uuid, id uuid, goal_id uuid NOT NULL, binding_sha256 text NOT NULL CHECK(binding_sha256 ~ '^[a-f0-9]{64}$'),
            batch_ref uuid NOT NULL, sampling_plan_ref uuid NOT NULL,
            PRIMARY KEY(project_id,id), UNIQUE(project_id,goal_id,batch_ref),
            FOREIGN KEY(project_id,goal_id) REFERENCES research_goal
        );
        CREATE TABLE planned_window (
            project_id uuid, goal_id uuid, subject_config text, window_key text, due_at timestamptz NOT NULL,
            source_id uuid NOT NULL, subject_version text, PRIMARY KEY(project_id,goal_id,subject_config,window_key),
            FOREIGN KEY(project_id,goal_id) REFERENCES research_goal,
            FOREIGN KEY(project_id,source_id) REFERENCES artifact_version
        );
        CREATE TABLE due_window (
            project_id uuid, goal_id uuid, subject_config text, window_key text, event_id uuid NOT NULL,
            PRIMARY KEY(project_id,goal_id,subject_config,window_key),
            FOREIGN KEY(project_id,goal_id,subject_config,window_key) REFERENCES planned_window,
            FOREIGN KEY(project_id,event_id) REFERENCES domain_event(project_id,id)
        );
        CREATE TABLE research_proposal (
            project_id uuid, id uuid, goal_id uuid NOT NULL, workflow_id uuid NOT NULL, revision bigint NOT NULL,
            actor_id uuid NOT NULL REFERENCES actor, grant_id uuid NOT NULL, consent_version bigint NOT NULL,
            run_id uuid, signature text NOT NULL, source_versions jsonb NOT NULL, body jsonb NOT NULL,
            received uuid NOT NULL, decided uuid NOT NULL, created_xid xid8 NOT NULL DEFAULT pg_current_xact_id(),
            PRIMARY KEY(project_id,id),
            UNIQUE(project_id,goal_id,id),
            UNIQUE(project_id,goal_id,actor_id,grant_id,consent_version,signature),
            FOREIGN KEY(project_id,goal_id) REFERENCES research_goal,
            FOREIGN KEY(project_id,goal_id,workflow_id) REFERENCES research_goal(project_id,id,workflow_id),
            FOREIGN KEY(project_id,workflow_id,revision) REFERENCES workflow_revision,
            FOREIGN KEY(project_id,grant_id,actor_id) REFERENCES grant_record(project_id,id,actor_id),
            FOREIGN KEY(project_id,run_id) REFERENCES run,
            FOREIGN KEY(project_id,received) REFERENCES domain_event(project_id,id),
            FOREIGN KEY(project_id,decided) REFERENCES domain_event(project_id,id)
        );
        CREATE TABLE proposed_lead (
            project_id uuid, id uuid, family_ref uuid NOT NULL, revision bigint NOT NULL CHECK(revision=1),
            statement text NOT NULL, prediction text NOT NULL, PRIMARY KEY(project_id,id,revision),
            FOREIGN KEY(project_id,family_ref) REFERENCES research_proposal,
            UNIQUE(project_id,family_ref,id,revision)
        );
        CREATE TABLE lead_competition (
            project_id uuid, family_ref uuid, left_id uuid, left_revision bigint NOT NULL,
            right_id uuid, right_revision bigint NOT NULL, CHECK(left_id<right_id),
            PRIMARY KEY(project_id,family_ref,left_id,left_revision,right_id,right_revision),
            FOREIGN KEY(project_id,family_ref,left_id,left_revision) REFERENCES proposed_lead(project_id,family_ref,id,revision),
            FOREIGN KEY(project_id,family_ref,right_id,right_revision) REFERENCES proposed_lead(project_id,family_ref,id,revision)
        );
        CREATE TABLE research_intent (
            project_id uuid, id uuid, goal_id uuid NOT NULL, proposal_id uuid NOT NULL,
            signature text NOT NULL, status text NOT NULL CHECK(status IN
                ('compiled','missing_template','missing_method','missing_budget','needs_discriminator',
                 'derivation_limit','dependency_blocked','freeze_required')),
            package jsonb NOT NULL, recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(project_id,id), UNIQUE(project_id,goal_id,id), UNIQUE(project_id,goal_id,signature),
            FOREIGN KEY(project_id,goal_id) REFERENCES research_goal,
            FOREIGN KEY(project_id,goal_id,proposal_id) REFERENCES research_proposal(project_id,goal_id,id)
        );
        CREATE TABLE proposal_step (
            project_id uuid, proposal_id uuid, local_id text, intent_id uuid NOT NULL, goal_id uuid NOT NULL,
            PRIMARY KEY(project_id,proposal_id,local_id),
            FOREIGN KEY(project_id,goal_id,proposal_id) REFERENCES research_proposal(project_id,goal_id,id),
            FOREIGN KEY(project_id,goal_id,intent_id) REFERENCES research_intent(project_id,goal_id,id)
        );
        CREATE FUNCTION require_open_research_parent() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_TABLE_NAME='planned_window' THEN
                PERFORM FROM research_goal WHERE project_id=NEW.project_id AND id=NEW.goal_id
                    AND created_xid=pg_current_xact_id();
            ELSIF TG_TABLE_NAME IN ('proposed_lead','lead_competition') THEN
                PERFORM FROM research_proposal WHERE project_id=NEW.project_id AND id=NEW.family_ref
                    AND created_xid=pg_current_xact_id();
            ELSE
                PERFORM FROM research_proposal WHERE project_id=NEW.project_id AND id=NEW.proposal_id
                    AND created_xid=pg_current_xact_id();
            END IF;
            IF NOT FOUND THEN RAISE EXCEPTION 'sealed research parent'; END IF;
            RETURN NEW;
        END $$;
    """)
    for table in (*CONFIG, *HISTORY):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"""CREATE POLICY current_project ON {table}
            USING(project_id=nullif(current_setting('eureka.project_id',true),'')::uuid)""")
    for table in (
        "planned_window",
        "proposed_lead",
        "lead_competition",
        "research_intent",
        "proposal_step",
    ):
        op.execute(f"""CREATE TRIGGER sealed_research_parent BEFORE INSERT ON {table}
            FOR EACH ROW EXECUTE FUNCTION require_open_research_parent()""")
    op.execute(f"""DO $$ DECLARE role_name text := quote_ident('eureka_kernel_' ||
        (SELECT oid FROM pg_database WHERE datname=current_database())); BEGIN
        EXECUTE 'GRANT SELECT ON {",".join(CONFIG)} TO ' || role_name;
        EXECUTE 'GRANT SELECT,INSERT ON {",".join(HISTORY)} TO ' || role_name;
        END $$""")


def downgrade() -> None:
    tables = ",".join((*CONFIG, *HISTORY))
    op.execute(f"LOCK TABLE {tables} IN ACCESS EXCLUSIVE MODE")
    exists = " OR ".join(f"EXISTS(SELECT FROM {t})" for t in (*CONFIG, *HISTORY))
    op.execute(f"""DO $$ BEGIN IF {exists} THEN
        RAISE EXCEPTION 'Research configuration or history exists; retain it and forward-fix';
        END IF; END $$""")
    op.execute(f"DROP TABLE {tables}")
    op.execute("DROP FUNCTION require_open_research_parent()")
    _events(PREVIOUS)
