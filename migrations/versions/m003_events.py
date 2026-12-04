"""Durable delivery progress on the original M001 outbox."""

from alembic import op

revision = "m003_events"
down_revision = "m003_budget"
branch_labels = None
depends_on = None

ROLE = "'eureka_events_' || left(encode(sha256(convert_to(current_database(),'UTF8')),'hex'),32)"
TABLES = (
    "event_inbox",
    "event_projection",
    "event_followup",
    "event_quarantine",
    "projection_rebuild",
)


def upgrade() -> None:
    op.execute("""
        ALTER TABLE outbox ADD lease_token uuid, ADD delivered_at timestamptz,
            ADD last_error text, ADD terminal_reason text;
        CREATE INDEX outbox_pending ON outbox(available_at,id)
            WHERE delivered_at IS NULL AND terminal_reason IS NULL;
        CREATE TABLE projection_rebuild (
            project_id uuid NOT NULL REFERENCES project, namespace uuid NOT NULL,
            requested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(project_id,namespace)
        );
        CREATE TABLE event_inbox (
            project_id uuid NOT NULL, namespace text NOT NULL, consumer text NOT NULL,
            event_id uuid NOT NULL, consumed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(project_id,namespace,consumer,event_id),
            FOREIGN KEY(project_id,event_id) REFERENCES domain_event(project_id,id),
            CHECK(namespace='domain' OR consumer='Projection')
        );
        CREATE TABLE event_projection (
            project_id uuid NOT NULL, namespace text NOT NULL, aggregate_type text NOT NULL,
            aggregate_id uuid NOT NULL, version bigint NOT NULL, event_id uuid NOT NULL,
            PRIMARY KEY(project_id,namespace,aggregate_type,aggregate_id),
            FOREIGN KEY(project_id,event_id) REFERENCES domain_event(project_id,id)
        );
        CREATE TABLE event_followup (
            project_id uuid NOT NULL, consumer text NOT NULL CHECK (consumer <> 'Projection'),
            aggregate_type text NOT NULL, aggregate_id uuid NOT NULL, source_version bigint NOT NULL,
            rule_version text NOT NULL, event_id uuid NOT NULL,
            terminal_reason text NOT NULL DEFAULT 'awaiting_handler',
            PRIMARY KEY(project_id,consumer,aggregate_type,aggregate_id,source_version,rule_version),
            FOREIGN KEY(project_id,event_id) REFERENCES domain_event(project_id,id)
        );
        CREATE TABLE event_quarantine (
            project_id uuid NOT NULL, event_id uuid NOT NULL, namespace text NOT NULL,
            lease_token uuid NOT NULL PRIMARY KEY, reason text NOT NULL, received jsonb NOT NULL,
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            FOREIGN KEY(project_id,event_id) REFERENCES domain_event(project_id,id)
        );
    """)
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"""CREATE POLICY current_project ON {table}
            USING (project_id=nullif(current_setting('eureka.project_id',true),'')::uuid)""")
    op.execute(f"""
        DO $$ DECLARE r text := {ROLE}; BEGIN
            EXECUTE 'CREATE ROLE ' || r || ' NOLOGIN NOBYPASSRLS';
            EXECUTE 'GRANT USAGE ON SCHEMA public TO ' || r;
            EXECUTE 'GRANT SELECT ON event_envelope TO ' || r;
            EXECUTE 'GRANT SELECT(id,project_id,schema_version,event_type,aggregate_type,aggregate_id,
                aggregate_version,correlation_id,causation_id,occurred_at,actor_ref,policy_version,
                payload_ref,payload_sha256,source_refs,visibility) ON domain_event TO ' || r;
            EXECUTE 'GRANT SELECT,INSERT(project_id,event_id,destination),
                UPDATE(available_at,leased_until,attempts,lease_token,delivered_at,last_error,terminal_reason)
                ON outbox TO ' || r;
            -- The dispatcher discovers and fences due work across projects. Facts and
            -- derived tables are visible only inside the claimed project transaction.
            EXECUTE 'CREATE POLICY dispatch_read ON outbox FOR SELECT TO ' || r || ' USING(true)';
            EXECUTE 'CREATE POLICY dispatch_claim ON outbox FOR UPDATE TO ' || r ||
                ' USING(true) WITH CHECK(true)';
            EXECUTE 'GRANT SELECT,INSERT ON event_inbox,event_projection,event_followup,
                event_quarantine,projection_rebuild TO ' || r;
            EXECUTE 'GRANT UPDATE(version,event_id) ON event_projection TO ' || r;
        END $$;
    """)


def downgrade() -> None:
    op.execute(f"""
        LOCK TABLE outbox,event_inbox,event_projection,event_followup,event_quarantine,projection_rebuild
            IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM outbox WHERE attempts>0 OR delivered_at IS NOT NULL
                OR terminal_reason IS NOT NULL OR destination<>'domain')
                OR EXISTS (SELECT FROM projection_rebuild) OR EXISTS (SELECT FROM event_inbox)
                OR EXISTS (SELECT FROM event_followup) OR EXISTS (SELECT FROM event_quarantine)
                OR EXISTS (SELECT FROM event_projection) THEN
                RAISE EXCEPTION 'M003 contains delivery history; retain it and forward-fix';
            END IF;
        END $$;
        DROP POLICY dispatch_read ON outbox;
        DROP POLICY dispatch_claim ON outbox;
        DROP TABLE event_quarantine,event_followup,event_projection,event_inbox,projection_rebuild;
        DROP INDEX outbox_pending;
        DO $$ DECLARE r text := {ROLE}; BEGIN
            EXECUTE 'REVOKE ALL PRIVILEGES ON public.outbox,public.domain_event,public.event_envelope FROM ' || r;
            EXECUTE 'REVOKE USAGE ON SCHEMA public FROM ' || r;
            EXECUTE 'DROP ROLE ' || r;
        END $$;
        ALTER TABLE outbox DROP lease_token,DROP delivered_at,DROP last_error,DROP terminal_reason;
    """)
