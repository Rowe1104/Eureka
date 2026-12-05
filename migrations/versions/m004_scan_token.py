"""Give each scanner binding/progress observation a non-reused database token."""

from alembic import op

revision = "m004_scan_token"
down_revision = "m004_scan_backoff"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""ALTER TABLE recovery_binding
        ADD COLUMN progress_token uuid NOT NULL DEFAULT gen_random_uuid();
        CREATE FUNCTION rotate_recovery_token() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN NEW.progress_token := pg_catalog.gen_random_uuid(); RETURN NEW; END $$;
        CREATE TRIGGER rotate_recovery_token BEFORE INSERT OR UPDATE ON recovery_binding
        FOR EACH ROW EXECUTE FUNCTION rotate_recovery_token();""")


def downgrade() -> None:
    op.execute("""LOCK TABLE recovery_binding IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN IF EXISTS(SELECT FROM recovery_binding WHERE failures>0)
        THEN RAISE EXCEPTION 'M004 contains recovery failures; retain it and forward-fix'; END IF; END $$;
        DROP TRIGGER rotate_recovery_token ON recovery_binding;
        DROP FUNCTION rotate_recovery_token();
        ALTER TABLE recovery_binding DROP COLUMN progress_token;""")
