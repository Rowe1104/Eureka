"""Field-level Observatory content for records admitted by the display projection."""

import re
from collections.abc import Iterable
from datetime import datetime
from typing import Any
from uuid import UUID

from psycopg import Connection
from psycopg.rows import dict_row

from eureka.dare.arp_access import Fields

# Authored narrative fields are separate from engine payloads, prompts and
# credentials. Suppress text that also appears to contain credential material.
_SECRET = re.compile(
    r"(?i)(?:(?:bearer\s+|(?:password|passwd|secret|token|api[_ -]?key|密钥|口令)\s*[:=]\s*)"
    r"\S{4,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:sk-(?:proj-)?|gh[pousr]_|github_pat_|"
    r"AKIA)[A-Z0-9_-]{12,}|https?://[^\s/@]+:[^\s/@]+@|[A-Za-z0-9_-]{40,})"
)

_RESEARCH_FIELDS: dict[str, tuple[str, ...]] = {
    "program": ("scope", "category"),
    "research_unit": ("question", "phenomenon"),
    "mechanism_hypothesis": (
        "mechanism",
        "scope",
        "prediction",
        "falsifier",
        "prior_difference",
        "independence",
        "inputs",
        "states",
        "operations",
        "outputs",
        "measurable_properties",
        "interventions",
        "held_conditions",
        "methods",
    ),
    "context_manifest": ("query", "visible_summary", "inclusion", "exclusion"),
    "hypothesis_review": (
        "structure",
        "sources",
        "discrimination",
        "duplication",
        "feasibility",
        "rebuttal",
        "reason",
    ),
    "experiment_plan": (
        "mode",
        "held_conditions",
        "controls",
        "independent_unit",
        "denominator",
        "metrics",
        "effect",
        "analysis",
        "criteria",
        "missing",
        "multiplicity",
        "stopping",
        "method_version",
    ),
    "research_manifest": (
        "method_version",
        "protocol_version",
        "scoring_version",
        "environment",
        "dependencies",
    ),
    "evidence_profile": (
        "claim_class",
        "scope",
        "required",
        "independence",
        "held_conditions",
        "comparisons",
        "supports",
        "challenges",
        "inconclusive",
        "statistics",
        "minimum_units",
    ),
    "research_finding": (
        "summary",
        "finding_type",
        "outcome",
        "novelty_search",
        "value",
        "limits",
        "reuse",
    ),
}

_GENERIC = """
    SELECT v.id,v.summary,c.state AS claim_state,c.prediction,c.discriminator,c.disposition,
        c.alternative,c.reason,c.reopen_conditions,
        ARRAY(SELECT DISTINCT e.to_version_id FROM provenance_edge e JOIN versions source
            ON (source.project_id,source.id)=(e.project_id,e.to_version_id)
            WHERE (e.project_id,e.from_version_id)=(v.project_id,v.id)
                AND e.visibility<>'hidden'
                AND NOT EXISTS (SELECT FROM publication_blocked b
                    WHERE (b.project_id,b.id)=(source.project_id,source.id))) AS sources
    FROM versions v LEFT JOIN claim_revision c ON (c.project_id,c.version_ref)=(v.project_id,v.id)
    WHERE v.id=ANY(%(refs)s) AND NOT EXISTS (
        SELECT FROM publication_blocked b WHERE (b.project_id,b.id)=(v.project_id,v.id)
    ) AND (v.kind IN ('claim','judgment','knowledge','analysis','proposal','validation') OR c.version_ref IS NOT NULL)
"""

_GOALS = """
    SELECT g.id,g.question FROM research_goal g
    WHERE g.project_id=%(project)s AND g.id=ANY(%(refs)s) AND NOT EXISTS (
        SELECT FROM planned_window w JOIN protected p ON p.ref=w.source_id
        WHERE (w.project_id,w.goal_id)=(g.project_id,g.id))
"""

