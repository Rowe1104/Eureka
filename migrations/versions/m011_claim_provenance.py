"""DEV-016 scientific claims, knowledge revisions, provenance graph, conflicts and judgments."""

from alembic import op

revision = "m011_claim_provenance"
down_revision = "m010_confirmation_arp"
branch_labels = None
depends_on = None

PREVIOUS_EVENTS = """'Policy.Updated','GlobalGate.Changed','Project.Paused','Project.Resumed',
    'Authorization.Revoked','Workflow.Revised','Task.Created','Task.Ready','Task.Cancelled',
    'Task.Claimed','ResearchPermit.Closed','Budget.Changed','Budget.Exhausted',
    'Artifact.Submitted','Task.Submitted','Lease.Released','Lease.Expired','Task.RetryScheduled',
    'Task.Failed','Run.Closed','Goal.Created','ObservationWindow.Due','Proposal.Received',
    'Proposal.Decided','Hypothesis.Proposed','ResearchDecision.Committed','ResearchPermit.Issued',
    'Observation.Registered','Task.Started','Session.Opened','Session.Stepped',
    'Session.Interrupted','Session.Resumed','Session.Closed','Action.IntentRegistered',
    'Action.Committed','Action.NotExecuted','Action.Uncertain','Action.Reconciled',
    'Snapshot.Frozen','Analysis.Recorded'"""

DEV016_EVENTS = """'Task.ValidationStarted','Task.Completed','Task.Rejected','Artifact.Validated',
    'Conflict.Detected','Lead.Revised','Judgment.Appended','Knowledge.Updated'"""

TABLES = (
    "entity_version",
    "provenance_edge",
    "task_validation",
    "claim_head",
    "claim_revision",
    "claim_relation",
    "claim_operation",
    "claim_conflict",
    "evidence_judgment",
    "knowledge_head",
    "knowledge_revision",
    "knowledge_retraction",
    "claim_receipt",
)

TRIGGERS = (
    ("sync_material_schema", "material_schema"),
    ("sync_artifact_version", "artifact_version"),
    ("sync_source_edge", "source_edge"),
    ("sync_frozen_snapshot", "frozen_snapshot"),
    ("sync_confirmation_analysis", "confirmation_analysis"),
    ("sync_research_proposal", "research_proposal"),
    ("sync_receipt_record", "receipt"),
    ("sync_proposed_lead", "proposed_lead"),
    ("sync_lead_competition", "lead_competition"),
)


def _events(values: str) -> None:
    op.execute(f"""ALTER TABLE domain_event DROP CONSTRAINT domain_event_event_type_check,
        ADD CONSTRAINT domain_event_event_type_check CHECK(event_type IN ({values}))""")


