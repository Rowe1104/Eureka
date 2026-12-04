"""M002 workflow slice: immutable revision membership and task bindings."""

from alembic import op

revision = "m002_workflow"
down_revision = "m001_project_authority"
branch_labels = None
depends_on = None

AUTHORITY_EVENTS = "'Policy.Updated','GlobalGate.Changed','Project.Paused','Project.Resumed','Authorization.Revoked'"
WORKFLOW_EVENTS = "'Workflow.Revised','Task.Created','Task.Ready','Task.Cancelled'"


def _event_types(types: str) -> None:
    op.execute(f"""
        ALTER TABLE domain_event DROP CONSTRAINT domain_event_event_type_check,
            ADD CONSTRAINT domain_event_event_type_check CHECK (event_type IN ({types}))
    """)


def upgrade() -> None:
    _event_types(f"{AUTHORITY_EVENTS},{WORKFLOW_EVENTS}")
    op.execute("""
        CREATE TABLE workflow (
            project_id uuid NOT NULL REFERENCES project, id uuid NOT NULL,
            head_revision bigint NOT NULL CHECK (head_revision > 0),
            row_version bigint NOT NULL CHECK (row_version >= head_revision),
            state text NOT NULL CHECK (state IN ('active','paused','archived')),
            PRIMARY KEY(project_id,id)
        );
        CREATE TABLE workflow_revision (
            project_id uuid NOT NULL, workflow_id uuid NOT NULL, revision bigint NOT NULL,
            parent bigint, reason text NOT NULL CHECK (btrim(reason) <> ''),
            created_xid xid8 NOT NULL DEFAULT pg_current_xact_id(),
            PRIMARY KEY(project_id,workflow_id,revision),
            CHECK (revision > 0 AND parent IS NOT DISTINCT FROM nullif(revision-1,0)),
            FOREIGN KEY(project_id,workflow_id) REFERENCES workflow,
            FOREIGN KEY(project_id,workflow_id,parent) REFERENCES workflow_revision
        );
        ALTER TABLE workflow ADD FOREIGN KEY(project_id,id,head_revision)
            REFERENCES workflow_revision DEFERRABLE INITIALLY DEFERRED;
        CREATE TABLE node_spec (
            project_id uuid NOT NULL, workflow_id uuid NOT NULL, revision bigint NOT NULL, task_id uuid NOT NULL,
            PRIMARY KEY(project_id,workflow_id,revision,task_id),
            FOREIGN KEY(project_id,workflow_id,revision) REFERENCES workflow_revision
        );
        CREATE TABLE dependency (
            project_id uuid NOT NULL, workflow_id uuid NOT NULL, revision bigint NOT NULL,
            predecessor uuid NOT NULL, successor uuid NOT NULL,
            condition text NOT NULL CHECK (condition IN ('success','failure','completion')),
            PRIMARY KEY(project_id,workflow_id,revision,successor,predecessor),
            CHECK (predecessor <> successor),
            FOREIGN KEY(project_id,workflow_id,revision,predecessor) REFERENCES node_spec,
            FOREIGN KEY(project_id,workflow_id,revision,successor) REFERENCES node_spec
        );
        CREATE TABLE task (
            project_id uuid NOT NULL, workflow_id uuid NOT NULL, revision bigint NOT NULL, id uuid NOT NULL,
            package_ref uuid NOT NULL, package_sha256 text NOT NULL CHECK (package_sha256 ~ '^[a-f0-9]{64}$'),
            formal boolean NOT NULL, policy_id uuid NOT NULL, row_version bigint NOT NULL CHECK (row_version > 0),
            state text NOT NULL CHECK (state IN ('CREATED','READY','LEASED','RUNNING','SUBMITTED',
                'VALIDATING','ACCEPTED','REJECTED','FAILED','CANCELLED','RETRY')),
            PRIMARY KEY(project_id,id), UNIQUE(project_id,workflow_id,id),
            FOREIGN KEY(project_id,workflow_id,revision,id) REFERENCES node_spec,
            FOREIGN KEY(project_id,policy_id) REFERENCES policy_version(project_id,id)
        );
        ALTER TABLE node_spec ADD FOREIGN KEY(project_id,workflow_id,task_id)
            REFERENCES task(project_id,workflow_id,id) DEFERRABLE INITIALLY DEFERRED;

        CREATE FUNCTION require_open_revision() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NOT EXISTS (SELECT FROM workflow_revision WHERE project_id=NEW.project_id
                AND workflow_id=NEW.workflow_id AND revision=NEW.revision
                AND created_xid=pg_current_xact_id()) THEN
                RAISE EXCEPTION 'sealed workflow revision';
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER open_nodes BEFORE INSERT ON node_spec FOR EACH ROW EXECUTE FUNCTION require_open_revision();
        CREATE TRIGGER open_edges BEFORE INSERT ON dependency FOR EACH ROW EXECUTE FUNCTION require_open_revision();
        DO $m$ DECLARE r text := 'eureka_kernel_' || (SELECT oid FROM pg_database WHERE datname=current_database());
        BEGIN
            EXECUTE 'GRANT SELECT,INSERT ON workflow,node_spec,dependency,task TO ' || quote_ident(r);
            EXECUTE 'GRANT SELECT,INSERT(project_id,workflow_id,revision,parent,reason)
                ON workflow_revision TO ' || quote_ident(r);
            EXECUTE 'GRANT UPDATE(head_revision,row_version,state) ON workflow TO ' || quote_ident(r);
            EXECUTE 'GRANT UPDATE(row_version,state) ON task TO ' || quote_ident(r);
        END $m$;
    """)
    for table in ("workflow", "workflow_revision", "node_spec", "dependency", "task"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"""CREATE POLICY current_project ON {table}
            USING (project_id = nullif(current_setting('eureka.project_id', true), '')::uuid)""")


def downgrade() -> None:
    op.execute("""
        LOCK TABLE workflow IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM workflow) THEN
                RAISE EXCEPTION 'M002 contains workflow history; retain it and forward-fix';
            END IF;
        END $$;
        DROP TABLE task,dependency,node_spec,workflow_revision,workflow;
        DROP FUNCTION require_open_revision();
    """)
    _event_types(AUTHORITY_EVENTS)