_KNOWLEDGE = """
    SELECT k.revision_id AS id,k.summary,k.scope,k.claim_id,
        c.version_ref AS claim_version,c.rev::text AS claim_revision,k.first_observed_at,
        ARRAY(SELECT DISTINCT e.to_version_id FROM provenance_edge e JOIN versions source
            ON (source.project_id,source.id)=(e.project_id,e.to_version_id)
            WHERE (e.project_id,e.from_version_id)=(k.project_id,k.revision_id)
                AND e.visibility<>'hidden'
                AND NOT EXISTS (SELECT FROM publication_blocked b
                    WHERE (b.project_id,b.id)=(source.project_id,source.id))) AS sources
    FROM knowledge_revision k JOIN versions v ON (v.project_id,v.id)=(k.project_id,k.revision_id)
    JOIN claim_revision c ON (c.project_id,c.lead_id,c.rev)=(k.project_id,k.claim_id,k.claim_rev)
    JOIN versions claim ON claim.id=c.version_ref
    WHERE k.revision_id=ANY(%(refs)s) AND NOT EXISTS (
        SELECT FROM publication_blocked b WHERE (b.project_id,b.id)=(k.project_id,k.revision_id)
    )
"""

_FOUNDATION = """
    SELECT f.version_ref AS id,f.kind,f.payload,
        ARRAY(SELECT v.version_ref FROM jsonb_array_elements(f.links) l
            JOIN foundation v ON v.version_ref::text=l->>'version_ref') AS parents
    FROM foundation f WHERE f.version_ref=ANY(%(refs)s) AND NOT EXISTS (
        SELECT FROM publication_blocked b WHERE (b.project_id,b.id)=(f.project_id,f.version_ref))
"""

_RECEIPTS = """
    SELECT r.receipt_ref AS id,r.payload->>'result' AS summary,
        r.payload->>'cost_units' AS cost_units,
        r.payload#>>'{counter_result,cohort}' AS cohort,
        r.payload#>>'{counter_result,planned_slots}' AS planned_slots,
        r.payload#>>'{counter_result,received_slots}' AS received_slots,
        r.payload#>>'{counter_result,effective_units}' AS effective_units,
        r.payload#>>'{counter_result,effect}' AS aggregate_effect
    FROM receipts r WHERE r.receipt_ref=ANY(%(refs)s) AND NOT EXISTS (
        SELECT FROM publication_blocked b WHERE (b.project_id,b.id)=(r.project_id,r.version_ref))
"""

_DECISIONS = """
    SELECT i.id,i.package->>'question' AS question,i.package->>'reason' AS proposal_reason,
        i.package->>'task_type' AS task_type,t.state AS task_state,t.id AS task_ref,
        selected.id AS decision_ref,selected.strategy_id AS strategy_ref,
        selected.outcome,selected.reason,selected.lane,selected.score,selected.estimated_cost,
        selected.cost_unit,selected.ranker
    FROM research_intent i JOIN research_proposal p ON (p.project_id,p.id)=(i.project_id,i.proposal_id)
    LEFT JOIN decision_task dt ON (dt.project_id,dt.intent_id)=(i.project_id,i.id)
    LEFT JOIN tasks t ON (t.project_id,t.id)=(dt.project_id,dt.task_id)
    LEFT JOIN LATERAL (
        SELECT d.id,d.strategy_id,d.result->'intents'->i.id::text->>'outcome' AS outcome,
            d.result->'intents'->i.id::text->>'reason_code' AS reason,c->>'lane' AS lane,
            d.result->'intents'->i.id::text->>'score' AS score,c->>'cost' AS estimated_cost,
            d.snapshot->>'primary_unit' AS cost_unit,policy.ranker
        FROM decision_round d CROSS JOIN LATERAL jsonb_array_elements(nullif(d.snapshot->'candidates','null')) c
        JOIN decision_policy policy ON (policy.project_id,policy.id)=(d.project_id,d.strategy_id)
        WHERE d.project_id=i.project_id AND c->>'intent'=i.id::text AND EXISTS (
            SELECT FROM safe_rounds eligible WHERE eligible.id=d.id)
        ORDER BY EXISTS (SELECT FROM research_permit permit
            WHERE (permit.project_id,permit.decision_ref,permit.intent_ref)=(d.project_id,d.id,i.id)
                AND permit.state='CONSUMED') DESC,d.version DESC LIMIT 1
    ) selected ON true
    WHERE i.id=ANY(%(refs)s) AND i.project_id=%(project)s
      AND NOT EXISTS (SELECT FROM publication_blocked b WHERE (b.project_id,b.id)=(p.project_id,p.id))
      AND NOT EXISTS (SELECT FROM jsonb_array_elements(p.source_versions) s JOIN protected forbidden
          ON forbidden.ref::text=s->>'id')
"""

