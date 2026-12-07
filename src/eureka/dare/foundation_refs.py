"""Resolve exact project-local dependencies before a research version can be used."""

from collections.abc import Iterable
from uuid import UUID

from psycopg import Connection

from eureka.dare.domain.authority import CommandContext, Rejected
from eureka.dare.postgres import _one
from eureka.dare.postgres_research import _sources
from eureka.dare.research_foundation import (
    REQUIRED_LINKS,
    ContextManifest,
    EvidenceProfile,
    KnowledgeInput,
    Program,
    ResearchDraft,
    ResearchFinding,
    ResearchManifest,
    ResearchUnit,
)


def checked_sources(
    db: Connection, ctx: CommandContext, ids: Iterable[UUID]
) -> list[dict[str, str]]:
    return _sources(db, ctx, tuple(dict.fromkeys(ids)))


def readable(db: Connection, ctx: CommandContext, ids: Iterable[UUID]) -> bool:
    try:
        checked_sources(db, ctx, ids)
    except Rejected as err:
        if str(err) != "material_scope":
            raise
        return False
    return True


def require_visible_goal(db: Connection, ctx: CommandContext, goal: UUID) -> None:
    sources = db.execute(
        "SELECT DISTINCT source_id FROM planned_window WHERE (project_id,goal_id)=(%s,%s)",
        (ctx.project, goal),
    ).fetchall()
    if not any(readable(db, ctx, [source]) for (source,) in sources):
        raise Rejected("material_scope")


def version_ancestry(db: Connection, ctx: CommandContext, ref: UUID) -> tuple[bool, list[UUID]]:
    (goal,) = _one(
        db.execute(
            "SELECT goal_ref FROM research_version WHERE (project_id,version_ref)=(%s,%s)",
            (ctx.project, ref),
        )
    )
    require_visible_goal(db, ctx, goal)
    return ancestors(db, ctx.project, ref)


def ancestors(db: Connection, project: UUID, ref: UUID) -> tuple[bool, list[UUID]]:
    """Withdrawal of an exact dependency invalidates subsequent use of its descendants."""
    return _one(
        db.execute(
            """
        WITH RECURSIVE chain AS (
            SELECT v.* FROM research_version v WHERE (project_id,version_ref)=(%s,%s)
            UNION
            SELECT parent.* FROM chain c CROSS JOIN LATERAL jsonb_array_elements(c.links) link
            JOIN research_version parent ON parent.project_id=%s
                AND parent.version_ref=(link->>'version_ref')::uuid
        )
        SELECT EXISTS(SELECT FROM publication_blocked WHERE (project_id,id)=(%s,%s)),
            coalesce(array_agg(DISTINCT (s->>'id')::uuid) FILTER (WHERE s IS NOT NULL),'{}'::uuid[])
        FROM chain c LEFT JOIN LATERAL jsonb_array_elements(c.source_refs) s ON true
    """,
            (project, ref, project, project, ref),
        )
    )


def _entity_sources(db: Connection, project: UUID, refs: list[UUID]) -> list[UUID]:
    # Include the material ancestry of linked historical records in the authorization closure.
    rows = db.execute(
        """
        WITH RECURSIVE origins(id) AS (
            SELECT unnest(%s::uuid[]) UNION
            SELECT e.to_version_id FROM origins o JOIN provenance_edge e
                ON e.project_id=%s AND e.from_version_id=o.id
        )
        SELECT v.id,v.kind,v.visibility FROM origins o JOIN entity_version v
            ON (v.project_id,v.id)=(%s,o.id)
    """,
        (refs, project, project),
    ).fetchall()
    if any(visibility == "hidden" for _, _, visibility in rows):
        raise Rejected("material_scope")
    return [ref for ref, kind, _ in rows if kind == "artifact"]


