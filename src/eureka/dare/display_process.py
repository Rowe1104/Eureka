"""Project a bounded graph from the Observatory's already-visible research records."""

from datetime import datetime
from uuid import UUID

from psycopg import Connection
from psycopg.rows import dict_row

from eureka.dare.arp_access import Fields
from eureka.dare.display_content import present

_LIMIT = 48

_GOAL_TASKS = """
    , process_tasks AS (
        SELECT t.*,i.goal_id,i.id AS intent_ref
        FROM tasks t JOIN decision_task d ON (d.project_id,d.task_id)=(t.project_id,t.id)
        JOIN research_intent i ON (i.project_id,i.id)=(d.project_id,d.intent_id)
        WHERE i.project_id=%(project)s
    ), process_rounds AS (
        SELECT DISTINCT r.id,i.goal_id FROM safe_rounds r
        CROSS JOIN LATERAL jsonb_array_elements(nullif(r.snapshot->'candidates','null')) c
        JOIN research_intent i ON i.project_id=r.project_id AND i.id::text=c->>'intent'
    )
"""

_GOAL_ACTIVITY = """
    SELECT g.id AS ref,'goal' AS kind,g.id AS goal_ref,
        greatest(e.occurred_at,
            (SELECT max(recorded_at) FROM foundation WHERE goal_ref=g.id),
            (SELECT max(recorded_at) FROM receipts WHERE goal_ref=g.id),
            (SELECT max(de.occurred_at) FROM process_tasks t JOIN domain_event de
              ON (de.project_id,de.aggregate_type,de.aggregate_id)=(t.project_id,'task',t.id)
              WHERE t.goal_id=g.id AND de.visibility IN ('project','governance'))
        ) AS at
    FROM research_goal g JOIN domain_event e ON (e.project_id,e.id)=(g.project_id,g.created_event)
    WHERE g.project_id=%(project)s
    ORDER BY at DESC,g.id LIMIT 24
"""

