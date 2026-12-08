"""Store the last accepted registered Agent request for Observatory presence."""

from alembic import op

revision = "m024_arp_activity"
down_revision = "m023_orca_turn"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE arp_consent ADD COLUMN last_activity_at timestamptz;
        DO $$ BEGIN EXECUTE format('GRANT UPDATE(last_activity_at) ON arp_consent TO %I',
            'eureka_kernel_' || (SELECT oid FROM pg_database WHERE datname=current_database()));
        END $$;
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE arp_consent DROP COLUMN last_activity_at")
