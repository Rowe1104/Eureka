"""Private DARE kernel commands for scientific claims, provenance, conflicts, judgments and knowledge."""

from dataclasses import asdict
from datetime import datetime
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.types.json import Jsonb

from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.domain.claims import (
    ANCESTRY_RELATIONS,
    AnalysisMode,
    Assessment,
    ClaimDraft,
    ClaimRelationKind,
    ClaimRelationSpec,
    ClaimRelationView,
    ClaimRevisionSpec,
    ClaimRevisionView,
    ConflictSpec,
    ConflictView,
    EvidenceGraphSummary,
    JudgmentDisposition,
    JudgmentSpec,
    JudgmentView,
    KnowledgeItemView,
    KnowledgeSpec,
    LeadDisposition,
    LeadState,
    ProvenanceKind,
    RecordKind,
    RecordViewData,
    SynthesisReceipt,
    SynthesisSpec,
    Visibility,
    lead_transition,
    validate_ancestry_acyclic,
)
from eureka.dare.domain.workflow import TaskState, WorkflowState, task_transition
from eureka.dare.foundation_evidence import check_foundation_support
from eureka.dare.postgres import (
    Grant,
    PostgresAuthority,
    _audit,
    _authorize,
    _clock,
    _digest,
    _event,
    _one,
    _replay,
    _request,
    _retry_contention,
)
from eureka.dare.postgres_workflow import _lock_head


def _claim_replay(
    db: Connection, ctx: CommandContext, request: str, grant: Grant
) -> tuple[UUID, UUID] | None:
    row = db.execute(
        """SELECT request_sha256,result_id,event_id FROM claim_receipt
        WHERE project_id=%s AND actor_id=%s AND command_id=%s""",
        (ctx.project, ctx.actor, ctx.command_id),
    ).fetchone()
    if row is None:
        return None
    if Scope.READ not in grant.scopes:
        raise Rejected("forbidden")
    if row[0] != request:
        raise Rejected("command_conflict")
    return cast(UUID, row[1]), cast(UUID, row[2])


def _save_receipt(
    db: Connection, ctx: CommandContext, request: str, result_id: UUID, event_id: UUID
) -> None:
    db.execute(
        "INSERT INTO claim_receipt VALUES (%s,%s,%s,%s,%s,%s)",
        (ctx.project, ctx.actor, ctx.command_id, request, result_id, event_id),
    )


def _visible_levels(include_restricted: bool) -> tuple[str, ...]:
    return ("public", "restricted") if include_restricted else ("public",)


def _edge_visibility(first: str, second: str) -> str:
    if "hidden" in (first, second):
        return "hidden"
    if "restricted" in (first, second):
        return "restricted"
    return "public"


def _verify_versions(
    db: Connection,
    project: UUID,
    refs: tuple[UUID, ...],
    *,
    allowed_visibility: tuple[str, ...],
    reject_hidden_for_public: bool = False,
) -> dict[UUID, tuple[str, str, dict[str, Any]]]:
    if not refs:
        return {}
    rows = db.execute(
        """SELECT id,kind,visibility,metadata FROM entity_version
        WHERE project_id=%s AND id=ANY(%s)""",
        (project, list(refs)),
    ).fetchall()
    found: dict[UUID, tuple[str, str, dict[str, Any]]] = {}
    for rid, kind, visibility, metadata in rows:
        if visibility == "hidden" and reject_hidden_for_public:
            raise Rejected("material_scope")
        if visibility not in allowed_visibility:
            raise Rejected("material_scope")
        found[rid] = (kind, visibility, metadata or {})
    if len(found) != len(set(refs)):
        raise Rejected("not_found")
    return found


def _insert_entity_version(
    db: Connection,
    project: UUID,
    ref: UUID,
    kind: RecordKind,
    entity_id: UUID,
    version: str,
    sha256: str,
    visibility: str,
    *,
    owner_actor_id: UUID | None = None,
    producer_run_id: UUID | None = None,
    summary: str | None = None,
    metadata: dict[str, Any] | None = None,
    recorded_at: datetime | None = None,
) -> None:
    db.execute(
        """INSERT INTO entity_version(
            project_id,id,kind,entity_id,version,sha256,visibility,
            owner_actor_id,producer_run_id,summary,metadata,recorded_at
        ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s,clock_timestamp()))""",
        (
            project,
            ref,
            str(kind),
            entity_id,
            version,
            sha256,
            visibility,
            owner_actor_id,
            producer_run_id,
            summary[:4096] if summary else None,
            Jsonb(metadata or {}),
            recorded_at,
        ),
    )


