"""Propagate exact discovery knowledge retractions through existing research/publication links."""

from alembic import op

revision = "m020_discovery_sources"
down_revision = "m019_research_foundation"
branch_labels = None
depends_on = None


def _view(knowledge: str) -> None:
    # CREATE OR REPLACE retains the existing kernel role's SELECT grant.
    op.execute(f"""
        CREATE OR REPLACE VIEW publication_blocked WITH (security_invoker=true) AS
        WITH RECURSIVE dependencies(project_id,consumer,source) AS (
            SELECT v.project_id,v.version_ref,(l->>'version_ref')::uuid FROM research_version v
              CROSS JOIN LATERAL jsonb_array_elements(v.links) l
            UNION ALL SELECT v.project_id,v.version_ref,(v.payload->>f)::uuid FROM research_version v
              CROSS JOIN unnest(ARRAY['knowledge_version_ref','claim_version_ref','analysis_ref','snapshot_ref']) f
              WHERE v.payload->>f IS NOT NULL
            {knowledge}
            UNION ALL SELECT v.project_id,v.version_ref,(s->>'id')::uuid FROM research_version v
              CROSS JOIN LATERAL jsonb_array_elements(v.source_refs) s
            UNION ALL SELECT v.project_id,v.version_ref,p.judgment_id FROM research_version v
              JOIN publication_release p ON (p.project_id,p.id)=(v.project_id,(v.payload->>'publication_ref')::uuid)
            UNION ALL SELECT project_id,judgment_ref,manifest_ref FROM research_support
            UNION ALL SELECT project_id,from_version_id,to_version_id FROM provenance_edge
              WHERE kind NOT IN ('supersedes','reopens')
            UNION ALL SELECT j.project_id,c.version_ref,j.id FROM evidence_judgment j JOIN claim_revision c
              ON (c.project_id,c.lead_id,c.rev)=(j.project_id,j.claim_id,j.claim_rev)
        ), impacted(project_id,id) AS (
            (SELECT project_id,version_ref FROM research_append WHERE operation='withdraw'
             UNION SELECT * FROM publication_legacy_blocked)
            UNION SELECT d.project_id,d.consumer FROM impacted i JOIN dependencies d
              ON (d.project_id,d.source)=(i.project_id,i.id)
        ) SELECT * FROM impacted;
    """)


def upgrade() -> None:
    _view("""UNION ALL SELECT v.project_id,v.version_ref,k.ref::uuid FROM research_version v
             CROSS JOIN LATERAL jsonb_array_elements_text(v.payload#>'{discovery,knowledge_versions}') k(ref)
             WHERE v.kind='context_manifest'""")


def downgrade() -> None:
    op.execute("""
        LOCK TABLE research_version IN SHARE MODE;
        DO $$ BEGIN
            IF EXISTS(SELECT FROM research_version WHERE kind='context_manifest'
                      AND jsonb_array_length(payload#>'{discovery,knowledge_versions}')>0) THEN
                RAISE EXCEPTION 'discovery knowledge dependencies exist; restore compatible application';
            END IF;
        END $$;
    """)
    _view("")
