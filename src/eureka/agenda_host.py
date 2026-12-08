"""Private DARE composition of frozen discovery inputs, replay and direction selection."""

from dataclasses import dataclass, replace
from typing import Literal
from uuid import UUID, uuid5

from psycopg import Connection

from eureka.agenda import AgendaInput, AgendaRequest, Replay, ReplayProposer, VisibleMaterial
from eureka.dare.agenda_contracts import AgendaAnswer, AgendaAudit, Direction, ReplayOrigin
from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.domain.decision import Candidate, choose
from eureka.dare.foundation_refs import ancestors, checked_sources, readable
from eureka.dare.postgres import _authorize, _clock, _one, _retry_contention
from eureka.dare.postgres_decision_pool import _resources, policy_pool
from eureka.dare.postgres_research import _goal, _pack
from eureka.dare.research_foundation import (
    ContextManifest,
    HypothesisReview,
    Link,
    MechanismHypothesis,
    Payload,
    Prediction,
    Program,
    ResearchDraft,
    ResearchUnit,
)
from eureka.discovery_host import DiscoveryHost, DiscoveryRequest, _parse, _VersionCommands
from eureka.hypothesis_engine import SourceRef
from eureka.proposer import ResearchProposer


def _public_sources(db: Connection, ctx: CommandContext, ids: tuple[UUID, ...]) -> None:
    # A readable public object can itself descend from restricted or withdrawn material.
    # Follow both material and research ancestry before exposing any content.
    unsafe = db.execute(
        """WITH RECURSIVE lineage(id) AS (
        SELECT unnest(%(sources)s::uuid[]) UNION SELECT edges.id FROM lineage l
        CROSS JOIN LATERAL (SELECT to_version_id AS id FROM provenance_edge
          WHERE (project_id,from_version_id)=(%(project)s,l.id)
          UNION SELECT input_id FROM source_edge WHERE (project_id,output_id)=(%(project)s,l.id)
          UNION SELECT source FROM research_dependency WHERE
          (project_id,consumer)=(%(project)s,l.id)) edges)
        SELECT 1 FROM lineage l WHERE EXISTS (SELECT FROM entity_version e
          WHERE (e.project_id,e.id)=(%(project)s,l.id) AND visibility<>'public')
        OR EXISTS (SELECT FROM artifact_version a WHERE (a.project_id,a.id)=(%(project)s,l.id)
          AND visibility<>'public')
        OR EXISTS (SELECT FROM confirmation_sample sample WHERE
          sample.project_id=%(project)s AND sample.source_id=l.id)
        OR EXISTS (SELECT FROM publication_blocked b WHERE
          (b.project_id,b.id)=(%(project)s,l.id)) LIMIT 1""",
        dict(sources=list(ids), project=ctx.project),
    ).fetchone()
    if unsafe:
        raise Rejected("material_scope")


def _context(
    db: Connection,
    ctx: CommandContext,
    policy: UUID,
    spec: AgendaRequest,
    materials: tuple[VisibleMaterial, ...],
) -> tuple[AgendaInput, UUID]:
    _, title, pack_id, event, head = _goal(db, ctx, spec.goal)
    if head.state != "active":
        raise Rejected("workflow_inactive")
    pack = _pack(db, ctx.project, pack_id, policy)
    versions = checked_sources(db, ctx, spec.sources)
    if versions != [m.source.model_dump(mode="json") for m in materials]:
        raise Rejected("source_version_mismatch")
    _public_sources(db, ctx, spec.sources)
    methods = db.execute(
        """SELECT a.id,t.task_type FROM research_template t JOIN approved_method a
        ON (a.project_id,a.id,a.policy_id,a.protocol,a.phase,a.output_schema)=
        (t.project_id,t.method_id,t.policy_id,t.protocol,t.phase,t.output_schema)
        WHERE (t.project_id,t.policy_id,t.protocol,t.phase,t.output_schema)=(%s,%s,%s,'pilot',%s)
        ORDER BY a.id LIMIT 65""",
        (ctx.project, policy, pack.protocol, pack.output_schema),
    ).fetchall()
    if len(methods) > 64:
        raise Rejected("agenda_method_limit")
    # Pack caps constrain one execution step. A direction can require several steps.
    # The final selection also checks live unheld balances via the Decision Pool.
    envelope: dict[str, int] = dict(
        db.execute(
            """SELECT unit_ref,min(limit_units) FROM budget_account
        WHERE project_id=%s AND scope_ref=project_id AND kind='resource' AND unit_ref=ANY(%s)
        AND starts_at<=statement_timestamp() AND statement_timestamp()<ends_at
        GROUP BY unit_ref HAVING count(*)=1""",
            (ctx.project, list(pack.caps)),
        ).fetchall()
    )
    return AgendaInput(
        request_ref=uuid5(ctx.actor, "agenda/" + str(ctx.command_id)),
        mission=title,
        sources=materials,
        approved_methods=dict(methods),
        resource_caps={unit: envelope.get(unit, 0) for unit in pack.caps},
        per_step_resource_caps=pack.caps,
        max_seconds=pack.max_seconds,
    ), event


