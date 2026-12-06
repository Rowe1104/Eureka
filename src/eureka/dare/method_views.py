"""Allowlisted Studio projections over existing protocol, method and strategy records."""

from psycopg import Connection
from psycopg.rows import dict_row

from eureka.dare.arp_access import Fields
from eureka.dare.domain.authority import CommandContext, Rejected
from eureka.dare.postgres_research import _sources

_CATALOG = """
WITH catalog AS (
    SELECT 'research_protocol' AS kind, p.id AS version_ref, p.policy_id,
        p.protocol AS protocol_ref, p.protocol AS label,
        CASE WHEN p.policy_id=%(policy)s THEN 'configured' ELSE 'historical' END AS state,
        jsonb_build_object('output_schema_ref',p.output_schema,'task_type',p.baseline_type) AS details,
        NULL::uuid[] AS sources
    FROM research_pack p WHERE p.project_id=%(project)s
    UNION ALL
    SELECT 'confirmation_protocol', p.id, p.policy_id, p.archive->>'protocol',
        p.archive->>'protocol',
        CASE WHEN w.protocol_id IS NOT NULL THEN 'withdrawn'
             WHEN p.policy_id=%(policy)s THEN 'configured' ELSE 'historical' END,
        jsonb_build_object('sha256',p.sha256,'withdrawal_reason',w.reason), NULL
    FROM confirmation_protocol p LEFT JOIN confirmation_withdrawal w
      ON (w.project_id,w.protocol_id)=(p.project_id,p.id)
    WHERE p.project_id=%(project)s
    UNION ALL
    SELECT 'configured_method', m.id, m.policy_id, m.protocol, m.phase || ' · ' || m.output_schema,
        CASE WHEN m.policy_id=%(policy)s THEN 'configured' ELSE 'historical' END,
        jsonb_build_object('phase',m.phase,'sha256',m.spec_sha256), NULL
    FROM approved_method m WHERE m.project_id=%(project)s
    UNION ALL
    SELECT 'method_candidate', c.id, c.policy_id, c.spec->>'protocol_ref',
        c.proposal->>'missing_capability', h.state,
        jsonb_build_object('method_ref',c.method_id,'version',c.version,'author_ref',c.author,
            'intent_ref',c.intent_id,'sha256',c.spec->>'spec_sha256',
            'plan_sha256',c.spec->>'primitive_plan_ref','release',c.bundle #>> '{manifest,plugin_version}',
            'limitations',c.spec->>'limitations'),
        ARRAY(SELECT value::uuid FROM jsonb_array_elements_text(c.proposal->'source_refs'))
    FROM method_candidate c JOIN LATERAL (
        SELECT h.state FROM method_history h
        WHERE (h.project_id,h.version_id)=(c.project_id,c.id) ORDER BY h.ordinal DESC LIMIT 1
    ) h ON true WHERE c.project_id=%(project)s
    UNION ALL
    SELECT 'strategy', coalesce(d.id,p.candidate_id), coalesce(d.policy_id,b.policy_id),
        p.plan->>'protocol', coalesce(d.ranker,p.plan->>'candidate'),
        CASE WHEN a.id IS NOT NULL AND a.policy_id=%(policy)s THEN 'active'
             WHEN d.id IS NOT NULL THEN 'historical'
             WHEN r.id IS NOT NULL THEN r.record->>'assessment'
             WHEN e.id IS NOT NULL THEN 'evaluated' ELSE 'planned' END,
        jsonb_build_object('version',d.revision,'baseline_ref',p.baseline_id,'author_ref',p.author,
            'recorded_at',p.recorded_at,'rotation',d.rotation,'unit_ref',d.primary_unit,
            'low_max',d.low_max,'middle_max',d.middle_max,
            'ttl_seconds',d.ttl_seconds,'cooldown_seconds',d.cooldown_seconds), NULL
    FROM (SELECT * FROM decision_policy WHERE project_id=%(project)s) d
    FULL JOIN (SELECT * FROM strategy_plan WHERE project_id=%(project)s) p
        ON (p.project_id,p.candidate_id)=(d.project_id,d.id)
    LEFT JOIN decision_policy b ON (b.project_id,b.id)=(p.project_id,p.baseline_id)
    LEFT JOIN active_decision_policy a ON (a.project_id,a.id)=(d.project_id,d.id)
    LEFT JOIN strategy_evaluation e ON (e.project_id,e.candidate_id)=(p.project_id,p.candidate_id)
    LEFT JOIN strategy_review r ON (r.project_id,r.candidate_id)=(p.project_id,p.candidate_id)
)
SELECT kind,version_ref::text,policy_id::text AS policy_ref,policy_id=%(policy)s AS current_policy,
    protocol_ref,label,state,details,sources
FROM catalog
WHERE (%(ref)s::uuid IS NULL OR (kind,version_ref)=(%(kind)s,%(ref)s::uuid))
ORDER BY kind,label NULLS LAST,version_ref
"""

_METHOD_HISTORY = """
SELECT h.ordinal,h.state,h.actor_id::text AS actor_ref,h.event_id::text AS event_ref,
    e.occurred_at::text AS recorded_at,h.record->>'reason' AS reason,
    h.record->>'approval_ref' AS approval_ref,h.record->>'policy_ref' AS policy_ref,
    h.record->>'outcome' AS outcome,h.record->'run_refs' AS run_refs
FROM method_history h JOIN domain_event e ON (e.project_id,e.id)=(h.project_id,h.event_id)
WHERE h.project_id=%s AND h.version_id=%s ORDER BY h.ordinal
"""

