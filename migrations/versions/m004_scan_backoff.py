"""Keep per-project scan failures and bounded cooldown across process restarts."""

from alembic import op

revision = "m004_scan_backoff"
down_revision = "m004_recovery_service"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""ALTER TABLE recovery_binding
        ADD COLUMN failures integer NOT NULL DEFAULT 0 CHECK (failures BETWEEN 0 AND 5),
        ADD COLUMN last_error text,
        ADD COLUMN retry_at timestamptz,
        ADD CONSTRAINT recovery_failure_progress CHECK (
          (failures=0 AND retry_at IS NULL AND last_error IS NULL) OR
          (failures>0 AND retry_at IS NOT NULL AND last_error IS NOT NULL))""")


def downgrade() -> None:
    op.execute("""LOCK TABLE recovery_binding IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN IF EXISTS (SELECT FROM recovery_binding WHERE failures>0)
        THEN RAISE EXCEPTION 'M004 contains recovery failures; retain it and forward-fix'; END IF; END $$;
        ALTER TABLE recovery_binding DROP COLUMN failures, DROP COLUMN last_error, DROP COLUMN retry_at;""")
