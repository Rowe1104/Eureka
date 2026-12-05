"""Private selection facts, frozen rounds and compiled task bindings."""

from alembic import op

revision = "m007_decisions"
down_revision = "m006_merge_model_goal"
branch_labels = None
depends_on = None

CONFIG = ("decision_policy", "decision_template")
HISTORY = (
    "decision_observation",
    "decision_round",
    "decision_task",
    "decision_cap",
    "decision_wakeup",
)
MATERIALIZE = (
    "research_permit,cost_bound,execution_plan,plan_bound,executor_offer,task_material,task_input"
)
PREVIOUS = """'Policy.Updated','GlobalGate.Changed','Project.Paused','Project.Resumed',
    'Authorization.Revoked','Workflow.Revised','Task.Created','Task.Ready','Task.Cancelled',
    'Task.Claimed','ResearchPermit.Closed','Budget.Changed','Budget.Exhausted',
    'Artifact.Submitted','Task.Submitted','Lease.Released','Lease.Expired','Task.RetryScheduled',
    'Task.Failed','Run.Closed','Goal.Created','ObservationWindow.Due','Proposal.Received',
    'Proposal.Decided','Hypothesis.Proposed'"""


def events(values: str) -> None:
    op.execute(f"""ALTER TABLE domain_event DROP CONSTRAINT domain_event_event_type_check,
        ADD CONSTRAINT domain_event_event_type_check CHECK(event_type IN ({values}))""")


