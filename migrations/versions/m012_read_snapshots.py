"""Disposable, principal-scoped budget pages and read access to delivery watermarks."""

from alembic import op

revision = "m012_read_snapshots"
down_revision = "m011_claim_provenance"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE budget_read_snapshot (
            project_id uuid NOT NULL REFERENCES project, id uuid NOT NULL,
            actor_id uuid NOT NULL, grant_id uuid NOT NULL, partition text NOT NULL,
            as_of timestamptz NOT NULL, expires_at timestamptz NOT NULL,
            accounts jsonb NOT NULL CHECK (jsonb_typeof(accounts)='array'),
            PRIMARY KEY(project_id,id),
            FOREIGN KEY(project_id,grant_id,actor_id) REFERENCES grant_record(project_id,id,actor_id)
        );
        CREATE INDEX budget_snapshot_expiry ON budget_read_snapshot(project_id,actor_id,expires_at);
        ALTER TABLE budget_read_snapshot ENABLE ROW LEVEL SECURITY;
        CREATE POLICY current_reader ON budget_read_snapshot USING (
            project_id=nullif(current_setting('eureka.project_id',true),'')::uuid AND
            actor_id=nullif(current_setting('eureka.actor_id',true),'')::uuid
        );
        DO $$ DECLARE r text := quote_ident('eureka_kernel_' ||
            (SELECT oid FROM pg_database WHERE datname=current_database())); BEGIN
            EXECUTE 'GRANT SELECT,INSERT,DELETE ON budget_read_snapshot TO ' || r;
            EXECUTE 'GRANT SELECT ON event_projection TO ' || r;
        END $$;
    """)


def downgrade() -> None:
    op.execute("""
        DROP TABLE budget_read_snapshot;
        DO $$ DECLARE r text := quote_ident('eureka_kernel_' ||
            (SELECT oid FROM pg_database WHERE datname=current_database())); BEGIN
            EXECUTE 'REVOKE SELECT ON event_projection FROM ' || r;
        END $$;
    """)
