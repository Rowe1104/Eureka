"""M002 execution slice. Keep historical attempts, consumed permits and receipts together."""

from alembic import op

revision = "m002_claim"
down_revision = "m002_workflow"
branch_labels = None
depends_on = None

PREVIOUS_EVENTS = """
    'Policy.Updated','GlobalGate.Changed','Project.Paused','Project.Resumed','Authorization.Revoked',
    'Workflow.Revised','Task.Created','Task.Ready','Task.Cancelled'
"""


def _events(types: str) -> None:
    op.execute(f"""ALTER TABLE domain_event DROP CONSTRAINT domain_event_event_type_check,
        ADD CONSTRAINT domain_event_event_type_check CHECK (event_type IN ({types}))""")


def upgrade() -> None:
    _events(PREVIOUS_EVENTS + ",'Task.Claimed','ResearchPermit.Closed'")
    op.execute("""
        ALTER TABLE task ADD COLUMN generation bigint NOT NULL DEFAULT 0 CHECK (generation >= 0);
        CREATE TABLE research_permit (
            project_id uuid NOT NULL, id uuid NOT NULL, task_id uuid NOT NULL,
            decision_ref uuid NOT NULL, intent_ref uuid NOT NULL, cost_cap_ref uuid NOT NULL,
            global_generation bigint NOT NULL CHECK (global_generation >= 0),
            project_generation bigint NOT NULL CHECK (project_generation >= 0),
            policy_id uuid NOT NULL, task_version bigint NOT NULL CHECK (task_version > 0),
            version bigint NOT NULL CHECK (version > 0), expires_at timestamptz NOT NULL,
            state text NOT NULL CHECK (state IN ('ISSUED','CONSUMED','EXPIRED','SUPERSEDED','REVOKED')),
            consumed_run uuid, CHECK ((state='CONSUMED') = (consumed_run IS NOT NULL)),
            PRIMARY KEY(project_id,id), UNIQUE(project_id,task_id,id), UNIQUE(project_id,id,consumed_run),
            FOREIGN KEY(project_id,task_id) REFERENCES task,
            FOREIGN KEY(project_id,policy_id) REFERENCES policy_version(project_id,id)
        );
        CREATE UNIQUE INDEX permit_one_open ON research_permit(project_id) WHERE state='ISSUED';
        CREATE TABLE lease (
            project_id uuid NOT NULL, id uuid NOT NULL, task_id uuid NOT NULL,
            generation bigint NOT NULL CHECK (generation > 0), grant_id uuid NOT NULL,
            actor_id uuid NOT NULL, consent_version bigint NOT NULL CHECK (consent_version > 0),
            global_generation bigint NOT NULL CHECK (global_generation >= 0),
            project_generation bigint NOT NULL CHECK (project_generation >= 0),
            issued_at timestamptz NOT NULL, expires_at timestamptz NOT NULL CHECK (issued_at < expires_at),
            closed_at timestamptz CHECK (closed_at >= issued_at),
            close_reason text CHECK (close_reason IN ('completed','released','expired','revoked')),
            CHECK ((closed_at IS NULL) = (close_reason IS NULL)),
            PRIMARY KEY(project_id,id), UNIQUE(project_id,task_id,generation),
            UNIQUE(project_id,task_id,id,generation),
            FOREIGN KEY(project_id,task_id) REFERENCES task,
            FOREIGN KEY(project_id,grant_id,actor_id) REFERENCES grant_record(project_id,id,actor_id)
        );
        CREATE UNIQUE INDEX lease_active_task ON lease(project_id,task_id) WHERE closed_at IS NULL;
        CREATE TABLE run (
            project_id uuid NOT NULL, id uuid NOT NULL, task_id uuid NOT NULL, attempt_no bigint NOT NULL,
            lease_id uuid NOT NULL, permit_id uuid NOT NULL,
            state text NOT NULL CHECK (state IN ('allocated','running','closed','reconciled')),
            PRIMARY KEY(project_id,id), UNIQUE(project_id,lease_id), UNIQUE(project_id,permit_id),
            UNIQUE(project_id,task_id,attempt_no), UNIQUE(project_id,permit_id,id),
            FOREIGN KEY(project_id,task_id,lease_id,attempt_no) REFERENCES lease(project_id,task_id,id,generation),
            FOREIGN KEY(project_id,task_id,permit_id) REFERENCES research_permit(project_id,task_id,id)
        );
        ALTER TABLE research_permit ADD FOREIGN KEY(project_id,id,consumed_run)
            REFERENCES run(project_id,permit_id,id);
        ALTER TABLE run ADD FOREIGN KEY(project_id,permit_id,id)
            REFERENCES research_permit(project_id,id,consumed_run) DEFERRABLE INITIALLY DEFERRED;
        ALTER TABLE lease ADD FOREIGN KEY(project_id,id)
            REFERENCES run(project_id,lease_id) DEFERRABLE INITIALLY DEFERRED;
        CREATE FUNCTION close_issued_permit() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.state <> 'ISSUED' OR NEW.state = 'ISSUED' OR NEW.version <> OLD.version+1 THEN
                RAISE EXCEPTION 'illegal permit transition';
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER permit_close BEFORE UPDATE ON research_permit
            FOR EACH ROW EXECUTE FUNCTION close_issued_permit();
        CREATE TABLE receipt (
            project_id uuid NOT NULL, actor_id uuid NOT NULL, command_id uuid NOT NULL,
            request_sha256 text NOT NULL CHECK (request_sha256 ~ '^[a-f0-9]{64}$'),
            run_id uuid NOT NULL, event_id uuid NOT NULL, expires_at timestamptz NOT NULL,
            PRIMARY KEY(project_id,actor_id,command_id), UNIQUE(project_id,event_id),
            FOREIGN KEY(project_id,run_id) REFERENCES run,
            FOREIGN KEY(project_id,event_id) REFERENCES domain_event(project_id,id)
        );
        DO $m$ DECLARE r text := quote_ident('eureka_kernel_' ||
            (SELECT oid FROM pg_database WHERE datname=current_database()));
        BEGIN
            EXECUTE 'GRANT SELECT,UPDATE(state,version,consumed_run) ON research_permit TO ' || r;
            EXECUTE 'GRANT SELECT,INSERT ON lease,run,receipt TO ' || r;
            EXECUTE 'GRANT UPDATE(generation) ON task TO ' || r;
        END $m$;
    """)
    for table in ("research_permit", "lease", "run", "receipt"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"""CREATE POLICY current_project ON {table}
            USING (project_id = nullif(current_setting('eureka.project_id', true), '')::uuid)""")


def downgrade() -> None:
    op.execute("""
        LOCK TABLE research_permit,lease,run,receipt IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM research_permit) OR EXISTS (SELECT FROM lease) THEN
                RAISE EXCEPTION 'M002 contains execution history; retain it and forward-fix';
            END IF;
        END $$;
        DROP TABLE receipt,run,research_permit,lease;
        DROP FUNCTION close_issued_permit();
        ALTER TABLE task DROP COLUMN generation;
    """)
    _events(PREVIOUS_EVENTS)
