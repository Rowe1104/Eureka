"""Project-local, rebuild-on-read projections. Only authorized rows enter the result sets."""

from typing import Literal
from uuid import UUID

from psycopg import Connection
from psycopg.rows import dict_row

from eureka.dare.arp_access import Fields

ResearchView = Literal["timeline", "evidence", "coverage", "diagnostics", "goals", "decisions"]

# Aggregated research views follow the visibility of listJudgments/queryKnowledge.
# Knowledge with a non-readable source must not reappear through its graph node.
_VISIBLE = """
WITH visible AS MATERIALIZED (
    SELECT e.* FROM entity_version e
    WHERE e.project_id=%(project)s AND e.visibility=ANY(%(levels)s)
      AND ('restricted'=ANY(%(levels)s) OR NOT EXISTS (SELECT FROM publication_blocked b
          WHERE (b.project_id,b.id)=(e.project_id,e.id)))
      AND NOT EXISTS (
        SELECT FROM knowledge_revision k JOIN provenance_edge p
          ON (p.project_id,p.from_version_id)=(k.project_id,k.revision_id)
        JOIN entity_version target ON (target.project_id,target.id)=(p.project_id,p.to_version_id)
        WHERE (k.project_id,k.revision_id)=(e.project_id,e.id) AND p.kind='derived_from'
          AND (p.visibility<>ALL(%(levels)s) OR target.visibility<>ALL(%(levels)s))
      )
)
"""

_KNOWLEDGE_RECORD = """
SELECT e.id::text AS revision_ref, k.claim_id::text AS claim_ref, e.version, e.sha256,
       k.first_observed_at, e.recorded_at, k.summary, k.scope,
       rt.retracted_at, rt.reason AS retraction_reason,
       ARRAY(SELECT DISTINCT source.id::text FROM provenance_edge p
             JOIN visible source ON (source.project_id,source.id)=(p.project_id,p.to_version_id)
             WHERE (p.project_id,p.from_version_id)=(e.project_id,e.id)
               AND p.visibility=ANY(%(levels)s) ORDER BY source.id::text) AS source_refs
FROM visible e
JOIN knowledge_revision k ON (k.project_id,k.revision_id)=(e.project_id,e.id)
JOIN claim_revision c ON (c.project_id,c.lead_id,c.rev)=(k.project_id,k.claim_id,k.claim_rev)
JOIN visible claim ON claim.id=c.version_ref
LEFT JOIN knowledge_retraction rt ON (rt.project_id,rt.revision_id)=(e.project_id,e.id)
WHERE e.id=%(ref)s
"""

