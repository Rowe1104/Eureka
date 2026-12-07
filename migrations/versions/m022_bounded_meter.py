"""Append-only engineering call slots for one shared, non-renewing rehearsal."""

from alembic import op

revision = "m022_bounded_meter"
down_revision = "m021_counter_runs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE bounded_engineering_slot (
            slot smallint PRIMARY KEY CHECK(slot BETWEEN 1 AND 8),
            reserved_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );
        CREATE TABLE bounded_engineering_settlement (
            slot smallint PRIMARY KEY REFERENCES bounded_engineering_slot
        );
        CREATE TABLE bounded_engineering_request (
            project_id uuid NOT NULL, request_ref uuid NOT NULL,
            goal_ref uuid NOT NULL, slot smallint NOT NULL UNIQUE REFERENCES bounded_engineering_slot,
            parent_ref uuid NOT NULL,
            PRIMARY KEY(project_id,request_ref),
            FOREIGN KEY(project_id,goal_ref) REFERENCES research_goal,
            FOREIGN KEY(project_id,parent_ref) REFERENCES research_version(project_id,version_ref)
        );
        ALTER TABLE bounded_engineering_request ENABLE ROW LEVEL SECURITY;
        CREATE POLICY current_project ON bounded_engineering_request
        USING(project_id=nullif(current_setting('eureka.project_id',true),'')::uuid);
        DO $$ DECLARE r text := 'eureka_kernel_' || (SELECT oid FROM pg_database WHERE datname=current_database());
        BEGIN EXECUTE format('GRANT SELECT, INSERT ON bounded_engineering_slot,
            bounded_engineering_settlement,bounded_engineering_request TO %I',r); END $$;
    """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE bounded_engineering_slot, research_version IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN IF EXISTS(SELECT FROM bounded_engineering_slot) OR
            EXISTS(SELECT FROM research_version WHERE payload ? 'bounded_study') OR
            EXISTS(SELECT FROM research_pack WHERE protocol='bounded-study@1')
            THEN RAISE EXCEPTION 'Bounded study history exists; retain it and forward-fix';
        END IF; END $$;
        DROP TABLE bounded_engineering_request,bounded_engineering_settlement,bounded_engineering_slot;
    """)
