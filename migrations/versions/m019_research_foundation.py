"""Private typed research versions, append-only receipts and withdrawal facts."""

from alembic import op

revision = "m019_research_foundation"
down_revision = "m018_executor_controls"
branch_labels = None
depends_on = None

TABLES = ("research_version", "research_append", "research_command", "research_support")


def upgrade() -> None:
    op.execute("""
        CREATE TABLE research_version (
            project_id uuid NOT NULL, goal_ref uuid NOT NULL, kind text NOT NULL,
            record_id uuid NOT NULL, revision bigint NOT NULL CHECK(revision>0),
            version_ref uuid NOT NULL, schema_version text NOT NULL CHECK(schema_version='1.0.0'),
            payload jsonb NOT NULL, links jsonb NOT NULL, source_refs jsonb NOT NULL,
            sha256 text NOT NULL CHECK(sha256 ~ '^[0-9a-f]{64}$'),
            actor_ref uuid NOT NULL REFERENCES actor, recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(project_id,version_ref), UNIQUE(project_id,kind,record_id,revision),
            FOREIGN KEY(project_id,goal_ref) REFERENCES research_goal(project_id,id)
        );
        CREATE INDEX research_version_goal ON research_version(project_id,goal_ref,recorded_at);
        CREATE TABLE research_append (
            project_id uuid NOT NULL, version_ref uuid NOT NULL, receipt_ref uuid NOT NULL,
            operation text NOT NULL CHECK(operation IN ('receipt','withdraw')),
            sequence bigint NOT NULL CHECK(sequence>0), payload jsonb NOT NULL, source_refs jsonb NOT NULL,
            actor_ref uuid NOT NULL REFERENCES actor, recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(project_id,receipt_ref), UNIQUE(project_id,version_ref,sequence),
            FOREIGN KEY(project_id,version_ref) REFERENCES research_version
        );
        CREATE UNIQUE INDEX research_one_withdrawal ON research_append(project_id,version_ref)
            WHERE operation='withdraw';
        CREATE TABLE research_support (
            project_id uuid NOT NULL, judgment_ref uuid NOT NULL, manifest_ref uuid NOT NULL,
            PRIMARY KEY(project_id,judgment_ref),
            FOREIGN KEY(project_id,judgment_ref) REFERENCES evidence_judgment(project_id,id),
            FOREIGN KEY(project_id,manifest_ref) REFERENCES research_version
        );
        CREATE TABLE research_command (
            project_id uuid NOT NULL REFERENCES project, actor_id uuid NOT NULL REFERENCES actor,
            command_id uuid NOT NULL, request_sha256 text NOT NULL, result_ref uuid NOT NULL,
            PRIMARY KEY(project_id,actor_id,command_id)
        );
    """)
    op.execute("""
        CREATE TRIGGER invalidate_research_withdrawal_snapshot AFTER INSERT ON research_append
          FOR EACH ROW WHEN (NEW.operation='withdraw') EXECUTE FUNCTION invalidate_publication_snapshot();
        ALTER VIEW publication_blocked RENAME TO publication_legacy_blocked;
        CREATE VIEW publication_blocked WITH (security_invoker=true) AS
        WITH RECURSIVE dependencies(project_id,consumer,source) AS (
            SELECT v.project_id,v.version_ref,(l->>'version_ref')::uuid FROM research_version v
              CROSS JOIN LATERAL jsonb_array_elements(v.links) l
            UNION ALL SELECT v.project_id,v.version_ref,(v.payload->>f)::uuid FROM research_version v
              CROSS JOIN unnest(ARRAY['knowledge_version_ref','claim_version_ref','analysis_ref','snapshot_ref']) f
              WHERE v.payload->>f IS NOT NULL
            UNION ALL SELECT v.project_id,v.version_ref,(s->>'id')::uuid FROM research_version v
              CROSS JOIN LATERAL jsonb_array_elements(v.source_refs) s
            UNION ALL SELECT v.project_id,v.version_ref,p.judgment_id FROM research_version v
              JOIN publication_release p ON (p.project_id,p.id)=(v.project_id,(v.payload->>'publication_ref')::uuid)
            UNION ALL SELECT project_id,judgment_ref,manifest_ref FROM research_support
            UNION ALL SELECT project_id,from_version_id,to_version_id FROM provenance_edge
              WHERE kind NOT IN ('supersedes','reopens')
            UNION ALL SELECT j.project_id,c.version_ref,j.id FROM evidence_judgment j JOIN claim_revision c
              ON (c.project_id,c.lead_id,c.rev)=(j.project_id,j.claim_id,j.claim_rev)
        ), impacted(project_id,id) AS (
            (SELECT project_id,version_ref FROM research_append WHERE operation='withdraw'
             UNION SELECT * FROM publication_legacy_blocked)
            UNION SELECT d.project_id,d.consumer FROM impacted i JOIN dependencies d
              ON (d.project_id,d.source)=(i.project_id,i.id)
        ) SELECT * FROM impacted;
        DO $$ BEGIN EXECUTE 'GRANT SELECT ON publication_blocked TO ' ||
            quote_ident('eureka_kernel_'||(SELECT oid FROM pg_database WHERE datname=current_database()));
        END $$;
    """)
    for table in TABLES:
        op.execute(f"""
            ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
            CREATE POLICY current_project ON {table} USING
                (project_id=nullif(current_setting('eureka.project_id',true),'')::uuid);
            DO $$ DECLARE k text := 'eureka_kernel_' ||
                (SELECT oid FROM pg_database WHERE datname=current_database());
            BEGIN EXECUTE format('GRANT SELECT,INSERT ON {table} TO %I',k);
            END $$;
        """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE research_version, research_append, research_command, research_support IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
          IF EXISTS(SELECT FROM research_version) OR EXISTS(SELECT FROM research_command) THEN
            RAISE EXCEPTION 'research foundation history exists; retain data and restore compatible application';
          END IF;
        END $$;
        DROP VIEW publication_blocked;
        ALTER VIEW publication_legacy_blocked RENAME TO publication_blocked;
        DROP TABLE research_support, research_command, research_append, research_version;
    """)