def upgrade() -> None:
    events(
        PREVIOUS + ",'ResearchDecision.Committed','ResearchPermit.Issued','Observation.Registered'"
    )
    op.execute("""
        CREATE TABLE decision_scan_progress (
            project_id uuid PRIMARY KEY REFERENCES recovery_binding ON DELETE CASCADE,
            failures integer NOT NULL DEFAULT 0 CHECK (failures>=0), last_error text, retry_at timestamptz,
            CHECK ((failures=0 AND last_error IS NULL AND retry_at IS NULL)
                OR (failures>0 AND last_error IS NOT NULL AND retry_at IS NOT NULL))
        );
        INSERT INTO decision_scan_progress(project_id) SELECT project_id FROM recovery_binding;
        CREATE FUNCTION bind_decision_scan() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP='UPDATE' AND
                (OLD.actor_id,OLD.grant_id,OLD.consent_version,OLD.global_generation,OLD.project_generation)
                IS NOT DISTINCT FROM
                (NEW.actor_id,NEW.grant_id,NEW.consent_version,NEW.global_generation,NEW.project_generation)
            THEN RETURN NEW; END IF;
            INSERT INTO decision_scan_progress(project_id) VALUES (NEW.project_id)
            ON CONFLICT(project_id) DO UPDATE SET failures=0,last_error=NULL,retry_at=NULL;
            RETURN NEW;
        END $$;
        CREATE TRIGGER decision_scan_binding AFTER INSERT OR UPDATE OF actor_id,grant_id,
            consent_version,global_generation,project_generation ON recovery_binding
            FOR EACH ROW EXECUTE FUNCTION bind_decision_scan();
        ALTER TABLE research_decision_head ADD COLUMN cursor_position integer NOT NULL DEFAULT 0;
        CREATE TABLE decision_policy (
            project_id uuid, id uuid, policy_id uuid NOT NULL, revision bigint NOT NULL CHECK(revision>0),
            rotation text[] NOT NULL CHECK (rotation @> ARRAY['followup','challenge','new_direction']
                AND rotation <@ ARRAY['followup','challenge','new_direction'] AND cardinality(rotation)<=32
                AND array_position(rotation,NULL) IS NULL),
            primary_unit text NOT NULL, low_max bigint NOT NULL CHECK(low_max>=0),
            middle_max bigint NOT NULL CHECK(middle_max>low_max), ttl_seconds integer NOT NULL CHECK(ttl_seconds BETWEEN 1 AND 86400),
            cooldown_seconds integer NOT NULL CHECK(cooldown_seconds BETWEEN 1 AND 86400),
            PRIMARY KEY(project_id,id), UNIQUE(project_id,policy_id,revision),
            FOREIGN KEY(project_id,policy_id) REFERENCES policy_version(project_id,id)
        );
        CREATE TABLE decision_template (
            project_id uuid, template_id uuid, challenge boolean NOT NULL,
            outcome_actions jsonb NOT NULL CHECK(jsonb_typeof(outcome_actions)='object'
                AND NOT jsonb_path_exists(outcome_actions,'$.* ? (@.type() != "string" || @ == "")')),
            conditions jsonb NOT NULL CHECK(jsonb_typeof(conditions)='object'),
            capabilities text[] NOT NULL, controlled_only boolean NOT NULL,
            material_policy text NOT NULL, destination text NOT NULL, schema_id uuid NOT NULL,
            domain_ref uuid, PRIMARY KEY(project_id,template_id),
            FOREIGN KEY(project_id,template_id) REFERENCES research_template,
            FOREIGN KEY(project_id,schema_id) REFERENCES material_schema
        );
        CREATE TABLE decision_observation (
            project_id uuid, intent_id uuid, revision bigint CHECK(revision>0), source_id uuid NOT NULL,
            event_id uuid NOT NULL, predicates text[] NOT NULL, gap text NOT NULL CHECK(gap IN ('unknown','control','independent','coverage')),
            urgency text NOT NULL CHECK(urgency IN ('unknown','conflict','confirmation')), duplicate boolean NOT NULL,
            PRIMARY KEY(project_id,intent_id,revision),
            FOREIGN KEY(project_id,intent_id) REFERENCES research_intent,
            FOREIGN KEY(project_id,source_id) REFERENCES artifact_version,
            FOREIGN KEY(project_id,event_id) REFERENCES domain_event(project_id,id)
        );
        CREATE TABLE decision_task (
            project_id uuid, intent_id uuid, task_id uuid NOT NULL, PRIMARY KEY(project_id,intent_id),
            created_xid xid8 NOT NULL DEFAULT pg_current_xact_id(),
            UNIQUE(project_id,task_id), FOREIGN KEY(project_id,intent_id) REFERENCES research_intent,
            FOREIGN KEY(project_id,task_id) REFERENCES task
        );
        CREATE TABLE decision_round (
            project_id uuid, id uuid, version bigint NOT NULL CHECK(version>0), strategy_id uuid NOT NULL,
            event_id uuid NOT NULL, snapshot jsonb NOT NULL, result jsonb NOT NULL, guard_digest text NOT NULL,
            permit_id uuid, next_cursor integer, CHECK((permit_id IS NULL)=(next_cursor IS NULL)),
            bindings jsonb NOT NULL DEFAULT '{}',
            PRIMARY KEY(project_id,id), UNIQUE(project_id,version), UNIQUE(project_id,permit_id),
            UNIQUE(project_id,id,permit_id), CHECK((result->>'winner' IS NULL)=(permit_id IS NULL)),
            FOREIGN KEY(project_id,strategy_id) REFERENCES decision_policy,
            FOREIGN KEY(project_id,event_id) REFERENCES domain_event(project_id,id),
            FOREIGN KEY(project_id,permit_id) REFERENCES research_permit DEFERRABLE INITIALLY DEFERRED
        );
        CREATE TABLE decision_cap (
            project_id uuid, task_id uuid, digest text, cap_id uuid NOT NULL,
            PRIMARY KEY(project_id,task_id,digest), UNIQUE(project_id,task_id,cap_id),
            FOREIGN KEY(project_id,task_id) REFERENCES decision_task(project_id,task_id),
            FOREIGN KEY(project_id,cap_id) REFERENCES cost_cap
        );
        ALTER TABLE research_permit ADD CONSTRAINT permit_decision FOREIGN KEY(project_id,decision_ref,id)
            REFERENCES decision_round(project_id,id,permit_id) DEFERRABLE INITIALLY DEFERRED NOT VALID;
        CREATE TABLE decision_wakeup (
            project_id uuid, source_id uuid, event_id uuid NOT NULL, PRIMARY KEY(project_id,source_id),
            FOREIGN KEY(project_id,source_id) REFERENCES domain_event(project_id,id),
            FOREIGN KEY(project_id,event_id) REFERENCES domain_event(project_id,id)
        );
        CREATE FUNCTION protect_decision_package() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF EXISTS(SELECT FROM decision_task WHERE project_id=NEW.project_id AND task_id=NEW.task_id
                    AND created_xid<>pg_current_xact_id()) THEN
                RAISE EXCEPTION 'sealed decision task package';
            END IF;
            RETURN NEW;
        END $$;
    """)
    for table in ("execution_plan", "plan_bound", "task_input", "task_material"):
        op.execute(f"""CREATE TRIGGER sealed_decision_package BEFORE INSERT ON {table}
            FOR EACH ROW EXECUTE FUNCTION protect_decision_package()""")
    for table in (*CONFIG, *HISTORY):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"""CREATE POLICY current_project ON {table}
            USING(project_id=nullif(current_setting('eureka.project_id',true),'')::uuid)""")
    op.execute(f"""DO $$ DECLARE r text := quote_ident('eureka_kernel_' ||
        (SELECT oid FROM pg_database WHERE datname=current_database())); BEGIN
        EXECUTE 'GRANT SELECT ON {",".join(CONFIG)} TO ' || r;
        EXECUTE 'GRANT SELECT ON event_followup TO ' || r;
        EXECUTE 'GRANT SELECT,INSERT ON {",".join(HISTORY)} TO ' || r;
        EXECUTE 'GRANT UPDATE(version,cursor_position) ON research_decision_head TO ' || r;
        EXECUTE 'GRANT INSERT ON {MATERIALIZE} TO ' || r;
        EXECUTE 'GRANT INSERT(project_id,id,task_id,policy_id,domain_ref) ON cost_cap TO ' || r;
        END $$""")


