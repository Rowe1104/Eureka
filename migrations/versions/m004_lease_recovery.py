"""Persist the S1 task retry deadline and bounded retry settings on its frozen policy."""

from alembic import op

revision = "m004_lease_recovery"
down_revision = "m004_executors"
branch_labels = None
depends_on = None

PREVIOUS = """'Policy.Updated','GlobalGate.Changed','Project.Paused','Project.Resumed',
    'Authorization.Revoked','Workflow.Revised','Task.Created','Task.Ready','Task.Cancelled',
    'Task.Claimed','ResearchPermit.Closed','Budget.Changed','Budget.Exhausted',
    'Artifact.Submitted','Task.Submitted'"""
RECOVERY = "'Lease.Released','Lease.Expired','Task.RetryScheduled','Task.Failed'"


def _events(values: str) -> None:
    op.execute(f"""ALTER TABLE domain_event DROP CONSTRAINT domain_event_event_type_check,
        ADD CONSTRAINT domain_event_event_type_check CHECK(event_type IN ({values}))""")


def upgrade() -> None:
    _events(PREVIOUS + "," + RECOVERY)
    op.execute("""
        ALTER TABLE policy_version
            ADD COLUMN attempt_limit integer NOT NULL DEFAULT 1 CHECK(attempt_limit BETWEEN 1 AND 100),
            ADD COLUMN retry_seconds integer NOT NULL DEFAULT 1 CHECK(retry_seconds BETWEEN 1 AND 3600);
        ALTER TABLE task ADD COLUMN retry_at timestamptz;
        CREATE INDEX task_retry_due ON task(project_id,retry_at,id) WHERE state='RETRY';
        CREATE INDEX lease_recovery_scan ON lease(project_id,expires_at,task_id) WHERE closed_at IS NULL;
        DO $$ BEGIN
            EXECUTE 'GRANT UPDATE(retry_at) ON task TO ' || quote_ident('eureka_kernel_' ||
                (SELECT oid FROM pg_database WHERE datname=current_database()));
        END $$;
    """)


def downgrade() -> None:
    op.execute(f"""
        LOCK TABLE task,policy_version,domain_event IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM domain_event WHERE event_type IN ({RECOVERY}))
               OR EXISTS (SELECT FROM policy_version WHERE attempt_limit<>1 OR retry_seconds<>1)
            THEN RAISE EXCEPTION 'M004 contains recovery history; retain it and forward-fix'; END IF;
        END $$;
        DROP INDEX lease_recovery_scan;
        ALTER TABLE task DROP COLUMN retry_at;
        ALTER TABLE policy_version DROP COLUMN attempt_limit, DROP COLUMN retry_seconds;
    """)
    _events(PREVIOUS)
