"""Private governance bindings for the DARE scanner and canonical Run close events."""

from alembic import op

revision = "m004_recovery_service"
down_revision = "m004_lease_recovery"
branch_labels = None
depends_on = None

PREVIOUS = """'Policy.Updated','GlobalGate.Changed','Project.Paused','Project.Resumed',
    'Authorization.Revoked','Workflow.Revised','Task.Created','Task.Ready','Task.Cancelled',
    'Task.Claimed','ResearchPermit.Closed','Budget.Changed','Budget.Exhausted',
    'Artifact.Submitted','Task.Submitted','Lease.Released','Lease.Expired','Task.RetryScheduled','Task.Failed'"""


def _events(values: str) -> None:
    op.execute(f"""ALTER TABLE domain_event DROP CONSTRAINT domain_event_event_type_check,
        ADD CONSTRAINT domain_event_event_type_check CHECK(event_type IN ({values}))""")


def upgrade() -> None:
    _events(PREVIOUS + ",'Run.Closed'")
    op.execute("""CREATE TABLE recovery_binding (
        project_id uuid PRIMARY KEY, actor_id uuid NOT NULL, grant_id uuid NOT NULL,
        consent_version bigint NOT NULL CHECK(consent_version>0),
        global_generation bigint NOT NULL CHECK(global_generation>=0),
        project_generation bigint NOT NULL CHECK(project_generation>=0),
        FOREIGN KEY(project_id,grant_id,actor_id) REFERENCES grant_record(project_id,id,actor_id)
    )""")


def downgrade() -> None:
    op.execute("""LOCK TABLE recovery_binding,domain_event IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
          IF EXISTS(SELECT FROM recovery_binding) OR EXISTS(SELECT FROM domain_event WHERE event_type='Run.Closed')
          THEN RAISE EXCEPTION 'M004 contains recovery service facts; retain it and forward-fix'; END IF;
        END $$;
        DROP TABLE recovery_binding;""")
    _events(PREVIOUS)