_ROUNDS = """
    SELECT r.id,r.strategy_id AS strategy_ref,p.ranker,p.revision::text AS strategy_version,
        r.snapshot->>'primary_unit' AS cost_unit,
        ARRAY(SELECT i.id FROM jsonb_array_elements(nullif(r.snapshot->'candidates','null')) c
            JOIN research_intent i ON i.project_id=r.project_id AND i.id::text=c->>'intent'
            ORDER BY i.id LIMIT 100) AS candidates,
        (SELECT jsonb_agg(jsonb_build_object(
            'question',c#>>'{facts,package,question}','reason',choice->>'reason_code',
            'outcome',choice->>'outcome','lane',c->>'lane','score',choice->>'score',
            'estimated_cost',c->>'cost'
        ) ORDER BY c->>'intent')
        FROM jsonb_array_elements(nullif(r.snapshot->'candidates','null')) c
        CROSS JOIN LATERAL (SELECT r.result->'intents'->(c->>'intent') AS choice) outcome_row
        ) AS comparisons
    FROM safe_rounds r JOIN decision_policy p ON (p.project_id,p.id)=(r.project_id,r.strategy_id)
    WHERE r.id=ANY(%(refs)s)
"""

_BUDGET = """
    SELECT id,kind AS account_kind,unit_ref,currency,precision_digits,window_ref,
        CASE WHEN isfinite(starts_at) THEN starts_at END AS starts_at,
        CASE WHEN isfinite(ends_at) THEN ends_at END AS ends_at,
        limit_units::text AS limit,spent::text,held::text,unknown_held::text,
        (limit_units-spent-held)::text AS available
    FROM visible_accounts WHERE id=ANY(%(refs)s)
"""

_METHODS = """
    SELECT id,protocol AS protocol_ref,output_schema AS output_schema_ref,baseline_type AS task_type
        FROM research_pack WHERE project_id=%(project)s AND id=ANY(%(refs)s)
    UNION ALL
    SELECT id,archive->>'protocol',NULL,NULL FROM confirmation_protocol
        WHERE project_id=%(project)s AND id=ANY(%(refs)s)
    UNION ALL
    SELECT id,protocol,output_schema,phase FROM approved_method
        WHERE project_id=%(project)s AND id=ANY(%(refs)s)
    UNION ALL
    SELECT id,spec->>'protocol_ref',NULL,NULL FROM method_candidate
        WHERE project_id=%(project)s AND id=ANY(%(refs)s)
"""

_STRATEGIES = """
    SELECT id,ranker,revision::text AS strategy_version,primary_unit AS cost_unit,
        low_max::text,middle_max::text,ttl_seconds,cooldown_seconds,rotation
    FROM decision_policy WHERE project_id=%(project)s AND id=ANY(%(refs)s)
"""

_COVERAGE = """
    SELECT d.event_id AS id,w.subject_config,w.subject_version,w.window_key,
        w.due_at,p.baseline_type AS task_type,
        (SELECT count(DISTINCT observation.event_id) FROM research_intent i
           JOIN LATERAL (
               SELECT o.event_id,o.duplicate FROM decision_observation o
               JOIN decision_sources visible ON visible.id=o.source_id
               WHERE (o.project_id,o.intent_id)=(i.project_id,i.id)
               ORDER BY o.revision DESC LIMIT 1
           ) observation ON NOT observation.duplicate
           WHERE i.project_id=d.project_id AND i.goal_id=d.goal_id
              AND i.package->>'window_event'=d.event_id::text) AS observations
    FROM due_window d JOIN planned_window w USING (project_id,goal_id,subject_config,window_key)
    JOIN research_goal g ON (g.project_id,g.id)=(d.project_id,d.goal_id)
    JOIN research_pack p ON (p.project_id,p.id)=(g.project_id,g.pack_id)
    WHERE d.project_id=%(project)s AND d.event_id=ANY(%(refs)s)
      AND NOT EXISTS (SELECT FROM protected x WHERE x.ref=w.source_id)
"""

