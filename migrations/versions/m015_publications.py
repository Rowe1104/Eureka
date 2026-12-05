"""Private governance decisions, verified withdrawals and transitive read barriers."""

from alembic import op

revision = "m015_publications"
down_revision = "m014_method_strategy"
branch_labels = None
depends_on = None

TABLES = (
    "publication_human",
    "publication_review",
    "publication_release",
    "publication_withdrawal",
    "publication_confirmation",
    "governance_refusal",
)


def upgrade() -> None:
    op.execute("""
        CREATE TABLE publication_human (
          project_id uuid, actor_id uuid, grant_id uuid, PRIMARY KEY(project_id,grant_id),
          FOREIGN KEY(project_id,grant_id,actor_id) REFERENCES grant_record(project_id,id,actor_id)
        );
        CREATE TABLE publication_review (
          project_id uuid, id uuid, judgment_id uuid NOT NULL, projection text NOT NULL,
          policy_id uuid NOT NULL, reviewer uuid NOT NULL REFERENCES actor,
          review_grant uuid NOT NULL, consent_version bigint NOT NULL, seq bigint GENERATED ALWAYS AS IDENTITY,
          FOREIGN KEY(project_id,review_grant,reviewer) REFERENCES grant_record(project_id,id,actor_id),
          approved boolean NOT NULL, reason text NOT NULL, at timestamptz NOT NULL DEFAULT clock_timestamp(),
          PRIMARY KEY(project_id,id), FOREIGN KEY(project_id,judgment_id) REFERENCES evidence_judgment,
          FOREIGN KEY(project_id,policy_id) REFERENCES policy_version(project_id,id)
        );
        CREATE TABLE publication_release (
          project_id uuid, id uuid, review_id uuid NOT NULL, judgment_id uuid NOT NULL,
          replaces uuid, approver uuid NOT NULL REFERENCES actor, reason text NOT NULL,
          at timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY(project_id,id),
          UNIQUE(project_id,judgment_id), UNIQUE(project_id,review_id), UNIQUE(project_id,replaces),
          FOREIGN KEY(project_id,judgment_id) REFERENCES evidence_judgment,
          FOREIGN KEY(project_id,review_id) REFERENCES publication_review,
          FOREIGN KEY(project_id,replaces) REFERENCES publication_release
        );
        CREATE TABLE publication_withdrawal (
          project_id uuid, id uuid, review_id uuid NOT NULL, actor_id uuid NOT NULL, grant_id uuid NOT NULL,
          consent_version bigint NOT NULL, correlation_id uuid NOT NULL, causation_id uuid,
          version bigint NOT NULL, reason text NOT NULL, request text NOT NULL, sha256 text NOT NULL,
          at timestamptz NOT NULL, PRIMARY KEY(project_id,id), UNIQUE(project_id,review_id),
          FOREIGN KEY(project_id,review_id) REFERENCES publication_review,
          FOREIGN KEY(project_id,grant_id,actor_id) REFERENCES grant_record(project_id,id,actor_id)
        );
        CREATE TABLE publication_confirmation (
          project_id uuid, id uuid, receipt uuid NOT NULL, event_id uuid NOT NULL,
          PRIMARY KEY(project_id,id), FOREIGN KEY(project_id,id) REFERENCES publication_withdrawal,
          FOREIGN KEY(project_id,event_id) REFERENCES domain_event(project_id,id)
        );
        CREATE TABLE governance_refusal (
          project_id uuid REFERENCES project, actor_id uuid NOT NULL, grant_id uuid NOT NULL,
          command_id uuid NOT NULL, operation text NOT NULL, reason_code text NOT NULL,
          correlation_id uuid NOT NULL, at timestamptz NOT NULL DEFAULT clock_timestamp(),
          FOREIGN KEY(project_id,grant_id,actor_id) REFERENCES grant_record(project_id,id,actor_id)
        );
        CREATE INDEX publication_review_subject ON publication_review(project_id,judgment_id);

        -- Readers may already have a repeatable-read snapshot while waiting for the
        -- project lock. Updating its tuple forces them to retry with a fresh snapshot.
        CREATE FUNCTION invalidate_publication_snapshot() RETURNS trigger
          LANGUAGE plpgsql SET search_path=pg_catalog,public AS $$
          BEGIN
            UPDATE public.project SET state=state WHERE id=NEW.project_id;
            RETURN NEW;
          END $$;
        CREATE TRIGGER invalidate_knowledge_snapshot AFTER INSERT ON knowledge_retraction
          FOR EACH ROW EXECUTE FUNCTION invalidate_publication_snapshot();
        CREATE TRIGGER invalidate_protocol_snapshot AFTER INSERT ON confirmation_withdrawal
          FOR EACH ROW EXECUTE FUNCTION invalidate_publication_snapshot();
        CREATE TRIGGER invalidate_withdrawal_snapshot AFTER INSERT ON publication_withdrawal
          FOR EACH ROW EXECUTE FUNCTION invalidate_publication_snapshot();
        CREATE TRIGGER invalidate_correction_snapshot AFTER INSERT ON publication_release
          FOR EACH ROW WHEN (NEW.replaces IS NOT NULL) EXECUTE FUNCTION invalidate_publication_snapshot();

        CREATE VIEW publication_blocked WITH (security_invoker=true) AS
        WITH RECURSIVE sources(project_id,consumer,source) AS (
          SELECT project_id,from_version_id,to_version_id FROM provenance_edge
            WHERE kind NOT IN ('supersedes','reopens')
          UNION ALL SELECT j.project_id,c.version_ref,j.id FROM evidence_judgment j JOIN claim_revision c
            ON (c.project_id,c.lead_id,c.rev)=(j.project_id,j.claim_id,j.claim_rev)
        ), roots(project_id,id) AS (
          SELECT r.project_id,r.judgment_id FROM publication_withdrawal w
            JOIN publication_review r ON (r.project_id,r.id)=(w.project_id,w.review_id)
          UNION SELECT p.project_id,p.judgment_id FROM publication_release p
            JOIN publication_release replacement ON (replacement.project_id,replacement.replaces)=(p.project_id,p.id)
          UNION SELECT f.project_id,f.id FROM frozen_snapshot f JOIN confirmation_withdrawal w
            ON (w.project_id,w.protocol_id)=(f.project_id,f.protocol_id)
          UNION SELECT project_id,revision_id FROM knowledge_retraction
        ), impacted(project_id,id) AS (
          SELECT * FROM roots UNION
          SELECT s.project_id,s.consumer FROM sources s JOIN impacted i
            ON (s.project_id,s.source)=(i.project_id,i.id)
        ) SELECT project_id,id FROM impacted;
        DO $$ DECLARE previous text; description text; BEGIN
          SELECT pg_get_expr(conbin,conrelid),obj_description(oid,'pg_constraint') INTO STRICT previous,description FROM pg_constraint
          WHERE conrelid='domain_event'::regclass AND conname='domain_event_event_type_check';
          ALTER TABLE domain_event RENAME CONSTRAINT domain_event_event_type_check TO pre_publication_events;
          EXECUTE format('ALTER TABLE domain_event ADD CONSTRAINT domain_event_event_type_check
            CHECK ((%s) OR event_type IN (%L,%L,%L))',previous,'Publication.Reviewed',
            'Evidence.Published','Publication.Withdrawn');
          EXECUTE format('COMMENT ON CONSTRAINT domain_event_event_type_check ON domain_event IS %L',description);
          EXECUTE format('COMMENT ON TABLE publication_review IS %L',previous);
          ALTER TABLE domain_event DROP CONSTRAINT pre_publication_events;
        END $$;
    """)
    for table in TABLES:
        rights = "SELECT" if table == "publication_human" else "SELECT,INSERT"
        op.execute(f"""ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
          CREATE POLICY current_project ON {table}
          USING (project_id=nullif(current_setting('eureka.project_id',true),'')::uuid);
          DO $$ BEGIN EXECUTE 'GRANT {rights} ON {table} TO ' || quote_ident('eureka_kernel_' ||
            (SELECT oid FROM pg_database WHERE datname=current_database())); END $$""")
    op.execute("""DO $$ BEGIN EXECUTE 'GRANT SELECT ON publication_blocked TO ' ||
        quote_ident('eureka_kernel_' || (SELECT oid FROM pg_database WHERE datname=current_database()));
        END $$""")


