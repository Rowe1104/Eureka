"""Closed, project-bound projections for the anonymous Observatory.

Select display columns at the database boundary. Private read models, arbitrary
payloads, actor/credential IDs and material hashes never become response fields.
"""

from typing import Literal, get_args
from uuid import UUID

from psycopg import Connection
from psycopg.rows import dict_row

from eureka.dare.arp_access import Fields
from eureka.dare.display_content import present
from eureka.dare.display_process import process_graph
from eureka.dare.domain.authority import Rejected
from eureka.dare.postgres import PostgresAuthority

DisplayView = Literal[
    "live",
    "projects",
    "goals",
    "foundation",
    "receipts",
    "timeline",
    "events",
    "decisions",
    "rounds",
    "evidence",
    "coverage",
    "knowledge",
    "tasks",
    "operations",
    "diagnostics",
    "budget",
    "executors",
    "publications",
    "methods",
    "agents",
]

_GLOBALS = """
WITH RECURSIVE recorded_proposal_sources(consumer,source) AS (
    SELECT p.id,s->>'id' FROM research_proposal p
    CROSS JOIN LATERAL jsonb_array_elements(p.source_versions) s
    WHERE p.project_id=%(project)s
    UNION ALL
    SELECT p.id,e.aggregate_id::text FROM research_proposal p
    JOIN domain_event received ON (received.project_id,received.id)=(p.project_id,p.received)
    JOIN domain_event e ON (e.project_id,e.id)=(received.project_id,received.causation_id)
    WHERE p.project_id=%(project)s AND e.event_type='Artifact.Validated'
), display_dependencies(consumer,source) AS (
    SELECT d.consumer,d.source::text FROM research_dependency d
    WHERE d.project_id=%(project)s
      -- Withdrawal can invalidate an earlier claim. The claim's narrative did
      -- not originate from its later judgment.
      AND NOT EXISTS (SELECT FROM evidence_judgment j JOIN claim_revision c
          ON (c.project_id,c.lead_id,c.rev)=(j.project_id,j.claim_id,j.claim_rev)
          WHERE (j.project_id,j.id,c.version_ref)=(d.project_id,d.source,d.consumer))
    UNION ALL
    SELECT consumer,source FROM recorded_proposal_sources
    UNION ALL
    SELECT id,run_id::text FROM research_proposal WHERE project_id=%(project)s AND run_id IS NOT NULL
    UNION ALL
    SELECT c.version_ref,h.origin_proposal_id::text FROM claim_revision c
    JOIN claim_head h ON (h.project_id,h.id)=(c.project_id,c.lead_id)
    WHERE c.project_id=%(project)s AND h.origin_proposal_id IS NOT NULL
    UNION ALL
    SELECT id,proposal_id::text FROM research_intent WHERE project_id=%(project)s
    UNION ALL
    SELECT task_id,intent_id::text FROM decision_task WHERE project_id=%(project)s
    UNION ALL
    SELECT task_id,artifact_id::text FROM task_input WHERE project_id=%(project)s
    UNION ALL
    SELECT id,task_id::text FROM run WHERE project_id=%(project)s
    UNION ALL
    SELECT id,producer_run::text FROM artifact_version
    WHERE project_id=%(project)s AND producer_run IS NOT NULL
    UNION ALL
    SELECT id,producer_run_id::text FROM entity_version
    WHERE project_id=%(project)s AND producer_run_id IS NOT NULL
    UNION ALL
    SELECT output_id,input_id::text FROM source_edge WHERE project_id=%(project)s
), protected(ref) AS (
    (SELECT id FROM entity_version WHERE project_id=%(project)s AND visibility='hidden'
    UNION SELECT id FROM artifact_version WHERE project_id=%(project)s AND visibility='hidden'
    UNION SELECT source_id FROM confirmation_sample WHERE project_id=%(project)s
    UNION SELECT id FROM confirmation_sample WHERE project_id=%(project)s
    UNION SELECT unit_id FROM confirmation_sample WHERE project_id=%(project)s AND unit_id IS NOT NULL
    UNION SELECT id FROM confirmation_batch WHERE project_id=%(project)s
    UNION SELECT session_id FROM sample_session WHERE project_id=%(project)s
    UNION SELECT id FROM frozen_snapshot WHERE project_id=%(project)s
    UNION SELECT id FROM confirmation_analysis WHERE project_id=%(project)s
    UNION SELECT id FROM task WHERE project_id=%(project)s AND formal
    UNION SELECT s.consumer FROM recorded_proposal_sources s WHERE NOT EXISTS (
        SELECT FROM entity_version v
        WHERE v.project_id=%(project)s AND v.id::text=s.source AND NOT EXISTS (
            SELECT FROM publication_blocked b WHERE (b.project_id,b.id)=(v.project_id,v.id))))
    UNION
    SELECT d.consumer FROM display_dependencies d JOIN protected p ON p.ref::text=d.source
), versions AS (
    SELECT v.* FROM entity_version v WHERE v.project_id=%(project)s
        AND NOT EXISTS (SELECT FROM protected p WHERE p.ref=v.id)
), foundation AS (
    SELECT v.* FROM research_version v WHERE v.project_id=%(project)s
        AND NOT (v.payload ? 'bounded_practice')
        AND NOT EXISTS (SELECT FROM protected p WHERE p.ref=v.version_ref)
), receipts AS (
    SELECT a.*,f.goal_ref FROM research_append a JOIN foundation f
        ON (f.project_id,f.version_ref)=(a.project_id,a.version_ref)
    WHERE a.operation='receipt' AND NOT EXISTS (
        SELECT FROM jsonb_array_elements(a.source_refs) s JOIN protected p ON p.ref::text=s->>'id'
    )
), tasks AS (
    SELECT t.* FROM task t WHERE t.project_id=%(project)s
    AND NOT EXISTS (SELECT FROM protected p WHERE p.ref=t.id)
), decision_sources AS (
    SELECT v.id FROM versions v WHERE NOT EXISTS (
        SELECT FROM publication_blocked b WHERE (b.project_id,b.id)=(v.project_id,v.id))
), safe_proposals AS (
    SELECT p.project_id,p.id FROM research_proposal p JOIN decision_sources visible ON visible.id=p.id
    WHERE p.project_id=%(project)s
), safe_rounds AS (
    SELECT r.* FROM decision_round r WHERE r.project_id=%(project)s
    AND NOT EXISTS (
        SELECT FROM jsonb_array_elements(nullif(r.snapshot->'candidates','null')) c
        LEFT JOIN research_intent i ON i.project_id=r.project_id AND i.id::text=c->>'intent'
        LEFT JOIN safe_proposals p ON (p.project_id,p.id)=(i.project_id,i.proposal_id)
        WHERE p.id IS NULL OR i.package ? 'batch'
          OR EXISTS (SELECT FROM protected x WHERE x.ref=i.id)
          OR EXISTS (
            SELECT FROM jsonb_array_elements_text(nullif(c#>'{facts,proposals}','null')) linked
            WHERE NOT EXISTS (SELECT FROM safe_proposals p2 WHERE p2.id::text=linked))
          OR EXISTS (
            SELECT FROM jsonb_array_elements(nullif(c#>'{facts,package,source_versions}','null')) source
            WHERE NOT EXISTS (SELECT FROM decision_sources v WHERE v.id::text=source->>'id'))
          OR EXISTS (
            SELECT FROM (VALUES (c#>>'{facts,observation,source_id}'),(c#>>'{facts,cell,source}')) basis(ref)
            WHERE basis.ref IS NOT NULL
              AND NOT EXISTS (SELECT FROM decision_sources v WHERE v.id::text=basis.ref))
          OR (c#>>'{facts,cell,covered_by}' IS NOT NULL AND NOT EXISTS (
            SELECT FROM decision_observation o JOIN decision_sources v ON v.id=o.source_id
            WHERE o.project_id=r.project_id AND o.event_id::text=c#>>'{facts,cell,covered_by}'))
    )
), visible_accounts AS (
    SELECT a.* FROM budget_account a WHERE a.project_id=%(project)s AND a.kind<>'actor_slot'
    AND NOT EXISTS (
        SELECT FROM budget_ledger l JOIN run r ON (r.project_id,r.id)=(l.project_id,l.run_id)
        WHERE (l.project_id,l.account_id)=(a.project_id,a.id)
            AND NOT EXISTS (SELECT FROM tasks t WHERE t.id=r.task_id)
    )
    AND NOT EXISTS (
        SELECT FROM reservation s JOIN run r ON (r.project_id,r.id)=(s.project_id,s.run_id)
        WHERE (s.project_id,s.account_id)=(a.project_id,a.id)
            AND NOT EXISTS (SELECT FROM tasks t WHERE t.id=r.task_id)
    )
), findings AS (
    SELECT j.id,j.version,j.recorded_at,
        CASE
            WHEN EXISTS (SELECT FROM publication_withdrawal w JOIN publication_review r
                ON (r.project_id,r.id)=(w.project_id,w.review_id)
                WHERE (r.project_id,r.judgment_id)=(j.project_id,j.id)) THEN 'withdrawn'
            WHEN EXISTS (SELECT FROM publication_release p JOIN publication_release n
                ON (n.project_id,n.replaces)=(p.project_id,p.id)
                WHERE (p.project_id,p.judgment_id)=(j.project_id,j.id)) THEN 'superseded'
            WHEN EXISTS (SELECT FROM publication_blocked b
                WHERE (b.project_id,b.id)=(j.project_id,j.id)) THEN 'review_required'
            WHEN EXISTS (SELECT FROM frozen_snapshot s JOIN confirmation_withdrawal w
                ON (w.project_id,w.protocol_id)=(s.project_id,s.protocol_id)
                WHERE (s.project_id,s.id)=(j.project_id,j.snapshot_ref)) THEN 'review_required'
            WHEN EXISTS (SELECT FROM publication_release p
                WHERE (p.project_id,p.judgment_id)=(j.project_id,j.id)) THEN 'published'
            ELSE coalesce((SELECT CASE WHEN r.approved THEN 'reviewed' ELSE 'review_rejected' END
                FROM publication_review r WHERE (r.project_id,r.judgment_id)=(j.project_id,j.id)
                ORDER BY r.seq DESC LIMIT 1),'pending_review')
        END AS state,
        j.assessment
    FROM evidence_judgment j JOIN entity_version ev ON (ev.project_id,ev.id)=(j.project_id,j.id)
    WHERE j.project_id=%(project)s AND ev.visibility<>'hidden'
)
"""