def downgrade() -> None:
    tables = ",".join((*CONFIG, *HISTORY))
    op.execute(f"LOCK TABLE {tables} IN ACCESS EXCLUSIVE MODE")
    exists = " OR ".join(f"EXISTS(SELECT FROM {t})" for t in (*CONFIG, *HISTORY))
    op.execute(f"""DO $$ BEGIN IF {exists} THEN RAISE EXCEPTION
        'Decision history exists; retain it and forward-fix'; END IF; END $$""")
    op.execute(f"""DO $$ DECLARE r text := quote_ident('eureka_kernel_' ||
        (SELECT oid FROM pg_database WHERE datname=current_database())); BEGIN
        EXECUTE 'REVOKE INSERT ON {MATERIALIZE} FROM ' || r;
        EXECUTE 'REVOKE INSERT(project_id,id,task_id,policy_id,domain_ref) ON cost_cap FROM ' || r;
        EXECUTE 'REVOKE SELECT ON event_followup FROM ' || r;
        EXECUTE 'REVOKE UPDATE(version,cursor_position) ON research_decision_head FROM ' || r;
        END $$""")
    op.execute("""LOCK TABLE decision_scan_progress IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN IF EXISTS(SELECT FROM decision_scan_progress WHERE failures>0) THEN RAISE EXCEPTION
        'Decision scan is waiting; retain it and forward-fix'; END IF; END $$;
        DROP TRIGGER decision_scan_binding ON recovery_binding;
        DROP FUNCTION bind_decision_scan();
        DROP TABLE decision_scan_progress;""")
    op.execute("ALTER TABLE research_permit DROP CONSTRAINT permit_decision")
    for table in ("execution_plan", "plan_bound", "task_input", "task_material"):
        op.execute(f"DROP TRIGGER sealed_decision_package ON {table}")
    op.execute("DROP FUNCTION protect_decision_package()")
    op.execute(f"DROP TABLE {tables}")
    op.execute("ALTER TABLE research_decision_head DROP COLUMN cursor_position")
    events(PREVIOUS)
