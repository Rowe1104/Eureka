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
          inventory_sha text NOT NULL, reason text NOT NULL, expires_at timestamptz NOT NULL, PRIMARY KEY(project_id,id),
          FOREIGN KEY(project_id,grant_id,actor_id) REFERENCES grant_record(project_id,id,actor_id)
        );
        ALTER TABLE resume_approval ENABLE ROW LEVEL SECURITY;
        CREATE POLICY current_project ON resume_approval
          USING (project_id=nullif(current_setting('eureka.project_id',true),'')::uuid);
        DO $$ BEGIN EXECUTE format('GRANT SELECT,INSERT ON resume_approval TO %I',
          'eureka_kernel_' || (SELECT oid FROM pg_database WHERE datname=current_database())); END $$;
        CREATE TABLE absent_denial (
          id uuid PRIMARY KEY, project_id uuid NOT NULL, kind text NOT NULL,target uuid NOT NULL,
          sha text NOT NULL,receipt uuid NOT NULL, original jsonb NOT NULL,
          missing_project boolean NOT NULL
        );
        CREATE FUNCTION guard_absent_subject() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
          SET search_path=pg_catalog,public AS $$ BEGIN
          IF TG_TABLE_NAME='project' THEN
            IF EXISTS(SELECT FROM public.absent_denial WHERE project_id=NEW.id AND missing_project) THEN
              RAISE EXCEPTION USING ERRCODE='ER027',MESSAGE='recovered denial'; END IF;
          ELSIF TG_TABLE_NAME='evidence_judgment' THEN
            IF EXISTS(SELECT FROM public.absent_denial WHERE project_id=NEW.project_id AND
              kind='withdraw_publication' AND original #>> '{withdrawn_review,judgment_id}'=NEW.id::text) THEN
              RAISE EXCEPTION USING ERRCODE='ER027',MESSAGE='recovered denial'; END IF;
          ELSIF EXISTS(SELECT FROM public.absent_denial WHERE project_id=NEW.project_id AND target=NEW.id AND kind=TG_ARGV[0]) THEN
              RAISE EXCEPTION USING ERRCODE='ER027',MESSAGE='recovered denial';
          END IF; RETURN NEW;
        END $$;
        REVOKE ALL ON FUNCTION guard_absent_subject() FROM PUBLIC;
        CREATE TRIGGER guard_absent_subject BEFORE INSERT ON grant_record FOR EACH ROW
          EXECUTE FUNCTION guard_absent_subject('revoke');
        CREATE TRIGGER guard_absent_subject BEFORE INSERT ON publication_review FOR EACH ROW
          EXECUTE FUNCTION guard_absent_subject('withdraw_publication');
        CREATE TRIGGER guard_absent_subject BEFORE INSERT ON evidence_judgment FOR EACH ROW
          EXECUTE FUNCTION guard_absent_subject();
        CREATE TRIGGER guard_absent_subject BEFORE INSERT ON project FOR EACH ROW
          EXECUTE FUNCTION guard_absent_subject();
        CREATE TABLE restored_object (
          project_id uuid, id uuid, physical_version text NOT NULL CHECK(physical_version NOT IN ('','null')),
          PRIMARY KEY(project_id,id), FOREIGN KEY(project_id,id) REFERENCES artifact_version
        );
        ALTER TABLE restored_object ENABLE ROW LEVEL SECURITY;
        CREATE POLICY current_project ON restored_object
          USING (project_id=nullif(current_setting('eureka.project_id',true),'')::uuid);
        DO $$ BEGIN EXECUTE format('GRANT SELECT(singleton,phase,epoch,lineage) ON recovery_control TO %I',
          'eureka_kernel_' || (SELECT oid FROM pg_database WHERE datname=current_database())); END $$;
        DO $$ BEGIN EXECUTE format('GRANT SELECT ON restored_object TO %I',
          'eureka_kernel_' || (SELECT oid FROM pg_database WHERE datname=current_database())); END $$;
        CREATE FUNCTION finish_disaster_window() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
          SET search_path=pg_catalog,public AS $$ BEGIN
          UPDATE public.recovery_control SET report=report || jsonb_build_object('reopened_at',clock_timestamp(),
                'rto_seconds',extract(epoch FROM clock_timestamp()-(report->>'incident_at')::timestamptz))
            WHERE phase='verified' AND NOT report ? 'reopened_at';
          RETURN NEW;
        END $$;
        REVOKE ALL ON FUNCTION finish_disaster_window() FROM PUBLIC;
        CREATE TRIGGER finish_disaster_window AFTER UPDATE OF state ON global_gate FOR EACH ROW
          WHEN (OLD.state='stopped' AND NEW.state='open') EXECUTE FUNCTION finish_disaster_window();
        CREATE VIEW recovery_risk AS SELECT
          EXISTS(SELECT FROM deny_pending d LEFT JOIN deny_confirmation c ON c.deny_id=d.id
                   WHERE c.deny_id IS NULL)
          OR EXISTS(SELECT FROM publication_withdrawal w LEFT JOIN publication_confirmation c
                    USING(project_id,id) WHERE c.id IS NULL)
          AS pending,
          (SELECT encode(sha256(convert_to(coalesce(string_agg(id::text || ':' || sha || ':' || receipt::text,
                   ',' ORDER BY id),''),'UTF8')),'hex') FROM (
            SELECT d.id,d.fact_sha256 AS sha,c.receipt_ref AS receipt FROM deny_pending d
              JOIN deny_confirmation c ON c.deny_id=d.id UNION ALL
            SELECT w.id,w.sha256,c.receipt FROM publication_withdrawal w JOIN publication_confirmation c
              USING(project_id,id) UNION ALL SELECT id,sha,receipt FROM absent_denial) AS facts) AS inventory_sha;
        DO $$ BEGIN EXECUTE format('GRANT SELECT ON recovery_risk TO %I',
          'eureka_kernel_' || (SELECT oid FROM pg_database WHERE datname=current_database())); END $$;
    """)


def downgrade() -> None:
    op.execute("""LOCK TABLE global_gate,recovery_control,restored_object IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN IF EXISTS(SELECT FROM restored_object) OR EXISTS(SELECT FROM absent_denial)
           OR EXISTS(SELECT FROM recovery_control WHERE phase<>'live' OR incident IS NOT NULL)
           OR EXISTS(SELECT FROM global_gate WHERE generation<>0 OR state<>'open')
           THEN RAISE EXCEPTION 'retain disaster recovery history and forward-fix'; END IF; END $$;
        DROP TRIGGER finish_disaster_window ON global_gate;
        DROP FUNCTION finish_disaster_window();
        DROP VIEW recovery_risk;
        DROP TRIGGER guard_absent_subject ON project; DROP TRIGGER guard_absent_subject ON grant_record;
        DROP TRIGGER guard_absent_subject ON evidence_judgment; DROP TRIGGER guard_absent_subject ON publication_review; DROP FUNCTION guard_absent_subject();
        DROP TABLE absent_denial,restored_object,resume_approval,recovery_control""")
