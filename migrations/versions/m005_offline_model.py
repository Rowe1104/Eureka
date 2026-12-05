"""Permit an explicit, administrator-staged offline project model profile."""

from alembic import op

revision = "m005_offline_model"
down_revision = "m004_scan_token"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""ALTER TABLE executor_profile DROP CONSTRAINT executor_profile_kind_check,
        ADD CONSTRAINT executor_profile_kind_check
        CHECK(kind IN ('simulated','controlled_program','project_model_offline'))""")


def downgrade() -> None:
    op.execute("""LOCK TABLE executor_profile,run_executor IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
          IF EXISTS(SELECT FROM executor_profile WHERE kind='project_model_offline')
             OR EXISTS(SELECT FROM run_executor WHERE kind='project_model_offline') THEN
            RAISE EXCEPTION 'M005 contains model executor facts; retain it and forward-fix';
          END IF;
        END $$;
        ALTER TABLE executor_profile DROP CONSTRAINT executor_profile_kind_check,
        ADD CONSTRAINT executor_profile_kind_check CHECK(kind IN ('simulated','controlled_program'))""")