_TIMELINE = """
SELECT e.id::text AS version_ref,e.entity_id::text AS entity_ref,e.kind,e.version,e.sha256,
    CASE WHEN EXISTS (SELECT FROM publication_withdrawal w JOIN publication_review r
        ON (r.project_id,r.id)=(w.project_id,w.review_id) WHERE (r.project_id,r.judgment_id)=(e.project_id,e.id))
        THEN CASE WHEN EXISTS (SELECT FROM publication_confirmation c JOIN publication_withdrawal w
          ON (w.project_id,w.id)=(c.project_id,c.id) JOIN publication_review r
          ON (r.project_id,r.id)=(w.project_id,w.review_id) WHERE (r.project_id,r.judgment_id)=(e.project_id,e.id))
          THEN 'WITHDRAWN' ELSE 'withdrawal_pending' END
        WHEN EXISTS (SELECT FROM publication_release p JOIN publication_release n
          ON (n.project_id,n.replaces)=(p.project_id,p.id) WHERE (p.project_id,p.judgment_id)=(e.project_id,e.id))
          THEN 'SUPERSEDED'
        WHEN EXISTS (SELECT FROM publication_blocked b WHERE (b.project_id,b.id)=(e.project_id,e.id))
          THEN 'needs_review'
        WHEN EXISTS (SELECT FROM publication_release p WHERE (p.project_id,p.judgment_id)=(e.project_id,e.id))
          THEN 'PUBLISHED' END AS publication_state,
    e.recorded_at,e.summary,cr.state,cr.disposition AS lead_disposition,cr.discriminator,
    cr.reason AS lead_reason,cr.prediction,cr.reopen_conditions,
    coalesce(j.alternative,cr.alternative) AS alternative,j.assessment,j.disposition,j.reason,j.next_question,
    j.independent_units,j.unit_definition_ref,j.cost_units,j.missing_conditions,
    h.first_seen_at,rt.retracted_at,rt.reason AS retraction_reason,
    analysis.id::text AS analysis_ref,snap.id::text AS snapshot_ref,
    f.protocol_id::text AS protocol_ref,f.archive #>> '{bindings,subject}' AS configuration_ref,
    f.archive #>> '{bindings,scorer}' AS scorer_ref,f.package->>'window_event' AS window_ref,
    f.archive #>> '{bindings,conditions}' AS conditions_ref,
    analysis.metadata->'included' AS effective_denominator,
    analysis.metadata->'planned' AS planned_denominator,
    analysis.metadata->'incomparable_count' AS incomparable_count
FROM visible e
LEFT JOIN claim_revision cr ON (cr.project_id,cr.version_ref)=(e.project_id,e.id)
LEFT JOIN claim_head h ON (h.project_id,h.id)=(cr.project_id,cr.lead_id)
LEFT JOIN evidence_judgment j ON (j.project_id,j.id)=(e.project_id,e.id)
LEFT JOIN knowledge_retraction rt ON (rt.project_id,rt.revision_id)=(e.project_id,e.id)
LEFT JOIN visible analysis ON analysis.id=coalesce(j.analysis_ref,cr.analysis_id,e.id)
    AND analysis.kind='analysis'
LEFT JOIN visible snap ON snap.kind='snapshot' AND snap.id::text=coalesce(
    j.snapshot_ref::text,analysis.metadata->>'snapshot_id',e.id::text)
LEFT JOIN frozen_snapshot f ON (f.project_id,f.id)=(snap.project_id,snap.id)
ORDER BY e.recorded_at,e.id
"""

_GRAPH = """
SELECT 'node' AS item_type,e.id::text AS source_ref,NULL::text AS target_ref,e.kind,
       e.version,e.summary,rt.retracted_at FROM visible e
LEFT JOIN knowledge_retraction rt ON (rt.project_id,rt.revision_id)=(e.project_id,e.id)
UNION ALL
SELECT DISTINCT 'provenance',a.id::text,b.id::text,p.kind,NULL,NULL,NULL::timestamptz FROM provenance_edge p
JOIN visible a ON (a.project_id,a.id)=(p.project_id,p.from_version_id)
JOIN visible b ON (b.project_id,b.id)=(p.project_id,p.to_version_id)
WHERE p.visibility=ANY(%(levels)s)
UNION ALL
SELECT 'claim_relation',a.id::text,b.id::text,r.kind,NULL,r.reason,NULL FROM claim_relation r
JOIN claim_revision ca ON (ca.project_id,ca.lead_id,ca.rev)=(r.project_id,r.from_lead_id,r.from_rev)
JOIN claim_revision cb ON (cb.project_id,cb.lead_id,cb.rev)=(r.project_id,r.to_lead_id,r.to_rev)
JOIN visible a ON (a.project_id,a.id)=(ca.project_id,ca.version_ref)
JOIN visible b ON (b.project_id,b.id)=(cb.project_id,cb.version_ref)
WHERE r.visibility=ANY(%(levels)s)
ORDER BY item_type,source_ref,target_ref,kind
"""

