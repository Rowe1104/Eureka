"""Persist retry deadlines on existing subscribed work. Earlier deliveries remain pending."""

from alembic import op

revision = "m017_study_followup"
down_revision = "m016_disaster"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE event_followup ADD COLUMN failures integer NOT NULL DEFAULT 0,
                                  ADD COLUMN retry_at timestamptz;
        DO $$ BEGIN EXECUTE format('GRANT UPDATE(terminal_reason,failures,retry_at) ON event_followup TO %I',
          'eureka_kernel_' || (SELECT oid FROM pg_database WHERE datname=current_database())); END $$;
    """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE event_followup IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
          IF EXISTS (SELECT FROM event_followup WHERE failures>0 OR terminal_reason LIKE 'study:%') THEN
            RAISE EXCEPTION 'study consumer history exists';
          END IF;
          EXECUTE format('REVOKE UPDATE(terminal_reason,failures,retry_at) ON event_followup FROM %I',
            'eureka_kernel_' || (SELECT oid FROM pg_database WHERE datname=current_database()));
        END $$;
        ALTER TABLE event_followup DROP COLUMN retry_at, DROP COLUMN failures;
    """)
