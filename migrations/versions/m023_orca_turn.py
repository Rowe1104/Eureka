"""Only one committed submission reservation for the e1529 trial in this database."""

from alembic import op

revision = "m023_orca_turn"
down_revision = "m022_bounded_meter"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE UNIQUE INDEX single_orca_turn_reservation
        ON research_version ((payload#>>'{bounded_study,permission,authority}'))
        WHERE payload#>>'{bounded_study,schema_version}'='bounded-study@2'
        AND payload#>>'{bounded_study,turn,state}'='reserved'""")


def downgrade() -> None:
    op.execute("""LOCK TABLE research_version IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN IF EXISTS(SELECT FROM research_version
        WHERE payload#>>'{bounded_study,schema_version}'='bounded-study@2') THEN
        RAISE EXCEPTION 'Orca turn history exists; retain it and forward-fix'; END IF; END $$;
        DROP INDEX single_orca_turn_reservation""")