# Drop inaccessible observations before deriving the count or coverage status.
_CELLS = """
, cells AS (
    SELECT p.project_id,p.goal_id,p.subject_config,p.subject_version,p.window_key,p.due_at,
           p.source_id,pack.baseline_type AS task_family,d.event_id AS due_event,
           count(DISTINCT obs.event_id) AS observations
    FROM planned_window p
    JOIN visible src ON (src.project_id,src.id)=(p.project_id,p.source_id)
    JOIN research_goal g ON (g.project_id,g.id)=(p.project_id,p.goal_id)
    JOIN research_pack pack ON (pack.project_id,pack.id)=(g.project_id,g.pack_id)
    LEFT JOIN due_window d ON (d.project_id,d.goal_id,d.subject_config,d.window_key)=
        (p.project_id,p.goal_id,p.subject_config,p.window_key)
    LEFT JOIN research_intent i ON (i.project_id,i.goal_id)=(p.project_id,p.goal_id)
        AND i.package->>'window_event'=d.event_id::text
    LEFT JOIN LATERAL (
        SELECT o.event_id,o.duplicate FROM decision_observation o JOIN visible ev
            ON (ev.project_id,ev.id)=(o.project_id,o.source_id)
        WHERE (o.project_id,o.intent_id)=(i.project_id,i.id)
        ORDER BY o.revision DESC LIMIT 1
    ) obs ON NOT obs.duplicate
    GROUP BY p.project_id,p.goal_id,p.subject_config,p.subject_version,p.window_key,p.due_at,
             p.source_id,pack.baseline_type,d.event_id
)
"""
_COVERAGE = """
SELECT goal_id::text,subject_config,subject_version,window_key,task_family,due_at,
       source_id::text AS source_ref,due_event::text,observations,
       CASE WHEN subject_version IS NULL THEN 'version_unknown'
            WHEN observations>0 THEN 'observed' WHEN due_event IS NOT NULL THEN 'open'
            ELSE 'planned' END AS status
FROM cells ORDER BY goal_id,subject_config,window_key
"""

_GOALS = """
SELECT g.id::text AS goal_id,g.question,e.occurred_at AS recorded_at
FROM research_goal g JOIN domain_event e ON (e.project_id,e.id)=(g.project_id,g.created_event)
WHERE g.project_id=%(project)s AND EXISTS (
    SELECT FROM planned_window w JOIN visible source ON source.id=w.source_id
    WHERE (w.project_id,w.goal_id)=(g.project_id,g.id)
)
ORDER BY e.occurred_at,g.id
"""


_TASKS = """
, tasks AS MATERIALIZED (
    SELECT t.id,t.state FROM task t WHERE t.project_id=%(project)s
    AND NOT EXISTS (SELECT FROM task_input i LEFT JOIN visible v
        ON (v.project_id,v.id)=(i.project_id,i.artifact_id)
        WHERE (i.project_id,i.task_id)=(t.project_id,t.id) AND v.id IS NULL)
    AND NOT EXISTS (SELECT FROM decision_task dt JOIN research_intent i
        ON (i.project_id,i.id)=(dt.project_id,dt.intent_id)
        CROSS JOIN LATERAL jsonb_array_elements(i.package->'source_versions') src
        WHERE (dt.project_id,dt.task_id)=(t.project_id,t.id)
        AND NOT EXISTS (SELECT FROM visible v WHERE v.id::text=src->>'id'))
), facts AS (
    SELECT e.*,coalesce(p.version,0)>=e.aggregate_version AS delivered
    FROM tasks t JOIN domain_event e ON e.project_id=%(project)s
        AND e.aggregate_type='task' AND e.aggregate_id=t.id
    LEFT JOIN event_projection p ON (p.project_id,p.aggregate_type,p.aggregate_id)=
        (e.project_id,e.aggregate_type,e.aggregate_id) AND p.namespace='domain'
    WHERE e.visibility IN ('project','governance')
)
"""