def discovery_knowledge(
    db: Connection, ctx: CommandContext, goal: UUID, refs: tuple[UUID, ...]
) -> tuple[list[KnowledgeInput], list[UUID]]:
    """Only project-public, unretracted exact knowledge and its permitted ancestry."""
    if not refs:
        return [], []
    rows = db.execute(
        """SELECT k.revision_id,k.scope,k.summary FROM knowledge_revision k JOIN claim_head h
        ON (h.project_id,h.id)=(k.project_id,k.claim_id)
        WHERE (k.project_id,h.goal_id)=(%s,%s) AND k.revision_id=ANY(%s)
        AND k.visibility='public' AND NOT EXISTS (SELECT FROM knowledge_retraction r
        WHERE (r.project_id,r.revision_id)=(k.project_id,k.revision_id))
        AND NOT EXISTS (SELECT FROM publication_blocked b
        WHERE (b.project_id,b.id)=(k.project_id,k.revision_id)) ORDER BY k.revision_id""",
        (ctx.project, goal, list(refs)),
    ).fetchall()
    if len(rows) != len(refs):
        raise Rejected("material_scope")
    # A judgment's bound research manifest and the manifest's sources are separate from provenance_edge.
    closure = db.execute(
        """WITH RECURSIVE origins(id) AS (
            SELECT unnest(%(refs)s::uuid[]) UNION
            SELECT d.source FROM origins o JOIN research_dependency d
            ON (d.project_id,d.consumer)=(%(project)s,o.id))
        SELECT a.id,v.visibility FROM origins o
        LEFT JOIN artifact_version a ON (a.project_id,a.id)=(%(project)s,o.id)
        LEFT JOIN entity_version v ON (v.project_id,v.id)=(%(project)s,o.id)
        ORDER BY o.id""",
        dict(project=ctx.project, refs=list(refs)),
    ).fetchall()
    if any(visibility == "hidden" for _, visibility in closure):
        raise Rejected("material_scope")
    sources = [artifact for artifact, _ in closure if artifact is not None]
    checked_sources(db, ctx, sources)
    return [
        KnowledgeInput(revision_ref=ref, scope=scope, summary=summary)
        for ref, scope, summary in rows
    ], sources


def discovery_method(db: Connection, project: UUID, goal: UUID, method: UUID | None) -> bool:
    return (
        db.execute(
            """SELECT 1 FROM approved_method a JOIN project cur ON (cur.id,cur.policy_id)=(a.project_id,a.policy_id)
        JOIN research_goal g ON g.project_id=a.project_id
        JOIN research_pack p ON (p.project_id,p.id)=(g.project_id,g.pack_id)
        JOIN research_template t ON (t.project_id,t.policy_id,t.method_id)=(a.project_id,p.policy_id,a.id)
        AND (t.task_type,t.protocol,t.phase,t.output_schema)=(p.baseline_type,a.protocol,a.phase,a.output_schema)
        WHERE (a.project_id,a.id,g.id)=(%s,%s,%s)
        AND (a.protocol,a.phase,a.output_schema)=(p.protocol,'pilot',p.output_schema)""",
            (project, method, goal),
        ).fetchone()
        is not None
    )