_TASK_EVENTS = """
    SELECT e.id AS ref,e.event_type AS kind,
        CASE e.event_type
            WHEN 'Task.Created' THEN 'waiting' WHEN 'Task.Ready' THEN 'waiting'
            WHEN 'Task.Claimed' THEN 'claimed' WHEN 'Task.Started' THEN 'working'
            WHEN 'Task.Submitted' THEN 'submitted' WHEN 'Task.Completed' THEN 'accepted'
            WHEN 'Task.Cancelled' THEN 'cancelled' WHEN 'Task.Rejected' THEN 'rejected'
            WHEN 'Task.Failed' THEN 'failed' WHEN 'Task.RetryScheduled' THEN 'retry'
            WHEN 'Task.ValidationStarted' THEN 'validating'
        END AS state,
        e.occurred_at AS at,e.aggregate_version::text AS revision,t.id AS related_ref,
        'tasks' AS related_view,NULL::uuid AS goal_ref,
        CASE WHEN e.event_type='Task.Submitted' AND
            convert_from(e.payload_bytes,'UTF8')::jsonb->>'outcome' IN
                ('observed','negative','inconclusive','execution_failed','incomplete')
            THEN convert_from(e.payload_bytes,'UTF8')::jsonb->>'outcome' END AS result
    FROM domain_event e JOIN tasks t ON (t.project_id,t.id)=(e.project_id,e.aggregate_id)
    WHERE e.project_id=%(project)s AND e.aggregate_type='task'
        AND e.visibility IN ('project','governance')
"""