_DIAGNOSTICS = """
SELECT 'task_event' AS kind,f.id::text AS ref,f.aggregate_id::text AS task_ref,
    f.occurred_at AS recorded_at,jsonb_build_object('type',f.event_type,
        'version',f.aggregate_version,'correlation_ref',f.correlation_id,
        'reason',convert_from(f.payload_bytes,'UTF8')::jsonb->>'reason',
        'projected',f.delivered,'current_state',t.state) AS detail
FROM facts f JOIN tasks t ON t.id=f.aggregate_id
UNION ALL
SELECT 'decision',r.id::text,t.id::text,e.occurred_at,jsonb_build_object(
    'intent_ref',i.id,'proposal_ref',i.proposal_id,'strategy_ref',r.strategy_id,
    'outcome',choice.value->>'outcome','reason',choice.value->>'reason_code',
    'permit_ref',p.id,'permit_state',p.state,'permit_expires_at',p.expires_at)
FROM decision_round r CROSS JOIN LATERAL jsonb_each(r.result->'intents') choice
JOIN research_intent i ON i.id::text=choice.key AND i.project_id=r.project_id
JOIN visible proposal ON proposal.id=i.proposal_id
JOIN domain_event e ON (e.project_id,e.id)=(r.project_id,r.event_id)
LEFT JOIN decision_task dt ON (dt.project_id,dt.intent_id)=(i.project_id,i.id)
LEFT JOIN tasks t ON t.id=dt.task_id
LEFT JOIN research_permit p ON (p.project_id,p.id,p.intent_ref)=(r.project_id,r.permit_id,i.id)
WHERE (dt.task_id IS NULL OR t.id IS NOT NULL)
  AND NOT EXISTS (SELECT FROM decision_observation o LEFT JOIN visible v ON v.id=o.source_id
      WHERE (o.project_id,o.intent_id)=(i.project_id,i.id) AND v.id IS NULL)
UNION ALL
SELECT 'run_account',r.id::text,t.id::text,l.issued_at,jsonb_build_object(
    'attempt',r.attempt_no,'run_state',r.state,'lease_closed_at',l.closed_at,
    'lease_close_reason',l.close_reason,'account_ref',a.id,'unit_ref',a.unit_ref,
    'window_ref',a.window_ref,'reserved',s.cap,'held',s.remaining,'unknown_held',s.unknown_held,
    'spent',coalesce((SELECT sum(b.spent_delta) FROM budget_ledger b WHERE
        (b.project_id,b.run_id,b.account_id)=(s.project_id,s.run_id,s.account_id)),0),
    'oldest_unknown_at',(SELECT min(ev.occurred_at) FROM budget_ledger b JOIN domain_event ev
        ON (ev.project_id,ev.id)=(b.project_id,b.event_id)
        WHERE (b.project_id,b.run_id,b.account_id)=(s.project_id,s.run_id,s.account_id)
          AND b.kind='unknown' AND NOT EXISTS (SELECT FROM budget_ledger x
            WHERE (x.project_id,x.run_id,x.account_id,x.effect_id)=(b.project_id,b.run_id,b.account_id,b.effect_id)
              AND x.kind='settle')))
FROM tasks t JOIN run r ON r.project_id=%(project)s AND r.task_id=t.id
JOIN lease l ON (l.project_id,l.id)=(r.project_id,r.lease_id)
JOIN reservation s ON (s.project_id,s.run_id)=(r.project_id,r.id)
JOIN budget_account a ON (a.project_id,a.id)=(s.project_id,s.account_id)
WHERE (%(scopes)s::uuid[] IS NULL OR a.scope_ref=ANY(%(scopes)s::uuid[]))
ORDER BY recorded_at,kind,ref,detail
"""

