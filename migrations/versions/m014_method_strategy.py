"""Join both deployed private governance revisions and restore method rollback metadata."""

from alembic import op

revision = "m014_method_strategy"
down_revision = ("m013_private_methods", "m013_strategy")
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Installing the original strategy sibling after the method sibling replaced
    # the CHECK, discarding its comment. Recover the pre-method acceptance set
    # from the actual combined predicate while preserving all unrelated types.
    op.execute("""DO $$ DECLARE expression text; previous text; BEGIN
        SELECT pg_get_expr(conbin,conrelid), obj_description(oid,'pg_constraint')
        INTO STRICT expression,previous FROM pg_constraint
        WHERE conrelid='domain_event'::regclass AND conname='domain_event_event_type_check';
        IF previous IS NULL THEN
            EXECUTE format('COMMENT ON CONSTRAINT domain_event_event_type_check ON domain_event IS %L',
                format('((%s) AND event_type NOT IN (%L,%L,%L,%L,%L))', expression,
                    'Method.Proposed','Method.TrialAdmitted','Method.TrialCompleted',
                    'Method.ValidationRecorded','Method.ActivationChanged'));
        END IF;
    END $$""")


def downgrade() -> None:
    # Both parent revisions still own their facts and independent downgrade guards.
    pass