def downgrade() -> None:
    op.execute(f"LOCK TABLE {','.join(TABLES)} IN ACCESS EXCLUSIVE MODE")
    for table in TABLES:
        op.execute(f"""DO $$ BEGIN IF EXISTS(SELECT FROM {table}) THEN
          RAISE EXCEPTION 'Refusing to remove governance history'; END IF; END $$""")
    op.execute("DROP TRIGGER invalidate_knowledge_snapshot ON knowledge_retraction")
    op.execute("DROP TRIGGER invalidate_protocol_snapshot ON confirmation_withdrawal")
    op.execute("DROP VIEW publication_blocked")
    op.execute("""DO $$ DECLARE previous text; description text; BEGIN
      SELECT obj_description('publication_review'::regclass,'pg_class') INTO STRICT previous;
      SELECT obj_description(oid,'pg_constraint') INTO STRICT description FROM pg_constraint
        WHERE conrelid='domain_event'::regclass AND conname='domain_event_event_type_check';
      ALTER TABLE domain_event DROP CONSTRAINT domain_event_event_type_check;
      EXECUTE format('ALTER TABLE domain_event ADD CONSTRAINT domain_event_event_type_check CHECK (%s)',previous);
      EXECUTE format('COMMENT ON CONSTRAINT domain_event_event_type_check ON domain_event IS %L',description);
      END $$""")
    op.execute(f"DROP TABLE {','.join(reversed(TABLES))}")
    op.execute("DROP FUNCTION invalidate_publication_snapshot()")
