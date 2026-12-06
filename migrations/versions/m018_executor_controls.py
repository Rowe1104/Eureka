"""Append private admission controls without rewriting registered executor consent."""

from alembic import op

revision = "m018_executor_controls"
down_revision = "m017_study_followup"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE executor_control (
            project_id uuid NOT NULL, grant_id uuid NOT NULL, consent_version bigint NOT NULL,
            version bigint CHECK(version>0), disabled boolean NOT NULL,
            max_seconds integer CHECK(max_seconds>0),
            unit_limits jsonb NOT NULL CHECK(jsonb_typeof(unit_limits)='object'),
            actor_id uuid NOT NULL REFERENCES actor(id), manager_grant uuid NOT NULL,
            manager_consent bigint NOT NULL CHECK(manager_consent>0), command_id uuid NOT NULL,
            request_sha256 text NOT NULL CHECK(length(request_sha256)=64),
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(project_id,grant_id,consent_version,version),
            UNIQUE(project_id,actor_id,manager_grant,manager_consent,command_id),
            FOREIGN KEY(project_id,grant_id,consent_version) REFERENCES executor_profile,
            FOREIGN KEY(project_id,manager_grant) REFERENCES grant_record(project_id,id)
        );
        ALTER TABLE executor_control ENABLE ROW LEVEL SECURITY;
        CREATE POLICY current_project ON executor_control USING
            (project_id=nullif(current_setting('eureka.project_id',true),'')::uuid);

        CREATE VIEW executor_admission WITH (security_invoker=true) AS
        SELECT e.*, coalesce(c.version,0) AS control_version,
               c.recorded_at AS configured_at, coalesce(c.disabled,false) AS disabled,
               e.online AND NOT coalesce(c.disabled,false) AS admission_enabled,
               CASE WHEN e.max_seconds IS NOT NULL THEN least(e.max_seconds,c.max_seconds) END
                   AS runtime_limit,
               l.unit_ceilings,l.unit_limits
        FROM executor_profile e LEFT JOIN LATERAL (
            SELECT version,disabled,max_seconds,unit_limits,recorded_at FROM executor_control c
            WHERE (c.project_id,c.grant_id,c.consent_version)=(e.project_id,e.grant_id,e.consent_version)
            ORDER BY version DESC LIMIT 1
        ) c ON true CROSS JOIN LATERAL (
            SELECT coalesce(jsonb_object_agg(unit_ref,maximum),'{}') AS unit_ceilings,
                   coalesce(jsonb_object_agg(unit_ref,least(maximum,
                        (c.unit_limits->>unit_ref)::bigint)),'{}') AS unit_limits
            FROM executor_limit l
            WHERE (l.project_id,l.grant_id,l.consent_version)=(e.project_id,e.grant_id,e.consent_version)
        ) l;

        DO $$ DECLARE k text := 'eureka_kernel_' ||
            (SELECT oid FROM pg_database WHERE datname=current_database());
        BEGIN
            EXECUTE format('GRANT SELECT,INSERT ON executor_control TO %I',k);
            EXECUTE format('GRANT SELECT ON executor_admission TO %I',k);
        END $$;
    """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE executor_control IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
          IF EXISTS(SELECT FROM executor_control) THEN
            RAISE EXCEPTION 'executor control history exists; retain it and forward-fix';
          END IF;
        END $$;
        DROP VIEW executor_admission;
        DROP TABLE executor_control;
    """)