def validate_draft(
    db: Connection, ctx: CommandContext, draft: ResearchDraft
) -> tuple[list[dict[str, str]], UUID | None]:
    payload = draft.payload
    claim_version: UUID | None = None
    project = ctx.project
    goal = draft.goal_ref
    goal_event, goal_title = _one(
        db.execute(
            "SELECT created_event,question FROM research_goal WHERE (project_id,id)=(%s,%s)",
            (project, goal),
        )
    )
    require_visible_goal(db, ctx, goal)
    ids = list(draft.source_refs)
    if len(set(ids)) != len(ids) or len({link.version_ref for link in draft.links}) != len(
        draft.links
    ):
        raise Rejected("duplicate_reference")
    roles = {link.role for link in draft.links}
    if not REQUIRED_LINKS[payload.kind] <= roles or (isinstance(payload, Program) and draft.links):
        raise Rejected("missing_dependency")
    for link in draft.links:
        (practice,) = _one(
            db.execute(
                """SELECT payload ? 'bounded_practice' FROM research_version
                WHERE (project_id,goal_ref,kind,version_ref)=(%s,%s,%s,%s)""",
                (project, goal, link.role, link.version_ref),
            )
        )
        if practice and not (isinstance(payload, ContextManifest) and payload.bounded_practice):
            raise Rejected("practice_dependency_forbidden")
        withdrawn, inherited = ancestors(db, project, link.version_ref)
        if withdrawn:
            raise Rejected("withdrawn_reference")
        ids.extend(inherited)
    entities: list[UUID] = []
    if isinstance(payload, ContextManifest) and payload.discovery:
        if payload.discovery.method_ref and not discovery_method(
            db, project, goal, payload.discovery.method_ref
        ):
            raise Rejected("method_unavailable")
        _, knowledge_sources = discovery_knowledge(
            db, ctx, goal, payload.discovery.knowledge_versions
        )
        ids.extend(knowledge_sources)
    if isinstance(payload, Program):
        if draft.record_id != goal:
            raise Rejected("invalid_program")
        if payload.goal_event_ref is not None and (
            payload.goal_event_ref != goal_event
            or payload.category != "primary"
            or payload.account_refs
            or payload.scope != goal_title.strip()
            or draft.source_refs
            or ctx.expected_version != 0
        ):
            raise Rejected("invalid_program_root")
        for account in payload.account_refs:
            _one(
                db.execute(
                    "SELECT 1 FROM budget_account WHERE project_id=%s AND id=%s", (project, account)
                )
            )
    if isinstance(payload, ResearchUnit):
        for intent in payload.intent_refs:
            (package,) = _one(
                db.execute(
                    "SELECT package FROM research_intent WHERE (project_id,goal_id,id)=(%s,%s,%s)",
                    (project, goal, intent),
                )
            )
            ids.extend(UUID(source["id"]) for source in package.get("source_versions", []))
    if isinstance(payload, ContextManifest) and payload.event_ref != goal_event:
        (versions,) = _one(
            db.execute(
                """
            SELECT p.source_versions FROM research_proposal p
            WHERE (p.project_id,p.goal_id)=(%s,%s) AND %s IN (p.received,p.decided)""",
                (project, goal, payload.event_ref),
            )
        )
        ids.extend(UUID(source["id"]) for source in versions)
    if isinstance(payload, EvidenceProfile):
        ver, claim_scope = _one(
            db.execute(
                """SELECT r.version_ref,r.scope FROM claim_head h JOIN claim_revision r
            ON (r.project_id,r.lead_id,r.rev)=(h.project_id,h.id,h.current_rev)
            WHERE (h.project_id,h.goal_id,h.id)=(%s,%s,%s) AND h.visibility<>'hidden'""",
                (project, goal, payload.claim_ref),
            )
        )
        if payload.scope != claim_scope:
            raise Rejected("claim_scope_mismatch")
        if payload.claim_version_ref is not None and payload.claim_version_ref != ver:
            raise Rejected("claim_version_mismatch")
        claim_version = ver
        entities.append(ver)
    if isinstance(payload, ResearchManifest):
        if not {payload.code.artifact_ref, *payload.data_versions} <= set(draft.source_refs):
            raise Rejected("material_scope")
        if payload.snapshot_ref is not None:
            _one(
                db.execute(
                    """SELECT 1 FROM frozen_snapshot f JOIN research_intent i
                ON (i.project_id,i.id)=(f.project_id,f.basis_id)
                WHERE (f.project_id,i.goal_id,f.id)=(%s,%s,%s) AND NOT EXISTS (
                   SELECT FROM confirmation_batch b WHERE (b.project_id,b.snapshot_id)=(f.project_id,f.id))""",
                    (project, goal, payload.snapshot_ref),
                )
            )
            entities.append(payload.snapshot_ref)
    if isinstance(payload, ResearchFinding):
        for ref, query in (
            (
                payload.claim_version_ref,
                """SELECT 1 FROM claim_revision r JOIN claim_head h
                ON (h.project_id,h.id)=(r.project_id,r.lead_id) WHERE
                (r.project_id,h.goal_id,r.version_ref)=(%s,%s,%s)""",
            ),
            (
                payload.knowledge_version_ref,
                """SELECT 1 FROM knowledge_revision r JOIN claim_head h
                ON (h.project_id,h.id)=(r.project_id,r.claim_id) WHERE
                (r.project_id,h.goal_id,r.revision_id)=(%s,%s,%s) AND NOT EXISTS (
                SELECT FROM knowledge_retraction w WHERE (w.project_id,w.revision_id)=(r.project_id,r.revision_id))""",
            ),
            (
                payload.analysis_ref,
                """SELECT 1 FROM entity_version a JOIN frozen_snapshot f
                ON f.project_id=a.project_id AND f.id=(a.metadata->>'snapshot_id')::uuid JOIN research_intent i
                ON (i.project_id,i.id)=(f.project_id,f.basis_id) WHERE a.kind='analysis'
                AND (a.project_id,i.goal_id,a.id)=(%s,%s,%s)""",
            ),
        ):
            if ref is not None:
                _one(db.execute(query, (project, goal, ref)))
                entities.append(ref)
        if payload.publication_ref is not None:
            (judgment,) = _one(
                db.execute(
                    """SELECT j.id FROM publication_release r JOIN evidence_judgment j
                ON (j.project_id,j.id)=(r.project_id,r.judgment_id) JOIN claim_head h
                ON (h.project_id,h.id)=(j.project_id,j.claim_id) WHERE
                (r.project_id,h.goal_id,r.id)=(%s,%s,%s)""",
                    (project, goal, payload.publication_ref),
                )
            )
            entities.append(judgment)
    if db.execute(
        "SELECT FROM publication_blocked WHERE project_id=%s AND id=ANY(%s) LIMIT 1",
        (project, entities),
    ).fetchone():
        raise Rejected("withdrawn_reference")
    ids.extend(_entity_sources(db, project, entities))
    return checked_sources(db, ctx, ids), claim_version