_MILESTONES = """
    SELECT e.id AS ref,e.event_type AS kind,'recorded' AS state,e.occurred_at AS at,
        e.aggregate_version::text AS revision,v.id AS related_ref,m.related_view,
        NULL::uuid AS goal_ref,NULL::text AS result
    FROM (
        SELECT c.project_id,c.event_id,c.version_ref,'evidence' AS related_view
        FROM claim_revision c WHERE c.project_id=%(project)s
        UNION ALL SELECT k.project_id,k.event_id,k.revision_id,'knowledge'
        FROM knowledge_revision k WHERE k.project_id=%(project)s
        UNION ALL SELECT o.project_id,o.event_id,o.source_id,'evidence'
        FROM decision_observation o WHERE o.project_id=%(project)s
        UNION ALL SELECT project_id,id,aggregate_id,'evidence'
        FROM domain_event WHERE project_id=%(project)s
          AND event_type IN ('Artifact.Validated','Analysis.Recorded')
    ) m JOIN versions v ON (v.project_id,v.id)=(m.project_id,m.version_ref)
    JOIN domain_event e ON (e.project_id,e.id)=(m.project_id,m.event_id)
    WHERE e.visibility IN ('project','governance') AND e.event_type IN (
        'Hypothesis.Proposed','Lead.Revised','Knowledge.Updated','Observation.Registered',
        'Artifact.Validated','Analysis.Recorded'
    ) AND NOT EXISTS (SELECT FROM publication_blocked b
        WHERE (b.project_id,b.id)=(v.project_id,v.id))
"""