_EDGES = """
    , picked AS (SELECT unnest(%(refs)s::uuid[]) AS ref),
    event_nodes AS (
        SELECT g.created_event AS event_ref,g.id AS node_ref
        FROM research_goal g WHERE (g.project_id,g.id)=(%(project)s,%(goal)s)
        UNION ALL SELECT d.event_id,d.event_id FROM due_window d
          WHERE (d.project_id,d.goal_id)=(%(project)s,%(goal)s)
        UNION ALL SELECT e.id,t.id FROM process_tasks t JOIN domain_event e
          ON (e.project_id,e.aggregate_type,e.aggregate_id)=(t.project_id,'task',t.id)
          WHERE t.goal_id=%(goal)s AND e.visibility IN ('project','governance')
        UNION ALL SELECT r.event_id,r.id FROM safe_rounds r JOIN process_rounds g USING (id)
          WHERE g.goal_id=%(goal)s
        UNION ALL SELECT e.id,v.id FROM versions v JOIN domain_event e
          ON (e.project_id,e.aggregate_id)=(v.project_id,v.id)
          WHERE e.event_type='Artifact.Validated' AND e.visibility IN ('project','governance')
        UNION ALL SELECT p.decided,i.id FROM research_intent i JOIN research_proposal p
          ON (p.project_id,p.id)=(i.project_id,i.proposal_id)
          WHERE (i.project_id,i.goal_id)=(%(project)s,%(goal)s)
        UNION ALL SELECT p.received,i.id FROM research_intent i JOIN research_proposal p
          ON (p.project_id,p.id)=(i.project_id,i.proposal_id)
          WHERE (i.project_id,i.goal_id)=(%(project)s,%(goal)s)
    ), edges AS (
        SELECT f.goal_ref AS from_ref,f.version_ref AS to_ref,'goal_record' AS kind,
          'reference' AS relation,f.version_ref AS evidence_ref FROM foundation f
          WHERE f.goal_ref=%(goal)s AND f.kind='program'
        UNION ALL SELECT ancestor.version_ref,f.version_ref,'version_link','reference',f.version_ref
          FROM foundation f CROSS JOIN LATERAL jsonb_array_elements(f.links) link
          JOIN foundation ancestor ON ancestor.version_ref::text=link->>'version_ref'
          WHERE f.goal_ref=%(goal)s
        UNION ALL SELECT parent.version_ref,f.version_ref,'previous_round','reference',f.version_ref
          FROM foundation f JOIN foundation parent
          ON parent.version_ref::text=f.payload#>>'{bounded_study,previous_version_ref}'
          AND parent.goal_ref=f.goal_ref
          WHERE f.goal_ref=%(goal)s AND f.kind='context_manifest'
        UNION ALL SELECT f.version_ref,a.receipt_ref,'manifest_receipt','reference',a.receipt_ref
          FROM receipts a JOIN foundation f ON f.version_ref=a.version_ref
          WHERE a.goal_ref=%(goal)s
        UNION ALL SELECT t.id,a.receipt_ref,'task_receipt','reference',a.receipt_ref
          FROM receipts a JOIN run r ON r.project_id=a.project_id
          AND r.id::text=a.payload#>>'{counter_result,delivery_run_ref}'
          JOIN process_tasks t ON (t.project_id,t.id)=(r.project_id,r.task_id)
          WHERE a.goal_ref=t.goal_id AND a.goal_ref=%(goal)s
        UNION ALL SELECT a.receipt_ref,f.version_ref,'result_source','reference',f.version_ref
          FROM foundation f CROSS JOIN LATERAL jsonb_array_elements(f.source_refs) s
          JOIN receipts a ON a.goal_ref=f.goal_ref
            AND a.payload#>>'{counter_result,artifact_ref}'=s->>'id'
          WHERE f.goal_ref=%(goal)s AND f.kind='research_finding'
        UNION ALL SELECT %(goal)s,i.id,'goal_intent','reference',i.id
          FROM research_intent i WHERE (i.project_id,i.goal_id)=(%(project)s,%(goal)s)
        UNION ALL SELECT i.id,r.id,'round_candidate','reference',r.id
          FROM safe_rounds r CROSS JOIN LATERAL jsonb_array_elements(nullif(r.snapshot->'candidates','null')) c
          JOIN research_intent i ON i.project_id=r.project_id AND i.id::text=c->>'intent'
          WHERE i.goal_id=%(goal)s
        UNION ALL SELECT t.intent_ref,t.id,'compiled_task','reference',t.id
          FROM process_tasks t WHERE t.goal_id=%(goal)s
        UNION ALL SELECT p.decision_ref,p.task_id,'decision_permit','reference',p.decision_ref
          FROM research_permit p JOIN process_tasks t ON (t.project_id,t.id)=(p.project_id,p.task_id)
          WHERE t.goal_id=%(goal)s AND p.decision_ref IS NOT NULL
        UNION ALL SELECT d.predecessor,d.successor,'workflow_dependency','reference',d.successor
          FROM process_tasks t JOIN dependency d
          ON (d.project_id,d.workflow_id,d.revision,d.successor)=(t.project_id,t.workflow_id,t.revision,t.id)
          WHERE t.goal_id=%(goal)s
        UNION ALL SELECT t.id,v.id,'validated_output','reference',v.id
          FROM versions v JOIN artifact_version a ON (a.project_id,a.id)=(v.project_id,v.id)
          JOIN run r ON (r.project_id,r.id)=(a.project_id,a.producer_run)
          JOIN process_tasks t ON (t.project_id,t.id)=(r.project_id,r.task_id)
          WHERE t.goal_id=%(goal)s
        UNION ALL SELECT source.node_ref,target.node_ref,'event_cause','causation',e.id
          FROM event_nodes target JOIN domain_event e ON e.project_id=%(project)s AND e.id=target.event_ref
          JOIN event_nodes source ON source.event_ref=e.causation_id
          WHERE source.node_ref<>target.node_ref
    )
    SELECT DISTINCT ON (e.from_ref,e.to_ref,e.kind) e.* FROM edges e
    JOIN picked src ON src.ref=e.from_ref
    JOIN picked dst ON dst.ref=e.to_ref ORDER BY e.from_ref,e.to_ref,e.kind,e.evidence_ref
"""