_DECISIONS = """
SELECT i.id::text AS intent_ref,i.goal_id::text,i.proposal_id::text AS proposal_ref,
    i.package->>'question' AS question,i.package->>'reason' AS proposal_reason,
    i.package->>'task_type' AS task_type,i.status AS compilation_status,
    p.source_versions AS source_versions,basis.id::text AS basis_ref,
    t.id::text AS task_ref,t.state AS task_state,
    r.id::text AS decision_ref,r.strategy_id::text AS strategy_ref,
    coalesce(r.recorded_at,i.recorded_at) AS recorded_at,r.outcome,r.reason,
    r.estimated_cost,r.cost_unit,r.ranker,r.lane,r.score,r.score_parts
FROM research_intent i
JOIN research_proposal p ON (p.project_id,p.id)=(i.project_id,i.proposal_id)
JOIN visible proposal ON proposal.id=p.id
JOIN domain_event received ON (received.project_id,received.id)=(p.project_id,p.received)
LEFT JOIN domain_event trigger ON (trigger.project_id,trigger.id)=(received.project_id,received.causation_id)
LEFT JOIN visible basis ON basis.id=trigger.aggregate_id AND trigger.event_type='Artifact.Validated'
LEFT JOIN decision_task dt ON (dt.project_id,dt.intent_id)=(i.project_id,i.id)
LEFT JOIN tasks t ON t.id=dt.task_id
LEFT JOIN LATERAL (
    SELECT round.id,round.strategy_id,e.occurred_at AS recorded_at,
        round.result->'intents'->i.id::text->>'outcome' AS outcome,
        round.result->'intents'->i.id::text->>'reason_code' AS reason,
        (candidate->>'cost')::bigint AS estimated_cost,round.snapshot->>'primary_unit' AS cost_unit,
        coalesce(round.snapshot->>'ranker','score@1') AS ranker,candidate->>'lane' AS lane,
        round.result->'intents'->i.id::text->'score' AS score,
        round.result->'intents'->i.id::text->'score_parts' AS score_parts
    FROM decision_round round
    JOIN domain_event e ON (e.project_id,e.id)=(round.project_id,round.event_id)
    CROSS JOIN LATERAL jsonb_array_elements(round.snapshot->'candidates') candidate
    WHERE round.project_id=i.project_id AND candidate->>'intent'=i.id::text
    ORDER BY EXISTS (SELECT FROM research_permit permit
        WHERE (permit.project_id,permit.decision_ref,permit.intent_ref)=(round.project_id,round.id,i.id)
          AND permit.state='CONSUMED') DESC,round.version DESC LIMIT 1
) r ON true
WHERE i.project_id=%(project)s AND (dt.task_id IS NULL OR t.id IS NOT NULL)
  AND (trigger.event_type IS DISTINCT FROM 'Artifact.Validated' OR basis.id IS NOT NULL)
  AND NOT EXISTS (SELECT FROM jsonb_array_elements(p.source_versions) s
      WHERE NOT EXISTS (SELECT FROM visible v WHERE v.id::text=s->>'id'))
  AND NOT EXISTS (SELECT FROM decision_observation o LEFT JOIN visible v ON v.id=o.source_id
      WHERE (o.project_id,o.intent_id)=(i.project_id,i.id) AND v.id IS NULL)
ORDER BY i.recorded_at DESC,i.id
"""


# Resolve the decision's own inputs. Joining each intent's latest observation or
# permit here would alter both historical visibility and the meaning of the comparison.
_ROUND_CANDIDATES = """
, readable_proposals AS MATERIALIZED (
    SELECT p.project_id,p.id
    FROM research_proposal p
    JOIN visible proposal ON proposal.id=p.id
    JOIN domain_event received ON (received.project_id,received.id)=(p.project_id,p.received)
    LEFT JOIN domain_event trigger ON (trigger.project_id,trigger.id)=(received.project_id,received.causation_id)
    WHERE (trigger.event_type IS DISTINCT FROM 'Artifact.Validated'
        OR EXISTS (SELECT FROM visible v WHERE v.id=trigger.aggregate_id))
      AND NOT EXISTS (SELECT FROM jsonb_array_elements(p.source_versions) source
        WHERE NOT EXISTS (SELECT FROM visible v WHERE v.id::text=source->>'id'))
), readable_candidates AS (
    SELECT r.id,r.strategy_id,strategy.revision,e.occurred_at,
        coalesce(r.snapshot->>'ranker','score@1') AS ranker,
        r.snapshot->>'primary_unit' AS cost_unit,i.id AS intent_id,i.goal_id,
        i.proposal_id,c AS candidate,r.result->'intents'->i.id::text AS choice
    FROM decision_round r
    JOIN domain_event e ON (e.project_id,e.id)=(r.project_id,r.event_id)
    JOIN decision_policy strategy ON (strategy.project_id,strategy.id)=(r.project_id,r.strategy_id)
    CROSS JOIN LATERAL jsonb_array_elements(nullif(r.snapshot->'candidates','null')) c
    JOIN research_intent i ON i.project_id=r.project_id AND i.id::text=c->>'intent'
    JOIN readable_proposals p ON (p.project_id,p.id)=(i.project_id,i.proposal_id)
    WHERE r.project_id=%(project)s AND (%(ref)s::uuid IS NULL OR r.id=%(ref)s)
      AND NOT EXISTS (
        SELECT FROM jsonb_array_elements_text(nullif(c#>'{facts,proposals}','null')) linked
        WHERE NOT EXISTS (SELECT FROM readable_proposals p2 WHERE p2.id::text=linked)
      )
      AND NOT EXISTS (
        SELECT FROM jsonb_array_elements(nullif(c#>'{facts,package,source_versions}','null')) source
        WHERE NOT EXISTS (SELECT FROM visible v WHERE v.id::text=source->>'id')
      )
      AND NOT EXISTS (
        SELECT FROM (VALUES (c#>>'{facts,observation,source_id}'),(c#>>'{facts,cell,source}')) AS basis(ref)
        WHERE basis.ref IS NOT NULL AND NOT EXISTS (SELECT FROM visible v WHERE v.id::text=basis.ref)
      )
      AND (c#>>'{facts,cell,covered_by}' IS NULL OR EXISTS (
        SELECT FROM decision_observation o JOIN visible v ON (v.project_id,v.id)=(o.project_id,o.source_id)
        WHERE o.project_id=r.project_id AND o.event_id::text=c#>>'{facts,cell,covered_by}'
      ))
)
"""