def upgrade() -> None:
    _events(PREVIOUS_EVENTS + "," + DEV016_EVENTS)
    op.execute("""
        CREATE EXTENSION IF NOT EXISTS pgcrypto;

        CREATE TABLE entity_version (
            project_id uuid NOT NULL REFERENCES project,
            id uuid NOT NULL,
            kind text NOT NULL CHECK(kind IN (
                'artifact','observation','analysis','snapshot','validation','review','run',
                'condition','schema','policy','receipt','event','context','proposal',
                'publication','other'
            )),
            entity_id uuid NOT NULL,
            version text NOT NULL CHECK(char_length(version) BETWEEN 1 AND 128),
            sha256 text NOT NULL CHECK(sha256 ~ '^[a-f0-9]{64}$'),
            visibility text NOT NULL CHECK(visibility IN ('public','restricted','hidden')),
            owner_actor_id uuid REFERENCES actor,
            producer_run_id uuid,
            summary text CHECK(summary IS NULL OR char_length(summary) BETWEEN 1 AND 4096),
            metadata jsonb NOT NULL DEFAULT '{}'::jsonb CHECK(jsonb_typeof(metadata)='object'),
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(project_id, id),
            UNIQUE(project_id, kind, entity_id, version),
            FOREIGN KEY(project_id, producer_run_id) REFERENCES run
        );
        CREATE INDEX entity_version_kind_recorded ON entity_version(project_id, kind, recorded_at);

        CREATE TABLE provenance_edge (
            project_id uuid NOT NULL REFERENCES project,
            from_version_id uuid NOT NULL,
            kind text NOT NULL CHECK(kind IN (
                'derived_from','recomputes','replicates','challenges','supports',
                'supersedes','reopens','summarizes','validates','evidence_for'
            )),
            to_version_id uuid NOT NULL,
            event_id uuid NOT NULL,
            actor_id uuid NOT NULL REFERENCES actor,
            visibility text NOT NULL CHECK(visibility IN ('public','restricted','hidden')),
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            CHECK(from_version_id <> to_version_id),
            PRIMARY KEY(project_id, from_version_id, kind, to_version_id, event_id),
            FOREIGN KEY(project_id, from_version_id) REFERENCES entity_version,
            FOREIGN KEY(project_id, to_version_id) REFERENCES entity_version,
            FOREIGN KEY(project_id, event_id) REFERENCES domain_event(project_id, id)
        );
        CREATE INDEX provenance_edge_outgoing ON provenance_edge(project_id, from_version_id, kind);
        CREATE INDEX provenance_edge_incoming ON provenance_edge(project_id, to_version_id, kind);

        CREATE TABLE task_validation (
            project_id uuid NOT NULL REFERENCES project,
            task_id uuid NOT NULL,
            run_id uuid NOT NULL,
            id uuid NOT NULL,
            passed boolean NOT NULL,
            reason text NOT NULL CHECK(char_length(reason) BETWEEN 1 AND 4096),
            validator_id uuid NOT NULL REFERENCES actor,
            event_id uuid NOT NULL,
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(project_id, task_id, run_id),
            UNIQUE(project_id, id),
            FOREIGN KEY(project_id, task_id) REFERENCES task,
            FOREIGN KEY(project_id, run_id) REFERENCES run,
            FOREIGN KEY(project_id, id) REFERENCES entity_version,
            FOREIGN KEY(project_id, event_id) REFERENCES domain_event(project_id, id)
        );

        CREATE TABLE claim_head (
            project_id uuid NOT NULL REFERENCES project,
            id uuid NOT NULL,
            goal_id uuid NOT NULL,
            family_ref uuid NOT NULL,
            origin_proposal_id uuid,
            first_seen_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            current_rev bigint NOT NULL DEFAULT 1 CHECK(current_rev >= 1),
            current_state text NOT NULL CHECK(current_state IN (
                'candidate','investigating','continued','deferred','archived'
            )),
            current_judgment_version bigint NOT NULL DEFAULT 0 CHECK(current_judgment_version >= 0),
            latest_judgment_id uuid,
            visibility text NOT NULL DEFAULT 'public' CHECK(visibility IN ('public','restricted','hidden')),
            row_version bigint NOT NULL DEFAULT 1 CHECK(row_version >= 1),
            PRIMARY KEY(project_id, id),
            FOREIGN KEY(project_id, goal_id) REFERENCES research_goal,
            FOREIGN KEY(project_id, origin_proposal_id) REFERENCES research_proposal
        );
        CREATE INDEX claim_head_family ON claim_head(project_id, family_ref, id);

        CREATE TABLE claim_revision (
            project_id uuid NOT NULL REFERENCES project,
            lead_id uuid NOT NULL,
            rev bigint NOT NULL CHECK(rev >= 1),
            version_ref uuid NOT NULL,
            state text NOT NULL CHECK(state IN (
                'candidate','investigating','continued','deferred','archived'
            )),
            disposition text NOT NULL CHECK(disposition IN (
                'initial','investigate','continue','defer','archive','reopen'
            )),
            statement text NOT NULL CHECK(char_length(statement) BETWEEN 1 AND 4096),
            prediction text NOT NULL CHECK(char_length(prediction) BETWEEN 1 AND 4096),
            scope text NOT NULL CHECK(char_length(scope) BETWEEN 1 AND 4096),
            alternative text NOT NULL CHECK(char_length(alternative) BETWEEN 1 AND 4096),
            discriminator text NOT NULL CHECK(char_length(discriminator) <= 4096),
            reason text NOT NULL CHECK(char_length(reason) BETWEEN 1 AND 4096),
            reopen_conditions jsonb NOT NULL DEFAULT '[]'::jsonb CHECK(jsonb_typeof(reopen_conditions)='array'),
            counter_evidence_refs jsonb NOT NULL DEFAULT '[]'::jsonb CHECK(jsonb_typeof(counter_evidence_refs)='array'),
            source_refs jsonb NOT NULL DEFAULT '[]'::jsonb CHECK(jsonb_typeof(source_refs)='array'),
            analysis_id uuid,
            reopens_rev bigint,
            recorded_by uuid NOT NULL REFERENCES actor,
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            event_id uuid NOT NULL,
            visibility text NOT NULL DEFAULT 'public' CHECK(visibility IN ('public','restricted','hidden')),
            CHECK((disposition = 'reopen') = (reopens_rev IS NOT NULL)),
            CHECK(reopens_rev IS NULL OR reopens_rev < rev),
            PRIMARY KEY(project_id, lead_id, rev),
            UNIQUE(project_id, version_ref),
            FOREIGN KEY(project_id, lead_id) REFERENCES claim_head,
            FOREIGN KEY(project_id, version_ref) REFERENCES entity_version,
            FOREIGN KEY(project_id, analysis_id) REFERENCES entity_version,
            FOREIGN KEY(project_id, lead_id, reopens_rev) REFERENCES claim_revision,
            FOREIGN KEY(project_id, event_id) REFERENCES domain_event(project_id, id)
        );

        CREATE TABLE claim_relation (
            project_id uuid NOT NULL REFERENCES project,
            id uuid NOT NULL,
            family_ref uuid NOT NULL,
            kind text NOT NULL CHECK(kind IN (
                'competes','compatible','equivalent','challenges','derives_from','synthesizes'
            )),
            from_lead_id uuid NOT NULL,
            from_rev bigint NOT NULL CHECK(from_rev >= 1),
            to_lead_id uuid NOT NULL,
            to_rev bigint NOT NULL CHECK(to_rev >= 1),
            reason text NOT NULL CHECK(char_length(reason) BETWEEN 1 AND 4096),
            source_refs jsonb NOT NULL DEFAULT '[]'::jsonb CHECK(jsonb_typeof(source_refs)='array'),
            proposal_id uuid,
            analysis_id uuid,
            recorded_by uuid NOT NULL REFERENCES actor,
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            event_id uuid NOT NULL,
            visibility text NOT NULL DEFAULT 'public' CHECK(visibility IN ('public','restricted','hidden')),
            CHECK(from_lead_id <> to_lead_id),
            PRIMARY KEY(project_id, id),
            UNIQUE(project_id, kind, from_lead_id, from_rev, to_lead_id, to_rev),
            FOREIGN KEY(project_id, from_lead_id, from_rev) REFERENCES claim_revision,
            FOREIGN KEY(project_id, to_lead_id, to_rev) REFERENCES claim_revision,
            FOREIGN KEY(project_id, proposal_id) REFERENCES research_proposal,
            FOREIGN KEY(project_id, analysis_id) REFERENCES entity_version,
            FOREIGN KEY(project_id, event_id) REFERENCES domain_event(project_id, id)
        );
        CREATE INDEX claim_relation_from ON claim_relation(project_id, from_lead_id, from_rev);
        CREATE INDEX claim_relation_to ON claim_relation(project_id, to_lead_id, to_rev);

        CREATE TABLE claim_operation (
            project_id uuid NOT NULL REFERENCES project,
            dedup_key text NOT NULL,
            operation text NOT NULL,
            result_id uuid NOT NULL,
            payload jsonb NOT NULL DEFAULT '{}'::jsonb,
            event_id uuid NOT NULL,
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(project_id, dedup_key),
            FOREIGN KEY(project_id, event_id) REFERENCES domain_event(project_id, id)
        );

        CREATE TABLE claim_conflict (
            project_id uuid NOT NULL REFERENCES project,
            id uuid NOT NULL,
            lead_id uuid NOT NULL,
            lead_rev bigint NOT NULL CHECK(lead_rev >= 1),
            version_ref uuid NOT NULL,
            analysis_id uuid,
            source_refs jsonb NOT NULL CHECK(jsonb_typeof(source_refs)='array'),
            alternative text NOT NULL CHECK(char_length(alternative) BETWEEN 1 AND 4096),
            discriminator text NOT NULL CHECK(char_length(discriminator) BETWEEN 1 AND 4096),
            reason text NOT NULL CHECK(char_length(reason) BETWEEN 1 AND 4096),
            recorded_by uuid NOT NULL REFERENCES actor,
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            event_id uuid NOT NULL,
            visibility text NOT NULL DEFAULT 'public' CHECK(visibility IN ('public','restricted','hidden')),
            PRIMARY KEY(project_id, id),
            UNIQUE(project_id, version_ref),
            FOREIGN KEY(project_id, lead_id, lead_rev) REFERENCES claim_revision,
            FOREIGN KEY(project_id, version_ref) REFERENCES entity_version,
            FOREIGN KEY(project_id, analysis_id) REFERENCES entity_version,
            FOREIGN KEY(project_id, event_id) REFERENCES domain_event(project_id, id)
        );
        CREATE INDEX claim_conflict_lead ON claim_conflict(project_id, lead_id, lead_rev);

        CREATE TABLE evidence_judgment (
            project_id uuid NOT NULL REFERENCES project,
            id uuid NOT NULL,
            claim_id uuid NOT NULL,
            claim_rev bigint NOT NULL CHECK(claim_rev >= 1),
            version bigint NOT NULL CHECK(version >= 1),
            previous_judgment_id uuid,
            analysis_ref uuid NOT NULL,
            snapshot_ref uuid NOT NULL,
            criteria_ref text NOT NULL CHECK(char_length(criteria_ref) BETWEEN 1 AND 128),
            source_refs jsonb NOT NULL CHECK(jsonb_typeof(source_refs)='array'),
            assessment text NOT NULL CHECK(assessment IN ('supports','challenges','inconclusive')),
            disposition text NOT NULL CHECK(disposition IN ('continue','archive','defer','reopen')),
            analysis_mode text NOT NULL CHECK(analysis_mode IN ('preregistered','post_hoc')),
            reason text NOT NULL CHECK(char_length(reason) BETWEEN 1 AND 4096),
            alternative text NOT NULL CHECK(char_length(alternative) BETWEEN 1 AND 4096),
            next_question text NOT NULL CHECK(char_length(next_question) BETWEEN 1 AND 4096),
            scope text NOT NULL CHECK(char_length(scope) BETWEEN 1 AND 4096),
            independent_units integer NOT NULL CHECK(independent_units >= 0),
            unit_definition_ref text NOT NULL CHECK(char_length(unit_definition_ref) BETWEEN 1 AND 128),
            cost_units integer NOT NULL CHECK(cost_units >= 0),
            missing_conditions jsonb NOT NULL DEFAULT '[]'::jsonb CHECK(jsonb_typeof(missing_conditions)='array'),
            recorded_by uuid NOT NULL REFERENCES actor,
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            event_id uuid NOT NULL,
            visibility text NOT NULL DEFAULT 'public' CHECK(visibility IN ('public','restricted','hidden')),
            CHECK((version = 1) = (previous_judgment_id IS NULL)),
            PRIMARY KEY(project_id, id),
            UNIQUE(project_id, claim_id, version),
            FOREIGN KEY(project_id, id) REFERENCES entity_version,
            FOREIGN KEY(project_id, claim_id) REFERENCES claim_head,
            FOREIGN KEY(project_id, claim_id, claim_rev) REFERENCES claim_revision,
            FOREIGN KEY(project_id, previous_judgment_id) REFERENCES evidence_judgment,
            FOREIGN KEY(project_id, analysis_ref) REFERENCES entity_version,
            FOREIGN KEY(project_id, snapshot_ref) REFERENCES entity_version,
            FOREIGN KEY(project_id, event_id) REFERENCES domain_event(project_id, id)
        );
        CREATE INDEX evidence_judgment_claim ON evidence_judgment(project_id, claim_id, version);
        ALTER TABLE claim_head ADD CONSTRAINT claim_head_latest_judgment_fkey
            FOREIGN KEY(project_id, latest_judgment_id) REFERENCES evidence_judgment(project_id, id);

        CREATE TABLE knowledge_head (
            project_id uuid NOT NULL REFERENCES project,
            id uuid NOT NULL,
            claim_id uuid NOT NULL,
            first_observed_at timestamptz NOT NULL,
            current_rev bigint NOT NULL DEFAULT 1 CHECK(current_rev >= 1),
            PRIMARY KEY(project_id, id),
            FOREIGN KEY(project_id, claim_id) REFERENCES claim_head
        );

        CREATE TABLE knowledge_revision (
            project_id uuid NOT NULL REFERENCES project,
            knowledge_id uuid NOT NULL,
            rev bigint NOT NULL CHECK(rev >= 1),
            revision_id uuid NOT NULL,
            claim_id uuid NOT NULL,
            claim_rev bigint NOT NULL CHECK(claim_rev >= 1),
            judgment_id uuid,
            summary text NOT NULL CHECK(char_length(summary) BETWEEN 1 AND 4096),
            scope text NOT NULL CHECK(char_length(scope) BETWEEN 1 AND 4096),
            first_observed_at timestamptz NOT NULL,
            source_refs jsonb NOT NULL DEFAULT '[]'::jsonb CHECK(jsonb_typeof(source_refs)='array'),
            recorded_by uuid NOT NULL REFERENCES actor,
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            event_id uuid NOT NULL,
            visibility text NOT NULL DEFAULT 'public' CHECK(visibility IN ('public','restricted','hidden')),
            PRIMARY KEY(project_id, knowledge_id, rev),
            UNIQUE(project_id, revision_id),
            FOREIGN KEY(project_id, knowledge_id) REFERENCES knowledge_head,
            FOREIGN KEY(project_id, revision_id) REFERENCES entity_version,
            FOREIGN KEY(project_id, claim_id, claim_rev) REFERENCES claim_revision,
            FOREIGN KEY(project_id, judgment_id) REFERENCES evidence_judgment,
            FOREIGN KEY(project_id, event_id) REFERENCES domain_event(project_id, id)
        );
        CREATE INDEX knowledge_revision_claim ON knowledge_revision(project_id, claim_id, recorded_at);

        CREATE TABLE knowledge_retraction (
            project_id uuid NOT NULL REFERENCES project,
            revision_id uuid NOT NULL,
            reason text NOT NULL CHECK(char_length(reason) BETWEEN 1 AND 4096),
            retracted_by uuid NOT NULL REFERENCES actor,
            retracted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            event_id uuid NOT NULL,
            PRIMARY KEY(project_id, revision_id),
            FOREIGN KEY(project_id, revision_id) REFERENCES knowledge_revision(project_id, revision_id),
            FOREIGN KEY(project_id, event_id) REFERENCES domain_event(project_id, id)
        );

        CREATE TABLE claim_receipt (
            project_id uuid NOT NULL REFERENCES project,
            actor_id uuid NOT NULL REFERENCES actor,
            command_id uuid NOT NULL,
            request_sha256 text NOT NULL CHECK(request_sha256 ~ '^[a-f0-9]{64}$'),
            result_id uuid NOT NULL,
            event_id uuid NOT NULL,
            PRIMARY KEY(project_id, actor_id, command_id),
            FOREIGN KEY(project_id, event_id) REFERENCES domain_event(project_id, id)
        );
    """)

    # Backfill existing deployed histories without mutating any prior table rows.
    op.execute("""
        INSERT INTO entity_version(
            project_id, id, kind, entity_id, version, sha256, visibility,
            summary, metadata, recorded_at
        )
        SELECT ms.project_id, ms.id, 'schema', ms.id, '1',
               encode(
                   public.digest(
                       convert_to(
                           jsonb_build_object('kind', ms.kind, 'fields', ms.fields)::text, 'UTF8'
                       ),
                       'sha256'
                   ),
                   'hex'
               ),
               'public',
               CASE
                   WHEN char_length(
                       jsonb_build_object('kind', ms.kind, 'fields', ms.fields)::text
                   ) <= 4096
                   THEN jsonb_build_object('kind', ms.kind, 'fields', ms.fields)::text
                   ELSE NULL
               END,
               jsonb_build_object('schema_kind', ms.kind, 'fields', ms.fields),
               clock_timestamp()
        FROM material_schema ms
        ON CONFLICT DO NOTHING;

        INSERT INTO entity_version(
            project_id, id, kind, entity_id, version, sha256, visibility, producer_run_id, summary
        )
        SELECT a.project_id, a.id, 'artifact', a.id, a.object_version, a.sha256,
               a.visibility, a.producer_run,
               'artifact media_type=' || a.media_type || ' bytes=' || a.byte_length::text
        FROM artifact_version a
        ON CONFLICT DO NOTHING;

        INSERT INTO provenance_edge(
            project_id, from_version_id, kind, to_version_id, event_id, actor_id, visibility
        )
        SELECT se.project_id, se.output_id, 'derived_from', se.input_id, se.event_id,
               e.actor_ref,
               CASE
                   WHEN a_out.visibility='hidden' OR a_in.visibility='hidden' THEN 'hidden'
                   WHEN a_out.visibility='restricted' OR a_in.visibility='restricted' THEN 'restricted'
                   ELSE 'public'
               END
        FROM source_edge se
        JOIN domain_event e ON (e.project_id, e.id)=(se.project_id, se.event_id)
        JOIN artifact_version a_out ON (a_out.project_id, a_out.id)=(se.project_id, se.output_id)
        JOIN artifact_version a_in ON (a_in.project_id, a_in.id)=(se.project_id, se.input_id)
        ON CONFLICT DO NOTHING;

        INSERT INTO entity_version(
            project_id, id, kind, entity_id, version, sha256, visibility, owner_actor_id,
            summary, metadata, recorded_at
        )
        SELECT s.project_id, s.id, 'snapshot', s.id, '1', s.digest, 'public', s.signer,
               'frozen_snapshot protocol=' || s.protocol_id::text,
               jsonb_build_object(
                   'protocol_id', s.protocol_id,
                   'basis_id', s.basis_id,
                   'replicates', s.replicates
               ),
               s.frozen_at
        FROM frozen_snapshot s
        ON CONFLICT DO NOTHING;

        INSERT INTO entity_version(
            project_id, id, kind, entity_id, version, sha256, visibility, owner_actor_id,
            summary, metadata, recorded_at
        )
        SELECT a.project_id, a.id, 'analysis', a.id, '1',
               encode(public.digest(convert_to(a.report::text, 'UTF8'), 'sha256'), 'hex'),
               'restricted', a.analyst,
               left('analysis mode=' || a.mode || ' verdict=' || coalesce(a.report->>'verdict','unknown')
                    || ' new_units=' || coalesce(a.report->>'new_units','0'), 4096),
               jsonb_build_object(
                   'mode', a.mode,
                   'batch_id', a.batch_id,
                   'snapshot_id', a.snapshot_id,
                   'prior_id', a.prior_id,
                   'verdict', a.report->>'verdict',
                   'new_units', COALESCE((a.report->>'new_units')::integer, 0),
                   'included', COALESCE((a.report->>'effective_units')::integer, 0),
                   'planned', COALESCE((a.report->>'planned')::integer, 0),
                   'unit_ids', COALESCE((
                       SELECT jsonb_agg(DISTINCT elem->>'unit')
                       FROM jsonb_array_elements(a.inputs) elem
                       WHERE elem->>'reason' IS NULL AND elem->>'unit' IS NOT NULL
                   ), '[]'::jsonb),
                   'incomparable_count', COALESCE((
                       SELECT count(*)::integer
                       FROM jsonb_array_elements(a.inputs) elem
                       WHERE elem->>'reason' IN (
                           'frozen_condition_unmet','independence_unverified','unverified_source'
                       )
                   ), 0)
               ),
               a.recorded_at
        FROM confirmation_analysis a
        ON CONFLICT DO NOTHING;

        INSERT INTO provenance_edge(
            project_id, from_version_id, kind, to_version_id, event_id, actor_id, visibility, recorded_at
        )
        SELECT a.project_id, a.id, 'derived_from', a.snapshot_id,
               COALESCE(
                   (SELECT e.id FROM domain_event e
                    WHERE e.project_id=a.project_id AND e.aggregate_type='analysis'
                      AND e.aggregate_id=a.id AND e.aggregate_version=1 LIMIT 1),
                   s.event_id
               ),
               a.analyst, 'restricted', a.recorded_at
        FROM confirmation_analysis a
        JOIN frozen_snapshot s ON (s.project_id, s.id)=(a.project_id, a.snapshot_id)
        ON CONFLICT DO NOTHING;

        INSERT INTO provenance_edge(
            project_id, from_version_id, kind, to_version_id, event_id, actor_id, visibility, recorded_at
        )
        SELECT a.project_id, a.id,
               CASE WHEN a.mode='recompute' THEN 'recomputes' ELSE 'supersedes' END,
               a.prior_id,
               COALESCE(
                   (SELECT e.id FROM domain_event e
                    WHERE e.project_id=a.project_id AND e.aggregate_type='analysis'
                      AND e.aggregate_id=a.id AND e.aggregate_version=1 LIMIT 1),
                   s.event_id
               ),
               a.analyst, 'restricted', a.recorded_at
        FROM confirmation_analysis a
        JOIN frozen_snapshot s ON (s.project_id, s.id)=(a.project_id, a.snapshot_id)
        WHERE a.prior_id IS NOT NULL
        ON CONFLICT DO NOTHING;

        INSERT INTO entity_version(
            project_id, id, kind, entity_id, version, sha256, visibility, owner_actor_id,
            producer_run_id, summary, recorded_at
        )
        SELECT p.project_id, p.id, 'proposal', p.id, p.revision::text, p.signature,
               CASE
                   WHEN EXISTS(
                       SELECT 1 FROM jsonb_array_elements(p.source_versions) elem
                       WHERE elem->>'visibility' = 'hidden'
                   ) THEN 'hidden'
                   WHEN EXISTS(
                       SELECT 1 FROM jsonb_array_elements(p.source_versions) elem
                       WHERE elem->>'visibility' <> 'public'
                   ) THEN 'restricted'
                   ELSE 'public'
               END,
               p.actor_id, p.run_id,
               left(COALESCE(NULLIF(p.body->>'question', ''), 'proposal'), 4096),
               COALESCE(e.occurred_at, clock_timestamp())
        FROM research_proposal p
        LEFT JOIN domain_event e ON (e.project_id, e.id)=(p.project_id, p.received)
        ON CONFLICT DO NOTHING;

        INSERT INTO entity_version(
            project_id, id, kind, entity_id, version, sha256, visibility, owner_actor_id,
            producer_run_id, summary, recorded_at
        )
        SELECT r.project_id, r.event_id, 'receipt', r.event_id, '1', r.request_sha256,
               'restricted', r.actor_id, r.run_id,
               'receipt event=' || e.event_type || ' run=' || r.run_id::text,
               e.occurred_at
        FROM receipt r
        JOIN domain_event e ON (e.project_id, e.id)=(r.project_id, r.event_id)
        ON CONFLICT DO NOTHING;

        WITH backfilled_leads AS (
            SELECT pl.project_id, pl.id AS lead_id, pl.family_ref, pl.revision,
                   pl.statement, pl.prediction, p.goal_id, p.actor_id, p.body, p.source_versions,
                   gen_random_uuid() AS version_ref,
                   COALESCE(he.id, p.decided) AS event_id,
                   COALESCE(he.occurred_at, pe.occurred_at, clock_timestamp()) AS seen_at,
                   CASE
                       WHEN EXISTS(
                           SELECT 1 FROM jsonb_array_elements(p.source_versions) elem
                           WHERE elem->>'visibility' = 'hidden'
                       ) THEN 'hidden'
                       WHEN EXISTS(
                           SELECT 1 FROM jsonb_array_elements(p.source_versions) elem
                           WHERE elem->>'visibility' <> 'public'
                       ) THEN 'restricted'
                       ELSE 'public'
                   END AS vis
            FROM proposed_lead pl
            JOIN research_proposal p ON (p.project_id, p.id)=(pl.project_id, pl.family_ref)
            LEFT JOIN domain_event he ON he.project_id=pl.project_id
                AND he.aggregate_type='lead' AND he.aggregate_id=pl.id AND he.aggregate_version=1
            LEFT JOIN domain_event pe ON (pe.project_id, pe.id)=(p.project_id, p.received)
        ),
        ins_head AS (
            INSERT INTO claim_head(
                project_id, id, goal_id, family_ref, origin_proposal_id,
                first_seen_at, current_rev, current_state, visibility
            )
            SELECT project_id, lead_id, goal_id, family_ref, family_ref,
                   seen_at, 1, 'candidate', vis
            FROM backfilled_leads
            ON CONFLICT DO NOTHING
        ),
        ins_ev AS (
            INSERT INTO entity_version(
                project_id, id, kind, entity_id, version, sha256, visibility, owner_actor_id,
                summary, recorded_at
            )
            SELECT project_id, version_ref, 'other', lead_id, '1',
                   encode(public.digest(convert_to(statement || '|' || prediction, 'UTF8'), 'sha256'), 'hex'),
                   vis, actor_id, left(statement, 4096), seen_at
            FROM backfilled_leads
            ON CONFLICT DO NOTHING
        )
        INSERT INTO claim_revision(
            project_id, lead_id, rev, version_ref, state, disposition, statement, prediction,
            scope, alternative, discriminator, reason, source_refs, recorded_by, recorded_at,
            event_id, visibility
        )
        SELECT project_id, lead_id, 1, version_ref, 'candidate', 'initial', statement, prediction,
               'proposal_scope',
               left(COALESCE(NULLIF(body->>'question', ''), statement), 4096),
               left(COALESCE(body->>'discriminator', ''), 4096),
               left(COALESCE(NULLIF(body->>'reason', ''), 'hypothesis_proposed'), 4096),
               COALESCE((
                   SELECT jsonb_agg(elem->>'id') FROM jsonb_array_elements(source_versions) elem
               ), '[]'::jsonb),
               actor_id, seen_at, event_id, vis
        FROM backfilled_leads
        ON CONFLICT DO NOTHING;

        INSERT INTO provenance_edge(
            project_id, from_version_id, kind, to_version_id, event_id, actor_id, visibility, recorded_at
        )
        SELECT cr.project_id, cr.version_ref, 'derived_from', ch.origin_proposal_id,
               cr.event_id, cr.recorded_by, cr.visibility, cr.recorded_at
        FROM claim_revision cr
        JOIN claim_head ch ON (ch.project_id, ch.id)=(cr.project_id, cr.lead_id)
        WHERE cr.rev=1 AND ch.origin_proposal_id IS NOT NULL
        ON CONFLICT DO NOTHING;

        INSERT INTO provenance_edge(
            project_id, from_version_id, kind, to_version_id, event_id, actor_id, visibility, recorded_at
        )
        SELECT cr.project_id, cr.version_ref, 'derived_from', ev.id,
               cr.event_id, cr.recorded_by,
               CASE
                   WHEN cr.visibility='hidden' OR ev.visibility='hidden' THEN 'hidden'
                   WHEN cr.visibility='restricted' OR ev.visibility='restricted' THEN 'restricted'
                   ELSE 'public'
               END,
               cr.recorded_at
        FROM claim_revision cr
        CROSS JOIN LATERAL jsonb_array_elements_text(cr.source_refs) AS src(ref_text)
        JOIN entity_version ev ON (ev.project_id, ev.id)=(cr.project_id, src.ref_text::uuid)
        WHERE cr.rev=1
        ON CONFLICT DO NOTHING;

        INSERT INTO claim_relation(
            project_id, id, family_ref, kind, from_lead_id, from_rev, to_lead_id, to_rev,
            reason, source_refs, proposal_id, recorded_by, recorded_at, event_id, visibility
        )
        SELECT lc.project_id, gen_random_uuid(), lc.family_ref, 'competes',
               lc.left_id, lc.left_revision, lc.right_id, lc.right_revision,
               'competing_proposal_explanations', '[]'::jsonb, lc.family_ref,
               p.actor_id, COALESCE(pe.occurred_at, clock_timestamp()), p.decided,
               CASE
                   WHEN ch1.visibility='hidden' OR ch2.visibility='hidden' THEN 'hidden'
                   WHEN ch1.visibility='restricted' OR ch2.visibility='restricted' THEN 'restricted'
                   ELSE 'public'
               END
        FROM lead_competition lc
        JOIN research_proposal p ON (p.project_id, p.id)=(lc.project_id, lc.family_ref)
        LEFT JOIN domain_event pe ON (pe.project_id, pe.id)=(p.project_id, p.decided)
        JOIN claim_head ch1 ON (ch1.project_id, ch1.id)=(lc.project_id, lc.left_id)
        JOIN claim_head ch2 ON (ch2.project_id, ch2.id)=(lc.project_id, lc.right_id)
        ON CONFLICT DO NOTHING;
    """)

    # Live sync triggers so DEV-009/012/015/021 writes stay version-registered in the same transaction.
    op.execute("""
        CREATE FUNCTION register_material_schema_entity_version() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            payload jsonb;
            payload_text text;
        BEGIN
            payload := jsonb_build_object('kind', NEW.kind, 'fields', NEW.fields);
            payload_text := payload::text;
            IF char_length(payload_text) > 4096 THEN
                RAISE EXCEPTION 'material_schema definition exceeds 4096-character RecordView limit';
            END IF;
            INSERT INTO entity_version(
                project_id, id, kind, entity_id, version, sha256, visibility,
                summary, metadata, recorded_at
            ) VALUES (
                NEW.project_id, NEW.id, 'schema', NEW.id, '1',
                encode(public.digest(convert_to(payload_text, 'UTF8'), 'sha256'), 'hex'),
                'public',
                payload_text,
                jsonb_build_object('schema_kind', NEW.kind, 'fields', NEW.fields),
                clock_timestamp()
            ) ON CONFLICT DO NOTHING;
            RETURN NEW;
        END $$;

        CREATE FUNCTION register_artifact_entity_version() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO entity_version(
                project_id, id, kind, entity_id, version, sha256, visibility, producer_run_id, summary
            ) VALUES (
                NEW.project_id, NEW.id, 'artifact', NEW.id, NEW.object_version, NEW.sha256,
                NEW.visibility, NEW.producer_run,
                'artifact media_type=' || NEW.media_type || ' bytes=' || NEW.byte_length::text
            ) ON CONFLICT DO NOTHING;
            RETURN NEW;
        END $$;

        CREATE FUNCTION register_source_edge_provenance() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            ev_actor uuid;
            edge_vis text;
        BEGIN
            SELECT actor_ref INTO ev_actor FROM domain_event
            WHERE project_id=NEW.project_id AND id=NEW.event_id;
            SELECT CASE
                WHEN a_out.visibility='hidden' OR a_in.visibility='hidden' THEN 'hidden'
                WHEN a_out.visibility='restricted' OR a_in.visibility='restricted' THEN 'restricted'
                ELSE 'public' END
            INTO edge_vis
            FROM artifact_version a_out
            JOIN artifact_version a_in ON a_in.project_id=a_out.project_id AND a_in.id=NEW.input_id
            WHERE a_out.project_id=NEW.project_id AND a_out.id=NEW.output_id;
            IF ev_actor IS NOT NULL THEN
                INSERT INTO provenance_edge(
                    project_id, from_version_id, kind, to_version_id, event_id, actor_id, visibility
                ) VALUES (
                    NEW.project_id, NEW.output_id, 'derived_from', NEW.input_id,
                    NEW.event_id, ev_actor, COALESCE(edge_vis, 'restricted')
                ) ON CONFLICT DO NOTHING;
            END IF;
            RETURN NEW;
        END $$;

        CREATE FUNCTION register_snapshot_entity_version() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO entity_version(
                project_id, id, kind, entity_id, version, sha256, visibility, owner_actor_id,
                summary, metadata, recorded_at
            ) VALUES (
                NEW.project_id, NEW.id, 'snapshot', NEW.id, '1', NEW.digest, 'public', NEW.signer,
                'frozen_snapshot protocol=' || NEW.protocol_id::text,
                jsonb_build_object(
                    'protocol_id', NEW.protocol_id,
                    'basis_id', NEW.basis_id,
                    'replicates', NEW.replicates
                ),
                NEW.frozen_at
            ) ON CONFLICT DO NOTHING;
            RETURN NEW;
        END $$;

        CREATE FUNCTION register_analysis_entity_version() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            ev_id uuid;
            unit_ids jsonb;
            incomp integer;
        BEGIN
            SELECT COALESCE(jsonb_agg(DISTINCT elem->>'unit'), '[]'::jsonb)
            INTO unit_ids
            FROM jsonb_array_elements(NEW.inputs) elem
            WHERE elem->>'reason' IS NULL AND elem->>'unit' IS NOT NULL;

            SELECT COALESCE(count(*)::integer, 0)
            INTO incomp
            FROM jsonb_array_elements(NEW.inputs) elem
            WHERE elem->>'reason' IN (
                'frozen_condition_unmet','independence_unverified','unverified_source'
            );

            INSERT INTO entity_version(
                project_id, id, kind, entity_id, version, sha256, visibility, owner_actor_id,
                summary, metadata, recorded_at
            ) VALUES (
                NEW.project_id, NEW.id, 'analysis', NEW.id, '1',
                encode(public.digest(convert_to(NEW.report::text, 'UTF8'), 'sha256'), 'hex'),
                'restricted', NEW.analyst,
                left('analysis mode=' || NEW.mode || ' verdict=' || coalesce(NEW.report->>'verdict','unknown')
                     || ' new_units=' || coalesce(NEW.report->>'new_units','0'), 4096),
                jsonb_build_object(
                    'mode', NEW.mode,
                    'batch_id', NEW.batch_id,
                    'snapshot_id', NEW.snapshot_id,
                    'prior_id', NEW.prior_id,
                    'verdict', NEW.report->>'verdict',
                    'new_units', COALESCE((NEW.report->>'new_units')::integer, 0),
                    'included', COALESCE((NEW.report->>'effective_units')::integer, 0),
                    'planned', COALESCE((NEW.report->>'planned')::integer, 0),
                    'unit_ids', unit_ids,
                    'incomparable_count', incomp
                ),
                NEW.recorded_at
            ) ON CONFLICT DO NOTHING;

            SELECT COALESCE(
                (SELECT e.id FROM domain_event e
                 WHERE e.project_id=NEW.project_id AND e.aggregate_type='analysis'
                   AND e.aggregate_id=NEW.id AND e.aggregate_version=1 LIMIT 1),
                (SELECT s.event_id FROM frozen_snapshot s
                 WHERE s.project_id=NEW.project_id AND s.id=NEW.snapshot_id)
            ) INTO ev_id;

            IF ev_id IS NOT NULL THEN
                INSERT INTO provenance_edge(
                    project_id, from_version_id, kind, to_version_id, event_id, actor_id, visibility, recorded_at
                ) VALUES (
                    NEW.project_id, NEW.id, 'derived_from', NEW.snapshot_id,
                    ev_id, NEW.analyst, 'restricted', NEW.recorded_at
                ) ON CONFLICT DO NOTHING;

                IF NEW.prior_id IS NOT NULL THEN
                    INSERT INTO provenance_edge(
                        project_id, from_version_id, kind, to_version_id, event_id, actor_id, visibility, recorded_at
                    ) VALUES (
                        NEW.project_id, NEW.id,
                        CASE WHEN NEW.mode='recompute' THEN 'recomputes' ELSE 'supersedes' END,
                        NEW.prior_id, ev_id, NEW.analyst, 'restricted', NEW.recorded_at
                    ) ON CONFLICT DO NOTHING;
                END IF;
            END IF;
            RETURN NEW;
        END $$;

        CREATE FUNCTION register_proposal_entity_version() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            vis text;
            ts timestamptz;
        BEGIN
            vis := CASE
                WHEN EXISTS(
                    SELECT 1 FROM jsonb_array_elements(NEW.source_versions) elem
                    WHERE elem->>'visibility' = 'hidden'
                ) THEN 'hidden'
                WHEN EXISTS(
                    SELECT 1 FROM jsonb_array_elements(NEW.source_versions) elem
                    WHERE elem->>'visibility' <> 'public'
                ) THEN 'restricted'
                ELSE 'public'
            END;
            SELECT COALESCE(occurred_at, clock_timestamp()) INTO ts
            FROM domain_event WHERE project_id=NEW.project_id AND id=NEW.received;

            INSERT INTO entity_version(
                project_id, id, kind, entity_id, version, sha256, visibility, owner_actor_id,
                producer_run_id, summary, recorded_at
            ) VALUES (
                NEW.project_id, NEW.id, 'proposal', NEW.id, NEW.revision::text, NEW.signature,
                vis, NEW.actor_id, NEW.run_id,
                left(COALESCE(NULLIF(NEW.body->>'question', ''), 'proposal'), 4096),
                COALESCE(ts, clock_timestamp())
            ) ON CONFLICT DO NOTHING;
            RETURN NEW;
        END $$;

        CREATE FUNCTION register_receipt_entity_version() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            ev_type text;
            ev_at timestamptz;
        BEGIN
            SELECT event_type, occurred_at INTO ev_type, ev_at
            FROM domain_event WHERE project_id=NEW.project_id AND id=NEW.event_id;
            INSERT INTO entity_version(
                project_id, id, kind, entity_id, version, sha256, visibility, owner_actor_id,
                producer_run_id, summary, recorded_at
            ) VALUES (
                NEW.project_id, NEW.event_id, 'receipt', NEW.event_id, '1', NEW.request_sha256,
                'restricted', NEW.actor_id, NEW.run_id,
                'receipt event=' || COALESCE(ev_type, 'unknown') || ' run=' || NEW.run_id::text,
                COALESCE(ev_at, clock_timestamp())
            ) ON CONFLICT DO NOTHING;
            RETURN NEW;
        END $$;

        CREATE FUNCTION register_proposed_lead_claim() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            p_goal uuid;
            p_actor uuid;
            p_body jsonb;
            p_sources jsonb;
            p_decided uuid;
            p_received uuid;
            ev_id uuid;
            seen_at timestamptz;
            vis text;
            v_ref uuid := gen_random_uuid();
            src_ids jsonb;
            src_uuid uuid;
        BEGIN
            SELECT goal_id, actor_id, body, source_versions, decided, received
            INTO p_goal, p_actor, p_body, p_sources, p_decided, p_received
            FROM research_proposal WHERE project_id=NEW.project_id AND id=NEW.family_ref;

            vis := CASE
                WHEN EXISTS(
                    SELECT 1 FROM jsonb_array_elements(p_sources) elem
                    WHERE elem->>'visibility' = 'hidden'
                ) THEN 'hidden'
                WHEN EXISTS(
                    SELECT 1 FROM jsonb_array_elements(p_sources) elem
                    WHERE elem->>'visibility' <> 'public'
                ) THEN 'restricted'
                ELSE 'public'
            END;

            SELECT id, occurred_at INTO ev_id, seen_at FROM domain_event
            WHERE project_id=NEW.project_id AND aggregate_type='lead'
              AND aggregate_id=NEW.id AND aggregate_version=1 LIMIT 1;
            IF ev_id IS NULL THEN
                ev_id := p_decided;
                SELECT occurred_at INTO seen_at FROM domain_event
                WHERE project_id=NEW.project_id AND id=p_received;
            END IF;
            seen_at := COALESCE(seen_at, clock_timestamp());

            SELECT COALESCE(jsonb_agg(elem->>'id'), '[]'::jsonb)
            INTO src_ids FROM jsonb_array_elements(p_sources) elem;

            INSERT INTO claim_head(
                project_id, id, goal_id, family_ref, origin_proposal_id,
                first_seen_at, current_rev, current_state, visibility
            ) VALUES (
                NEW.project_id, NEW.id, p_goal, NEW.family_ref, NEW.family_ref,
                seen_at, 1, 'candidate', vis
            ) ON CONFLICT DO NOTHING;

            INSERT INTO entity_version(
                project_id, id, kind, entity_id, version, sha256, visibility, owner_actor_id,
                summary, recorded_at
            ) VALUES (
                NEW.project_id, v_ref, 'other', NEW.id, '1',
                encode(public.digest(convert_to(NEW.statement || '|' || NEW.prediction, 'UTF8'), 'sha256'), 'hex'),
                vis, p_actor, left(NEW.statement, 4096), seen_at
            ) ON CONFLICT DO NOTHING;

            INSERT INTO claim_revision(
                project_id, lead_id, rev, version_ref, state, disposition, statement, prediction,
                scope, alternative, discriminator, reason, source_refs, recorded_by, recorded_at,
                event_id, visibility
            ) VALUES (
                NEW.project_id, NEW.id, 1, v_ref, 'candidate', 'initial', NEW.statement, NEW.prediction,
                'proposal_scope',
                left(COALESCE(NULLIF(p_body->>'question', ''), NEW.statement), 4096),
                left(COALESCE(p_body->>'discriminator', ''), 4096),
                left(COALESCE(NULLIF(p_body->>'reason', ''), 'hypothesis_proposed'), 4096),
                src_ids, p_actor, seen_at, ev_id, vis
            ) ON CONFLICT DO NOTHING;

            INSERT INTO provenance_edge(
                project_id, from_version_id, kind, to_version_id, event_id, actor_id, visibility, recorded_at
            ) VALUES (
                NEW.project_id, v_ref, 'derived_from', NEW.family_ref, ev_id, p_actor, vis, seen_at
            ) ON CONFLICT DO NOTHING;

            FOR src_uuid IN
                SELECT (elem->>'id')::uuid FROM jsonb_array_elements(p_sources) elem
            LOOP
                IF EXISTS(SELECT 1 FROM entity_version WHERE project_id=NEW.project_id AND id=src_uuid) THEN
                    INSERT INTO provenance_edge(
                        project_id, from_version_id, kind, to_version_id, event_id, actor_id, visibility, recorded_at
                    ) VALUES (
                        NEW.project_id, v_ref, 'derived_from', src_uuid, ev_id, p_actor, vis, seen_at
                    ) ON CONFLICT DO NOTHING;
                END IF;
            END LOOP;

            RETURN NEW;
        END $$;

        CREATE FUNCTION register_lead_competition_relation() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            p_actor uuid;
            p_decided uuid;
            vis text;
        BEGIN
            SELECT actor_id, decided INTO p_actor, p_decided
            FROM research_proposal WHERE project_id=NEW.project_id AND id=NEW.family_ref;
            SELECT CASE
                WHEN c1.visibility='hidden' OR c2.visibility='hidden' THEN 'hidden'
                WHEN c1.visibility='restricted' OR c2.visibility='restricted' THEN 'restricted'
                ELSE 'public' END
            INTO vis
            FROM claim_head c1
            JOIN claim_head c2 ON c2.project_id=c1.project_id AND c2.id=NEW.right_id
            WHERE c1.project_id=NEW.project_id AND c1.id=NEW.left_id;

            INSERT INTO claim_relation(
                project_id, id, family_ref, kind, from_lead_id, from_rev, to_lead_id, to_rev,
                reason, source_refs, proposal_id, recorded_by, event_id, visibility
            ) VALUES (
                NEW.project_id, gen_random_uuid(), NEW.family_ref, 'competes',
                NEW.left_id, NEW.left_revision, NEW.right_id, NEW.right_revision,
                'competing_proposal_explanations', '[]'::jsonb, NEW.family_ref,
                p_actor, p_decided, COALESCE(vis, 'public')
            ) ON CONFLICT DO NOTHING;
            RETURN NEW;
        END $$;

        CREATE TRIGGER sync_material_schema AFTER INSERT ON material_schema
            FOR EACH ROW EXECUTE FUNCTION register_material_schema_entity_version();
        CREATE TRIGGER sync_artifact_version AFTER INSERT ON artifact_version
            FOR EACH ROW EXECUTE FUNCTION register_artifact_entity_version();
        CREATE TRIGGER sync_source_edge AFTER INSERT ON source_edge
            FOR EACH ROW EXECUTE FUNCTION register_source_edge_provenance();
        CREATE TRIGGER sync_frozen_snapshot AFTER INSERT ON frozen_snapshot
            FOR EACH ROW EXECUTE FUNCTION register_snapshot_entity_version();
        CREATE TRIGGER sync_confirmation_analysis AFTER INSERT ON confirmation_analysis
            FOR EACH ROW EXECUTE FUNCTION register_analysis_entity_version();
        CREATE TRIGGER sync_research_proposal AFTER INSERT ON research_proposal
            FOR EACH ROW EXECUTE FUNCTION register_proposal_entity_version();
        CREATE TRIGGER sync_receipt_record AFTER INSERT ON receipt
            FOR EACH ROW EXECUTE FUNCTION register_receipt_entity_version();
        CREATE TRIGGER sync_proposed_lead AFTER INSERT ON proposed_lead
            FOR EACH ROW EXECUTE FUNCTION register_proposed_lead_claim();
        CREATE TRIGGER sync_lead_competition AFTER INSERT ON lead_competition
            FOR EACH ROW EXECUTE FUNCTION register_lead_competition_relation();
    """)

    for table in TABLES:
        op.execute(f"""
            ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
            CREATE POLICY current_project ON {table}
                USING(project_id=nullif(current_setting('eureka.project_id',true),'')::uuid);
        """)

    op.execute(f"""
        DO $$ DECLARE r text := quote_ident('eureka_kernel_' ||
            (SELECT oid FROM pg_database WHERE datname=current_database()));
        BEGIN
            EXECUTE 'GRANT SELECT,INSERT ON {",".join(TABLES)} TO ' || r;
            EXECUTE 'GRANT UPDATE(current_rev,current_state,current_judgment_version,latest_judgment_id,row_version) ON claim_head TO ' || r;
            EXECUTE 'GRANT UPDATE(current_rev) ON knowledge_head TO ' || r;
        END $$;
    """)