_METHOD_RUNS = """
SELECT c.stage,r.id::text AS run_ref,r.state,v.passed AS validation_passed,
    EXISTS (SELECT FROM method_result x WHERE (x.project_id,x.run_id)=(r.project_id,r.id))
        AS result_recorded
FROM method_compile c JOIN decision_task d USING(project_id,intent_id)
JOIN run r ON (r.project_id,r.task_id)=(d.project_id,d.task_id)
LEFT JOIN task_validation v ON (v.project_id,v.task_id,v.run_id)=(r.project_id,r.task_id,r.id)
WHERE c.project_id=%s AND c.version_id=%s ORDER BY c.stage,r.id
"""

_PROTOCOL_FREEZES = """
SELECT f.id::text AS snapshot_ref,f.digest AS snapshot_sha256,f.frozen_at::text AS recorded_at,
    f.event_id::text AS event_ref,f.signer::text AS actor_ref
FROM frozen_snapshot f JOIN entity_version s ON (s.project_id,s.id)=(f.project_id,f.id)
WHERE f.project_id=%s AND f.protocol_id=%s AND s.visibility IN ('public','restricted')
ORDER BY f.frozen_at,f.id
"""

_STRATEGY_TRIAL = """
SELECT p.candidate_id::text AS trial_ref,p.plan->>'baseline' AS baseline_ranker,
    p.plan->>'candidate' AS ranker,p.plan->>'limitations' AS limitations,
    p.plan->'max_extra' AS thresholds,e.id::text AS evaluation_ref,e.passed,
    e.recorded_at::text AS evaluated_at,
    (SELECT jsonb_agg(jsonb_build_object('split',case_row->'split','scenario',case_row->'scenario',
        'frozen_case',case_row->'frozen_case') || scores ORDER BY n)
      FROM jsonb_array_elements(e.metrics) WITH ORDINALITY AS m(case_row,n)
      CROSS JOIN LATERAL (
        SELECT jsonb_object_agg(arm,(
            SELECT jsonb_object_agg(metric,value) FROM jsonb_each(measures) AS measure(metric,value)
            WHERE metric IN ('cost','false_upgrades','misses','discovery_delay','starvation')
        )) AS scores
        FROM jsonb_each(case_row->'arms' || jsonb_build_object('delta',case_row->'delta')) AS a(arm,measures)
        WHERE arm IN ('baseline','candidate','fifo','delta')
      ) summary) AS comparison,
    r.id::text AS independent_review_ref,r.reviewer::text AS reviewer_ref,
    r.record->>'assessment' AS assessment,r.recorded_at::text AS reviewed_at,
    r.record->>'frozen_evaluation_ref' AS plan_sha256,r.record->>'metrics_ref' AS metrics_ref
FROM strategy_plan p
LEFT JOIN strategy_evaluation e USING(project_id,candidate_id)
LEFT JOIN strategy_review r USING(project_id,candidate_id)
WHERE p.project_id=%s AND p.candidate_id=%s
"""

_STRATEGY_HISTORY = """
SELECT a.version,a.previous_id::text AS previous_ref,a.strategy_id::text AS activated_ref,
    a.event_id::text AS event_ref,e.actor_ref::text,e.occurred_at::text AS recorded_at,
    a.record->>'approval_ref' AS approval_ref,a.record->>'reason' AS reason,
    convert_from(e.payload_bytes,'UTF8')::jsonb->>'review' AS independent_review_ref
FROM strategy_activation a JOIN domain_event e ON (e.project_id,e.id)=(a.project_id,a.event_id)
WHERE a.project_id=%s AND %s IN (a.previous_id,a.strategy_id) ORDER BY a.policy_id,a.version
"""


def catalog(db: Connection, ctx: CommandContext, kind: str = "", ref: str = "") -> list[Fields]:
    policy = db.execute("SELECT policy_id FROM project WHERE id=%s", (ctx.project,)).fetchall()[0][
        0
    ]
    with db.cursor(row_factory=dict_row) as cur:
        rows = cur.execute(
            _CATALOG, dict(project=ctx.project, policy=policy, kind=kind, ref=ref or None)
        ).fetchall()
        result = []
        for row in rows:
            sources = row.pop("sources")
            if sources is not None:
                try:
                    versions = _sources(db, ctx, tuple(sources))
                except Rejected as exc:
                    if str(exc) != "material_scope":
                        raise
                    continue
                if ref:
                    row["source_versions"] = versions
            details = row.pop("details")
            if ref:
                row.update(details)
                key = (ctx.project, ref)
                if kind == "confirmation_protocol":
                    row["trials"] = cur.execute(_PROTOCOL_FREEZES, key).fetchall()
                elif kind == "method_candidate":
                    row["trials"] = cur.execute(_METHOD_RUNS, key).fetchall()
                    row["history"] = cur.execute(_METHOD_HISTORY, key).fetchall()
                elif kind == "strategy":
                    row["trials"] = cur.execute(_STRATEGY_TRIAL, key).fetchall()
                    row["history"] = cur.execute(_STRATEGY_HISTORY, key).fetchall()
            else:
                row["version"] = details.get("version")
            result.append(row)
        return result
