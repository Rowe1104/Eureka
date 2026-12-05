"""M004 material policies, immutable object versions and issued context."""

from alembic import op

revision = "m004_artifacts"
down_revision = "m003_events"
branch_labels = None
depends_on = None

CONFIG = ("material_schema", "task_material", "grant_material", "task_input", "grant_input")
HISTORY = ("artifact_version", "issued_context", "context_item", "upload_ticket", "source_edge")
PREVIOUS = """'Policy.Updated','GlobalGate.Changed','Project.Paused','Project.Resumed',
    'Authorization.Revoked','Workflow.Revised','Task.Created','Task.Ready','Task.Cancelled',
    'Task.Claimed','ResearchPermit.Closed','Budget.Changed','Budget.Exhausted'"""


def _events(values: str) -> None:
    op.execute(f"""ALTER TABLE domain_event DROP CONSTRAINT domain_event_event_type_check,
        ADD CONSTRAINT domain_event_event_type_check CHECK(event_type IN ({values}))""")


def upgrade() -> None:
    _events(PREVIOUS + ",'Artifact.Submitted','Task.Submitted'")
    op.execute("""
        CREATE TABLE material_schema (
            project_id uuid REFERENCES project, id uuid NOT NULL,
            kind text NOT NULL CHECK(kind IN ('structured_observation','task_artifact','diagnostic_log')),
            fields jsonb NOT NULL CHECK(jsonb_typeof(fields)='object'),
            PRIMARY KEY(project_id,id)
        );
        CREATE TABLE task_material (
            project_id uuid, task_id uuid, policy_ref text NOT NULL, destination_ref text NOT NULL,
            input_mode text NOT NULL CHECK(input_mode IN ('public_inputs','task_workspace','selected_inputs')),
            schema_id uuid NOT NULL, PRIMARY KEY(project_id,task_id),
            FOREIGN KEY(project_id,task_id) REFERENCES task,
            FOREIGN KEY(project_id,schema_id) REFERENCES material_schema
        );
        CREATE TABLE grant_material (
            project_id uuid, grant_id uuid, consent_version bigint NOT NULL, policy_ref text NOT NULL,
            destination_ref text NOT NULL, input_mode text NOT NULL
                CHECK(input_mode IN ('public_inputs','task_workspace','selected_inputs')),
            allowed_kinds text[] NOT NULL CHECK(allowed_kinds <@ ARRAY['structured_observation','task_artifact','diagnostic_log']),
            max_upload_bytes bigint NOT NULL CHECK(max_upload_bytes>=0),
            created_xid xid8 NOT NULL DEFAULT pg_current_xact_id(),
            CHECK(input_mode<>'public_inputs' OR allowed_kinds <@ ARRAY['structured_observation']),
            PRIMARY KEY(project_id,grant_id,consent_version),
            FOREIGN KEY(project_id,grant_id) REFERENCES grant_record(project_id,id)
        );
        CREATE TABLE artifact_version (
            project_id uuid REFERENCES project, id uuid, object_version text NOT NULL
                CHECK(object_version NOT IN ('','null')), sha256 text NOT NULL CHECK(sha256 ~ '^[a-f0-9]{64}$'),
            byte_length bigint NOT NULL CHECK(byte_length>0), media_type text NOT NULL,
            visibility text NOT NULL CHECK(visibility IN ('public','restricted','hidden')),
            schema_id uuid NOT NULL, producer_run uuid,
            created_xid xid8 NOT NULL DEFAULT pg_current_xact_id(), PRIMARY KEY(project_id,id),
            FOREIGN KEY(project_id,schema_id) REFERENCES material_schema,
            FOREIGN KEY(project_id,producer_run) REFERENCES run,
            CHECK(producer_run IS NULL OR visibility='restricted')
        );
        CREATE TABLE task_input (
            project_id uuid, task_id uuid, position integer NOT NULL CHECK(position BETWEEN 0 AND 99),
            artifact_id uuid NOT NULL, PRIMARY KEY(project_id,task_id,position),
            UNIQUE(project_id,task_id,artifact_id),
            FOREIGN KEY(project_id,task_id) REFERENCES task_material,
            FOREIGN KEY(project_id,artifact_id) REFERENCES artifact_version
        );
        CREATE TABLE grant_input (
            project_id uuid, grant_id uuid, consent_version bigint, artifact_id uuid,
            PRIMARY KEY(project_id,grant_id,consent_version,artifact_id),
            FOREIGN KEY(project_id,grant_id,consent_version) REFERENCES grant_material,
            FOREIGN KEY(project_id,artifact_id) REFERENCES artifact_version
        );
        CREATE TABLE issued_context (
            project_id uuid, run_id uuid, digest text NOT NULL CHECK(digest ~ '^[a-f0-9]{64}$'),
            task_version bigint NOT NULL, policy_id uuid NOT NULL, PRIMARY KEY(project_id,run_id),
            created_xid xid8 NOT NULL DEFAULT pg_current_xact_id(),
            FOREIGN KEY(project_id,run_id) REFERENCES run,
            FOREIGN KEY(project_id,policy_id) REFERENCES policy_version(project_id,id)
        );
        CREATE TABLE context_item (
            project_id uuid, run_id uuid, position integer NOT NULL CHECK(position BETWEEN 0 AND 99),
            artifact_id uuid NOT NULL, PRIMARY KEY(project_id,run_id,position),
            UNIQUE(project_id,run_id,artifact_id),
            FOREIGN KEY(project_id,run_id) REFERENCES issued_context,
            FOREIGN KEY(project_id,artifact_id) REFERENCES artifact_version
        );
        CREATE TABLE upload_ticket (
            project_id uuid, id uuid, run_id uuid NOT NULL, command_id uuid NOT NULL,
            request_sha256 text NOT NULL, schema_id uuid NOT NULL, sha256 text NOT NULL
                CHECK(sha256 ~ '^[a-f0-9]{64}$'), byte_length bigint NOT NULL CHECK(byte_length>0),
            expires_at timestamptz NOT NULL, PRIMARY KEY(project_id,id),
            UNIQUE(project_id,run_id,command_id),
            FOREIGN KEY(project_id,run_id) REFERENCES issued_context,
            FOREIGN KEY(project_id,schema_id) REFERENCES material_schema
        );
        CREATE TABLE source_edge (
            project_id uuid, output_id uuid, input_id uuid, event_id uuid NOT NULL,
            PRIMARY KEY(project_id,output_id,input_id), CHECK(output_id<>input_id),
            FOREIGN KEY(project_id,output_id) REFERENCES artifact_version,
            FOREIGN KEY(project_id,input_id) REFERENCES artifact_version,
            FOREIGN KEY(project_id,event_id) REFERENCES domain_event(project_id,id)
        );
        CREATE INDEX source_edge_incoming ON source_edge(project_id,input_id);
        CREATE FUNCTION require_material_parent() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_TABLE_NAME='grant_input' THEN
                PERFORM FROM grant_material WHERE project_id=NEW.project_id AND grant_id=NEW.grant_id
                    AND consent_version=NEW.consent_version AND created_xid=pg_current_xact_id();
            ELSIF TG_TABLE_NAME='context_item' THEN
                PERFORM FROM issued_context WHERE project_id=NEW.project_id AND run_id=NEW.run_id
                    AND created_xid=pg_current_xact_id();
            ELSE
                PERFORM FROM artifact_version a JOIN context_item i ON (i.project_id,i.run_id)=(a.project_id,a.producer_run)
                    JOIN domain_event e ON e.project_id=a.project_id AND e.id=NEW.event_id
                    WHERE (a.project_id,a.id)=(NEW.project_id,NEW.output_id) AND i.artifact_id=NEW.input_id
                    AND e.aggregate_id=a.id AND e.event_type='Artifact.Submitted' AND a.created_xid=pg_current_xact_id();
            END IF;
            IF NOT FOUND THEN RAISE EXCEPTION 'sealed or invalid material parent'; END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER sealed_selection BEFORE INSERT ON grant_input FOR EACH ROW EXECUTE FUNCTION require_material_parent();
        CREATE TRIGGER sealed_context BEFORE INSERT ON context_item FOR EACH ROW EXECUTE FUNCTION require_material_parent();
        CREATE TRIGGER sealed_source BEFORE INSERT ON source_edge FOR EACH ROW EXECUTE FUNCTION require_material_parent();
        DO $m$ DECLARE r text := quote_ident('eureka_kernel_' ||
            (SELECT oid FROM pg_database WHERE datname=current_database()));
        BEGIN
            EXECUTE 'GRANT SELECT ON material_schema,task_material,grant_material,task_input,grant_input TO ' || r;
            EXECUTE 'GRANT INSERT(project_id,grant_id,consent_version,policy_ref,destination_ref,input_mode,allowed_kinds,max_upload_bytes)
                     ON grant_material TO ' || r;
            EXECUTE 'GRANT INSERT ON grant_input TO ' || r;
            EXECUTE 'GRANT SELECT,INSERT ON artifact_version,issued_context,context_item,upload_ticket,source_edge TO ' || r;
            EXECUTE 'GRANT UPDATE(closed_at,close_reason) ON lease TO ' || r;
            EXECUTE 'GRANT UPDATE(state) ON run TO ' || r;
        END $m$;
    """)
    for table in (*CONFIG, *HISTORY):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"""CREATE POLICY current_project ON {table}
            USING(project_id=nullif(current_setting('eureka.project_id',true),'')::uuid)""")


def downgrade() -> None:
    tables = ",".join((*CONFIG, *HISTORY))
    op.execute(f"LOCK TABLE {tables} IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS(SELECT FROM material_schema) OR EXISTS(SELECT FROM grant_material)
           OR EXISTS(SELECT FROM issued_context) THEN
            RAISE EXCEPTION 'M004 contains material history; retain it and forward-fix';
        END IF;
    END $$""")
    op.execute(f"DROP TABLE {tables}")
    op.execute("DROP FUNCTION require_material_parent()")
    op.execute("""DO $$ DECLARE r text := quote_ident('eureka_kernel_' ||
        (SELECT oid FROM pg_database WHERE datname=current_database()));
    BEGIN
        EXECUTE 'REVOKE UPDATE(closed_at,close_reason) ON lease FROM ' || r;
        EXECUTE 'REVOKE UPDATE(state) ON run FROM ' || r;
    END $$""")
    _events(PREVIOUS)