_ROUND_LIST = """
SELECT DISTINCT id::text AS decision_ref,occurred_at AS recorded_at,
    strategy_id::text AS strategy_ref,revision AS strategy_version,ranker,cost_unit
FROM readable_candidates
ORDER BY recorded_at DESC,decision_ref
"""

_ROUND_DETAIL = """
SELECT id::text AS decision_ref,occurred_at AS recorded_at,
    strategy_id::text AS strategy_ref,revision AS strategy_version,ranker,cost_unit,
    jsonb_agg(jsonb_build_object(
        'intent_ref',intent_id,'goal_id',goal_id,'proposal_ref',proposal_id,
        'question',candidate#>>'{facts,package,question}',
        'proposal_reason',candidate#>>'{facts,package,reason}',
        'task_type',candidate#>>'{facts,package,task_type}',
        'compilation_status',candidate#>>'{facts,status}',
        'lane',candidate->>'lane','outcome',choice->>'outcome',
        'reason',choice->>'reason_code','score',choice->'score',
        'score_parts',choice->'score_parts','estimated_cost',candidate->'cost'
    ) ORDER BY intent_id) AS candidates
FROM readable_candidates
GROUP BY id,occurred_at,strategy_id,revision,ranker,cost_unit
"""


def decision_round_rows(db: Connection, project: UUID, ref: str) -> list[Fields]:
    with db.cursor(row_factory=dict_row) as cur:
        return cur.execute(
            _VISIBLE + _ROUND_CANDIDATES + (_ROUND_DETAIL if ref else _ROUND_LIST),
            {"project": project, "levels": ["public", "restricted"], "ref": ref or None},
        ).fetchall()


def research_rows(
    db: Connection, project: UUID, view: ResearchView, levels: list[str], scopes: list[UUID] | None
) -> list[Fields]:
    query = {
        "timeline": _TIMELINE,
        "evidence": _GRAPH,
        "coverage": _CELLS + _COVERAGE,
        "diagnostics": _TASKS + _DIAGNOSTICS,
        "goals": _GOALS,
        "decisions": _TASKS + _DECISIONS,
    }[view]
    with db.cursor(row_factory=dict_row) as cur:
        return cur.execute(
            _VISIBLE + query, {"project": project, "levels": levels, "scopes": scopes}
        ).fetchall()


def knowledge_record(db: Connection, project: UUID, ref: str) -> Fields | None:
    with db.cursor(row_factory=dict_row) as cur:
        return cur.execute(
            _VISIBLE + _KNOWLEDGE_RECORD,
            {"project": project, "levels": ["public", "restricted"], "ref": ref},
        ).fetchone()