class _Records:
    def __init__(self, db: Connection, ctx: CommandContext, spec: AgendaRequest, run: UUID):
        self.db, self.ctx, self.spec, self.run = db, ctx, spec, run

    def write(
        self,
        label: str,
        payload: Payload,
        links: tuple[Link, ...],
        *,
        root: bool = False,
        revision: int = 1,
    ) -> Link:
        record = self.spec.goal if root else uuid5(self.run, label)
        draft = ResearchDraft(
            goal_ref=self.spec.goal,
            record_id=record,
            payload=payload,
            links=links,
            source_refs=() if root else self.spec.sources,
        )
        cmd = replace(
            self.ctx,
            expected_version=revision - 1,
            command_id=uuid5(self.run, f"{label}/{revision}"),
        )
        ref = _VersionCommands(self.db)._record(cmd, draft, "record_agenda")
        return Link(role=payload.kind, version_ref=ref)

    def manifest(
        self, audit: AgendaAudit, event: UUID, mission: str, links: tuple[Link, ...], revision: int
    ) -> Link:
        return self.write(
            "manifest",
            ContextManifest(
                event_ref=event,
                retrieved_at=_clock(self.db),
                query=mission,
                counterexamples=(),
                inclusion="Exact project-public pilot observation versions",
                exclusion="Restricted, hidden, withdrawn and unrelated material",
                visible_summary=audit.reason,
                exposure="Local development replay",
                limit=8,
                agenda=audit,
            ),
            links,
            revision=revision,
        )


def _normalize(value: str) -> str:
    return " ".join(value.casefold().split())


def _retained_questions(
    db: Connection, ctx: CommandContext, goal: UUID, candidates: tuple[Direction, ...]
) -> set[str]:
    rows = db.execute(
        """SELECT r.version_ref,u.payload->>'question' FROM research_version u
        JOIN research_version h ON (h.project_id,h.goal_ref,h.kind)=
          (u.project_id,u.goal_ref,'mechanism_hypothesis')
          AND h.links @> jsonb_build_array(jsonb_build_object('version_ref',u.version_ref))
        JOIN research_version r ON (r.project_id,r.goal_ref,r.kind)=
          (h.project_id,h.goal_ref,'hypothesis_review')
          AND r.links @> jsonb_build_array(jsonb_build_object('version_ref',h.version_ref))
        WHERE (u.project_id,u.goal_ref,u.kind)=(%s,%s,'research_unit')
          AND r.payload->>'disposition'='retain'
          AND lower(regexp_replace(trim(u.payload->>'question'),'[[:space:]]+',' ','g'))=ANY(
            SELECT lower(regexp_replace(trim(q),'[[:space:]]+',' ','g')) FROM unnest(%s::text[]) q)
          AND NOT EXISTS (SELECT FROM publication_blocked b
                          WHERE (b.project_id,b.id)=(r.project_id,r.version_ref))
        LIMIT 101""",
        (ctx.project, goal, [c.question for c in candidates]),
    ).fetchall()
    if len(rows) > 100:
        raise Rejected("agenda_history_limit")
    questions = set()
    for review, question in rows:
        removed, ids = ancestors(db, ctx.project, review)
        if not removed and readable(db, ctx, ids):
            questions.add(_normalize(question))
    return questions