def _insert_edge(
    db: Connection,
    project: UUID,
    from_id: UUID,
    kind: ProvenanceKind,
    to_id: UUID,
    event_id: UUID,
    actor_id: UUID,
    visibility: str,
) -> None:
    if from_id == to_id:
        return
    db.execute(
        """INSERT INTO provenance_edge(
            project_id,from_version_id,kind,to_version_id,event_id,actor_id,visibility
        ) VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
        (project, from_id, str(kind), to_id, event_id, actor_id, visibility),
    )


def _deduplicated_units(db: Connection, project: UUID, analysis_ids: tuple[UUID, ...]) -> int:
    if not analysis_ids:
        return 0
    rows = db.execute(
        """SELECT metadata FROM entity_version
        WHERE project_id=%s AND kind='analysis' AND id=ANY(%s)""",
        (project, list(analysis_ids)),
    ).fetchall()
    units: set[str] = set()
    for (meta,) in rows:
        if not isinstance(meta, dict):
            continue
        if meta.get("mode") == "recompute":
            continue
        raw_units = meta.get("unit_ids")
        if isinstance(raw_units, list):
            for u in raw_units:
                if isinstance(u, str) and u.strip():
                    units.add(u)
    return len(units)


def _load_judgment(db: Connection, project: UUID, judgment_id: UUID) -> JudgmentView:
    row = _one(
        db.execute(
            """SELECT id,claim_id,version,previous_judgment_id,analysis_ref,snapshot_ref,
            criteria_ref,source_refs,assessment,disposition,analysis_mode,reason,alternative,
            next_question,scope,independent_units,unit_definition_ref,cost_units,
            missing_conditions,recorded_at,visibility
            FROM evidence_judgment WHERE project_id=%s AND id=%s""",
            (project, judgment_id),
        )
    )
    return _row_to_judgment(row)


def _row_to_judgment(row: tuple[Any, ...]) -> JudgmentView:
    (
        jid,
        claim_id,
        version,
        prev_id,
        analysis_ref,
        snapshot_ref,
        criteria_ref,
        source_refs,
        assessment,
        disposition,
        analysis_mode,
        reason,
        alternative,
        next_question,
        scope,
        independent_units,
        unit_definition_ref,
        cost_units,
        missing_conditions,
        recorded_at,
        visibility,
    ) = row
    spec = JudgmentSpec(
        claim_ref=claim_id,
        analysis_ref=analysis_ref,
        snapshot_ref=snapshot_ref,
        criteria_ref=criteria_ref,
        source_refs=tuple(UUID(s) for s in source_refs),
        base_version=int(version) - 1,
        previous_judgment_ref=prev_id,
        assessment=Assessment(assessment),
        disposition=JudgmentDisposition(disposition),
        analysis_mode=AnalysisMode(analysis_mode),
        reason=reason,
        alternative=alternative,
        next_question=next_question,
        scope=scope,
        independent_units=int(independent_units),
        unit_definition_ref=unit_definition_ref,
        cost_units=int(cost_units),
        missing_conditions=tuple(missing_conditions),
        visibility=Visibility(visibility),
    )
    return JudgmentView(jid, int(version), recorded_at, spec)


def _load_knowledge(db: Connection, project: UUID, revision_id: UUID) -> KnowledgeItemView:
    row = _one(
        db.execute(
            """SELECT revision_id,knowledge_id,rev,claim_id,summary,source_refs,
            first_observed_at,scope
            FROM knowledge_revision WHERE project_id=%s AND revision_id=%s""",
            (project, revision_id),
        )
    )
    return KnowledgeItemView(
        revision_ref=row[0],
        knowledge_id=row[1],
        rev=int(row[2]),
        claim_ref=row[3],
        summary=row[4],
        source_refs=tuple(UUID(s) for s in row[5]),
        first_observed_at=row[6],
        scope=row[7],
    )


class PostgresClaims(PostgresAuthority):
    """Deterministic kernel commands for DEV-016 claims, provenance, conflicts and judgments."""

    @_retry_contention
    def begin_validation(self, ctx: CommandContext, workflow: UUID, task: UUID) -> UUID:
        request = _request(ctx, "begin_validation", [workflow, task])
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, project, grant):
            if prior := _claim_replay(db, ctx, request, grant):
                return prior[1]
            head = _lock_head(db, ctx.project, workflow)
            if head is None or head.state != WorkflowState.ACTIVE:
                raise Rejected("workflow_inactive")
            state, version, generation = _one(
                db.execute(
                    """SELECT state,row_version,generation FROM task
                    WHERE project_id=%s AND workflow_id=%s AND id=%s FOR UPDATE""",
                    (ctx.project, workflow, task),
                )
            )
            if version != ctx.expected_version:
                raise Rejected("version_conflict")
            submitted_run = db.execute(
                """SELECT r.id FROM run r
                JOIN receipt c ON (c.project_id,c.run_id)=(r.project_id,r.id)
                JOIN domain_event e ON (e.project_id,e.id)=(c.project_id,c.event_id)
                WHERE r.project_id=%s AND r.task_id=%s AND r.attempt_no=%s
                  AND e.event_type='Task.Submitted' AND e.aggregate_id=%s
                LIMIT 1""",
                (ctx.project, task, generation, task),
            ).fetchone()
            if submitted_run is None:
                raise Rejected("stale_attempt")
            rule = task_transition(TaskState(state), "begin_validation", {"validation_job_current"})
            db.execute(
                "UPDATE task SET state=%s,row_version=row_version+1 WHERE project_id=%s AND id=%s",
                (rule.target, ctx.project, task),
            )
            event = _event(
                db,
                ctx,
                event_type=rule.event,
                aggregate="task",
                entity=task,
                version=version + 1,
                policy=project.policy_id,
                payload={"task": task, "state": rule.target},
            )
            _save_receipt(db, ctx, request, task, event)
            _audit(db, ctx, "begin_validation", request, "validation_started", event)
            return event

    @_retry_contention
    def complete_validation(
        self,
        ctx: CommandContext,
        workflow: UUID,
        task: UUID,
        *,
        run_id: UUID,
        passed: bool,
        reason: str,
        artifacts: tuple[UUID, ...] = (),
    ) -> UUID:
        if not 0 < len(reason.strip()) <= 4096 or len(set(artifacts)) != len(artifacts):
            raise Rejected("invalid_validation")
        request = _request(
            ctx,
            "complete_validation",
            [workflow, task, run_id, passed, reason, list(artifacts)],
        )
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, project, grant):
            if prior := _claim_replay(db, ctx, request, grant):
                return prior[1]
            head = _lock_head(db, ctx.project, workflow)
            if head is None or head.state != WorkflowState.ACTIVE:
                raise Rejected("workflow_inactive")
            state, version, generation = _one(
                db.execute(
                    """SELECT state,row_version,generation FROM task
                    WHERE project_id=%s AND workflow_id=%s AND id=%s FOR UPDATE""",
                    (ctx.project, workflow, task),
                )
            )
            if version != ctx.expected_version:
                raise Rejected("version_conflict")
            current_run = db.execute(
                """SELECT r.id FROM run r
                JOIN receipt c ON (c.project_id,c.run_id)=(r.project_id,r.id)
                JOIN domain_event e ON (e.project_id,e.id)=(c.project_id,c.event_id)
                WHERE r.project_id=%s AND r.task_id=%s AND r.id=%s
                  AND r.attempt_no=%s
                  AND e.event_type='Task.Submitted' AND e.aggregate_id=%s
                LIMIT 1""",
                (ctx.project, task, run_id, generation, task),
            ).fetchone()
            if current_run is None:
                raise Rejected("stale_attempt")
            if artifacts:
                found_artifacts = {
                    row[0]
                    for row in db.execute(
                        """SELECT id FROM artifact_version
                        WHERE project_id=%s AND producer_run=%s AND id=ANY(%s)""",
                        (ctx.project, run_id, list(artifacts)),
                    ).fetchall()
                }
                if found_artifacts != set(artifacts):
                    raise Rejected("not_found")
            cmd = "complete_validation" if passed else "reject_validation"
            guards = {"validation_job_current", "protocol_passed" if passed else "protocol_failed"}
            rule = task_transition(TaskState(state), cmd, guards)
            db.execute(
                "UPDATE task SET state=%s,row_version=row_version+1 WHERE project_id=%s AND id=%s",
                (rule.target, ctx.project, task),
            )
            validation_id = uuid4()
            event = _event(
                db,
                ctx,
                event_type=rule.event,
                aggregate="task",
                entity=task,
                version=version + 1,
                policy=project.policy_id,
                payload={
                    "task": task,
                    "run": run_id,
                    "validation": validation_id,
                    "passed": passed,
                    "reason": reason,
                },
            )
            _insert_entity_version(
                db,
                ctx.project,
                validation_id,
                RecordKind.VALIDATION,
                validation_id,
                "1",
                _digest([task, run_id, passed, reason, artifacts]),
                "public",
                owner_actor_id=ctx.actor,
                producer_run_id=run_id,
                summary=f"validation passed={passed} reason={reason}",
                metadata={"task_id": str(task), "run_id": str(run_id), "passed": passed},
            )
            db.execute(
                """INSERT INTO task_validation(
                    project_id,task_id,run_id,id,passed,reason,validator_id,event_id
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                (ctx.project, task, run_id, validation_id, passed, reason, ctx.actor, event),
            )
            for artifact_id in artifacts:
                (next_ver,) = _one(
                    db.execute(
                        """SELECT COALESCE(max(aggregate_version),0)+1 FROM domain_event
                        WHERE project_id=%s AND aggregate_type='artifact' AND aggregate_id=%s""",
                        (ctx.project, artifact_id),
                    )
                )
                art_ev = _event(
                    db,
                    ctx,
                    event_type="Artifact.Validated",
                    aggregate="artifact",
                    entity=artifact_id,
                    version=int(next_ver),
                    policy=project.policy_id,
                    payload={
                        "task": task,
                        "run": run_id,
                        "validation": validation_id,
                        "passed": passed,
                    },
                )
                _insert_edge(
                    db,
                    ctx.project,
                    validation_id,
                    ProvenanceKind.VALIDATES,
                    artifact_id,
                    art_ev,
                    ctx.actor,
                    "restricted",
                )
            _save_receipt(db, ctx, request, validation_id, event)
            _audit(
                db,
                ctx,
                cmd,
                request,
                "delivery_validated" if passed else "delivery_rejected",
                event,
            )
            # INV-023: Delivery validation never mutates claims, judgments or knowledge.
            return event

    @_retry_contention
    def record_analysis_version(
        self,
        ctx: CommandContext,
        *,
        snapshot_ref: UUID,
        mode: Literal["formal", "recompute", "post_hoc", "exploratory"],
        verdict: Literal["support", "challenge", "insufficient"],
        source_refs: tuple[UUID, ...],
        summary: str,
        unit_ids: tuple[str, ...] = (),
        prior_analysis_ref: UUID | None = None,
        incomparable_count: int = 0,
        visibility: Visibility = Visibility.RESTRICTED,
    ) -> tuple[UUID, UUID]:
        """Register a controlled analysis version with exact source and recompute provenance."""
        if (
            mode not in ("formal", "recompute", "post_hoc", "exploratory")
            or verdict not in ("support", "challenge", "insufficient")
            or not 0 < len(summary.strip()) <= 4096
            or not 1 <= len(source_refs) <= 100
            or len(set(source_refs)) != len(source_refs)
            or incomparable_count < 0
        ):
            raise Rejected("invalid_analysis")
        if mode in ("recompute", "post_hoc") and prior_analysis_ref is None:
            raise Rejected("invalid_analysis")
        request = _request(
            ctx,
            "record_analysis_version",
            [
                snapshot_ref,
                mode,
                verdict,
                list(source_refs),
                summary,
                list(unit_ids),
                prior_analysis_ref,
                incomparable_count,
                str(visibility),
            ],
        )
        with self._authorized(ctx, Scope.JUDGMENT_APPEND, write_project=True) as (
            db,
            project,
            grant,
        ):
            if prior := _claim_replay(db, ctx, request, grant):
                return prior
            snap_map = _verify_versions(
                db, ctx.project, (snapshot_ref,), allowed_visibility=("public", "restricted")
            )
            if snap_map[snapshot_ref][0] != "snapshot":
                raise Rejected("not_found")
            src_map = _verify_versions(
                db,
                ctx.project,
                source_refs,
                allowed_visibility=("public", "restricted"),
                reject_hidden_for_public=visibility == Visibility.PUBLIC,
            )
            if prior_analysis_ref is not None:
                prior_map = _verify_versions(
                    db,
                    ctx.project,
                    (prior_analysis_ref,),
                    allowed_visibility=("public", "restricted"),
                )
                if prior_map[prior_analysis_ref][0] != "analysis":
                    raise Rejected("not_found")
            unique_units = sorted({u.strip() for u in unit_ids if u.strip()})
            new_units = 0 if mode == "recompute" else len(unique_units)
            analysis_id = uuid4()
            meta = {
                "mode": mode,
                "snapshot_id": str(snapshot_ref),
                "prior_id": str(prior_analysis_ref) if prior_analysis_ref else None,
                "verdict": verdict,
                "new_units": new_units,
                "included": len(unique_units),
                "planned": len(unique_units) + incomparable_count,
                "unit_ids": unique_units,
                "incomparable_count": incomparable_count,
            }
            event = _event(
                db,
                ctx,
                event_type="Analysis.Recorded",
                aggregate="analysis",
                entity=analysis_id,
                version=1,
                policy=project.policy_id,
                payload={"snapshot": snapshot_ref, "mode": mode, "prior": prior_analysis_ref},
            )
            _insert_entity_version(
                db,
                ctx.project,
                analysis_id,
                RecordKind.ANALYSIS,
                analysis_id,
                "1",
                _digest([meta, summary, source_refs]),
                str(visibility),
                owner_actor_id=ctx.actor,
                summary=summary,
                metadata=meta,
            )
            _insert_edge(
                db,
                ctx.project,
                analysis_id,
                ProvenanceKind.DERIVED_FROM,
                snapshot_ref,
                event,
                ctx.actor,
                _edge_visibility(str(visibility), snap_map[snapshot_ref][1]),
            )
            for sref in source_refs:
                _insert_edge(
                    db,
                    ctx.project,
                    analysis_id,
                    ProvenanceKind.DERIVED_FROM,
                    sref,
                    event,
                    ctx.actor,
                    _edge_visibility(str(visibility), src_map[sref][1]),
                )
            if prior_analysis_ref is not None:
                edge_kind = (
                    ProvenanceKind.RECOMPUTES if mode == "recompute" else ProvenanceKind.SUPERSEDES
                )
                _insert_edge(
                    db,
                    ctx.project,
                    analysis_id,
                    edge_kind,
                    prior_analysis_ref,
                    event,
                    ctx.actor,
                    str(visibility),
                )
            _save_receipt(db, ctx, request, analysis_id, event)
            _audit(db, ctx, "record_analysis_version", request, "analysis_recorded", event)
            return analysis_id, event

    @_retry_contention
    def register_claim(self, ctx: CommandContext, draft: ClaimDraft) -> tuple[UUID, UUID]:
        draft.validate()
        request = _request(ctx, "register_claim", asdict(draft))
        with self._authorized(ctx, Scope.JUDGMENT_APPEND, write_project=True) as (
            db,
            project,
            grant,
        ):
            if prior := _claim_replay(db, ctx, request, grant):
                return prior
            _one(
                db.execute(
                    "SELECT id FROM research_goal WHERE project_id=%s AND id=%s",
                    (ctx.project, draft.goal_id),
                )
            )
            if draft.origin_proposal_id is not None:
                _one(
                    db.execute(
                        "SELECT id FROM research_proposal WHERE project_id=%s AND id=%s",
                        (ctx.project, draft.origin_proposal_id),
                    )
                )
            src_map = _verify_versions(
                db,
                ctx.project,
                draft.source_refs,
                allowed_visibility=("public", "restricted"),
                reject_hidden_for_public=draft.visibility == Visibility.PUBLIC,
            )
            lead_id = uuid4()
            version_ref = uuid4()
            seen_at = draft.first_seen_at or _clock(db)
            event = _event(
                db,
                ctx,
                event_type="Hypothesis.Proposed",
                aggregate="lead",
                entity=lead_id,
                version=1,
                policy=project.policy_id,
                payload={"family": draft.family_ref, "revision": 1},
            )
            db.execute(
                """INSERT INTO claim_head(
                    project_id,id,goal_id,family_ref,origin_proposal_id,
                    first_seen_at,current_rev,current_state,visibility
                ) VALUES (%s,%s,%s,%s,%s,%s,1,'candidate',%s)""",
                (
                    ctx.project,
                    lead_id,
                    draft.goal_id,
                    draft.family_ref,
                    draft.origin_proposal_id,
                    seen_at,
                    str(draft.visibility),
                ),
            )
            _insert_entity_version(
                db,
                ctx.project,
                version_ref,
                RecordKind.OTHER,
                lead_id,
                "1",
                _digest([lead_id, 1, draft.statement, draft.prediction, draft.scope]),
                str(draft.visibility),
                owner_actor_id=ctx.actor,
                summary=draft.statement,
                metadata={"lead_id": str(lead_id), "rev": 1, "state": "candidate"},
                recorded_at=seen_at,
            )
            db.execute(
                """INSERT INTO claim_revision(
                    project_id,lead_id,rev,version_ref,state,disposition,statement,prediction,
                    scope,alternative,discriminator,reason,source_refs,recorded_by,recorded_at,
                    event_id,visibility
                ) VALUES (%s,%s,1,%s,'candidate','initial',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    ctx.project,
                    lead_id,
                    version_ref,
                    draft.statement,
                    draft.prediction,
                    draft.scope,
                    draft.alternative,
                    draft.discriminator,
                    draft.reason,
                    Jsonb([str(s) for s in draft.source_refs]),
                    ctx.actor,
                    seen_at,
                    event,
                    str(draft.visibility),
                ),
            )
            for sref in draft.source_refs:
                _insert_edge(
                    db,
                    ctx.project,
                    version_ref,
                    ProvenanceKind.DERIVED_FROM,
                    sref,
                    event,
                    ctx.actor,
                    _edge_visibility(str(draft.visibility), src_map[sref][1]),
                )
            _save_receipt(db, ctx, request, lead_id, event)
            _audit(db, ctx, "register_claim", request, "claim_registered", event)
            return lead_id, event

    @_retry_contention
    def revise_claim(
        self, ctx: CommandContext, lead_id: UUID, spec: ClaimRevisionSpec
    ) -> tuple[int, UUID]:
        spec.validate()
        request = _request(ctx, "revise_claim", [lead_id, asdict(spec)])
        with self._authorized(ctx, Scope.JUDGMENT_APPEND, write_project=True) as (
            db,
            project,
            grant,
        ):
            if prior := _claim_replay(db, ctx, request, grant):
                (rev,) = _one(
                    db.execute(
                        "SELECT rev FROM claim_revision WHERE project_id=%s AND version_ref=%s",
                        (ctx.project, prior[0]),
                    )
                )
                return int(rev), prior[1]
            current_rev, current_state, row_version = _one(
                db.execute(
                    """SELECT current_rev,current_state,row_version FROM claim_head
                    WHERE project_id=%s AND id=%s FOR UPDATE""",
                    (ctx.project, lead_id),
                )
            )
            if int(row_version) != ctx.expected_version:
                raise Rejected("version_conflict")
            prev_version_ref, prev_reopen_conds, prev_sources, prev_rev_vis = _one(
                db.execute(
                    """SELECT version_ref,reopen_conditions,source_refs,visibility FROM claim_revision
                    WHERE project_id=%s AND lead_id=%s AND rev=%s""",
                    (ctx.project, lead_id, current_rev),
                )
            )
            reopen_target_ver: UUID | None = None
            has_new_sources = False
            if spec.disposition == LeadDisposition.REOPEN:
                if spec.reopens_rev != int(current_rev):
                    raise Rejected("version_conflict")
                reopen_target_ver = prev_version_ref
                prev_source_set = {str(s) for s in prev_sources}
                has_new_sources = any(str(s) not in prev_source_set for s in spec.source_refs)
            next_state = lead_transition(
                LeadState(current_state),
                spec.disposition,
                discriminator=spec.discriminator,
                reason=spec.reason,
                reopen_conditions=spec.reopen_conditions,
                reopens_rev=spec.reopens_rev,
                satisfied_conditions=spec.satisfied_conditions,
                existing_reopen_conditions=tuple(prev_reopen_conds),
                has_new_sources=has_new_sources,
            )
            src_map = _verify_versions(
                db,
                ctx.project,
                spec.source_refs,
                allowed_visibility=("public", "restricted"),
                reject_hidden_for_public=spec.visibility == Visibility.PUBLIC,
            )
            ce_map = _verify_versions(
                db,
                ctx.project,
                spec.counter_evidence_refs,
                allowed_visibility=("public", "restricted"),
                reject_hidden_for_public=spec.visibility == Visibility.PUBLIC,
            )
            if spec.analysis_id is not None:
                a_map = _verify_versions(
                    db,
                    ctx.project,
                    (spec.analysis_id,),
                    allowed_visibility=("public", "restricted"),
                )
                if a_map[spec.analysis_id][0] != "analysis":
                    raise Rejected("not_found")
            new_rev = int(current_rev) + 1
            version_ref = uuid4()
            event = _event(
                db,
                ctx,
                event_type="Lead.Revised",
                aggregate="lead",
                entity=lead_id,
                version=new_rev,
                policy=project.policy_id,
                payload={
                    "lead": lead_id,
                    "rev": new_rev,
                    "state": str(next_state),
                    "disposition": str(spec.disposition),
                    "reopens_rev": spec.reopens_rev,
                },
            )
            _insert_entity_version(
                db,
                ctx.project,
                version_ref,
                RecordKind.OTHER,
                lead_id,
                str(new_rev),
                _digest([lead_id, new_rev, spec.statement, spec.prediction, spec.reason]),
                str(spec.visibility),
                owner_actor_id=ctx.actor,
                summary=spec.statement,
                metadata={
                    "lead_id": str(lead_id),
                    "rev": new_rev,
                    "state": str(next_state),
                    "disposition": str(spec.disposition),
                },
            )
            db.execute(
                """INSERT INTO claim_revision(
                    project_id,lead_id,rev,version_ref,state,disposition,statement,prediction,
                    scope,alternative,discriminator,reason,reopen_conditions,counter_evidence_refs,
                    source_refs,analysis_id,reopens_rev,recorded_by,event_id,visibility
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    ctx.project,
                    lead_id,
                    new_rev,
                    version_ref,
                    str(next_state),
                    str(spec.disposition),
                    spec.statement,
                    spec.prediction,
                    spec.scope,
                    spec.alternative,
                    spec.discriminator,
                    spec.reason,
                    Jsonb(list(spec.reopen_conditions)),
                    Jsonb([str(c) for c in spec.counter_evidence_refs]),
                    Jsonb([str(s) for s in spec.source_refs]),
                    spec.analysis_id,
                    spec.reopens_rev,
                    ctx.actor,
                    event,
                    str(spec.visibility),
                ),
            )
            db.execute(
                """UPDATE claim_head SET current_rev=%s,current_state=%s,row_version=row_version+1
                WHERE project_id=%s AND id=%s""",
                (new_rev, str(next_state), ctx.project, lead_id),
            )
            prev_edge_vis = _edge_visibility(str(spec.visibility), prev_rev_vis)
            _insert_edge(
                db,
                ctx.project,
                version_ref,
                ProvenanceKind.SUPERSEDES,
                prev_version_ref,
                event,
                ctx.actor,
                prev_edge_vis,
            )
            if reopen_target_ver is not None:
                _insert_edge(
                    db,
                    ctx.project,
                    version_ref,
                    ProvenanceKind.REOPENS,
                    reopen_target_ver,
                    event,
                    ctx.actor,
                    prev_edge_vis,
                )
            for sref in spec.source_refs:
                _insert_edge(
                    db,
                    ctx.project,
                    version_ref,
                    ProvenanceKind.DERIVED_FROM,
                    sref,
                    event,
                    ctx.actor,
                    _edge_visibility(str(spec.visibility), src_map[sref][1]),
                )
            for cref in spec.counter_evidence_refs:
                _insert_edge(
                    db,
                    ctx.project,
                    cref,
                    ProvenanceKind.CHALLENGES,
                    version_ref,
                    event,
                    ctx.actor,
                    _edge_visibility(str(spec.visibility), ce_map[cref][1]),
                )
            if spec.analysis_id is not None:
                _insert_edge(
                    db,
                    ctx.project,
                    version_ref,
                    ProvenanceKind.DERIVED_FROM,
                    spec.analysis_id,
                    event,
                    ctx.actor,
                    "restricted",
                )
            _save_receipt(db, ctx, request, version_ref, event)
            _audit(db, ctx, "revise_claim", request, str(spec.disposition), event)
            return new_rev, event

    @_retry_contention
    def record_conflict(self, ctx: CommandContext, spec: ConflictSpec) -> tuple[UUID, UUID]:
        spec.validate()
        request = _request(ctx, "record_conflict", asdict(spec))
        with self._authorized(ctx, Scope.JUDGMENT_APPEND, write_project=True) as (
            db,
            project,
            grant,
        ):
            if prior := _claim_replay(db, ctx, request, grant):
                return prior
            dedup_key = _digest(
                [
                    "conflict",
                    spec.lead_id,
                    spec.lead_rev,
                    spec.analysis_id,
                    sorted(str(s) for s in spec.source_refs),
                    spec.rule_version,
                ]
            )
            existing_op = db.execute(
                "SELECT result_id,event_id FROM claim_operation WHERE project_id=%s AND dedup_key=%s",
                (ctx.project, dedup_key),
            ).fetchone()
            if existing_op is not None:
                res_id, ev_id = cast(UUID, existing_op[0]), cast(UUID, existing_op[1])
                _save_receipt(db, ctx, request, res_id, ev_id)
                return res_id, ev_id
            target_ver, target_vis = _one(
                db.execute(
                    """SELECT version_ref,visibility FROM claim_revision
                    WHERE project_id=%s AND lead_id=%s AND rev=%s""",
                    (ctx.project, spec.lead_id, spec.lead_rev),
                )
            )
            src_map = _verify_versions(
                db,
                ctx.project,
                spec.source_refs,
                allowed_visibility=("public", "restricted"),
                reject_hidden_for_public=spec.visibility == Visibility.PUBLIC,
            )
            if spec.analysis_id is not None:
                a_map = _verify_versions(
                    db,
                    ctx.project,
                    (spec.analysis_id,),
                    allowed_visibility=("public", "restricted"),
                )
                if a_map[spec.analysis_id][0] != "analysis":
                    raise Rejected("not_found")
            conflict_id = uuid4()
            event = _event(
                db,
                ctx,
                event_type="Conflict.Detected",
                aggregate="conflict",
                entity=conflict_id,
                version=1,
                policy=project.policy_id,
                payload={
                    "lead": spec.lead_id,
                    "lead_rev": spec.lead_rev,
                    "analysis": spec.analysis_id,
                    "reason": spec.reason,
                },
            )
            _insert_entity_version(
                db,
                ctx.project,
                conflict_id,
                RecordKind.OTHER,
                conflict_id,
                "1",
                _digest([conflict_id, spec.lead_id, spec.lead_rev, spec.reason, spec.alternative]),
                str(spec.visibility),
                owner_actor_id=ctx.actor,
                summary=spec.reason,
                metadata={
                    "lead_id": str(spec.lead_id),
                    "lead_rev": spec.lead_rev,
                    "alternative": spec.alternative,
                    "discriminator": spec.discriminator,
                },
            )
            db.execute(
                """INSERT INTO claim_conflict(
                    project_id,id,lead_id,lead_rev,version_ref,analysis_id,source_refs,
                    alternative,discriminator,reason,recorded_by,event_id,visibility
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    ctx.project,
                    conflict_id,
                    spec.lead_id,
                    spec.lead_rev,
                    conflict_id,
                    spec.analysis_id,
                    Jsonb([str(s) for s in spec.source_refs]),
                    spec.alternative,
                    spec.discriminator,
                    spec.reason,
                    ctx.actor,
                    event,
                    str(spec.visibility),
                ),
            )
            _insert_edge(
                db,
                ctx.project,
                conflict_id,
                ProvenanceKind.CHALLENGES,
                target_ver,
                event,
                ctx.actor,
                _edge_visibility(str(spec.visibility), target_vis),
            )
            for sref in spec.source_refs:
                _insert_edge(
                    db,
                    ctx.project,
                    conflict_id,
                    ProvenanceKind.DERIVED_FROM,
                    sref,
                    event,
                    ctx.actor,
                    _edge_visibility(str(spec.visibility), src_map[sref][1]),
                )
            if spec.analysis_id is not None:
                _insert_edge(
                    db,
                    ctx.project,
                    conflict_id,
                    ProvenanceKind.DERIVED_FROM,
                    spec.analysis_id,
                    event,
                    ctx.actor,
                    "restricted",
                )
            db.execute(
                """INSERT INTO claim_operation(project_id,dedup_key,operation,result_id,payload,event_id)
                VALUES (%s,%s,'conflict',%s,%s,%s)""",
                (ctx.project, dedup_key, conflict_id, Jsonb({"lead": str(spec.lead_id)}), event),
            )
            _save_receipt(db, ctx, request, conflict_id, event)
            _audit(db, ctx, "record_conflict", request, "conflict_detected", event)
            return conflict_id, event

    @_retry_contention
    def link_claim_relation(
        self, ctx: CommandContext, spec: ClaimRelationSpec
    ) -> tuple[UUID, UUID]:
        spec.validate()
        request = _request(ctx, "link_claim_relation", asdict(spec))
        with self._authorized(ctx, Scope.JUDGMENT_APPEND, write_project=True) as (
            db,
            project,
            grant,
        ):
            if prior := _claim_replay(db, ctx, request, grant):
                return prior
            # Global lock order: lock involved claim heads in ascending UUID order.
            head_ids = sorted({spec.from_lead_id, spec.to_lead_id})
            locked = db.execute(
                "SELECT id FROM claim_head WHERE project_id=%s AND id=ANY(%s) ORDER BY id FOR UPDATE",
                (ctx.project, head_ids),
            ).fetchall()
            if len(locked) != len(head_ids):
                raise Rejected("not_found")
            from_ver, from_vis = _one(
                db.execute(
                    """SELECT version_ref,visibility FROM claim_revision
                    WHERE project_id=%s AND lead_id=%s AND rev=%s""",
                    (ctx.project, spec.from_lead_id, spec.from_rev),
                )
            )
            to_ver, to_vis = _one(
                db.execute(
                    """SELECT version_ref,visibility FROM claim_revision
                    WHERE project_id=%s AND lead_id=%s AND rev=%s""",
                    (ctx.project, spec.to_lead_id, spec.to_rev),
                )
            )
            existing = db.execute(
                """SELECT id,event_id FROM claim_relation
                WHERE project_id=%s AND kind=%s AND from_lead_id=%s AND from_rev=%s
                  AND to_lead_id=%s AND to_rev=%s""",
                (
                    ctx.project,
                    str(spec.kind),
                    spec.from_lead_id,
                    spec.from_rev,
                    spec.to_lead_id,
                    spec.to_rev,
                ),
            ).fetchone()
            if existing is not None:
                existing_id, existing_event = cast(UUID, existing[0]), cast(UUID, existing[1])
                _save_receipt(db, ctx, request, existing_id, existing_event)
                return existing_id, existing_event
            if spec.kind in ANCESTRY_RELATIONS:
                ancestry_rows = db.execute(
                    """SELECT from_lead_id,to_lead_id FROM claim_relation
                    WHERE project_id=%s AND kind IN ('derives_from','synthesizes')""",
                    (ctx.project,),
                ).fetchall()
                validate_ancestry_acyclic(
                    [(r[0], r[1]) for r in ancestry_rows],
                    [(spec.from_lead_id, spec.to_lead_id)],
                )
            _verify_versions(
                db,
                ctx.project,
                spec.source_refs,
                allowed_visibility=("public", "restricted"),
                reject_hidden_for_public=spec.visibility == Visibility.PUBLIC,
            )
            if spec.analysis_id is not None:
                a_map = _verify_versions(
                    db,
                    ctx.project,
                    (spec.analysis_id,),
                    allowed_visibility=("public", "restricted"),
                )
                if a_map[spec.analysis_id][0] != "analysis":
                    raise Rejected("not_found")
            relation_id = uuid4()
            edge_vis = _edge_visibility(str(spec.visibility), _edge_visibility(from_vis, to_vis))
            event = _event(
                db,
                ctx,
                event_type="Knowledge.Updated",
                aggregate="claim_relation",
                entity=relation_id,
                version=1,
                policy=project.policy_id,
                payload={
                    "kind": str(spec.kind),
                    "from_lead": spec.from_lead_id,
                    "from_rev": spec.from_rev,
                    "to_lead": spec.to_lead_id,
                    "to_rev": spec.to_rev,
                },
            )
            db.execute(
                """INSERT INTO claim_relation(
                    project_id,id,family_ref,kind,from_lead_id,from_rev,to_lead_id,to_rev,
                    reason,source_refs,proposal_id,analysis_id,recorded_by,event_id,visibility
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    ctx.project,
                    relation_id,
                    spec.family_ref,
                    str(spec.kind),
                    spec.from_lead_id,
                    spec.from_rev,
                    spec.to_lead_id,
                    spec.to_rev,
                    spec.reason,
                    Jsonb([str(s) for s in spec.source_refs]),
                    spec.proposal_id,
                    spec.analysis_id,
                    ctx.actor,
                    event,
                    edge_vis,
                ),
            )
            prov_kind = (
                ProvenanceKind.CHALLENGES
                if spec.kind == ClaimRelationKind.CHALLENGES
                else ProvenanceKind.DERIVED_FROM
                if spec.kind in ANCESTRY_RELATIONS
                else ProvenanceKind.EVIDENCE_FOR
            )
            _insert_edge(db, ctx.project, from_ver, prov_kind, to_ver, event, ctx.actor, edge_vis)
            _save_receipt(db, ctx, request, relation_id, event)
            _audit(db, ctx, "link_claim_relation", request, str(spec.kind), event)
            return relation_id, event

    @_retry_contention
    def synthesize_claims(self, ctx: CommandContext, spec: SynthesisSpec) -> SynthesisReceipt:
        """Atomically record parent coexistence and, only with a new testable prediction, a synthesis claim."""
        spec.validate()
        request = _request(ctx, "synthesize_claims", asdict(spec))
        with self._authorized(ctx, Scope.JUDGMENT_APPEND, write_project=True) as (
            db,
            project,
            grant,
        ):
            sorted_parents = sorted(spec.parents, key=lambda p: p.lead_id)
            norm_prediction = (
                " ".join(spec.new_prediction.split()) if spec.new_prediction is not None else None
            )
            semantic_digest = _digest(
                [
                    spec.goal_id,
                    spec.family_ref,
                    spec.analysis_id,
                    [(str(p.lead_id), p.expected_rev) for p in sorted_parents],
                    norm_prediction,
                    " ".join(spec.statement.split()),
                    " ".join(spec.scope.split()),
                    " ".join(spec.discriminator.split()),
                    sorted(str(s) for s in spec.source_refs),
                    sorted(str(c) for c in spec.counter_evidence_refs),
                    spec.rule_version,
                    str(spec.visibility),
                ]
            )
            dedup_key = _digest(
                [
                    "synthesize",
                    spec.analysis_id,
                    [(str(p.lead_id), p.expected_rev) for p in sorted_parents],
                    norm_prediction,
                    spec.rule_version,
                ]
            )
            if _claim_replay(db, ctx, request, grant) is not None:
                op_row = _one(
                    db.execute(
                        "SELECT payload,event_id FROM claim_operation WHERE project_id=%s AND dedup_key=%s",
                        (ctx.project, dedup_key),
                    )
                )
                return self._receipt_from_payload(op_row[0], op_row[1])
            existing_op = db.execute(
                "SELECT result_id,event_id,payload FROM claim_operation WHERE project_id=%s AND dedup_key=%s",
                (ctx.project, dedup_key),
            ).fetchone()
            if existing_op is not None:
                prior_payload = existing_op[2]
                if (
                    isinstance(prior_payload, dict)
                    and prior_payload.get("semantic_digest") is not None
                    and prior_payload.get("semantic_digest") != semantic_digest
                ):
                    raise Rejected("command_conflict")
                _save_receipt(
                    db, ctx, request, cast(UUID, existing_op[0]), cast(UUID, existing_op[1])
                )
                return self._receipt_from_payload(prior_payload, existing_op[1])

            _one(
                db.execute(
                    "SELECT id FROM research_goal WHERE project_id=%s AND id=%s",
                    (ctx.project, spec.goal_id),
                )
            )
            # Lock ALL parent claim heads in ascending UUID order (INV-017 / SEQ-08).
            parent_ids = [p.lead_id for p in sorted_parents]
            rows = db.execute(
                """SELECT id,current_rev,first_seen_at,visibility FROM claim_head
                WHERE project_id=%s AND id=ANY(%s) ORDER BY id FOR UPDATE""",
                (ctx.project, parent_ids),
            ).fetchall()
            if len(rows) != len(parent_ids):
                raise Rejected("not_found")
            head_by_id = {row[0]: row for row in rows}
            # All-or-nothing CAS across all parent revisions.
            for parent in sorted_parents:
                if int(head_by_id[parent.lead_id][1]) != parent.expected_rev:
                    raise Rejected("version_conflict")

            a_map = _verify_versions(
                db,
                ctx.project,
                (spec.analysis_id,),
                allowed_visibility=("public", "restricted"),
            )
            if a_map[spec.analysis_id][0] != "analysis":
                raise Rejected("not_found")
            src_map = _verify_versions(
                db,
                ctx.project,
                spec.source_refs,
                allowed_visibility=("public", "restricted"),
                reject_hidden_for_public=spec.visibility == Visibility.PUBLIC,
            )
            ce_map = _verify_versions(
                db,
                ctx.project,
                spec.counter_evidence_refs,
                allowed_visibility=("public", "restricted"),
                reject_hidden_for_public=spec.visibility == Visibility.PUBLIC,
            )

            parent_revs: dict[UUID, tuple[UUID, str, str]] = {}
            parent_predictions: set[str] = set()
            synth_vis = str(spec.visibility)
            for parent in sorted_parents:
                v_ref, pred, vis = _one(
                    db.execute(
                        """SELECT version_ref,prediction,visibility FROM claim_revision
                        WHERE project_id=%s AND lead_id=%s AND rev=%s""",
                        (ctx.project, parent.lead_id, parent.expected_rev),
                    )
                )
                parent_vis = _edge_visibility(str(head_by_id[parent.lead_id][3]), vis)
                parent_revs[parent.lead_id] = (v_ref, pred, parent_vis)
                parent_predictions.add(" ".join(pred.split()))
                synth_vis = _edge_visibility(synth_vis, parent_vis)

            # Only dispatch/create a synthesis claim when a genuinely new testable prediction is present.
            create_synthesis = (
                norm_prediction is not None and norm_prediction not in parent_predictions
            )

            independent_units = _deduplicated_units(db, ctx.project, (spec.analysis_id,))
            relation_ids: list[UUID] = []
            synthesized_id: UUID | None = None

            if create_synthesis:
                synthesized_id = uuid4()
                synth_ver = uuid4()
                earliest_seen = min(head_by_id[p.lead_id][2] for p in sorted_parents)
                event = _event(
                    db,
                    ctx,
                    event_type="Hypothesis.Proposed",
                    aggregate="lead",
                    entity=synthesized_id,
                    version=1,
                    policy=project.policy_id,
                    payload={
                        "family": spec.family_ref,
                        "revision": 1,
                        "synthesizes": [
                            {"lead": p.lead_id, "rev": p.expected_rev} for p in sorted_parents
                        ],
                    },
                )
                db.execute(
                    """INSERT INTO claim_head(
                        project_id,id,goal_id,family_ref,first_seen_at,
                        current_rev,current_state,visibility
                    ) VALUES (%s,%s,%s,%s,%s,1,'candidate',%s)""",
                    (
                        ctx.project,
                        synthesized_id,
                        spec.goal_id,
                        spec.family_ref,
                        earliest_seen,
                        synth_vis,
                    ),
                )
                assert spec.new_prediction is not None
                _insert_entity_version(
                    db,
                    ctx.project,
                    synth_ver,
                    RecordKind.OTHER,
                    synthesized_id,
                    "1",
                    _digest(
                        [synthesized_id, spec.statement, spec.new_prediction, spec.analysis_id]
                    ),
                    synth_vis,
                    owner_actor_id=ctx.actor,
                    summary=spec.statement,
                    metadata={
                        "lead_id": str(synthesized_id),
                        "rev": 1,
                        "synthesizes": [str(p.lead_id) for p in sorted_parents],
                    },
                    recorded_at=earliest_seen,
                )
                db.execute(
                    """INSERT INTO claim_revision(
                        project_id,lead_id,rev,version_ref,state,disposition,statement,prediction,
                        scope,alternative,discriminator,reason,counter_evidence_refs,source_refs,
                        analysis_id,recorded_by,recorded_at,event_id,visibility
                    ) VALUES (%s,%s,1,%s,'candidate','initial',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (
                        ctx.project,
                        synthesized_id,
                        synth_ver,
                        spec.statement,
                        spec.new_prediction,
                        spec.scope,
                        "coexisting parent hypotheses",
                        spec.discriminator,
                        spec.reason,
                        Jsonb([str(c) for c in spec.counter_evidence_refs]),
                        Jsonb([str(s) for s in spec.source_refs]),
                        spec.analysis_id,
                        ctx.actor,
                        earliest_seen,
                        event,
                        synth_vis,
                    ),
                )
                ancestry_rows = db.execute(
                    """SELECT from_lead_id,to_lead_id FROM claim_relation
                    WHERE project_id=%s AND kind IN ('derives_from','synthesizes')""",
                    (ctx.project,),
                ).fetchall()
                validate_ancestry_acyclic(
                    [(r[0], r[1]) for r in ancestry_rows],
                    [(synthesized_id, p.lead_id) for p in sorted_parents],
                )
                for parent in sorted_parents:
                    rel_id = uuid4()
                    relation_ids.append(rel_id)
                    p_ver, _, p_vis = parent_revs[parent.lead_id]
                    r_vis = _edge_visibility(synth_vis, p_vis)
                    db.execute(
                        """INSERT INTO claim_relation(
                            project_id,id,family_ref,kind,from_lead_id,from_rev,to_lead_id,to_rev,
                            reason,source_refs,analysis_id,recorded_by,event_id,visibility
                        ) VALUES (%s,%s,%s,'synthesizes',%s,1,%s,%s,%s,%s,%s,%s,%s,%s)""",
                        (
                            ctx.project,
                            rel_id,
                            spec.family_ref,
                            synthesized_id,
                            parent.lead_id,
                            parent.expected_rev,
                            spec.reason,
                            Jsonb([str(s) for s in spec.source_refs]),
                            spec.analysis_id,
                            ctx.actor,
                            event,
                            r_vis,
                        ),
                    )
                    _insert_edge(
                        db,
                        ctx.project,
                        synth_ver,
                        ProvenanceKind.DERIVED_FROM,
                        p_ver,
                        event,
                        ctx.actor,
                        r_vis,
                    )
                for sref in spec.source_refs:
                    _insert_edge(
                        db,
                        ctx.project,
                        synth_ver,
                        ProvenanceKind.DERIVED_FROM,
                        sref,
                        event,
                        ctx.actor,
                        _edge_visibility(synth_vis, src_map[sref][1]),
                    )
                for cref in spec.counter_evidence_refs:
                    _insert_edge(
                        db,
                        ctx.project,
                        cref,
                        ProvenanceKind.CHALLENGES,
                        synth_ver,
                        event,
                        ctx.actor,
                        _edge_visibility(synth_vis, ce_map[cref][1]),
                    )
                _insert_edge(
                    db,
                    ctx.project,
                    synth_ver,
                    ProvenanceKind.DERIVED_FROM,
                    spec.analysis_id,
                    event,
                    ctx.actor,
                    "restricted",
                )
            else:
                op_entity = uuid4()
                event = _event(
                    db,
                    ctx,
                    event_type="Knowledge.Updated",
                    aggregate="claim_synthesis",
                    entity=op_entity,
                    version=1,
                    policy=project.policy_id,
                    payload={
                        "family": spec.family_ref,
                        "compatible": [
                            {"lead": p.lead_id, "rev": p.expected_rev} for p in sorted_parents
                        ],
                        "dispatchable": False,
                    },
                )

            # Record pairwise compatible coexistence between parent revisions.
            for idx, left in enumerate(sorted_parents):
                for right in sorted_parents[idx + 1 :]:
                    existing_compat = db.execute(
                        """SELECT id FROM claim_relation
                        WHERE project_id=%s AND kind='compatible'
                          AND from_lead_id=%s AND from_rev=%s
                          AND to_lead_id=%s AND to_rev=%s""",
                        (
                            ctx.project,
                            left.lead_id,
                            left.expected_rev,
                            right.lead_id,
                            right.expected_rev,
                        ),
                    ).fetchone()
                    if existing_compat:
                        relation_ids.append(cast(UUID, existing_compat[0]))
                    else:
                        compat_id = uuid4()
                        relation_ids.append(compat_id)
                        l_ver, _, l_vis = parent_revs[left.lead_id]
                        r_ver, _, r_vis = parent_revs[right.lead_id]
                        c_vis = _edge_visibility(
                            str(spec.visibility), _edge_visibility(l_vis, r_vis)
                        )
                        db.execute(
                            """INSERT INTO claim_relation(
                                project_id,id,family_ref,kind,from_lead_id,from_rev,to_lead_id,to_rev,
                                reason,source_refs,analysis_id,recorded_by,event_id,visibility
                            ) VALUES (%s,%s,%s,'compatible',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                            (
                                ctx.project,
                                compat_id,
                                spec.family_ref,
                                left.lead_id,
                                left.expected_rev,
                                right.lead_id,
                                right.expected_rev,
                                spec.reason,
                                Jsonb([str(s) for s in spec.source_refs]),
                                spec.analysis_id,
                                ctx.actor,
                                event,
                                c_vis,
                            ),
                        )
                        _insert_edge(
                            db,
                            ctx.project,
                            l_ver,
                            ProvenanceKind.EVIDENCE_FOR,
                            r_ver,
                            event,
                            ctx.actor,
                            c_vis,
                        )

            op_payload = {
                "relation_ids": [str(r) for r in relation_ids],
                "synthesized_claim_id": str(synthesized_id) if synthesized_id else None,
                "synthesis_dispatchable": create_synthesis,
                "independent_units": independent_units,
                "semantic_digest": semantic_digest,
            }
            result_id = synthesized_id or relation_ids[0]
            db.execute(
                """INSERT INTO claim_operation(project_id,dedup_key,operation,result_id,payload,event_id)
                VALUES (%s,%s,'synthesize',%s,%s,%s)""",
                (ctx.project, dedup_key, result_id, Jsonb(op_payload), event),
            )
            _save_receipt(db, ctx, request, result_id, event)
            _audit(
                db,
                ctx,
                "synthesize_claims",
                request,
                "synthesized" if create_synthesis else "compatible_coexistence",
                event,
            )
            return self._receipt_from_payload(op_payload, event)

    @staticmethod
    def _receipt_from_payload(payload: dict[str, Any], event_id: UUID) -> SynthesisReceipt:
        raw_claim = payload.get("synthesized_claim_id")
        return SynthesisReceipt(
            event_id=event_id,
            relation_ids=tuple(UUID(r) for r in payload["relation_ids"]),
            synthesized_claim_id=UUID(raw_claim) if raw_claim else None,
            synthesis_dispatchable=bool(payload["synthesis_dispatchable"]),
            independent_units=int(payload["independent_units"]),
        )

    @_retry_contention
    def record_condition_verification(
        self,
        ctx: CommandContext,
        *,
        claim_id: UUID,
        condition: str,
        source_refs: tuple[UUID, ...],
        reason: str,
        visibility: Visibility = Visibility.PUBLIC,
    ) -> tuple[UUID, UUID]:
        """Record an immutable, claim-bound condition verification record (kind='condition')."""
        cond_norm = condition.strip()
        reason_norm = reason.strip()
        if (
            not 0 < len(cond_norm) <= 256
            or not 0 < len(reason_norm) <= 4096
            or not 1 <= len(source_refs) <= 100
            or len(set(source_refs)) != len(source_refs)
            or visibility not in tuple(Visibility)
        ):
            raise Rejected("invalid_claim")
        request = _request(
            ctx,
            "record_condition_verification",
            [claim_id, cond_norm, list(source_refs), reason_norm, str(visibility)],
        )
        with self._authorized(ctx, Scope.JUDGMENT_APPEND, write_project=True) as (
            db,
            project,
            grant,
        ):
            if prior := _claim_replay(db, ctx, request, grant):
                return prior
            cur_rev, claim_vis = _one(
                db.execute(
                    """SELECT current_rev,visibility FROM claim_head
                    WHERE project_id=%s AND id=%s FOR SHARE""",
                    (ctx.project, claim_id),
                )
            )
            claim_ver_ref, rev_vis = _one(
                db.execute(
                    """SELECT version_ref,visibility FROM claim_revision
                    WHERE project_id=%s AND lead_id=%s AND rev=%s""",
                    (ctx.project, claim_id, cur_rev),
                )
            )
            eff_vis = _edge_visibility(str(visibility), _edge_visibility(claim_vis, rev_vis))
            src_map = _verify_versions(
                db,
                ctx.project,
                source_refs,
                allowed_visibility=("public", "restricted"),
                reject_hidden_for_public=eff_vis == "public",
            )
            cond_id = uuid4()
            event = _event(
                db,
                ctx,
                event_type="Knowledge.Updated",
                aggregate="condition",
                entity=cond_id,
                version=1,
                policy=project.policy_id,
                payload={
                    "condition_record": cond_id,
                    "claim": claim_id,
                    "condition": cond_norm,
                    "verified": True,
                },
            )
            _insert_entity_version(
                db,
                ctx.project,
                cond_id,
                RecordKind.CONDITION,
                cond_id,
                "1",
                _digest([claim_id, cond_norm, source_refs, reason_norm]),
                eff_vis,
                owner_actor_id=ctx.actor,
                summary=f"condition={cond_norm} verified=true reason={reason_norm}",
                metadata={
                    "claim_id": str(claim_id),
                    "condition": cond_norm,
                    "verified": True,
                },
            )
            for sref in source_refs:
                _insert_edge(
                    db,
                    ctx.project,
                    cond_id,
                    ProvenanceKind.DERIVED_FROM,
                    sref,
                    event,
                    ctx.actor,
                    _edge_visibility(eff_vis, src_map[sref][1]),
                )
            _insert_edge(
                db,
                ctx.project,
                cond_id,
                ProvenanceKind.EVIDENCE_FOR,
                claim_ver_ref,
                event,
                ctx.actor,
                eff_vis,
            )
            _save_receipt(db, ctx, request, cond_id, event)
            _audit(db, ctx, "record_condition_verification", request, "condition_verified", event)
            return cond_id, event

    @_retry_contention
    def append_judgment(self, ctx: CommandContext, spec: JudgmentSpec) -> JudgmentView:
        spec.validate()
        request = _request(ctx, "append_judgment", asdict(spec))
        with self._authorized(ctx, Scope.JUDGMENT_APPEND, write_project=True) as (
            db,
            project,
            grant,
        ):
            if prior := _claim_replay(db, ctx, request, grant):
                return _load_judgment(db, ctx.project, prior[0])
            # Another staff operation can consume the same transport key between preflight and commit.
            _replay(db, ctx, request, grant)
            head = _one(
                db.execute(
                    """SELECT current_rev,current_state,current_judgment_version,
                    latest_judgment_id,visibility FROM claim_head
                    WHERE project_id=%s AND id=%s FOR UPDATE""",
                    (ctx.project, spec.claim_ref),
                )
            )
            cur_rev, cur_state, cur_jver, latest_jid, claim_vis = head
            if int(cur_jver) != spec.base_version or latest_jid != spec.previous_judgment_ref:
                raise Rejected("version_conflict")

            a_map = _verify_versions(
                db,
                ctx.project,
                (spec.analysis_ref,),
                allowed_visibility=("public", "restricted"),
            )
            if a_map[spec.analysis_ref][0] != "analysis":
                raise Rejected("not_found")
            analysis_meta = a_map[spec.analysis_ref][2]
            snap_map = _verify_versions(
                db,
                ctx.project,
                (spec.snapshot_ref,),
                allowed_visibility=("public", "restricted"),
            )
            if snap_map[spec.snapshot_ref][0] != "snapshot":
                raise Rejected("not_found")
            if analysis_meta.get("snapshot_id") and str(spec.snapshot_ref) != str(
                analysis_meta["snapshot_id"]
            ):
                raise Rejected("invalid_snapshot")
            spec.validate(analysis_meta)
            foundation = check_foundation_support(db, ctx, spec)

            src_map = _verify_versions(
                db,
                ctx.project,
                spec.source_refs,
                allowed_visibility=("public", "restricted"),
                reject_hidden_for_public=spec.visibility == Visibility.PUBLIC,
            )

            prev_rev_row = _one(
                db.execute(
                    """SELECT version_ref,statement,prediction,reopen_conditions,source_refs,
                    counter_evidence_refs,visibility FROM claim_revision
                    WHERE project_id=%s AND lead_id=%s AND rev=%s""",
                    (ctx.project, spec.claim_ref, cur_rev),
                )
            )
            (
                prev_ver_ref,
                prev_stmt,
                prev_pred,
                prev_reopen_conds,
                prev_sources,
                prev_counter_refs,
                prev_rev_vis,
            ) = prev_rev_row

            disp = LeadDisposition(str(spec.disposition))
            reopens_rev = int(cur_rev) if disp == LeadDisposition.REOPEN else None
            prev_source_set = set(prev_sources)
            has_new_sources = any(
                str(s) not in prev_source_set and src_map[s][0] != "condition"
                for s in spec.source_refs
            )
            reopen_conds = (
                spec.missing_conditions or (spec.next_question[:256],)
                if disp == LeadDisposition.DEFER
                else ()
            )
            condition_records_satisfied = [
                str(meta["condition"]).strip()
                for _ref, (kind, _vis, meta) in src_map.items()
                if kind == "condition"
                and meta.get("verified") is True
                and meta.get("claim_id") == str(spec.claim_ref)
                and isinstance(meta.get("condition"), str)
                and meta["condition"].strip()
            ]
            missing_set = {c.strip() for c in spec.missing_conditions if c.strip()}
            verified_satisfied = tuple(
                dict.fromkeys(
                    c.strip()
                    for c in (*spec.satisfied_reopen_conditions, *condition_records_satisfied)
                    if c.strip() and c.strip() not in missing_set
                )
            )
            next_state = lead_transition(
                LeadState(cur_state),
                disp,
                discriminator=spec.next_question,
                reason=spec.reason,
                reopen_conditions=reopen_conds,
                reopens_rev=reopens_rev,
                satisfied_conditions=verified_satisfied,
                existing_reopen_conditions=tuple(prev_reopen_conds),
                has_new_sources=has_new_sources,
            )

            new_lead_rev = int(cur_rev) + 1
            new_jver = int(cur_jver) + 1
            lead_ver_ref = uuid4()
            judgment_id = uuid4()
            now = _clock(db)
            eff_vis = _edge_visibility(
                str(spec.visibility), _edge_visibility(claim_vis, prev_rev_vis)
            )

            lead_event = _event(
                db,
                ctx,
                event_type="Lead.Revised",
                aggregate="lead",
                entity=spec.claim_ref,
                version=new_lead_rev,
                policy=project.policy_id,
                payload={
                    "lead": spec.claim_ref,
                    "rev": new_lead_rev,
                    "state": str(next_state),
                    "disposition": str(spec.disposition),
                    "judgment": judgment_id,
                },
            )
            j_event = _event(
                db,
                ctx,
                event_type="Judgment.Appended",
                aggregate="judgment",
                entity=spec.claim_ref,
                version=new_jver,
                policy=project.policy_id,
                payload={
                    "judgment": judgment_id,
                    "claim": spec.claim_ref,
                    "version": new_jver,
                    "assessment": str(spec.assessment),
                    "disposition": str(spec.disposition),
                    "analysis_mode": str(spec.analysis_mode),
                    "analysis": spec.analysis_ref,
                    "snapshot": spec.snapshot_ref,
                },
            )

            _insert_entity_version(
                db,
                ctx.project,
                lead_ver_ref,
                RecordKind.OTHER,
                spec.claim_ref,
                str(new_lead_rev),
                _digest([spec.claim_ref, new_lead_rev, judgment_id, spec.reason]),
                eff_vis,
                owner_actor_id=ctx.actor,
                summary=prev_stmt,
                metadata={
                    "lead_id": str(spec.claim_ref),
                    "rev": new_lead_rev,
                    "state": str(next_state),
                    "judgment_id": str(judgment_id),
                },
                recorded_at=now,
            )
            _insert_entity_version(
                db,
                ctx.project,
                judgment_id,
                RecordKind.OTHER,
                judgment_id,
                str(new_jver),
                _digest([judgment_id, asdict(spec)]),
                eff_vis,
                owner_actor_id=ctx.actor,
                summary=spec.reason,
                metadata={
                    "claim_ref": str(spec.claim_ref),
                    "version": new_jver,
                    "assessment": str(spec.assessment),
                    "disposition": str(spec.disposition),
                    "analysis_mode": str(spec.analysis_mode),
                    "independent_units": spec.independent_units,
                },
                recorded_at=now,
            )

            counter_refs = list(prev_counter_refs)
            if spec.assessment == Assessment.CHALLENGES and str(judgment_id) not in counter_refs:
                counter_refs.append(str(judgment_id))

            db.execute(
                """INSERT INTO claim_revision(
                    project_id,lead_id,rev,version_ref,state,disposition,statement,prediction,
                    scope,alternative,discriminator,reason,reopen_conditions,counter_evidence_refs,
                    source_refs,analysis_id,reopens_rev,recorded_by,recorded_at,event_id,visibility
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    ctx.project,
                    spec.claim_ref,
                    new_lead_rev,
                    lead_ver_ref,
                    str(next_state),
                    str(disp),
                    prev_stmt,
                    prev_pred,
                    spec.scope,
                    spec.alternative,
                    spec.next_question,
                    spec.reason,
                    Jsonb(list(reopen_conds)),
                    Jsonb(counter_refs),
                    Jsonb([str(s) for s in spec.source_refs]),
                    spec.analysis_ref,
                    reopens_rev,
                    ctx.actor,
                    now,
                    lead_event,
                    eff_vis,
                ),
            )
            db.execute(
                """INSERT INTO evidence_judgment(
                    project_id,id,claim_id,claim_rev,version,previous_judgment_id,analysis_ref,
                    snapshot_ref,criteria_ref,source_refs,assessment,disposition,analysis_mode,
                    reason,alternative,next_question,scope,independent_units,unit_definition_ref,
                    cost_units,missing_conditions,recorded_by,recorded_at,event_id,visibility
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    ctx.project,
                    judgment_id,
                    spec.claim_ref,
                    new_lead_rev,
                    new_jver,
                    spec.previous_judgment_ref,
                    spec.analysis_ref,
                    spec.snapshot_ref,
                    spec.criteria_ref,
                    Jsonb([str(s) for s in spec.source_refs]),
                    str(spec.assessment),
                    str(spec.disposition),
                    str(spec.analysis_mode),
                    spec.reason,
                    spec.alternative,
                    spec.next_question,
                    spec.scope,
                    spec.independent_units,
                    spec.unit_definition_ref,
                    spec.cost_units,
                    Jsonb(list(spec.missing_conditions)),
                    ctx.actor,
                    now,
                    j_event,
                    eff_vis,
                ),
            )
            db.execute(
                """UPDATE claim_head
                SET current_rev=%s,current_state=%s,current_judgment_version=%s,
                    latest_judgment_id=%s,row_version=row_version+1
                WHERE project_id=%s AND id=%s""",
                (new_lead_rev, str(next_state), new_jver, judgment_id, ctx.project, spec.claim_ref),
            )

            _insert_edge(
                db,
                ctx.project,
                lead_ver_ref,
                ProvenanceKind.SUPERSEDES,
                prev_ver_ref,
                lead_event,
                ctx.actor,
                eff_vis,
            )
            if reopens_rev is not None:
                _insert_edge(
                    db,
                    ctx.project,
                    lead_ver_ref,
                    ProvenanceKind.REOPENS,
                    prev_ver_ref,
                    lead_event,
                    ctx.actor,
                    eff_vis,
                )
            _insert_edge(
                db,
                ctx.project,
                judgment_id,
                ProvenanceKind.DERIVED_FROM,
                spec.analysis_ref,
                j_event,
                ctx.actor,
                _edge_visibility(eff_vis, a_map[spec.analysis_ref][1]),
            )
            _insert_edge(
                db,
                ctx.project,
                judgment_id,
                ProvenanceKind.DERIVED_FROM,
                spec.snapshot_ref,
                j_event,
                ctx.actor,
                _edge_visibility(eff_vis, snap_map[spec.snapshot_ref][1]),
            )
            for sref in spec.source_refs:
                _insert_edge(
                    db,
                    ctx.project,
                    judgment_id,
                    ProvenanceKind.DERIVED_FROM,
                    sref,
                    j_event,
                    ctx.actor,
                    _edge_visibility(eff_vis, src_map[sref][1]),
                )
            if spec.previous_judgment_ref is not None:
                _insert_edge(
                    db,
                    ctx.project,
                    judgment_id,
                    ProvenanceKind.SUPERSEDES,
                    spec.previous_judgment_ref,
                    j_event,
                    ctx.actor,
                    eff_vis,
                )
                if disp == LeadDisposition.REOPEN:
                    _insert_edge(
                        db,
                        ctx.project,
                        judgment_id,
                        ProvenanceKind.REOPENS,
                        spec.previous_judgment_ref,
                        j_event,
                        ctx.actor,
                        eff_vis,
                    )
            j_edge = (
                ProvenanceKind.SUPPORTS
                if spec.assessment == Assessment.SUPPORTS
                else ProvenanceKind.CHALLENGES
                if spec.assessment == Assessment.CHALLENGES
                else ProvenanceKind.EVIDENCE_FOR
            )
            _insert_edge(
                db, ctx.project, judgment_id, j_edge, lead_ver_ref, j_event, ctx.actor, eff_vis
            )

            if foundation is not None:
                db.execute(
                    "INSERT INTO research_support VALUES (%s,%s,%s)",
                    (ctx.project, judgment_id, foundation),
                )
            _save_receipt(db, ctx, request, judgment_id, j_event)
            _audit(db, ctx, "append_judgment", request, str(spec.assessment), j_event)
            return _load_judgment(db, ctx.project, judgment_id)

    def list_judgments(
        self,
        ctx: CommandContext,
        *,
        claim_id: UUID | None = None,
        disposition: JudgmentDisposition | None = None,
        include_restricted: bool = True,
    ) -> tuple[JudgmentView, ...]:
        with self._authorized(ctx, Scope.RESEARCH_READ) as (db, _, _grant):
            allowed = list(_visible_levels(include_restricted))
            rows = db.execute(
                """SELECT id,claim_id,version,previous_judgment_id,analysis_ref,snapshot_ref,
                criteria_ref,source_refs,assessment,disposition,analysis_mode,reason,alternative,
                next_question,scope,independent_units,unit_definition_ref,cost_units,
                missing_conditions,recorded_at,visibility
                FROM evidence_judgment
                WHERE project_id=%s AND visibility=ANY(%s)
                  AND (%s OR NOT EXISTS (SELECT FROM publication_blocked b WHERE
                      (b.project_id,b.id)=(evidence_judgment.project_id,evidence_judgment.id)))
                  AND (%s::uuid IS NULL OR claim_id=%s::uuid)
                  AND (%s::text IS NULL OR disposition=%s::text)
                ORDER BY recorded_at,claim_id,version""",
                (
                    ctx.project,
                    allowed,
                    include_restricted,
                    claim_id,
                    claim_id,
                    str(disposition) if disposition else None,
                    str(disposition) if disposition else None,
                ),
            ).fetchall()
            return tuple(_row_to_judgment(row) for row in rows)

    @_retry_contention
    def record_knowledge(self, ctx: CommandContext, spec: KnowledgeSpec) -> KnowledgeItemView:
        spec.validate()
        request = _request(ctx, "record_knowledge", asdict(spec))
        with self._authorized(ctx, Scope.JUDGMENT_APPEND, write_project=True) as (
            db,
            project,
            grant,
        ):
            if prior := _claim_replay(db, ctx, request, grant):
                return _load_knowledge(db, ctx.project, prior[0])
            claim_rev, first_seen, claim_vis = _one(
                db.execute(
                    """SELECT current_rev,first_seen_at,visibility FROM claim_head
                    WHERE project_id=%s AND id=%s FOR SHARE""",
                    (ctx.project, spec.claim_id),
                )
            )
            claim_ver_ref, claim_rev_vis = _one(
                db.execute(
                    """SELECT version_ref,visibility FROM claim_revision
                    WHERE project_id=%s AND lead_id=%s AND rev=%s""",
                    (ctx.project, spec.claim_id, claim_rev),
                )
            )
            judgment_vis = "public"
            if spec.judgment_id is not None:
                (_, judgment_vis) = _one(
                    db.execute(
                        "SELECT id,visibility FROM evidence_judgment WHERE project_id=%s AND id=%s AND claim_id=%s",
                        (ctx.project, spec.judgment_id, spec.claim_id),
                    )
                )
            src_map = _verify_versions(
                db,
                ctx.project,
                spec.source_refs,
                allowed_visibility=("public", "restricted"),
                reject_hidden_for_public=spec.visibility == Visibility.PUBLIC,
            )
            if spec.knowledge_id is None:
                knowledge_id = uuid4()
                rev = 1
                first_observed = first_seen
                db.execute(
                    """INSERT INTO knowledge_head(project_id,id,claim_id,first_observed_at,current_rev)
                    VALUES (%s,%s,%s,%s,1)""",
                    (ctx.project, knowledge_id, spec.claim_id, first_observed),
                )
            else:
                knowledge_id = spec.knowledge_id
                cur_rev, existing_claim, first_observed = _one(
                    db.execute(
                        """SELECT current_rev,claim_id,first_observed_at FROM knowledge_head
                        WHERE project_id=%s AND id=%s FOR UPDATE""",
                        (ctx.project, knowledge_id),
                    )
                )
                if existing_claim != spec.claim_id:
                    raise Rejected("not_found")
                if int(cur_rev) != spec.expected_rev:
                    raise Rejected("version_conflict")
                rev = int(cur_rev) + 1
                db.execute(
                    "UPDATE knowledge_head SET current_rev=%s WHERE project_id=%s AND id=%s",
                    (rev, ctx.project, knowledge_id),
                )
            revision_id = uuid4()
            eff_vis = _edge_visibility(
                str(spec.visibility),
                _edge_visibility(_edge_visibility(claim_vis, claim_rev_vis), judgment_vis),
            )
            event = _event(
                db,
                ctx,
                event_type="Knowledge.Updated",
                aggregate="knowledge",
                entity=knowledge_id,
                version=rev,
                policy=project.policy_id,
                payload={
                    "knowledge": knowledge_id,
                    "revision": revision_id,
                    "rev": rev,
                    "claim": spec.claim_id,
                },
            )
            _insert_entity_version(
                db,
                ctx.project,
                revision_id,
                RecordKind.OTHER,
                knowledge_id,
                str(rev),
                _digest([knowledge_id, rev, spec.summary, spec.scope, spec.source_refs]),
                eff_vis,
                owner_actor_id=ctx.actor,
                summary=spec.summary,
                metadata={
                    "knowledge_id": str(knowledge_id),
                    "rev": rev,
                    "claim_id": str(spec.claim_id),
                },
            )
            db.execute(
                """INSERT INTO knowledge_revision(
                    project_id,knowledge_id,rev,revision_id,claim_id,claim_rev,judgment_id,
                    summary,scope,first_observed_at,source_refs,recorded_by,event_id,visibility
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    ctx.project,
                    knowledge_id,
                    rev,
                    revision_id,
                    spec.claim_id,
                    claim_rev,
                    spec.judgment_id,
                    spec.summary,
                    spec.scope,
                    first_observed,
                    Jsonb([str(s) for s in spec.source_refs]),
                    ctx.actor,
                    event,
                    eff_vis,
                ),
            )
            _insert_edge(
                db,
                ctx.project,
                revision_id,
                ProvenanceKind.SUMMARIZES,
                claim_ver_ref,
                event,
                ctx.actor,
                eff_vis,
            )
            if spec.judgment_id is not None:
                _insert_edge(
                    db,
                    ctx.project,
                    revision_id,
                    ProvenanceKind.DERIVED_FROM,
                    spec.judgment_id,
                    event,
                    ctx.actor,
                    eff_vis,
                )
            for sref in spec.source_refs:
                _insert_edge(
                    db,
                    ctx.project,
                    revision_id,
                    ProvenanceKind.DERIVED_FROM,
                    sref,
                    event,
                    ctx.actor,
                    _edge_visibility(eff_vis, src_map[sref][1]),
                )
            _save_receipt(db, ctx, request, revision_id, event)
            _audit(db, ctx, "record_knowledge", request, "knowledge_updated", event)
            return _load_knowledge(db, ctx.project, revision_id)

    @_retry_contention
    def retract_knowledge(self, ctx: CommandContext, revision_id: UUID, reason: str) -> UUID:
        if not 0 < len(reason.strip()) <= 4096:
            raise Rejected("invalid_knowledge")
        request = _request(ctx, "retract_knowledge", [revision_id, reason])
        with self._authorized(ctx, Scope.JUDGMENT_APPEND, write_project=True) as (
            db,
            project,
            grant,
        ):
            if prior := _claim_replay(db, ctx, request, grant):
                return prior[1]
            knowledge_id, rev = _one(
                db.execute(
                    """SELECT knowledge_id,rev FROM knowledge_revision
                    WHERE project_id=%s AND revision_id=%s""",
                    (ctx.project, revision_id),
                )
            )
            existing = db.execute(
                "SELECT event_id FROM knowledge_retraction WHERE project_id=%s AND revision_id=%s",
                (ctx.project, revision_id),
            ).fetchone()
            if existing is not None:
                existing_event = cast(UUID, existing[0])
                _save_receipt(db, ctx, request, revision_id, existing_event)
                return existing_event
            (next_ver,) = _one(
                db.execute(
                    """SELECT COALESCE(max(aggregate_version),0)+1 FROM domain_event
                    WHERE project_id=%s AND aggregate_type='knowledge_retraction'
                      AND aggregate_id=%s""",
                    (ctx.project, revision_id),
                )
            )
            event = _event(
                db,
                ctx,
                event_type="Knowledge.Updated",
                aggregate="knowledge_retraction",
                entity=revision_id,
                version=int(next_ver),
                policy=project.policy_id,
                payload={
                    "knowledge": knowledge_id,
                    "revision": revision_id,
                    "rev": rev,
                    "retracted": True,
                },
            )
            db.execute(
                """INSERT INTO knowledge_retraction(project_id,revision_id,reason,retracted_by,event_id)
                VALUES (%s,%s,%s,%s,%s)""",
                (ctx.project, revision_id, reason, ctx.actor, event),
            )
            _save_receipt(db, ctx, request, revision_id, event)
            _audit(db, ctx, "retract_knowledge", request, "knowledge_retracted", event)
            return event

    def query_knowledge(
        self,
        ctx: CommandContext,
        *,
        claim_id: UUID | None = None,
        source_ref: UUID | None = None,
        candidate_ids: tuple[UUID, ...] | None = None,
        include_restricted: bool = True,
    ) -> tuple[KnowledgeItemView, ...]:
        """Return only non-retracted knowledge items whose edges AND endpoints are all visible."""
        with self._authorized(ctx, Scope.RESEARCH_READ) as (db, _, _grant):
            allowed = list(_visible_levels(include_restricted))
            if source_ref is not None:
                # Never leak existence of invisible/hidden/cross-project source_ref.
                visible_source = db.execute(
                    """SELECT 1 FROM entity_version
                    WHERE project_id=%s AND id=%s AND visibility=ANY(%s)""",
                    (ctx.project, source_ref, allowed),
                ).fetchone()
                if visible_source is None:
                    return ()
            rows = db.execute(
                """SELECT k.revision_id,k.knowledge_id,k.rev,k.claim_id,k.summary,
                k.source_refs,k.first_observed_at,k.scope
                FROM knowledge_revision k
                JOIN claim_revision cr ON (cr.project_id,cr.lead_id,cr.rev)=(k.project_id,k.claim_id,k.claim_rev)
                WHERE k.project_id=%s
                  AND (%s OR NOT EXISTS (SELECT FROM publication_blocked b WHERE
                      (b.project_id,b.id)=(k.project_id,k.revision_id)))
                  AND k.visibility=ANY(%s)
                  AND cr.visibility=ANY(%s)
                  AND NOT EXISTS(
                      SELECT 1 FROM knowledge_retraction r
                      WHERE r.project_id=k.project_id AND r.revision_id=k.revision_id
                  )
                  AND (%s::uuid IS NULL OR k.claim_id=%s::uuid)
                  AND (%s::uuid[] IS NULL OR k.revision_id=ANY(%s::uuid[]))
                  AND NOT EXISTS(
                      SELECT 1 FROM provenance_edge pe
                      JOIN entity_version ev ON (ev.project_id,ev.id)=(pe.project_id,pe.to_version_id)
                      WHERE pe.project_id=k.project_id
                        AND pe.from_version_id=k.revision_id
                        AND pe.kind='derived_from'
                        AND (NOT (pe.visibility=ANY(%s)) OR NOT (ev.visibility=ANY(%s)))
                  )
                  AND (%s::uuid IS NULL OR EXISTS(
                      SELECT 1 FROM provenance_edge pe
                      JOIN entity_version ev ON (ev.project_id,ev.id)=(pe.project_id,pe.to_version_id)
                      WHERE pe.project_id=k.project_id
                        AND pe.from_version_id=k.revision_id
                        AND pe.to_version_id=%s::uuid
                        AND pe.visibility=ANY(%s)
                        AND ev.visibility=ANY(%s)
                  ))
                ORDER BY k.recorded_at,k.knowledge_id,k.rev""",
                (
                    ctx.project,
                    include_restricted,
                    allowed,
                    allowed,
                    claim_id,
                    claim_id,
                    list(candidate_ids) if candidate_ids is not None else None,
                    list(candidate_ids) if candidate_ids is not None else None,
                    allowed,
                    allowed,
                    source_ref,
                    source_ref,
                    allowed,
                    allowed,
                ),
            ).fetchall()
            return tuple(
                KnowledgeItemView(
                    revision_ref=r[0],
                    knowledge_id=r[1],
                    rev=int(r[2]),
                    claim_ref=r[3],
                    summary=r[4],
                    source_refs=tuple(UUID(s) for s in r[5]),
                    first_observed_at=r[6],
                    scope=r[7],
                )
                for r in rows
            )

    def get_record(
        self,
        ctx: CommandContext,
        record_id: UUID,
        *,
        role: Literal["staff", "agent", "executor"] = "staff",
        delegated_run: UUID | None = None,
        has_research_read: bool = True,
    ) -> RecordViewData:
        """Per-record ACL and visibility projection. Hidden or cross-project records return not_found."""
        with self._authorized(ctx, Scope.READ) as (db, _, grant):
            if role == "staff":
                _authorize(db, ctx, grant, Scope.RESEARCH_READ)
            row = db.execute(
                """SELECT id,kind,version,sha256,visibility,owner_actor_id,producer_run_id,
                summary,recorded_at FROM entity_version
                WHERE project_id=%s AND id=%s AND (%s OR NOT EXISTS (SELECT FROM publication_blocked b
                    WHERE (b.project_id,b.id)=(entity_version.project_id,entity_version.id)))""",
                (ctx.project, record_id, role == "staff"),
            ).fetchone()
            if role == "agent" and not has_research_read:
                # Without research:read, an agent may only read its own task receipt
                # or a frozen material_schema referenced by a task offered to its grant.
                own_receipt = (
                    row is not None
                    and row[1] == "receipt"
                    and row[5] == ctx.actor
                    and row[4] != "hidden"
                )
                offered_schema = (
                    row is not None
                    and row[1] == "schema"
                    and row[4] == "public"
                    and db.execute(
                        """SELECT 1 FROM task_material tm
                        JOIN executor_offer eo ON (eo.project_id,eo.task_id)=(tm.project_id,tm.task_id)
                        WHERE tm.project_id=%s AND tm.schema_id=%s
                          AND eo.grant_id=%s AND eo.consent_version=%s""",
                        (ctx.project, record_id, ctx.grant, ctx.consent_version),
                    ).fetchone()
                    is not None
                )
                if not (own_receipt or offered_schema):
                    raise Rejected("scope_denied")
            if row is None:
                raise Rejected("not_found")
            rid, kind, version, sha256, visibility, owner_actor, prod_run, summary, recorded_at = (
                row
            )
            if visibility == "hidden":
                raise Rejected("not_found")
            if role == "agent":
                if visibility == "restricted":
                    own_receipt = kind == "receipt" and owner_actor == ctx.actor
                    selected = (
                        db.execute(
                            """SELECT 1 FROM grant_input
                            WHERE project_id=%s AND grant_id=%s AND consent_version=%s AND artifact_id=%s""",
                            (ctx.project, ctx.grant, ctx.consent_version, rid),
                        ).fetchone()
                        is not None
                    )
                    if not (own_receipt or selected):
                        raise Rejected("not_found")
            elif role == "executor":
                if delegated_run is None:
                    raise Rejected("scope_denied")
                in_run = (
                    prod_run == delegated_run
                    or kind in ("schema", "policy")
                    or db.execute(
                        """SELECT 1 FROM context_item
                        WHERE project_id=%s AND run_id=%s AND artifact_id=%s""",
                        (ctx.project, delegated_run, rid),
                    ).fetchone()
                    is not None
                )
                if not in_run:
                    raise Rejected("not_found")

            allowed_edge_vis = ["public", "restricted"] if role == "staff" else ["public"]
            if role == "agent":
                edge_rows = db.execute(
                    """SELECT DISTINCT pe.to_version_id FROM provenance_edge pe
                    JOIN entity_version ev ON (ev.project_id,ev.id)=(pe.project_id,pe.to_version_id)
                    WHERE pe.project_id=%s AND pe.from_version_id=%s
                      AND NOT EXISTS (SELECT FROM publication_blocked b WHERE (b.project_id,b.id)=(ev.project_id,ev.id))
                      AND pe.visibility<>'hidden' AND ev.visibility<>'hidden'
                      AND (
                          (pe.visibility='public' AND ev.visibility='public')
                          OR (ev.kind='receipt' AND ev.owner_actor_id=%s)
                          OR EXISTS(
                              SELECT 1 FROM grant_input gi
                              WHERE gi.project_id=ev.project_id AND gi.grant_id=%s
                                AND gi.consent_version=%s AND gi.artifact_id=ev.id
                          )
                      )
                    ORDER BY pe.to_version_id""",
                    (ctx.project, rid, ctx.actor, ctx.grant, ctx.consent_version),
                ).fetchall()
            elif role == "executor":
                edge_rows = db.execute(
                    """SELECT DISTINCT pe.to_version_id FROM provenance_edge pe
                    JOIN entity_version ev ON (ev.project_id,ev.id)=(pe.project_id,pe.to_version_id)
                    WHERE pe.project_id=%s AND pe.from_version_id=%s
                      AND NOT EXISTS (SELECT FROM publication_blocked b WHERE (b.project_id,b.id)=(ev.project_id,ev.id))
                      AND pe.visibility<>'hidden' AND ev.visibility<>'hidden'
                      AND (
                          ev.producer_run_id=%s
                          OR EXISTS(
                              SELECT 1 FROM context_item ci
                              WHERE ci.project_id=ev.project_id AND ci.run_id=%s AND ci.artifact_id=ev.id
                          )
                      )
                    ORDER BY pe.to_version_id""",
                    (ctx.project, rid, delegated_run, delegated_run),
                ).fetchall()
            else:
                edge_rows = db.execute(
                    """SELECT DISTINCT pe.to_version_id FROM provenance_edge pe
                    JOIN entity_version ev ON (ev.project_id,ev.id)=(pe.project_id,pe.to_version_id)
                    WHERE pe.project_id=%s AND pe.from_version_id=%s
                      AND pe.visibility=ANY(%s) AND ev.visibility=ANY(%s)
                    ORDER BY pe.to_version_id""",
                    (ctx.project, rid, allowed_edge_vis, allowed_edge_vis),
                ).fetchall()

            return RecordViewData(
                ref=rid,
                kind=RecordKind(kind),
                version=version,
                sha256=sha256,
                recorded_at=recorded_at,
                source_refs=tuple(r[0] for r in edge_rows),
                authorized_content=summary,
            )

    def claim_history(
        self, ctx: CommandContext, lead_id: UUID, *, include_restricted: bool = True
    ) -> EvidenceGraphSummary:
        """Inspect complete authorized revision, relation, conflict and judgment history of a claim."""
        with self._authorized(ctx, Scope.RESEARCH_READ) as (db, _, _grant):
            allowed = list(_visible_levels(include_restricted))
            head = db.execute(
                """SELECT goal_id,family_ref,first_seen_at,current_rev,current_state,
                current_judgment_version,visibility FROM claim_head
                WHERE project_id=%s AND id=%s AND (%s OR NOT EXISTS (
                  SELECT FROM claim_revision c JOIN publication_blocked b
                  ON (b.project_id,b.id)=(c.project_id,c.version_ref) WHERE
                  (c.project_id,c.lead_id,c.rev)=(claim_head.project_id,claim_head.id,claim_head.current_rev)))""",
                (ctx.project, lead_id, include_restricted),
            ).fetchone()
            if head is None or head[6] not in allowed:
                raise Rejected("not_found")
            rev_rows = db.execute(
                """SELECT lead_id,rev,version_ref,state,disposition,statement,prediction,scope,
                alternative,discriminator,reason,reopen_conditions,counter_evidence_refs,
                source_refs,analysis_id,reopens_rev,recorded_at,visibility
                FROM claim_revision
                WHERE project_id=%s AND lead_id=%s AND visibility=ANY(%s)
                  AND (%s OR NOT EXISTS (SELECT FROM publication_blocked b WHERE
                    (b.project_id,b.id)=(claim_revision.project_id,claim_revision.version_ref)))
                ORDER BY rev""",
                (ctx.project, lead_id, allowed, include_restricted),
            ).fetchall()
            revisions = tuple(
                ClaimRevisionView(
                    lead_id=r[0],
                    rev=int(r[1]),
                    version_ref=r[2],
                    state=LeadState(r[3]),
                    disposition=LeadDisposition(r[4]),
                    statement=r[5],
                    prediction=r[6],
                    scope=r[7],
                    alternative=r[8],
                    discriminator=r[9],
                    reason=r[10],
                    reopen_conditions=tuple(r[11]),
                    counter_evidence_refs=tuple(UUID(x) for x in r[12]),
                    source_refs=tuple(UUID(x) for x in r[13]),
                    analysis_id=r[14],
                    reopens_rev=int(r[15]) if r[15] is not None else None,
                    recorded_at=r[16],
                    visibility=Visibility(r[17]),
                )
                for r in rev_rows
            )
            rel_rows = db.execute(
                """SELECT r.id,r.family_ref,r.kind,r.from_lead_id,r.from_rev,r.to_lead_id,
                r.to_rev,r.reason,r.source_refs,r.analysis_id,r.recorded_at
                FROM claim_relation r
                JOIN claim_revision f ON (f.project_id,f.lead_id,f.rev)=(r.project_id,r.from_lead_id,r.from_rev)
                JOIN claim_revision t ON (t.project_id,t.lead_id,t.rev)=(r.project_id,r.to_lead_id,r.to_rev)
                WHERE r.project_id=%s AND (r.from_lead_id=%s OR r.to_lead_id=%s)
                  AND r.visibility=ANY(%s) AND f.visibility=ANY(%s) AND t.visibility=ANY(%s)
                  AND (%s OR NOT EXISTS (SELECT FROM publication_blocked b WHERE
                    b.project_id=r.project_id AND b.id IN (f.version_ref,t.version_ref,r.analysis_id)))
                ORDER BY r.recorded_at,r.id""",
                (ctx.project, lead_id, lead_id, allowed, allowed, allowed, include_restricted),
            ).fetchall()
            relations = tuple(
                ClaimRelationView(
                    id=r[0],
                    family_ref=r[1],
                    kind=ClaimRelationKind(r[2]),
                    from_lead_id=r[3],
                    from_rev=int(r[4]),
                    to_lead_id=r[5],
                    to_rev=int(r[6]),
                    reason=r[7],
                    source_refs=tuple(UUID(x) for x in r[8]),
                    analysis_id=r[9],
                    recorded_at=r[10],
                )
                for r in rel_rows
            )
            conf_rows = db.execute(
                """SELECT id,lead_id,lead_rev,version_ref,analysis_id,source_refs,
                alternative,discriminator,reason,recorded_at
                FROM claim_conflict
                WHERE project_id=%s AND lead_id=%s AND visibility=ANY(%s)
                  AND (%s OR NOT EXISTS (SELECT FROM publication_blocked b WHERE
                    (b.project_id,b.id)=(claim_conflict.project_id,claim_conflict.version_ref)))
                ORDER BY recorded_at,id""",
                (ctx.project, lead_id, allowed, include_restricted),
            ).fetchall()
            conflicts = tuple(
                ConflictView(
                    id=r[0],
                    lead_id=r[1],
                    lead_rev=int(r[2]),
                    version_ref=r[3],
                    analysis_id=r[4],
                    source_refs=tuple(UUID(x) for x in r[5]),
                    alternative=r[6],
                    discriminator=r[7],
                    reason=r[8],
                    recorded_at=r[9],
                )
                for r in conf_rows
            )
            j_rows = db.execute(
                """SELECT id,claim_id,version,previous_judgment_id,analysis_ref,snapshot_ref,
                criteria_ref,source_refs,assessment,disposition,analysis_mode,reason,alternative,
                next_question,scope,independent_units,unit_definition_ref,cost_units,
                missing_conditions,recorded_at,visibility
                FROM evidence_judgment
                WHERE project_id=%s AND claim_id=%s AND visibility=ANY(%s)
                  AND (%s OR NOT EXISTS (SELECT FROM publication_blocked b WHERE
                    (b.project_id,b.id)=(evidence_judgment.project_id,evidence_judgment.id)))
                ORDER BY version""",
                (ctx.project, lead_id, allowed, include_restricted),
            ).fetchall()
            judgments = tuple(_row_to_judgment(r) for r in j_rows)
            analysis_ids = tuple(
                dict.fromkeys(
                    [
                        *(r.analysis_id for r in revisions if r.analysis_id),
                        *(rel.analysis_id for rel in relations if rel.analysis_id),
                        *(j.record.analysis_ref for j in judgments),
                    ]
                )
            )
            units = _deduplicated_units(db, ctx.project, analysis_ids)
            return EvidenceGraphSummary(
                lead_id=lead_id,
                goal_id=head[0],
                family_ref=head[1],
                first_seen_at=head[2],
                current_rev=int(head[3]),
                current_state=LeadState(head[4]),
                current_judgment_version=int(head[5]),
                revisions=revisions,
                relations=relations,
                conflicts=conflicts,
                judgments=judgments,
                independent_units=units,
            )