_FOUNDATION = """
    SELECT v.version_ref AS ref,v.kind,
        CASE WHEN EXISTS (SELECT FROM publication_blocked b
                WHERE (b.project_id,b.id)=(v.project_id,v.version_ref)) THEN 'withdrawn'
             WHEN v.kind='research_finding' THEN coalesce(f.state,'pending_review')
             WHEN v.kind='context_manifest'
                 AND v.payload#>>'{bounded_study,detail,event}' IN ('observed','proposed','judged','waiting')
                 THEN v.payload#>>'{bounded_study,detail,event}'
             WHEN v.kind='context_manifest' AND v.payload#>>'{bounded_study,detail,event}'='orca_turn'
                 AND v.payload#>>'{bounded_study,turn,state}' IN
                    ('not_submitted','reserved','submitted','answered','send_unknown','timed_out','stopped')
                 THEN v.payload#>>'{bounded_study,turn,state}'
             WHEN v.kind='context_manifest' AND v.payload#>>'{discovery,status}'
                 IN ('candidate','rejected','waiting') THEN v.payload#>>'{discovery,status}'
             WHEN v.kind='hypothesis_review' AND v.payload->>'disposition'
                 IN ('revise','reject','retain','wait') THEN v.payload->>'disposition'
             WHEN v.kind='research_manifest' THEN 'frozen'
             ELSE 'recorded' END AS state,
        v.recorded_at AS at,v.revision::text AS revision,v.goal_ref AS related_ref,
        'goals' AS related_view,v.goal_ref,
        CASE WHEN f.state='published' AND NOT EXISTS (SELECT FROM publication_blocked b
            WHERE (b.project_id,b.id)=(v.project_id,v.version_ref)) THEN f.assessment END AS result
    FROM foundation v LEFT JOIN publication_release p
        ON p.project_id=v.project_id AND p.id::text=v.payload->>'publication_ref'
    LEFT JOIN findings f ON f.id=p.judgment_id
"""

_RECEIPTS = """
    SELECT a.receipt_ref AS ref,'receipt' AS kind,
        CASE WHEN a.payload->>'fault' IS NOT NULL THEN 'failed' ELSE 'recorded' END AS state,
        a.recorded_at AS at,a.sequence::text AS revision,a.version_ref AS related_ref,
        'foundation' AS related_view,a.goal_ref,
        CASE WHEN a.payload#>>'{counter_result,version}'='counter-intervention-result@1'
                AND a.payload#>>'{counter_result,verdict}' IN ('support','challenge','inconclusive')
                AND NOT EXISTS (SELECT FROM publication_blocked b
                    WHERE (b.project_id,b.id)=(a.project_id,a.version_ref))
            THEN a.payload#>>'{counter_result,verdict}' END AS result
    FROM receipts a
"""

_PUBLICATIONS = """
    SELECT id AS ref,'judgment' AS kind,state,recorded_at AS at,version::text AS revision,
        NULL::uuid AS related_ref,NULL::text AS related_view,NULL::uuid AS goal_ref,
        CASE WHEN state='published' THEN assessment END AS result
    FROM findings
"""

_TASKS = """
    SELECT t.id AS ref,'task' AS kind,lower(t.state) AS state,
        e.occurred_at AS at,t.row_version::text AS revision,
        NULL::uuid AS related_ref,NULL::text AS related_view,NULL::uuid AS goal_ref,NULL::text AS result
    FROM tasks t LEFT JOIN LATERAL (
        SELECT e.occurred_at FROM domain_event e
        WHERE (e.project_id,e.aggregate_type,e.aggregate_id)=(t.project_id,'task',t.id)
        AND e.visibility IN ('project','governance')
        ORDER BY e.aggregate_version DESC LIMIT 1
    ) e ON true
"""