_ACTIVITY = """
    SELECT t.id, count(DISTINCT l.actor_id) AS agents
    FROM process_tasks t JOIN lease l ON (l.project_id,l.task_id)=(t.project_id,t.id)
    JOIN arp_consent c ON (c.project_id,c.id,c.agent_id)=(l.project_id,l.grant_id,l.actor_id)
    JOIN grant_record g ON (g.project_id,g.id)=(c.project_id,c.id)
    JOIN project p ON p.id=t.project_id CROSS JOIN global_gate gg
    WHERE t.goal_id=%(goal)s AND t.id=ANY(%(refs)s) AND t.state IN ('LEASED','RUNNING')
      AND c.effective IS NOT NULL AND c.last_activity_at>transaction_timestamp()-interval '30 seconds'
      AND l.closed_at IS NULL AND l.expires_at>transaction_timestamp()
      AND (l.global_generation,l.project_generation,l.consent_version)=(gg.generation,p.generation,g.consent_version)
      AND (c.global_generation,c.project_generation)=(gg.generation,p.generation)
      AND p.state='open' AND gg.state='open' AND NOT g.pending AND g.revoked_at IS NULL
      AND g.expires_at>transaction_timestamp()
      AND EXISTS (SELECT FROM arp_token tok WHERE (tok.project_id,tok.consent_id)=(c.project_id,c.id)
        AND tok.kind='agent' AND tok.expires_at>transaction_timestamp())
    GROUP BY t.id
"""

_OBSERVATIONS = """
    SELECT v.id AS ref,'observation' AS kind,'recorded' AS state,event.occurred_at AS at,
        NULL::text AS revision,t.id AS related_ref,'tasks' AS related_view,t.goal_id AS goal_ref,
        NULL::text AS result,'evidence' AS view
    FROM versions v JOIN artifact_version a ON (a.project_id,a.id)=(v.project_id,v.id)
    JOIN run r ON (r.project_id,r.id)=(a.project_id,a.producer_run)
    JOIN process_tasks t ON (t.project_id,t.id)=(r.project_id,r.task_id)
    JOIN LATERAL (SELECT e.occurred_at FROM domain_event e
        WHERE (e.project_id,e.aggregate_id,e.event_type)=(v.project_id,v.id,'Artifact.Validated')
        AND e.visibility IN ('project','governance')
        ORDER BY e.aggregate_version DESC LIMIT 1
    ) event ON true WHERE t.goal_id=%(goal)s
      AND NOT EXISTS (SELECT FROM publication_blocked b WHERE (b.project_id,b.id)=(v.project_id,v.id))
"""


def _rows(db: Connection, query: str, params: Fields) -> list[Fields]:
    with db.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(query, params).fetchall()


def _ref(row: Fields) -> str:
    return str(row["ref"])


