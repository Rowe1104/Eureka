"""M003 budget slice. Every amount is an integer in its account's smallest unit."""

from alembic import op

revision = "m003_budget"
down_revision = "m002_claim"
branch_labels = None
depends_on = None

PREVIOUS_EVENTS = """
    'Policy.Updated','GlobalGate.Changed','Project.Paused','Project.Resumed','Authorization.Revoked',
    'Workflow.Revised','Task.Created','Task.Ready','Task.Cancelled','Task.Claimed','ResearchPermit.Closed'
"""

TABLES = (
    "budget_account",
    "cost_cap",
    "cost_bound",
    "reservation",
    "meter_evidence",
    "budget_ledger",
)


def _events(types: str) -> None:
    op.execute(f"""ALTER TABLE domain_event DROP CONSTRAINT domain_event_event_type_check,
        ADD CONSTRAINT domain_event_event_type_check CHECK (event_type IN ({types}))""")


def upgrade() -> None:
    _events(PREVIOUS_EVENTS + ",'Budget.Changed','Budget.Exhausted'")
    op.execute("""
        CREATE TABLE budget_account (
            project_id uuid NOT NULL REFERENCES project, id uuid NOT NULL,
            kind text NOT NULL CHECK (kind IN ('resource','project_slot','actor_slot','domain_slot')),
            scope_ref uuid NOT NULL, unit_ref text NOT NULL CHECK (length(unit_ref) BETWEEN 1 AND 128),
            currency text CHECK (currency ~ '^[A-Z]{3}$'),
            precision_digits smallint NOT NULL CHECK (precision_digits BETWEEN 0 AND 18),
            window_ref uuid NOT NULL, starts_at timestamptz NOT NULL, ends_at timestamptz NOT NULL,
            CHECK (starts_at < ends_at),
            CHECK (kind <> 'project_slot' OR scope_ref=project_id),
            CHECK (kind='resource' OR (unit_ref='slot' AND currency IS NULL AND precision_digits=0
                AND starts_at='-infinity' AND ends_at='infinity')),
            limit_units bigint NOT NULL CHECK (limit_units >= 0),
            spent bigint NOT NULL DEFAULT 0, held bigint NOT NULL DEFAULT 0,
            unknown_held bigint NOT NULL DEFAULT 0, version bigint NOT NULL DEFAULT 0 CHECK (version>=0),
            CHECK (spent>=0 AND held>=0 AND unknown_held>=0 AND unknown_held<=held
                AND spent<=limit_units-held),
            PRIMARY KEY(project_id,id), UNIQUE(project_id,kind,scope_ref,unit_ref,window_ref)
        );
        CREATE UNIQUE INDEX slot_scope ON budget_account(project_id,kind,scope_ref) WHERE kind<>'resource';
        CREATE TABLE cost_cap (
            project_id uuid NOT NULL, id uuid NOT NULL, task_id uuid NOT NULL, policy_id uuid NOT NULL,
            domain_ref uuid, created_xid xid8 NOT NULL DEFAULT pg_current_xact_id(),
            PRIMARY KEY(project_id,id), FOREIGN KEY(project_id,task_id) REFERENCES task,
            FOREIGN KEY(project_id,policy_id) REFERENCES policy_version(project_id,id)
        );
        CREATE TABLE cost_bound (
            project_id uuid NOT NULL, cap_id uuid NOT NULL, account_id uuid NOT NULL,
            maximum bigint NOT NULL CHECK (maximum>=0),
            PRIMARY KEY(project_id,cap_id,account_id), FOREIGN KEY(project_id,cap_id) REFERENCES cost_cap,
            FOREIGN KEY(project_id,account_id) REFERENCES budget_account
        );
        CREATE FUNCTION require_open_cost_cap() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NOT EXISTS (SELECT FROM cost_cap WHERE project_id=NEW.project_id AND id=NEW.cap_id
                    AND created_xid=pg_current_xact_id()) THEN
                RAISE EXCEPTION 'sealed cost cap';
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER open_cost_bound BEFORE INSERT ON cost_bound
            FOR EACH ROW EXECUTE FUNCTION require_open_cost_cap();
        CREATE TABLE reservation (
            project_id uuid NOT NULL, run_id uuid NOT NULL, account_id uuid NOT NULL,
            cap bigint NOT NULL CHECK (cap>=0), remaining bigint NOT NULL,
            unknown_held bigint NOT NULL DEFAULT 0, closed boolean NOT NULL DEFAULT false,
            CHECK (remaining BETWEEN 0 AND cap AND unknown_held BETWEEN 0 AND remaining),
            CHECK (NOT closed OR remaining=unknown_held),
            PRIMARY KEY(project_id,run_id,account_id), FOREIGN KEY(project_id,run_id) REFERENCES run,
            FOREIGN KEY(project_id,account_id) REFERENCES budget_account
        );
        CREATE TABLE meter_evidence (
            project_id uuid NOT NULL, id uuid NOT NULL, run_id uuid NOT NULL, account_id uuid NOT NULL,
            effect_id uuid NOT NULL, outcome text NOT NULL CHECK (outcome IN ('executed','not_executed')),
            actual bigint NOT NULL CHECK (actual>=0), source_sha256 text NOT NULL
                CHECK (source_sha256 ~ '^[a-f0-9]{64}$'),
            PRIMARY KEY(project_id,id),
            UNIQUE(project_id,id,run_id,account_id,effect_id),
            FOREIGN KEY(project_id,run_id,account_id) REFERENCES reservation
        );
        CREATE TABLE budget_ledger (
            project_id uuid NOT NULL, run_id uuid NOT NULL, account_id uuid NOT NULL,
            kind text NOT NULL CHECK (kind IN ('reserve','unknown','settle','release')),
            effect_id uuid NOT NULL, amount bigint NOT NULL CHECK (amount>=0),
            held_delta bigint NOT NULL, spent_delta bigint NOT NULL, unknown_delta bigint NOT NULL,
            evidence_id uuid, event_id uuid NOT NULL,
            CHECK ((kind='settle')=(evidence_id IS NOT NULL)),
            CHECK (CASE kind
                WHEN 'reserve' THEN held_delta=amount AND spent_delta=0 AND unknown_delta=0 AND effect_id=run_id
                WHEN 'release' THEN held_delta=-amount AND spent_delta=0 AND unknown_delta=0 AND effect_id=run_id
                WHEN 'unknown' THEN held_delta=0 AND spent_delta=0 AND unknown_delta=amount
                WHEN 'settle' THEN spent_delta=amount AND unknown_delta<=-amount
                    AND (held_delta=unknown_delta OR held_delta=-amount)
            END),
            PRIMARY KEY(project_id,run_id,account_id,kind,effect_id),
            FOREIGN KEY(project_id,run_id,account_id) REFERENCES reservation,
            FOREIGN KEY(project_id,evidence_id,run_id,account_id,effect_id)
                REFERENCES meter_evidence(project_id,id,run_id,account_id,effect_id),
            FOREIGN KEY(project_id,event_id) REFERENCES domain_event(project_id,id)
        );
        CREATE INDEX evidence_per_effect ON meter_evidence(project_id,run_id,account_id,effect_id);
        DO $m$ DECLARE r text := quote_ident('eureka_kernel_' ||
            (SELECT oid FROM pg_database WHERE datname=current_database()));
        BEGIN
            EXECUTE 'GRANT SELECT ON cost_cap,cost_bound,meter_evidence TO ' || r;
            EXECUTE 'GRANT SELECT,UPDATE(spent,held,unknown_held,version) ON budget_account TO ' || r;
            EXECUTE 'GRANT SELECT,INSERT,UPDATE(remaining,unknown_held,closed) ON reservation TO ' || r;
            EXECUTE 'GRANT SELECT,INSERT ON budget_ledger TO ' || r;
        END $m$;
    """)
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"""CREATE POLICY current_project ON {table}
            USING (project_id = nullif(current_setting('eureka.project_id',true),'')::uuid)""")


def downgrade() -> None:
    op.execute("""
        LOCK TABLE budget_account,cost_cap,cost_bound,reservation,meter_evidence,budget_ledger
            IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM budget_account) OR EXISTS (SELECT FROM cost_cap) THEN
                RAISE EXCEPTION 'M003 contains budget history; retain it and forward-fix';
            END IF;
        END $$;
        DROP TABLE budget_ledger,meter_evidence,reservation,cost_bound,cost_cap,budget_account;
        DROP FUNCTION require_open_cost_cap();
    """)
    _events(PREVIOUS_EVENTS)