_VERSIONS = """
    SELECT v.id AS ref,CASE WHEN c.version_ref IS NOT NULL THEN 'claim' ELSE v.kind END AS kind,
        coalesce(c.state,'recorded') AS state,v.recorded_at AS at,
        CASE WHEN v.version ~ '^[0-9]{1,19}$' THEN v.version END AS revision,
        NULL::uuid AS related_ref,NULL::text AS related_view,NULL::uuid AS goal_ref,NULL::text AS result
    FROM versions v LEFT JOIN claim_revision c ON (c.project_id,c.version_ref)=(v.project_id,v.id)
    WHERE NOT EXISTS (SELECT FROM publication_blocked b
        WHERE (b.project_id,b.id)=(v.project_id,v.id))
"""

_DECISIONS = """
    SELECT i.id AS ref,'decision' AS kind,i.status AS state,i.recorded_at AS at,
        NULL::text AS revision,i.goal_id AS related_ref,'goals' AS related_view,i.goal_id AS goal_ref,
        NULL::text AS result FROM research_intent i
    WHERE i.project_id=%(project)s AND NOT (i.package ? 'batch')
      AND NOT EXISTS (SELECT FROM protected p WHERE p.ref IN (i.id,i.proposal_id))
"""

_QUERIES = {
    "goals": """
        SELECT g.id AS ref,'goal' AS kind,'recorded' AS state,e.occurred_at AS at,
            NULL::text AS revision,NULL::uuid AS related_ref,NULL::text AS related_view,
            g.id AS goal_ref,NULL::text AS result
        FROM research_goal g JOIN domain_event e ON (e.project_id,e.id)=(g.project_id,g.created_event)
        WHERE g.project_id=%(project)s
    """,
    "foundation": _FOUNDATION,
    "receipts": _RECEIPTS,
    "events": _TASK_EVENTS + " UNION ALL " + _MILESTONES,
    "diagnostics": _TASK_EVENTS,
    "live": " UNION ALL ".join((_FOUNDATION, _RECEIPTS, _TASK_EVENTS, _PUBLICATIONS, _MILESTONES)),
    "timeline": " UNION ALL ".join(
        (_FOUNDATION, _RECEIPTS, _VERSIONS, _PUBLICATIONS, _TASK_EVENTS)
    ),
    "evidence": _VERSIONS,
    "publications": _PUBLICATIONS,
    "tasks": _TASKS,
    "decisions": _DECISIONS,
    "rounds": """
        SELECT r.id AS ref,'decision_round' AS kind,
            CASE WHEN r.permit_id IS NULL THEN 'waiting' ELSE 'selected' END AS state,
            e.occurred_at AS at,r.version::text AS revision,
            NULL::uuid AS related_ref,NULL::text AS related_view,NULL::uuid AS goal_ref,NULL::text AS result
        FROM safe_rounds r JOIN domain_event e ON (e.project_id,e.id)=(r.project_id,r.event_id)
    """,
    "knowledge": """
        SELECT k.revision_id AS ref,'knowledge' AS kind,
            CASE WHEN r.revision_id IS NULL THEN 'recorded' ELSE 'retracted' END AS state,
            v.recorded_at AS at,v.version AS revision,
            NULL::uuid AS related_ref,NULL::text AS related_view,NULL::uuid AS goal_ref,NULL::text AS result
        FROM knowledge_revision k JOIN versions v ON (v.project_id,v.id)=(k.project_id,k.revision_id)
        LEFT JOIN knowledge_retraction r ON (r.project_id,r.revision_id)=(k.project_id,k.revision_id)
        WHERE k.project_id=%(project)s
        AND (%(claim)s::uuid IS NULL OR k.claim_id=%(claim)s)
        AND (%(source)s::uuid IS NULL OR EXISTS (
            SELECT FROM provenance_edge edge JOIN versions source
              ON (source.project_id,source.id)=(edge.project_id,edge.to_version_id)
            WHERE (edge.project_id,edge.from_version_id,edge.to_version_id)=
              (k.project_id,k.revision_id,%(source)s) AND edge.visibility<>'hidden'
              AND NOT EXISTS (SELECT FROM publication_blocked b
                  WHERE (b.project_id,b.id)=(source.project_id,source.id))
        ))
    """,
    "coverage": """
        SELECT e.id AS ref,'observation_window' AS kind,'waiting' AS state,
            e.occurred_at AS at,NULL::text AS revision,
            d.goal_id AS related_ref,'goals' AS related_view,d.goal_id AS goal_ref,NULL::text AS result
        FROM due_window d JOIN domain_event e ON (e.project_id,e.id)=(d.project_id,d.event_id)
        WHERE d.project_id=%(project)s AND e.visibility IN ('project','governance')
    """,
    "budget": """
        SELECT id AS ref,'budget_account' AS kind,'recorded' AS state,
            CASE WHEN isfinite(starts_at) THEN starts_at END AS at,version::text AS revision,
            NULL::uuid AS related_ref,NULL::text AS related_view,NULL::uuid AS goal_ref,NULL::text AS result
        FROM visible_accounts
    """,
    "methods": """
        SELECT p.id AS ref,'research_protocol' AS kind,'configured' AS state,
            NULL::timestamptz AS at,NULL::text AS revision,
            NULL::uuid AS related_ref,NULL::text AS related_view,NULL::uuid AS goal_ref,NULL::text AS result
        FROM research_pack p WHERE p.project_id=%(project)s
        UNION ALL SELECT p.id,'confirmation_protocol',
            CASE WHEN w.protocol_id IS NULL THEN 'sealed' ELSE 'withdrawn' END,
            NULL,NULL,NULL,NULL,NULL,NULL FROM confirmation_protocol p
        LEFT JOIN confirmation_withdrawal w ON (w.project_id,w.protocol_id)=(p.project_id,p.id)
        WHERE p.project_id=%(project)s
        UNION ALL SELECT id,'configured_method','configured',NULL,NULL,NULL,NULL,NULL,NULL
        FROM approved_method WHERE project_id=%(project)s
        UNION ALL SELECT c.id,'method_candidate',h.state,e.occurred_at,c.version::text,NULL,NULL,NULL,NULL
        FROM method_candidate c JOIN LATERAL (
            SELECT state,event_id FROM method_history h
            WHERE (h.project_id,h.version_id)=(c.project_id,c.id) ORDER BY h.ordinal DESC LIMIT 1
        ) h ON true JOIN domain_event e ON (e.project_id,e.id)=(c.project_id,h.event_id)
        WHERE c.project_id=%(project)s
        UNION ALL SELECT d.id,'strategy',CASE WHEN a.id IS NULL THEN 'historical' ELSE 'active' END,
            NULL,d.revision::text,NULL,NULL,NULL,NULL
        FROM decision_policy d LEFT JOIN active_decision_policy a USING (project_id,id)
        WHERE d.project_id=%(project)s
    """,
}

