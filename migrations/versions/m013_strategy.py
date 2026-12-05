"""Freeze private policy trials and append independently approved activations."""

from alembic import op

revision = "m013_strategy"
down_revision = "m012_read_snapshots"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE decision_policy ADD COLUMN ranker text NOT NULL DEFAULT 'score@1'
            CHECK (ranker IN ('score@1','cost-aware@1','fifo@1'));
        CREATE TABLE strategy_plan (
            project_id uuid, candidate_id uuid, baseline_id uuid NOT NULL,
            author uuid NOT NULL REFERENCES actor, plan jsonb NOT NULL,
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(project_id,candidate_id),
            FOREIGN KEY(project_id,baseline_id) REFERENCES decision_policy
        );
        CREATE TABLE strategy_evaluation (
            project_id uuid, candidate_id uuid, id uuid NOT NULL, metrics jsonb NOT NULL,
            passed boolean NOT NULL, recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(project_id,candidate_id), UNIQUE(project_id,id),
            FOREIGN KEY(project_id,candidate_id) REFERENCES strategy_plan
        );
        CREATE TABLE strategy_review (
            project_id uuid, candidate_id uuid, id uuid NOT NULL,
            reviewer uuid NOT NULL REFERENCES actor, record jsonb NOT NULL,
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(project_id,candidate_id), UNIQUE(project_id,id),
            FOREIGN KEY(project_id,candidate_id) REFERENCES strategy_evaluation
        );
        CREATE TABLE strategy_activation (
            project_id uuid, policy_id uuid, version bigint CHECK(version>0),
            previous_id uuid NOT NULL, strategy_id uuid NOT NULL, event_id uuid NOT NULL,
            record jsonb NOT NULL, PRIMARY KEY(project_id,policy_id,version),
            FOREIGN KEY(project_id,policy_id) REFERENCES policy_version(project_id,id),
            FOREIGN KEY(project_id,previous_id) REFERENCES decision_policy,
            FOREIGN KEY(project_id,strategy_id) REFERENCES decision_policy,
            FOREIGN KEY(project_id,event_id) REFERENCES domain_event(project_id,id)
        );
        CREATE VIEW active_decision_policy WITH (security_invoker=true) AS
            SELECT DISTINCT ON (p.project_id,p.policy_id) p.*
            FROM decision_policy p LEFT JOIN LATERAL (
                SELECT a.strategy_id FROM strategy_activation a
                WHERE (a.project_id,a.policy_id)=(p.project_id,p.policy_id)
                ORDER BY a.version DESC LIMIT 1
            ) latest ON true
            WHERE p.id=latest.strategy_id OR (latest.strategy_id IS NULL AND p.ranker='score@1')
            ORDER BY p.project_id,p.policy_id,p.revision DESC;
        DO $$ DECLARE previous text; BEGIN
            SELECT pg_get_expr(conbin,conrelid) INTO STRICT previous FROM pg_constraint
                WHERE conrelid='domain_event'::regclass AND conname='domain_event_event_type_check';
            ALTER TABLE domain_event DROP CONSTRAINT domain_event_event_type_check;
            EXECUTE format('ALTER TABLE domain_event ADD CONSTRAINT domain_event_event_type_check
                CHECK ((%s) OR event_type=''Strategy.ActivationChanged'')', previous);
        END $$;
    """)
    for table in ("strategy_plan", "strategy_evaluation", "strategy_review", "strategy_activation"):
        op.execute(f"""ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
            CREATE POLICY current_project ON {table} USING
            (project_id=nullif(current_setting('eureka.project_id',true),'')::uuid)""")
    op.execute("""DO $$ DECLARE r text := quote_ident('eureka_kernel_' ||
        (SELECT oid FROM pg_database WHERE datname=current_database())); BEGIN
        EXECUTE 'GRANT SELECT ON active_decision_policy TO ' || r;
        EXECUTE 'GRANT SELECT,INSERT ON strategy_plan,strategy_evaluation,strategy_review,strategy_activation TO ' || r;
        EXECUTE 'GRANT INSERT ON decision_policy TO ' || r;
        END $$""")


def downgrade() -> None:
    op.execute("""LOCK TABLE decision_policy,strategy_plan,strategy_evaluation,strategy_review,strategy_activation,
            domain_event IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN IF EXISTS(SELECT FROM strategy_plan) OR EXISTS(SELECT FROM strategy_activation)
            OR EXISTS(SELECT FROM decision_policy WHERE ranker<>'score@1') THEN
            RAISE EXCEPTION 'Strategy history exists; retain it and forward-fix'; END IF; END $$;
        DO $$ DECLARE expression text; previous text; BEGIN
            SELECT pg_get_expr(conbin,conrelid),obj_description(oid,'pg_constraint')
                INTO STRICT expression,previous FROM pg_constraint
                WHERE conrelid='domain_event'::regclass AND conname='domain_event_event_type_check';
            ALTER TABLE domain_event DROP CONSTRAINT domain_event_event_type_check;
            EXECUTE format('ALTER TABLE domain_event ADD CONSTRAINT domain_event_event_type_check CHECK (%s)',
                replace(expression, '(event_type = ''Strategy.ActivationChanged''::text)', 'false'));
            -- The remaining method sibling uses this predicate when it is later
            -- downgraded. Replacing a PostgreSQL constraint discards its comment.
            IF previous IS NOT NULL THEN
                EXECUTE format('COMMENT ON CONSTRAINT domain_event_event_type_check ON domain_event IS %L',
                    replace(previous, '(event_type = ''Strategy.ActivationChanged''::text)', 'false'));
            END IF;
        END $$;
        DO $$ DECLARE r text := quote_ident('eureka_kernel_' ||
            (SELECT oid FROM pg_database WHERE datname=current_database())); BEGIN
            EXECUTE 'REVOKE INSERT ON decision_policy FROM ' || r;
        END $$;
        DROP VIEW active_decision_policy;
        DROP TABLE strategy_activation,strategy_review,strategy_evaluation,strategy_plan;
        ALTER TABLE decision_policy DROP COLUMN ranker;""")