def process_graph(
    db: Connection,
    project: UUID,
    selected_goal: UUID | None,
    prefix: str,
    views: dict[str, str],
    *,
    pin: UUID | None,
) -> Fields:
    """Use stable keys and recorded edges. An absent binding produces an absent edge."""
    base = prefix + _GOAL_TASKS
    args: Fields = {"project": project}
    goals = _rows(db, base + _GOAL_ACTIVITY, args)
    present(db, prefix, project, goals, detail=False)
    options = [dict(ref=g["ref"], title=g["details"].get("question"), at=g["at"]) for g in goals]
    goal = selected_goal or (goals[0]["ref"] if goals else None)
    if goal is None:
        return dict(
            goals=options, goal_ref=None, nodes=[], edges=[], latest_key=None, truncated=False
        )
    args.update(goal=goal, limit=_LIMIT + 1, pin=pin)
    # Every branch has one view for its stable detail URL. All rows have already
    # passed the same material/holdout boundary as that view.
    nodes = _rows(
        db,
        base
        + ", nodes AS ("
        + " UNION ALL ".join(
            f"SELECT picked.*, '{view}' AS view FROM ({views[view]}) picked"
            for view in (
                "goals",
                "foundation",
                "receipts",
                "decisions",
                "rounds",
                "tasks",
                "coverage",
            )
        )
        + " UNION ALL "
        + _OBSERVATIONS
        + """), task_outcome AS ("""
        + views["diagnostics"]
        + """), ranked AS (
          SELECT n.ref,n.kind,n.state,n.at,n.revision,n.related_ref,n.related_view,
                 coalesce(n.goal_ref,t.goal_id,r.goal_id) AS goal_ref,
                 coalesce(submission.result,n.result) AS result,n.view,
                 row_number() OVER (PARTITION BY n.kind ORDER BY n.at DESC NULLS LAST,n.ref) AS kind_rank,
                 count(*) OVER () AS total_nodes
          FROM nodes n
          LEFT JOIN process_tasks t ON n.view='tasks' AND t.id=n.ref
          LEFT JOIN process_rounds r ON n.view='rounds' AND r.id=n.ref AND r.goal_id=%(goal)s
          LEFT JOIN LATERAL (
              SELECT outcome.result FROM task_outcome outcome
              WHERE outcome.related_ref=t.id AND outcome.kind='Task.Submitted'
              ORDER BY outcome.at DESC,outcome.ref LIMIT 1
          ) submission ON t.state IN ('SUBMITTED','VALIDATING','ACCEPTED','REJECTED','FAILED')
          WHERE coalesce(n.goal_ref,t.goal_id,r.goal_id)=%(goal)s AND n.state IS NOT NULL
        )
          SELECT * FROM ranked
          WHERE kind<>'decision_round' OR kind_rank<=8 OR ref=%(pin)s::uuid
          ORDER BY CASE WHEN kind='goal' THEN 0 WHEN ref=%(pin)s::uuid THEN 1 ELSE 2 END,
            kind_rank,at DESC NULLS LAST,ref
          LIMIT %(limit)s
        """,
        args,
    )
    truncated = bool(nodes and nodes[0]["total_nodes"] > min(len(nodes), _LIMIT))
    nodes = nodes[:_LIMIT]
    for node in nodes:
        del node["kind_rank"], node["total_nodes"]
    present(db, prefix, project, nodes, detail=True)
    args["refs"] = [row["ref"] for row in nodes]
    links = _rows(db, base + _EDGES, args)
    agents = {row["id"]: row["agents"] for row in _rows(db, base + _ACTIVITY, args)}
    rounds = {
        row["version_ref"]: row["round_number"]
        for row in _rows(
            db,
            base
            + """SELECT version_ref,payload#>>'{bounded_study,round_number}' AS round_number
                FROM foundation WHERE goal_ref=%(goal)s AND version_ref=ANY(%(refs)s)
                AND payload#>>'{bounded_study,round_number}' ~ '^[0-8]$'""",
            args,
        )
    }
    edges = [
        dict(
            source=str(row["from_ref"]),
            target=str(row["to_ref"]),
            kind=row["kind"],
            relation=row["relation"],
            evidence_ref=row["evidence_ref"],
        )
        for row in links
    ]
    alternatives: list[Fields] = []
    for row in nodes:
        key = _ref(row)
        row.update(
            key=key,
            agents=agents.get(row["ref"], 0),
            round=int(rounds[row["ref"]]) if row["ref"] in rounds else None,
        )
        for rank, detail in enumerate(row["details"].get("alternatives", ()), start=1):
            if len(alternatives) == 12:
                truncated = True
                break
            # An alternative is a field in this immutable hypothesis version,
            # so its link uses that version rather than inventing a new record.
            alternative = f"{key}:alternative:{rank}"
            alternatives.append(
                {
                    **row,
                    "key": alternative,
                    "kind": "competing_hypothesis",
                    "details": detail,
                    "agents": 0,
                }
            )
            edges.append(
                dict(
                    source=key,
                    target=alternative,
                    kind="competing_explanation",
                    relation="reference",
                    evidence_ref=row["ref"],
                )
            )
    latest = max(
        (row for row in nodes if row["kind"] != "goal" and isinstance(row["at"], datetime)),
        key=lambda row: (row["at"], _ref(row)),
        default=None,
    )
    return dict(
        goals=options,
        goal_ref=goal,
        nodes=nodes + alternatives,
        edges=edges,
        latest_key=_ref(latest) if latest else None,
        truncated=truncated,
    )