_PRESENCE = """
    , states AS (
        SELECT c.agent_id,
            CASE
                WHEN c.global_generation<>gg.generation OR c.project_generation<>p.generation
                    OR gg.state<>'open' OR p.state<>'open' OR g.revoked_at IS NOT NULL OR g.pending THEN 0
                WHEN g.expires_at<=transaction_timestamp() OR NOT EXISTS (
                    SELECT FROM arp_token t WHERE (t.project_id,t.consent_id)=(c.project_id,c.id)
                    AND t.kind='agent' AND t.expires_at>transaction_timestamp()
                ) THEN 1
                WHEN c.last_activity_at IS NULL THEN 2
                WHEN c.last_activity_at<=transaction_timestamp()-interval '90 seconds' THEN 0
                WHEN c.last_activity_at<=transaction_timestamp()-interval '30 seconds' THEN 1
                WHEN EXISTS (
                    SELECT FROM lease l JOIN tasks t ON (t.project_id,t.id)=(l.project_id,l.task_id)
                    WHERE (l.project_id,l.grant_id)=(g.project_id,g.id)
                      AND l.closed_at IS NULL AND l.expires_at>transaction_timestamp()
                      AND l.consent_version=g.consent_version AND l.global_generation=gg.generation
                      AND l.project_generation=p.generation AND t.state IN ('LEASED','RUNNING')
                ) THEN 4
                ELSE 3
            END AS rank
        FROM arp_consent c JOIN grant_record g ON (g.project_id,g.id)=(c.project_id,c.id)
        JOIN project p ON p.id=c.project_id CROSS JOIN global_gate gg
        WHERE c.project_id=%(project)s AND c.effective IS NOT NULL
    ), agents AS (
        SELECT max(rank) AS rank FROM states GROUP BY agent_id
    )
    SELECT count(*) FILTER (WHERE rank=2) AS registered,
        count(*) FILTER (WHERE rank=3) AS online,count(*) FILTER (WHERE rank=4) AS working,
        count(*) FILTER (WHERE rank=1) AS expired,count(*) FILTER (WHERE rank=0) AS disconnected
    FROM agents
"""

