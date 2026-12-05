"""Recovery control records and verified physical object mappings."""

from alembic import op

revision = "m016_disaster"
down_revision = "m015_publications"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE recovery_control (
          singleton boolean PRIMARY KEY CHECK(singleton), lineage uuid NOT NULL,
          phase text NOT NULL CHECK(phase IN ('live','retired','loading','verified')),
          epoch uuid NOT NULL, incident uuid, pair_id uuid, verified_at timestamptz, report jsonb
        );
        INSERT INTO recovery_control VALUES(true,gen_random_uuid(),'live',gen_random_uuid());
        CREATE TABLE resume_approval (
          project_id uuid, id uuid, actor_id uuid NOT NULL, grant_id uuid NOT NULL, consent_version bigint NOT NULL,
          generation bigint NOT NULL, project_generation bigint NOT NULL, epoch uuid NOT NULL,
          reason text NOT NULL, expires_at timestamptz NOT NULL, PRIMARY KEY(project_id,id),
          FOREIGN KEY(project_id,grant_id,actor_id) REFERENCES grant_record(project_id,id,actor_id)
        );
        ALTER TABLE resume_approval ENABLE ROW LEVEL SECURITY;
        CREATE POLICY current_project ON resume_approval
          USING (project_id=nullif(current_setting('eureka.project_id',true),'')::uuid);
        DO $$ BEGIN EXECUTE format('GRANT SELECT,INSERT ON resume_approval TO %I',
          'eureka_kernel_' || (SELECT oid FROM pg_database WHERE datname=current_database())); END $$;
        CREATE TABLE restored_object (
          project_id uuid, id uuid, physical_version text NOT NULL CHECK(physical_version NOT IN ('','null')),
          PRIMARY KEY(project_id,id), FOREIGN KEY(project_id,id) REFERENCES artifact_version
        );
        ALTER TABLE restored_object ENABLE ROW LEVEL SECURITY;
        CREATE POLICY current_project ON restored_object
          USING (project_id=nullif(current_setting('eureka.project_id',true),'')::uuid);
        DO $$ BEGIN EXECUTE format('GRANT SELECT ON recovery_control,restored_object TO %I',
          'eureka_kernel_' || (SELECT oid FROM pg_database WHERE datname=current_database())); END $$;
        CREATE VIEW recovery_risk AS SELECT
          EXISTS(SELECT FROM deny_pending d LEFT JOIN deny_confirmation c ON c.deny_id=d.id
                   WHERE c.deny_id IS NULL)
          OR EXISTS(SELECT FROM publication_withdrawal w LEFT JOIN publication_confirmation c
                    USING(project_id,id) WHERE c.id IS NULL)
          AS pending;
        DO $$ BEGIN EXECUTE format('GRANT SELECT ON recovery_risk TO %I',
          'eureka_kernel_' || (SELECT oid FROM pg_database WHERE datname=current_database())); END $$;
    """)


def downgrade() -> None:
    op.execute("""LOCK TABLE global_gate,recovery_control,restored_object IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN IF EXISTS(SELECT FROM restored_object)
           OR EXISTS(SELECT FROM recovery_control WHERE phase<>'live' OR incident IS NOT NULL)
           OR EXISTS(SELECT FROM global_gate WHERE generation<>0 OR state<>'open')
           THEN RAISE EXCEPTION 'retain disaster recovery history and forward-fix'; END IF; END $$;
        DROP VIEW recovery_risk;
        DROP TABLE restored_object,resume_approval,recovery_control""")