def _review(item: Direction, visible: AgendaInput, seen: set[str]) -> str | None:
    left, right = item.hypotheses
    if len(set(item.source_refs)) != len(item.source_refs) or not set(item.source_refs) <= {
        m.source.id for m in visible.sources
    }:
        return "invalid_source"
    if (
        _normalize(left.mechanism) == _normalize(right.mechanism)
        or left.prediction == right.prediction
        or _normalize(item.experiment.intervention) == _normalize(item.experiment.control)
    ):
        return "unidentifiable"
    if _normalize(item.question) in seen:
        return "duplicate"
    if item.required_method not in visible.approved_methods:
        return "missing_method"
    if (
        not item.resource_estimate
        or item.resource_estimate.keys() != visible.resource_caps.keys()
        or any(n > visible.resource_caps[unit] for unit, n in item.resource_estimate.items())
    ):
        return "budget"
    return None


def _hypothesis(item: Direction) -> MechanismHypothesis:
    first, rival = item.hypotheses
    test = item.experiment
    return MechanismHypothesis(
        mechanism=first.mechanism,
        inputs=(test.intervention,),
        states=(first.scope,),
        operations=(test.intervention,),
        outputs=(test.measurement,),
        measurable_properties=(test.measurement,),
        scope=first.scope,
        prediction=str(first.prediction),
        alternatives=(Prediction(explanation=rival.mechanism, prediction=str(rival.prediction)),),
        falsifier=first.falsifier,
        interventions=(test.intervention,),
        held_conditions=(test.control,),
        independence=first.uncertainty,
        prior_difference=item.novelty_or_gap,
        resources=tuple(
            f"{unit}: {quantity}" for unit, quantity in (item.resource_estimate or {}).items()
        )
        or ("unknown",),
        methods=(str(item.required_method),),
    )


@dataclass(frozen=True)
class SelectedDirection:
    selection_version: UUID
    context_version: UUID
    unit_version: UUID
    hypothesis_version: UUID
    review_version: UUID
    source_versions: tuple[SourceRef, ...]
    proposal: Direction


def selected_direction(
    db: Connection, ctx: CommandContext, goal: UUID, selection: UUID
) -> SelectedDirection:
    """Read an exact selection inside the caller's authorized project transaction."""
    raw, links = _one(
        db.execute(
            """SELECT payload->'agenda',links FROM research_version
        WHERE (project_id,goal_ref,version_ref,kind,revision)=(%s,%s,%s,'context_manifest',2)
        AND payload ? 'agenda'""",
            (ctx.project, goal, selection),
        )
    )
    withdrawn, ids = ancestors(db, ctx.project, selection)
    checked_sources(db, ctx, ids)
    _public_sources(db, ctx, tuple(ids))
    if withdrawn:
        raise Rejected("withdrawn_reference")
    audit = AgendaAudit.model_validate(raw)
    if (
        audit.status != "selected"
        or not audit.choice
        or not audit.snapshot
        or not audit.choice["winner"]
    ):
        raise Rejected("agenda_selection_unavailable")
    winner = audit.choice["winner"]
    facts = next(c["facts"] for c in audit.snapshot["candidates"] if c["intent"] == winner)
    proposal = audit.candidates[facts["candidate_index"]]
    sources = tuple(
        SourceRef.model_validate(v) for v in checked_sources(db, ctx, proposal.source_refs)
    )
    context = next(link["version_ref"] for link in links if link["role"] == "context_manifest")
    return SelectedDirection(
        selection,
        UUID(context),
        UUID(winner),
        UUID(facts["hypothesis"]),
        UUID(facts["review"]),
        sources,
        proposal,
    )