def downgrade() -> None:
    tables = ", ".join(TABLES)
    op.execute(f"""
        LOCK TABLE {tables} IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS(SELECT FROM task_validation)
               OR EXISTS(SELECT FROM claim_operation)
               OR EXISTS(SELECT FROM claim_conflict)
               OR EXISTS(SELECT FROM evidence_judgment)
               OR EXISTS(SELECT FROM knowledge_head)
               OR EXISTS(SELECT FROM knowledge_revision)
               OR EXISTS(SELECT FROM knowledge_retraction)
               OR EXISTS(SELECT FROM claim_receipt)
               OR EXISTS(SELECT FROM claim_revision WHERE rev > 1)
               OR EXISTS(SELECT FROM claim_head WHERE origin_proposal_id IS NULL)
               OR EXISTS(
                   SELECT FROM claim_relation r
                   WHERE r.kind <> 'competes' OR r.proposal_id IS NULL
                     OR NOT EXISTS(
                         SELECT 1 FROM lead_competition lc
                         WHERE (lc.project_id,lc.family_ref,lc.left_id,lc.left_revision,lc.right_id,lc.right_revision)
                             = (r.project_id,r.family_ref,r.from_lead_id,r.from_rev,r.to_lead_id,r.to_rev)
                     )
               )
               OR EXISTS(
                   SELECT FROM entity_version ev
                   WHERE NOT (
                       (ev.kind='schema' AND EXISTS(SELECT 1 FROM material_schema ms WHERE (ms.project_id,ms.id)=(ev.project_id,ev.id)))
                       OR (ev.kind='artifact' AND EXISTS(SELECT 1 FROM artifact_version a WHERE (a.project_id,a.id)=(ev.project_id,ev.id)))
                       OR (ev.kind='snapshot' AND EXISTS(SELECT 1 FROM frozen_snapshot s WHERE (s.project_id,s.id)=(ev.project_id,ev.id)))
                       OR (ev.kind='analysis' AND EXISTS(SELECT 1 FROM confirmation_analysis a WHERE (a.project_id,a.id)=(ev.project_id,ev.id)))
                       OR (ev.kind='proposal' AND EXISTS(SELECT 1 FROM research_proposal p WHERE (p.project_id,p.id)=(ev.project_id,ev.id)))
                       OR (ev.kind='receipt' AND EXISTS(SELECT 1 FROM receipt r WHERE (r.project_id,r.event_id)=(ev.project_id,ev.id)))
                       OR (ev.kind='other' AND ev.version='1' AND EXISTS(SELECT 1 FROM proposed_lead pl WHERE (pl.project_id,pl.id)=(ev.project_id,ev.entity_id)))
                   )
               )
               OR EXISTS(
                   SELECT FROM provenance_edge pe
                   WHERE pe.kind NOT IN ('derived_from','recomputes','supersedes')
               )
            THEN
                RAISE EXCEPTION 'M011 contains claim/provenance history; retain it and forward-fix';
            END IF;
        END $$;
    """)
    for trigger, table in TRIGGERS:
        op.execute(f"DROP TRIGGER {trigger} ON {table}")
    op.execute("""
        DROP FUNCTION register_lead_competition_relation();
        DROP FUNCTION register_proposed_lead_claim();
        DROP FUNCTION register_receipt_entity_version();
        DROP FUNCTION register_proposal_entity_version();
        DROP FUNCTION register_analysis_entity_version();
        DROP FUNCTION register_snapshot_entity_version();
        DROP FUNCTION register_source_edge_provenance();
        DROP FUNCTION register_artifact_entity_version();
        DROP FUNCTION register_material_schema_entity_version();
        ALTER TABLE claim_head DROP CONSTRAINT claim_head_latest_judgment_fkey;
    """)
    op.execute(f"DROP TABLE {', '.join(reversed(TABLES))}")
    _events(PREVIOUS_EVENTS)
