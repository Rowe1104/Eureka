"""Local ARP 1.0 enrollment and transport receipts."""

from alembic import op

revision = "m008_arp"
down_revision = "m007_decisions"
branch_labels = None
depends_on = None

TABLES = ("arp_consent", "arp_token", "arp_receipt", "arp_attempt")


PREVIOUS = """'Policy.Updated','GlobalGate.Changed','Project.Paused','Project.Resumed',
    'Authorization.Revoked','Workflow.Revised','Task.Created','Task.Ready','Task.Cancelled',
    'Task.Claimed','ResearchPermit.Closed','Budget.Changed','Budget.Exhausted',
    'Artifact.Submitted','Task.Submitted','Lease.Released','Lease.Expired','Task.RetryScheduled',
    'Task.Failed','Run.Closed','Goal.Created','ObservationWindow.Due','Proposal.Received',
    'Proposal.Decided','Hypothesis.Proposed','ResearchDecision.Committed','ResearchPermit.Issued','Observation.Registered'"""


def events(values: str) -> None:
    op.execute(f"""ALTER TABLE domain_event DROP CONSTRAINT domain_event_event_type_check,
        ADD CONSTRAINT domain_event_event_type_check CHECK(event_type IN ({values}))""")


def session_schema_present() -> bool:
    return bool(
        op.get_bind()
        .exec_driver_sql("SELECT to_regclass('public.session_plan') IS NOT NULL")
        .scalar_one()
    )


def upgrade() -> None:
    op.execute("""
        CREATE EXTENSION IF NOT EXISTS pgcrypto;
        CREATE TABLE arp_consent (
            project_id uuid, id uuid, owner_id uuid NOT NULL REFERENCES actor,
            agent_id uuid NOT NULL REFERENCES agent, signed jsonb NOT NULL, effective jsonb, declared jsonb,
            policy_id uuid NOT NULL, global_generation bigint NOT NULL, project_generation bigint NOT NULL,
            PRIMARY KEY(project_id,id), FOREIGN KEY(project_id,policy_id) REFERENCES policy_version(project_id,id)
        );
        CREATE TABLE arp_token (
            project_id uuid, digest bytea, consent_id uuid NOT NULL, kind text NOT NULL
                CHECK(kind IN ('bootstrap','agent')), expires_at timestamptz NOT NULL,
            PRIMARY KEY(project_id,digest), FOREIGN KEY(project_id,consent_id) REFERENCES arp_consent
        );
        CREATE TABLE arp_receipt (
            project_id uuid, subject uuid, key text, fingerprint bytea NOT NULL,
            encrypted bytea NOT NULL, expires_at timestamptz, PRIMARY KEY(project_id,subject,key)
        );
        CREATE TABLE arp_attempt (
            project_id uuid, lease_id uuid, secret_hash bytea NOT NULL, deadline timestamptz NOT NULL,
            PRIMARY KEY(project_id,lease_id), FOREIGN KEY(project_id,lease_id) REFERENCES lease(project_id,id)
        );
        -- Keep the signed grant and the registered executor in the same transaction.
        -- The gateway role cannot update claim_limit directly or raise an existing limit.
        CREATE FUNCTION narrow_arp_claim_limit() RETURNS trigger LANGUAGE plpgsql
            SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
        BEGIN
            UPDATE public.grant_record
               SET claim_limit=least(claim_limit,(NEW.effective->'limits'->>'max_tasks')::bigint)
             WHERE project_id=NEW.project_id AND id=NEW.id AND actor_id=NEW.agent_id
               AND grantor_id=NEW.owner_id;
            IF NOT FOUND THEN RAISE EXCEPTION 'missing enrolled grant'; END IF;
            RETURN NULL;
        END $$;
        REVOKE ALL ON FUNCTION narrow_arp_claim_limit() FROM PUBLIC;
        CREATE TRIGGER registered_claim_limit AFTER UPDATE OF effective ON arp_consent
            FOR EACH ROW WHEN (NEW.effective IS NOT NULL)
            EXECUTE FUNCTION narrow_arp_claim_limit();
        DO $m$ DECLARE r text := quote_ident('eureka_kernel_' ||
            (SELECT oid FROM pg_database WHERE datname=current_database()));
        BEGIN
            EXECUTE 'GRANT SELECT,INSERT ON arp_consent,arp_token,arp_receipt,arp_attempt TO ' || r;
            EXECUTE 'GRANT UPDATE(effective,declared) ON arp_consent TO ' || r;
            EXECUTE 'GRANT INSERT ON executor_profile,executor_limit TO ' || r;
            EXECUTE 'GRANT UPDATE(expires_at) ON lease TO ' || r;
        END $m$;
    """)
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"""CREATE POLICY current_project ON {table}
            USING(project_id=nullif(current_setting('eureka.project_id',true),'')::uuid)""")
    if not session_schema_present():
        events(PREVIOUS + ",'Task.Started'")


def downgrade() -> None:
    op.execute("LOCK TABLE arp_consent,arp_receipt,arp_token,arp_attempt IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT FROM arp_consent) OR EXISTS(SELECT FROM arp_receipt)
        THEN RAISE EXCEPTION 'ARP history exists; retain and forward-fix'; END IF; END $$""")
    op.execute("""DO $$ DECLARE r text := quote_ident('eureka_kernel_' ||
        (SELECT oid FROM pg_database WHERE datname=current_database())); BEGIN
        EXECUTE 'REVOKE INSERT ON executor_profile,executor_limit FROM ' || r;
        EXECUTE 'REVOKE UPDATE(expires_at) ON lease FROM ' || r; END $$""")
    op.execute("DROP TABLE arp_attempt,arp_receipt,arp_token,arp_consent")
    op.execute("DROP FUNCTION narrow_arp_claim_limit()")
    if not session_schema_present():
        events(PREVIOUS)