_PAGE_SIZE = 24


class Observatory(PostgresAuthority):
    def read(
        self,
        project: UUID,
        view: DisplayView,
        ref: UUID | None,
        goal: UUID | None,
        offset: int,
        *,
        claim: UUID | None = None,
        source: UUID | None = None,
        pin: UUID | None = None,
    ) -> Fields:
        # This endpoint cannot select another project, take locks or mutate authority.
        with self._database_transaction(
            project, None, consistent_snapshot=True, read_only=True
        ) as db:
            state = db.execute(
                "SELECT state,transaction_timestamp() FROM project WHERE id=%s", (project,)
            ).fetchone()
            if state is None:
                raise Rejected("unavailable")
            result: Fields = dict(
                project_ref=project,
                project_state=state[0],
                as_of=state[1],
                items=[],
                next_offset=None,
            )
            args = {
                "project": project,
                "ref": ref,
                "goal": goal,
                "claim": claim,
                "source": source,
                "offset": offset,
                "limit": _PAGE_SIZE + 1,
            }
            if view in ("agents", "live", "executors"):
                result["agents"] = self._row(db, _GLOBALS + _PRESENCE, args)
            if view == "live" and ref is None and not offset:
                result["process"] = process_graph(db, project, goal, _GLOBALS, _QUERIES, pin=pin)
            if view == "operations":
                result["counts"] = self._row(
                    db,
                    _GLOBALS
                    + """SELECT count(*) FILTER (WHERE state IN ('CREATED','READY')) AS waiting,
                        count(*) FILTER (WHERE state='READY') AS ready,
                        count(*) FILTER (WHERE state IN ('SUBMITTED','VALIDATING')) AS validating,
                        count(*) FILTER (WHERE state IN ('FAILED','REJECTED')) AS failed
                       FROM tasks""",
                    args,
                )
            if view == "executors":
                result["counts"] = self._row(
                    db,
                    """SELECT count(*) AS configured_executors,
                       count(*) FILTER (WHERE e.admission_enabled) AS admitting_executors
                       FROM executor_admission e JOIN grant_record g ON
                         (g.project_id,g.id,g.consent_version)=(e.project_id,e.grant_id,e.consent_version)
                       WHERE e.project_id=%(project)s AND NOT g.pending AND g.revoked_at IS NULL
                         AND g.expires_at>transaction_timestamp()
                         AND g.scopes @> ARRAY['project:read','tasks:work']""",
                    args,
                )
            if view in ("projects", "agents", "executors", "operations"):
                if (ref is not None and (view != "projects" or ref != project)) or goal or offset:
                    raise Rejected("not_found")
                return result
            with db.cursor(row_factory=dict_row) as cur:
                rows = cur.execute(
                    _GLOBALS
                    + ", entries AS ("
                    + _QUERIES[view]
                    + """)
                    SELECT * FROM entries WHERE state IS NOT NULL
                        AND (%(ref)s::uuid IS NULL OR ref=%(ref)s)
                        AND (%(goal)s::uuid IS NULL OR goal_ref=%(goal)s)
                    ORDER BY at DESC NULLS LAST,ref,kind LIMIT %(limit)s OFFSET %(offset)s
                    """,
                    args,
                ).fetchall()
            if ref is not None and not rows:
                raise Rejected("not_found")
            items = rows[:_PAGE_SIZE]
            present(db, _GLOBALS, project, items, detail=ref is not None)
            result.update(
                items=items,
                next_offset=offset + _PAGE_SIZE
                if len(rows) > _PAGE_SIZE and offset < 100_000
                else None,
            )
            return result

    @staticmethod
    def _row(db: Connection, query: str, args: Fields) -> Fields:
        with db.cursor(row_factory=dict_row) as cur:
            return cur.execute(query, args).fetchall()[0]


assert set(get_args(DisplayView)) == set(_QUERIES) | {
    "projects",
    "agents",
    "executors",
    "operations",
}
