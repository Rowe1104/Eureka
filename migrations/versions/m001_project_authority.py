"""M001: closed project authority and the transactional event journal."""

from alembic import op

revision = "m001_project_authority"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE actor (
            id uuid PRIMARY KEY, team_id uuid NOT NULL,
            kind text NOT NULL CHECK (kind IN ('governance','participant','agent')),
            may_create_project boolean NOT NULL DEFAULT false,
            may_stop_all boolean NOT NULL DEFAULT false,
            CHECK (kind = 'governance' OR NOT (may_create_project OR may_stop_all))
        );
        CREATE TABLE global_gate (
            singleton boolean PRIMARY KEY CHECK (singleton),
            state text NOT NULL CHECK (state IN ('open','pending','stopped')),
            generation bigint NOT NULL CHECK (generation >= 0)
        );
        INSERT INTO global_gate VALUES (true, 'open', 0);
        CREATE TABLE project (
            id uuid PRIMARY KEY,
            state text NOT NULL CHECK (state IN ('open','pending','paused')),
            generation bigint NOT NULL CHECK (generation >= 0),
            policy_id uuid NOT NULL
        );
        CREATE TABLE agent (
            id uuid PRIMARY KEY REFERENCES actor, owner_id uuid NOT NULL REFERENCES actor,
            client_name text NOT NULL, client_version text NOT NULL,
            declared_capabilities text[] NOT NULL, verified_capabilities text[] NOT NULL,
            trust_level text NOT NULL, CHECK (owner_id <> id)
        );
    """)
    for table in ("policy_version", "protocol_version", "plugin_version"):
        op.execute(f"""
            CREATE TABLE {table} (
                id uuid PRIMARY KEY, project_id uuid NOT NULL REFERENCES project,
                logical_name text NOT NULL, version bigint NOT NULL CHECK (version > 0),
                manifest_sha256 text NOT NULL CHECK (manifest_sha256 ~ '^[a-f0-9]{{64}}$'),
                schema_sha256 text NOT NULL CHECK (schema_sha256 ~ '^[a-f0-9]{{64}}$'),
                signature_ref uuid NOT NULL, approved_by uuid NOT NULL REFERENCES actor,
                UNIQUE (project_id, id), UNIQUE (project_id, logical_name, version)
            )
        """)
    op.execute("""
        ALTER TABLE project ADD FOREIGN KEY (id, policy_id)
            REFERENCES policy_version(project_id, id) DEFERRABLE INITIALLY DEFERRED;
        CREATE TABLE grant_record (
            id uuid PRIMARY KEY, project_id uuid NOT NULL REFERENCES project,
            actor_id uuid NOT NULL REFERENCES actor, grantor_id uuid NOT NULL REFERENCES actor,
            agent_id uuid REFERENCES agent, consent_version bigint NOT NULL CHECK (consent_version > 0),
            scopes text[] NOT NULL CHECK (cardinality(scopes) > 0),
            mode text NOT NULL CHECK (mode IN ('once','timed')),
            claim_limit bigint NOT NULL CHECK (claim_limit >= 0),
            expires_at timestamptz NOT NULL, revoked_at timestamptz, pending boolean NOT NULL DEFAULT false,
            row_version bigint NOT NULL DEFAULT 1 CHECK (row_version >= 1),
            CHECK (agent_id IS NULL OR agent_id = actor_id),
            CHECK (mode <> 'once' OR claim_limit <= 1),
            UNIQUE (project_id, id), UNIQUE (project_id, id, actor_id)
        );
        CREATE INDEX grant_actor ON grant_record(project_id, actor_id);
        CREATE TABLE deny_pending (
            id uuid PRIMARY KEY, project_id uuid NOT NULL REFERENCES project,
            kind text NOT NULL CHECK (kind IN ('pause','revoke','stop_all')),
            target_grant uuid, actor_id uuid NOT NULL, grant_id uuid NOT NULL,
            consent_version bigint NOT NULL, correlation_id uuid NOT NULL, causation_id uuid,
            request_sha256 text NOT NULL, fact_sha256 text NOT NULL,
            target_version bigint NOT NULL, recorded_at timestamptz NOT NULL,
            CHECK ((kind = 'revoke') = (target_grant IS NOT NULL)),
            FOREIGN KEY (project_id, grant_id, actor_id) REFERENCES grant_record(project_id,id,actor_id),
            FOREIGN KEY (project_id, target_grant) REFERENCES grant_record(project_id,id),
            UNIQUE(project_id, id)
        );
        CREATE TABLE deny_confirmation (
            project_id uuid NOT NULL, deny_id uuid PRIMARY KEY, receipt_ref uuid NOT NULL,
            confirmed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            FOREIGN KEY(project_id, deny_id) REFERENCES deny_pending(project_id,id)
        );
        CREATE TABLE domain_event (
            id uuid PRIMARY KEY, project_id uuid NOT NULL REFERENCES project,
            aggregate_type text NOT NULL, aggregate_id uuid NOT NULL, aggregate_version bigint NOT NULL CHECK (aggregate_version > 0),
            event_type text NOT NULL CHECK (event_type IN
                ('Policy.Updated','GlobalGate.Changed','Project.Paused','Project.Resumed','Authorization.Revoked')),
            occurred_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            schema_version text NOT NULL DEFAULT '1.0' CHECK (schema_version = '1.0'),
            correlation_id uuid NOT NULL, causation_id uuid, actor_ref uuid NOT NULL REFERENCES actor,
            policy_version uuid NOT NULL, payload_ref uuid NOT NULL UNIQUE,
            payload_bytes bytea NOT NULL, payload_sha256 text NOT NULL,
            CHECK (encode(sha256(payload_bytes),'hex') = payload_sha256),
            visibility text NOT NULL DEFAULT 'governance' CHECK (visibility IN ('governance','controlled','project')),
            source_refs uuid[] NOT NULL DEFAULT '{}',
            FOREIGN KEY (project_id, policy_version) REFERENCES policy_version(project_id,id),
            FOREIGN KEY (project_id, causation_id) REFERENCES domain_event(project_id,id),
            UNIQUE (project_id,id), UNIQUE (project_id,aggregate_type,aggregate_id,aggregate_version)
        );
        ALTER TABLE deny_pending ADD FOREIGN KEY (project_id,causation_id)
            REFERENCES domain_event(project_id,id);
        CREATE TABLE outbox (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(), project_id uuid NOT NULL,
            event_id uuid NOT NULL, destination text NOT NULL,
            available_at timestamptz NOT NULL DEFAULT clock_timestamp(), leased_until timestamptz,
            attempts bigint NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            FOREIGN KEY (project_id,event_id) REFERENCES domain_event(project_id,id),
            UNIQUE(project_id,event_id,destination)
        );
        CREATE VIEW event_envelope WITH (security_invoker=true) AS
            SELECT project_id,id,jsonb_strip_nulls(jsonb_build_object(
                'schema_version',schema_version,'event_type',event_type,'event_id',id,
                'project_id',project_id,'aggregate_id',aggregate_id,'aggregate_type',aggregate_type,
                'aggregate_version',aggregate_version,'correlation_id',correlation_id,'causation_id',causation_id,
                'occurred_at',to_char(occurred_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
                'actor_ref',actor_ref,'policy_version',policy_version,'payload_ref',payload_ref,
                'payload_sha256',payload_sha256,'source_refs',source_refs,'visibility',visibility
            )) AS envelope FROM domain_event;
        CREATE TABLE audit (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(), project_id uuid NOT NULL REFERENCES project,
            actor_id uuid NOT NULL, grant_id uuid NOT NULL, consent_version bigint NOT NULL,
            operation text NOT NULL, reason text NOT NULL, correlation_id uuid NOT NULL,
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            command_id uuid NOT NULL, request_sha256 text NOT NULL, event_id uuid,
            FOREIGN KEY (project_id, grant_id, actor_id) REFERENCES grant_record(project_id,id,actor_id),
            FOREIGN KEY (project_id,event_id) REFERENCES domain_event(project_id,id),
            UNIQUE (actor_id,command_id,operation)
        );
        CREATE UNIQUE INDEX audit_command_once ON audit(actor_id,command_id)
            WHERE operation <> 'deny_confirmed';
    """)
    # Each isolated database gets its own non-login, non-owner runtime role.
    # Refuse an existing role of the same name instead of trusting its privileges.
    op.execute("""
        DO $m$ DECLARE r text := 'eureka_kernel_' || (SELECT oid FROM pg_database WHERE datname=current_database());
        BEGIN
            EXECUTE 'CREATE ROLE ' || quote_ident(r) || ' NOLOGIN NOBYPASSRLS';
            EXECUTE 'GRANT USAGE ON SCHEMA public TO ' || quote_ident(r);
            EXECUTE 'GRANT SELECT ON actor, agent, global_gate, event_envelope TO ' || quote_ident(r);
            EXECUTE 'GRANT UPDATE (state,generation) ON global_gate TO ' || quote_ident(r);
            EXECUTE 'GRANT SELECT,INSERT ON project, policy_version, grant_record,
                deny_pending, deny_confirmation, domain_event, outbox, audit TO ' || quote_ident(r);
            EXECUTE 'GRANT UPDATE (state,generation,policy_id) ON project TO ' || quote_ident(r);
            EXECUTE 'GRANT UPDATE (revoked_at,pending,row_version) ON grant_record TO ' || quote_ident(r);
        END $m$;
    """)
    for table in (
        "project",
        "policy_version",
        "protocol_version",
        "plugin_version",
        "grant_record",
        "deny_pending",
        "deny_confirmation",
        "domain_event",
        "outbox",
        "audit",
    ):
        column = "id" if table == "project" else "project_id"
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"""CREATE POLICY current_project ON {table}
            USING ({column} = nullif(current_setting('eureka.project_id', true), '')::uuid)
        """)


def downgrade() -> None:
    # Retain the entire revision on a populated installation; transactional DDL also
    # rolls back the lock/guard and Alembic version stamp if another writer wins.
    op.execute("""
        LOCK TABLE actor, global_gate, project IN ACCESS EXCLUSIVE MODE;
        DO $m$ BEGIN
            IF EXISTS (SELECT FROM actor) OR EXISTS (SELECT FROM project)
                OR EXISTS (SELECT FROM global_gate WHERE generation <> 0 OR state <> 'open') THEN
                RAISE EXCEPTION 'M001 contains authority data; retain it and forward-fix';
            END IF;
        END $m$;
        DROP VIEW event_envelope;
        DROP TABLE audit, outbox, domain_event, deny_confirmation, deny_pending, grant_record;
        DROP TABLE project, policy_version, protocol_version, plugin_version;
        DROP TABLE agent, actor, global_gate;
        DO $m$ DECLARE r text := 'eureka_kernel_' || (SELECT oid FROM pg_database WHERE datname=current_database());
        BEGIN
            EXECUTE 'REVOKE USAGE ON SCHEMA public FROM ' || quote_ident(r);
            EXECUTE 'DROP ROLE ' || quote_ident(r);
        END $m$;
    """)