def research_events(db: Connection, project: UUID) -> list[Fields]:
    # Expose a milestone only through its visible exact version. Event envelopes also
    # carry internal payload, actor and causal references that this view does not need.
    with db.cursor(row_factory=dict_row) as cur:
        return cur.execute(
            _VISIBLE
            + """
            , knowledge AS (
                SELECT k.project_id,k.event_id,k.revision_id
                FROM knowledge_revision k JOIN claim_revision c
                    ON (k.project_id,k.claim_id,k.claim_rev)=(c.project_id,c.lead_id,c.rev)
                JOIN visible claim ON (claim.project_id,claim.id)=(c.project_id,c.version_ref)
            ), milestones AS (
                SELECT project_id,event_id,version_ref FROM claim_revision
                WHERE project_id=%(project)s
                UNION ALL
                SELECT project_id,event_id,id FROM evidence_judgment WHERE project_id=%(project)s
                UNION ALL
                SELECT project_id,event_id,revision_id FROM knowledge
                UNION ALL
                SELECT r.project_id,r.event_id,k.revision_id FROM knowledge k
                JOIN knowledge_retraction r USING (project_id,revision_id)
                UNION ALL
                SELECT project_id,event_id,source_id FROM decision_observation WHERE project_id=%(project)s
                UNION ALL
                SELECT project_id,id,aggregate_id FROM domain_event
                WHERE project_id=%(project)s AND event_type IN
                    ('Artifact.Validated','Snapshot.Frozen','Analysis.Recorded')
            )
            SELECT e.id::text AS event_ref,e.event_type,e.occurred_at,v.id::text AS version_ref
            FROM milestones m
            JOIN visible v ON (v.project_id,v.id)=(m.project_id,m.version_ref)
            JOIN domain_event e ON (e.project_id,e.id)=(m.project_id,m.event_id)
            WHERE e.visibility IN ('governance','project') AND e.event_type IN
                ('Hypothesis.Proposed','Lead.Revised','Judgment.Appended','Knowledge.Updated',
                 'Observation.Registered','Artifact.Validated','Snapshot.Frozen','Analysis.Recorded')
            ORDER BY e.occurred_at,e.id
            """,
            {"project": project, "levels": ["public", "restricted"]},
        ).fetchall()


def operations(db: Connection, project: UUID) -> Fields:
    # Statistics are authoritative at the query snapshot. The separately reported delivery
    # position tracks only visible task streams, including holes behind a newer stream.
    with db.cursor(row_factory=dict_row) as cur:
        return cur.execute(
            _VISIBLE
            + _CELLS
            + _TASKS
            + """
            , ready AS (
                SELECT t.id,max(f.occurred_at) AS ready_at FROM tasks t
                LEFT JOIN facts f ON f.aggregate_id=t.id AND f.event_type='Task.Ready'
                WHERE t.state='READY' GROUP BY t.id
            )
            SELECT (SELECT count(*) FROM ready) AS ready_count,
                (SELECT count(*) FROM tasks WHERE state IN ('SUBMITTED','VALIDATING')) AS pending_validation_count,
                (SELECT floor(extract(epoch FROM (transaction_timestamp()-min(ready_at))))::bigint
                    FROM ready) AS oldest_ready_seconds,
                ARRAY(SELECT due_event::text FROM cells WHERE due_event IS NOT NULL
                    AND observations=0 ORDER BY due_at,due_event LIMIT 100) AS open_gap_refs,
                ARRAY(SELECT DISTINCT left(coalesce(convert_from(payload_bytes,'UTF8')::jsonb->>'reason',
                    event_type),128) AS reason FROM facts WHERE event_type IN
                    ('Task.Failed','Task.Cancelled','Task.Rejected') ORDER BY reason LIMIT 100) AS stop_reasons,
                (SELECT count(*) FILTER (WHERE delivered) FROM facts) AS delivered,
                (SELECT count(*) FROM facts) AS authoritative
            """,
            {"project": project, "levels": ["public", "restricted"]},
        ).fetchall()[0]