_TASKS = """
    SELECT t.id,i.package->>'task_type' AS task_type,i.package->>'question' AS question
    FROM tasks t
    LEFT JOIN decision_task dt ON (dt.project_id,dt.task_id)=(t.project_id,t.id)
    LEFT JOIN research_intent i ON (i.project_id,i.id)=(dt.project_id,dt.intent_id)
    WHERE t.id=ANY(%(refs)s)
"""


def _safe(value: Any) -> Any:
    if isinstance(value, str):
        return value if value and len(value) <= 4096 and not _SECRET.search(value) else None
    if isinstance(value, list):
        return [entry for item in value[:100] if (entry := _safe(item)) is not None]
    # Typed database columns carry numeric, timestamp and stable UUID metadata.
    return value if isinstance(value, (int, UUID, datetime)) else None


def _details(source: Fields, keys: Iterable[str]) -> Fields:
    return {
        key: value for key in keys if (value := _safe(source.get(key))) is not None and value != []
    }


def _links(view: str, refs: Iterable[UUID]) -> list[Fields]:
    return [dict(view=view, ref=ref) for ref in dict.fromkeys(refs)]


def present(
    db: Connection, prefix: str, project: UUID, rows: list[Fields], *, detail: bool
) -> None:
    """Attach explicit descriptive fields and only display-resolvable links."""
    by_kind: dict[str, dict[UUID, Fields]] = {}
    for row in rows:
        links = (
            _links("goals", [row["goal_ref"]]) if row["goal_ref"] and row["kind"] != "goal" else []
        )
        row.update(details={}, links=links)
        by_kind.setdefault(row["kind"], {})[row["ref"]] = row

    def apply(query: str, kinds: Iterable[str]) -> None:
        select = {ref: row for kind in kinds for ref, row in by_kind.get(kind, {}).items()}
        if not select:
            return
        with db.cursor(row_factory=dict_row) as cursor:
            content = cursor.execute(
                prefix + query, {"project": project, "refs": list(select)}
            ).fetchall()
        for record in content:
            item = select[record.pop("id")]
            if item["kind"] == "observation_window" and record.get("observations", 0) > 0:
                item["state"] = "observed"
            if "payload" in record:
                payload = record.pop("payload")
                value = _details(payload, _RESEARCH_FIELDS[record["kind"]])
                if detail and record["kind"] == "mechanism_hypothesis":
                    value["alternatives"] = _comparisons(
                        payload.get("alternatives"), ("explanation", "prediction")
                    )
                item["details"].update(value)
                item["links"] += _links("foundation", record.pop("parents"))
            if "sources" in record:
                item["links"] += _links("evidence", record.pop("sources"))
            if "candidates" in record:
                item["links"] += _links("decisions", record.pop("candidates"))
                comparisons = record.pop("comparisons")
                if detail:
                    item["details"]["comparisons"] = _comparisons(
                        comparisons,
                        ("question", "reason", "outcome", "lane", "score", "estimated_cost"),
                    )
            for key, view in (
                ("task_ref", "tasks"),
                ("decision_ref", "rounds"),
                ("strategy_ref", "methods"),
                ("claim_version", "evidence"),
            ):
                if ref := record.pop(key, None):
                    item["links"] += _links(view, [ref])
            item["details"].update(_details(record, (key for key in record if key != "kind")))

    apply(_GOALS, ("goal",))
    apply(_GENERIC, ("claim", "knowledge", "analysis", "proposal", "validation"))
    apply(_KNOWLEDGE, ("knowledge",))
    apply(_FOUNDATION, _RESEARCH_FIELDS)
    apply(_RECEIPTS, ("receipt",))
    apply(_DECISIONS, ("decision",))
    apply(_ROUNDS, ("decision_round",))
    apply(_BUDGET, ("budget_account",))
    apply(
        _METHODS,
        ("research_protocol", "confirmation_protocol", "configured_method", "method_candidate"),
    )
    apply(_STRATEGIES, ("strategy",))
    apply(_COVERAGE, ("observation_window",))
    apply(_TASKS, ("task",))
    for row in rows:
        row["links"] = list({(link["view"], link["ref"]): link for link in row["links"]}.values())


def _comparisons(raw: Any, fields: tuple[str, ...]) -> list[Fields]:
    if not isinstance(raw, list):
        return []
    return [item for obj in raw[:100] if isinstance(obj, dict) and (item := _details(obj, fields))]