class AgendaHost(DiscoveryHost):
    def selected(self, ctx: CommandContext, goal: UUID, selection: UUID) -> SelectedDirection:
        with self._authorized(ctx, Scope.RESEARCH_READ) as (db, _, grant):
            result = selected_direction(db, ctx, goal, selection)
            _authorize(db, ctx, grant, Scope.RESEARCH_READ)
            return result

    def freeze(self, ctx: CommandContext, spec: AgendaRequest) -> tuple[UUID, AgendaInput]:
        source_refs, objects = self._objects(
            ctx, DiscoveryRequest(goal=spec.goal, sources=spec.sources)
        )
        if any(s.visibility != "public" for s in source_refs):
            raise Rejected("material_scope")
        with self._authorized(ctx, Scope.ADMIN) as (db, _, grant):
            _authorize(db, ctx, grant, Scope.RESEARCH_READ)
            _public_sources(db, ctx, spec.sources)
        materials = tuple(
            VisibleMaterial(source=s, observations=_parse(self.store.read(ctx.project, o)))
            for s, o in zip(source_refs, objects, strict=True)
        )
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, project, grant):
            _authorize(db, ctx, grant, Scope.RESEARCH_READ)
            visible, event = _context(db, ctx, project.policy_id, spec, materials)
            records = _Records(db, ctx, spec, visible.request_ref)
            existing = db.execute(
                """SELECT version_ref,goal_ref,payload->'agenda' FROM research_version
                WHERE (project_id,kind,record_id,revision)=(%s,'context_manifest',%s,1)""",
                (ctx.project, uuid5(visible.request_ref, "manifest")),
            ).fetchone()
            if existing:
                if existing[1] != spec.goal or existing[2]["context_sha256"] != visible.digest:
                    raise Rejected("command_conflict")
                withdrawn, inherited = ancestors(db, ctx.project, existing[0])
                checked_sources(db, ctx, inherited)
                if withdrawn:
                    raise Rejected("withdrawn_reference")
                ref = existing[0]
            else:
                program = db.execute(
                    """SELECT version_ref FROM research_version WHERE
                    (project_id,goal_ref,kind)=(%s,%s,'program') ORDER BY revision DESC LIMIT 1""",
                    (ctx.project, spec.goal),
                ).fetchone()
                root = (
                    Link(role="program", version_ref=program[0])
                    if program
                    else records.write(
                        "program",
                        Program(
                            scope=visible.mission,
                            category="primary",
                            account_refs=(),
                            goal_event_ref=event,
                        ),
                        (),
                        root=True,
                    )
                )
                unit = records.write(
                    "mission",
                    ResearchUnit(
                        question=visible.mission,
                        phenomenon="Authorized observations for problem discovery",
                    ),
                    (root,),
                )
                ref = records.manifest(
                    AgendaAudit(
                        request_ref=visible.request_ref,
                        context_sha256=visible.digest,
                        status="awaiting_replay",
                        reason="Original-key proposal receipt pending",
                    ),
                    event,
                    visible.mission,
                    (unit,),
                    1,
                ).version_ref
            _authorize(db, ctx, grant, Scope.RESEARCH_READ)
            return ref, visible

    def replay(self, ctx: CommandContext, spec: AgendaRequest, replay: Replay) -> UUID:
        frozen, visible = self.freeze(ctx, spec)
        proposer: ResearchProposer[AgendaInput, tuple[ReplayOrigin, AgendaAnswer]] = ReplayProposer(
            replay
        )
        try:
            origin, answer = proposer.propose(visible)
        except (ValueError, RecursionError):
            origin = ReplayOrigin(format=replay.format, content_sha256=replay.digest)
            answer = None
        return self._commit(ctx, spec, frozen, visible, origin, answer)

    @_retry_contention
    def _commit(
        self,
        ctx: CommandContext,
        spec: AgendaRequest,
        frozen: UUID,
        visible: AgendaInput,
        origin: ReplayOrigin,
        answer: AgendaAnswer | None,
    ) -> UUID:
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, project, grant):
            _authorize(db, ctx, grant, Scope.RESEARCH_READ)
            if db.execute(
                """SELECT 1 FROM research_version WHERE (project_id,kind,record_id)=
                (%s,'context_manifest',%s)""",
                (ctx.project, uuid5(visible.request_ref, "submission")),
            ).fetchone():
                raise Rejected("agenda_reservation_owned")
            ref = self._record_selection(
                db,
                ctx,
                project.policy_id,
                spec,
                frozen,
                visible,
                origin,
                answer,
                mode="offline_replay",
            )
            _authorize(db, ctx, grant, Scope.RESEARCH_READ)
            return ref

    def _record_selection(
        self,
        db: Connection,
        ctx: CommandContext,
        policy: UUID,
        spec: AgendaRequest,
        frozen: UUID,
        visible: AgendaInput,
        origin: ReplayOrigin,
        answer: AgendaAnswer | None,
        *,
        mode: Literal["offline_replay", "codex_native_loopback"],
        reservation: UUID | None = None,
    ) -> UUID:
        current, event = _context(db, ctx, policy, spec, visible.sources)
        if current != visible:
            raise Rejected("agenda_input_changed")
        withdrawn, inherited = ancestors(db, ctx.project, frozen)
        checked_sources(db, ctx, inherited)
        if withdrawn:
            raise Rejected("withdrawn_reference")
        run = visible.request_ref
        previous = db.execute(
            """SELECT version_ref,payload->'agenda' FROM research_version WHERE
            (project_id,kind,record_id,revision)=(%s,'context_manifest',%s,2)""",
            (ctx.project, uuid5(run, "manifest")),
        ).fetchone()
        if previous:
            if AgendaAudit.model_validate(previous[1]).origin != origin:
                raise Rejected("command_conflict")
            revoked, ids = ancestors(db, ctx.project, previous[0])
            checked_sources(db, ctx, ids)
            if revoked:
                raise Rejected("withdrawn_reference")
            return UUID(str(previous[0]))
        records = _Records(db, ctx, spec, run)
        mission, program = _one(
            db.execute(
                """SELECT (m.links->0->>'version_ref')::uuid,
            (u.links->0->>'version_ref')::uuid FROM research_version m JOIN research_version u
            ON (u.project_id,u.version_ref)=(m.project_id,(m.links->0->>'version_ref')::uuid)
            WHERE (m.project_id,m.version_ref)=(%s,%s)""",
                (ctx.project, frozen),
            )
        )
        links = [
            Link(role="research_unit", version_ref=mission),
            Link(role="context_manifest", version_ref=frozen),
        ]
        if reservation:
            links.append(Link(role="context_manifest", version_ref=reservation))
        audit = AgendaAudit(
            mode=mode,
            request_ref=run,
            context_sha256=visible.digest,
            origin=origin,
            status="rejected",
            reason="invalid_replay" if mode == "offline_replay" else "invalid_native_answer",
        )
        if answer:
            pool = policy_pool(db, ctx, policy)
            snapshot = pool.snapshot
            candidates = answer.candidates
            seen = _retained_questions(db, ctx, spec.goal, candidates)
            for i, c in enumerate(candidates):
                reason = _review(c, visible, seen)
                label = f"direction/{i}"
                unit = records.write(
                    label,
                    ResearchUnit(question=c.question, phenomenon=c.why_now),
                    (Link(role="program", version_ref=program), links[1]),
                )
                hyp = None
                if reason not in {"invalid_source", "unidentifiable"}:
                    hyp = records.write(label + "/hypothesis", _hypothesis(c), (unit, links[1]))
                caps = c.resource_estimate or {}
                if reason is None and not _resources(db, ctx.project, spec.goal, caps)[1]:
                    reason = "budget"
                if reason is None:
                    seen.add(_normalize(c.question))
                review = None
                if hyp:
                    review = records.write(
                        label + "/review",
                        HypothesisReview(
                            generator=ReplayProposer.version,
                            reviewer="agenda-structural-review@1",
                            structure="Closed proposal schema",
                            sources="Frozen visible versions",
                            discrimination="Different numeric predictions under one intervention",
                            duplication="Checked against visible questions",
                            feasibility=reason or "Method and account caps available",
                            rebuttal="Falsifiers supplied for both alternatives",
                            disposition="wait" if reason else "retain",
                            reason=reason or "Eligible for direction selection",
                        ),
                        (hyp,),
                    )
                links.append(review or unit)
                snapshot["candidates"].append(
                    Candidate(
                        intent=str(unit.version_ref),
                        entered=f"{i:02}",
                        lane="new_direction",
                        actions=[] if reason else ["discriminate"],
                        gap="coverage" if not reason else "unknown",
                        urgency="unknown",
                        cost=caps.get(snapshot["primary_unit"]),
                        blocked=reason,
                        facts={
                            "candidate_index": i,
                            "hypothesis": str(hyp.version_ref) if hyp else None,
                            "review": str(review.version_ref) if review else None,
                        },
                    )
                )
            choice = choose(snapshot)
            audit = AgendaAudit(
                mode=mode,
                request_ref=run,
                context_sha256=visible.digest,
                origin=origin,
                status="selected" if choice["winner"] else "waiting",
                reason="selected_by_policy" if choice["winner"] else "no_eligible_direction",
                candidates=candidates,
                snapshot=snapshot,
                choice=choice,
            )
        result = records.manifest(audit, event, visible.mission, tuple(links), 2)
        return result.version_ref
