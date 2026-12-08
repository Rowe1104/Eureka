"""Advance one bounded Development study from an exact selected counter experiment."""

import argparse
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from os import environ
from time import sleep
from typing import Any, Literal
from uuid import UUID, uuid5

import psycopg
from psycopg import Connection
from psycopg.types.json import Jsonb

from eureka.agenda import AgendaRequest
from eureka.agenda_cycle import public_counter_replay
from eureka.agenda_host import AgendaHost, selected_direction
from eureka.dare.agenda_cycle_contracts import CycleDecision
from eureka.dare.counter_contracts import CounterResult
from eureka.dare.counter_execution import CounterExecution
from eureka.dare.counter_planning import check_plan_authority
from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.domain.execution import Attempt
from eureka.dare.foundation_refs import checked_sources, version_ancestry
from eureka.dare.postgres import Grant, ProjectGate, _authorize, _clock, _grants, _one
from eureka.dare.postgres_materials import LiveAttempt
from eureka.dare.postgres_research import _goal
from eureka.dare.research_foundation import HypothesisReview, Link, ResearchDraft, ResearchFinding
from eureka.discovery_host import _VersionCommands
from eureka.private_agenda_counter import AgendaCounterStudy
from eureka.private_runtime import Deployment


@dataclass(frozen=True)
class Evidence:
    manifest: UUID
    finding: UUID
    viewer: CommandContext
    decision: UUID | None = None

    def check(self, db: Connection) -> None:
        _authorize(
            db, self.viewer, _grants(db, self.viewer)[self.viewer.grant], Scope.RESEARCH_READ
        )
        withdrawn, ids = version_ancestry(db, self.viewer, self.decision or self.finding)
        checked_sources(db, self.viewer, ids)
        if withdrawn:
            raise Rejected("withdrawn_reference")
        check_plan_authority(db, self.viewer, self.manifest)


class _ContinuationExecution(CounterExecution):
    guard: Callable[[Connection], None]

    @contextmanager
    def _live(
        self, ctx: CommandContext, workflow: UUID, task: UUID, attempt: Attempt
    ) -> Iterator[tuple[Connection, LiveAttempt]]:
        with super()._live(ctx, workflow, task, attempt) as (db, live):
            self.guard(db)
            yield db, live


class _ContinuationAgenda(AgendaHost):
    guard: Callable[[Connection], None]

    @contextmanager
    def _authorized(
        self,
        ctx: CommandContext,
        scope: Scope,
        *,
        write_project: bool = False,
        allow_paused: bool = False,
    ) -> Iterator[tuple[Connection, ProjectGate, Grant]]:
        with super()._authorized(
            ctx, scope, write_project=write_project, allow_paused=allow_paused
        ) as result:
            self.guard(result[0])
            yield result


def _fenced(root: UUID, error: Rejected) -> dict[str, Any]:
    reason = str(error)
    if reason not in {
        "forbidden",
        "stale_generation",
        "material_scope",
        "withdrawn_reference",
        "gate_closed",
        "workflow_inactive",
        "cycle_deadline",
        "transaction_busy",
        "agenda_selection_unavailable",
        "agenda_development_enrollment_required",
    }:
        raise error
    # A failed grant fences any private fields from earlier iterations of the same command.
    return dict(
        root_selection=str(root),
        opportunities=3,
        rounds=[],
        history_visible=False,
        status="stop" if reason == "cycle_deadline" else "waiting",
        reason=reason,
    )


class AgendaCycles(AgendaCounterStudy):
    def _root(self, root: UUID) -> tuple[datetime, int]:
        ctx = self.ctx("manager", "development-cycles/root")
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, _, grant):
            _authorize(db, ctx, grant, Scope.RESEARCH_READ)
            chosen = selected_direction(db, ctx, self.goal, root)
            _, _, pack, _, head = _goal(db, ctx, self.goal)
            if head.state != "active":
                raise Rejected("workflow_inactive")
            seconds, derivations = _one(
                db.execute(
                    "SELECT max_seconds,derivation_limit FROM research_pack WHERE (project_id,id)=(%s,%s)",
                    (ctx.project, pack),
                )
            )
            if derivations not in (3, 5, 7):
                raise Rejected("agenda_development_enrollment_required")
            enrolled = (int(derivations) - 1) // 2
            ref = _VersionCommands(db).record_research_version(
                ctx,
                ResearchDraft(
                    goal_ref=self.goal,
                    record_id=uuid5(self.goal, "development-cycles/root"),
                    source_refs=(self.source,),
                    links=(
                        Link(role="context_manifest", version_ref=root),
                        Link(role="mechanism_hypothesis", version_ref=chosen.hypothesis_version),
                    ),
                    payload=HypothesisReview(
                        generator="agenda-selection",
                        reviewer="public-counter-continuation@1",
                        structure="Bounded development study",
                        sources="Public synthetic counter",
                        discrimination="Frozen panel and independent repeat",
                        duplication="One root per goal",
                        feasibility=f"{enrolled} enrolled experiments at {seconds} seconds each, under existing accounts and permits",
                        rebuttal="Stop on support, wait on inconclusive evidence, reselect on challenge",
                        disposition="retain",
                        reason="Start from this exact selection",
                    ),
                ),
            )
            (start,) = _one(
                db.execute(
                    "SELECT recorded_at FROM research_version WHERE (project_id,version_ref)=(%s,%s)",
                    (ctx.project, ref),
                )
            )
            assert isinstance(start, datetime)
            return min(
                self.config.expires, start + timedelta(seconds=enrolled * int(seconds))
            ), enrolled

    def _guard(self, db: Connection, deadline: datetime | None, history: list[Evidence]) -> None:
        if deadline is not None and _clock(db) >= deadline:
            raise Rejected("cycle_deadline")
        base = self.ctx("counter-reviewer", "development-cycles/authority")
        grant = _grants(db, base)[base.grant]
        _authorize(db, base, grant, Scope.RESEARCH_READ)
        _authorize(db, base, grant, Scope.ADMIN)
        if _goal(db, base, self.goal)[-1].state != "active":
            raise Rejected("workflow_inactive")
        for evidence in history:
            evidence.check(db)

    def _decision(
        self,
        root: UUID,
        selection: UUID,
        number: Literal[1, 2, 3],
        result: dict[str, Any],
        evidence: Evidence,
    ) -> CycleDecision:
        ctx = evidence.viewer
        with self._authorized(ctx, Scope.RESEARCH_READ) as (db, _, _):
            evidence.check(db)
            chosen = selected_direction(db, ctx, self.goal, selection)
            if (
                result["context_ref"],
                result["unit_version_ref"],
                result["hypothesis_ref"],
                result["review_version_ref"],
            ) != tuple(
                str(ref)
                for ref in (
                    chosen.context_version,
                    chosen.unit_version,
                    chosen.hypothesis_version,
                    chosen.review_version,
                )
            ):
                raise Rejected("counter_allocation_mismatch")
            row = _one(
                db.execute(
                    """SELECT f.payload FROM research_version f JOIN research_version m ON
                    (m.project_id,m.goal_ref,m.version_ref,m.kind)=(f.project_id,f.goal_ref,%s,'research_manifest')
                    JOIN research_version p ON (p.project_id,p.goal_ref,p.version_ref,p.kind)=
                    (m.project_id,m.goal_ref,%s,'experiment_plan') WHERE
                    (f.project_id,f.goal_ref,f.version_ref,f.actor_ref,f.kind)=(%s,%s,%s,%s,'research_finding')
                    AND f.links @> %s AND m.links @> %s AND p.links @> %s""",
                    (
                        evidence.manifest,
                        result["plan_ref"],
                        ctx.project,
                        self.goal,
                        evidence.finding,
                        ctx.actor,
                        Jsonb(
                            [
                                dict(role="research_manifest", version_ref=str(evidence.manifest)),
                                dict(role="research_unit", version_ref=str(chosen.unit_version)),
                            ]
                        ),
                        Jsonb([dict(role="experiment_plan", version_ref=result["plan_ref"])]),
                        Jsonb([dict(role="context_manifest", version_ref=str(selection))]),
                    ),
                )
            )
            finding = ResearchFinding.model_validate(row[0])
            rows = db.execute(
                """SELECT r.receipt_ref,r.payload->'counter_result',e.id FROM research_append r
                LEFT JOIN event_followup f ON (f.project_id,f.consumer,f.aggregate_type,f.aggregate_id)=
                (r.project_id,'Research','artifact',(r.payload->'counter_result'->>'artifact_ref')::uuid)
                LEFT JOIN domain_event e ON (e.project_id,e.id,e.event_type)=(f.project_id,f.event_id,'Artifact.Validated')
                AND convert_from(e.payload_bytes,'UTF8')::jsonb @> jsonb_build_object(
                    'passed',true,'run',r.payload->'counter_result'->>'delivery_run_ref')
                WHERE (r.project_id,r.version_ref,r.operation,r.actor_ref)=(%s,%s,'receipt',%s)
                ORDER BY r.sequence""",
                (ctx.project, evidence.manifest, self.config.ref("validator")),
            ).fetchall()
            if len(rows) != 2:
                raise Rejected("counter_verified_receipts_required")
            outcomes = [CounterResult.model_validate(r[1]) for r in rows]
            receipts = {r.cohort: ref for r, (ref, _, _) in zip(outcomes, rows, strict=True)}
            if set(receipts) != {"primary", "replication"} or result["receipt_refs"] != {
                k: str(v) for k, v in receipts.items()
            }:
                raise Rejected("counter_verified_receipts_required")
            for r in outcomes:
                if (
                    r.manifest_ref != evidence.manifest
                    or r.validator_ref != self.config.ref("validator")
                    or result["cohorts"].get(r.cohort)
                    != r.model_dump(mode="json", exclude={"observations"})
                ):
                    raise Rejected("counter_allocation_mismatch")
                if (
                    r.run_ref is not None
                    and not db.execute(
                        """SELECT 1 FROM research_permit WHERE
                    (project_id,id,consumed_run,state)=(%s,%s,%s,'CONSUMED')""",
                        (ctx.project, r.permit_ref, r.delivery_run_ref),
                    ).fetchone()
                ):
                    raise Rejected("counter_waiting_for_permit")
            verdict = (
                outcomes[0].verdict
                if outcomes[0].verdict == outcomes[1].verdict
                else "inconclusive"
            )
            if (result["selection_version_ref"], result["verdict"], finding.outcome) != (
                str(selection),
                verdict,
                {"challenge": "negative", "support": "positive", "inconclusive": "undetermined"}[
                    verdict
                ],
            ):
                raise Rejected("counter_allocation_mismatch")
            events = tuple(event for _, _, event in rows if event)
            action: Literal["reselect", "stop", "wait"] = "wait"
            if result["status"] != "verified":
                reason = "incomplete_evidence"
            elif len(events) != 2:
                reason = "awaiting_validation_events"
            elif verdict == "inconclusive":
                reason = "independent_verification_inconclusive"
            elif verdict == "support":
                action, reason = "stop", "supported_in_frozen_scope"
            elif number == 3:
                action, reason = "stop", "opportunity_limit"
            else:
                action, reason = "reselect", "challenged_primary_forecast"
            return CycleDecision(
                root_selection=root,
                round_number=number,
                selection_ref=selection,
                manifest_ref=evidence.manifest,
                finding_ref=evidence.finding,
                receipts=receipts,
                validation_events=events,
                verdict=verdict,
                planned_arms=sum(r.planned_slots for r in outcomes),
                received_arms=sum(r.received_slots for r in outcomes),
                action=action,
                reason=reason,
            )

    def _save(
        self,
        decision: CycleDecision,
        viewer: CommandContext,
        unit: UUID,
        guard: Callable[[Connection], None],
    ) -> UUID:
        label = "cycle/decision"
        if decision.reason == "awaiting_validation_events":
            label = "cycle/await/" + ",".join(str(v) for v in decision.validation_events)
        identity = uuid5(decision.selection_ref, label)
        ctx = replace(viewer, command_id=identity, correlation_id=identity)
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, _, _):
            guard(db)
            links = [
                Link(role="research_unit", version_ref=unit),
                Link(role="research_finding", version_ref=decision.finding_ref),
                Link(role="context_manifest", version_ref=decision.selection_ref),
            ]
            if decision.next_selection:
                links.append(Link(role="context_manifest", version_ref=decision.next_selection))
            draft = ResearchDraft(
                goal_ref=self.goal,
                record_id=identity,
                links=tuple(links),
                source_refs=(self.source,),
                payload=ResearchFinding(
                    finding_type="counterexample"
                    if decision.verdict == "challenge"
                    else "synthesis",
                    outcome="derived" if decision.verdict != "inconclusive" else "undetermined",
                    summary=decision.reason,
                    claim_version_ref=None,
                    knowledge_version_ref=None,
                    analysis_ref=None,
                    novelty_search="Public counter development observations",
                    value="Private engineering decision",
                    limits=("Frozen finite panel only",),
                    reuse=("Read the exact source finding and both verified receipts",),
                    contributions=tuple(str(v) for v in decision.receipts.values()),
                    cycle=decision,
                ),
            )
            return _VersionCommands(db)._record(ctx, draft, "record_agenda_cycle")

    def _completed(
        self, root: UUID, selection: UUID, history: list[Evidence]
    ) -> tuple[UUID, CycleDecision, Evidence] | None:
        """Resolve a committed decision under its original grant, even after the dispatch deadline."""
        base = self.ctx("counter-reviewer", "completed")
        identity = uuid5(selection, "cycle/decision")
        with self._authorized(base, Scope.RESEARCH_READ) as (db, _, _):
            row = db.execute(
                """SELECT c.result_ref,a.grant_id FROM research_command c JOIN audit a
                    USING (project_id,actor_id,command_id)
                    WHERE (c.project_id,c.actor_id,c.command_id,a.operation)=(%s,%s,%s,'record_agenda_cycle')""",
                (base.project, base.actor, identity),
            ).fetchone()
        if row is None:
            return None
        ref, grant = row
        viewer = replace(base, grant=grant)
        with self._authorized(viewer, Scope.RESEARCH_READ) as (db, _, _):
            withdrawn, ids = version_ancestry(db, viewer, ref)
            checked_sources(db, viewer, ids)
            if withdrawn:
                raise Rejected("withdrawn_reference")
            (raw,) = _one(
                db.execute(
                    """SELECT payload->'cycle' FROM research_version WHERE
                      (project_id,goal_ref,version_ref,record_id,kind)=(%s,%s,%s,%s,'research_finding')""",
                    (viewer.project, self.goal, ref, identity),
                )
            )
            decision = CycleDecision.model_validate(raw)
            if (decision.root_selection, decision.selection_ref) != (root, selection):
                raise Rejected("command_conflict")
            evidence = Evidence(decision.manifest_ref, decision.finding_ref, viewer, ref)
            self._guard(db, None, [*history, evidence])
            return ref, decision, evidence

    def advance(self, root: UUID) -> dict[str, Any]:
        if environ.get("EUREKA_PRIVATE_PREVIEW") == "1":
            raise Rejected("private_development_only")
        rounds: list[dict[str, Any]] = []
        report: dict[str, Any] = dict(root_selection=str(root), opportunities=3, rounds=rounds)
        with psycopg.connect(self._conninfo, autocommit=True) as owner:
            if not _one(
                owner.execute(
                    "SELECT pg_try_advisory_lock(hashtextextended(%s,0))",
                    ("agenda-cycles/" + str(self.goal),),
                )
            )[0]:
                return dict(report, status="waiting", reason="already_running")
            try:
                return self._advance(root, report, rounds)
            except Rejected as exc:
                return _fenced(root, exc)

    def _advance(
        self, root: UUID, report: dict[str, Any], rounds: list[dict[str, Any]]
    ) -> dict[str, Any]:
        deadline, report["enrolled_experiments"] = self._root(root)
        history: list[Evidence] = []

        def guard(db: Connection) -> None:
            self._guard(db, deadline, history)

        selection = root
        study = AgendaCounterStudy(self._conninfo, self.store, self.config)
        execution = _ContinuationExecution(self._conninfo, self.store)
        execution.guard = guard
        study.execution = execution
        agenda = _ContinuationAgenda(self._conninfo, self.store)
        agenda.guard = guard
        spec = AgendaRequest(goal=self.goal, sources=(self.source,))
        numbers: tuple[Literal[1, 2, 3], ...] = (1, 2, 3)
        for number in numbers:
            completed = self._completed(root, selection, history)
            if completed:
                ref, decision, evidence = completed
                rounds.append(
                    dict(decision_version_ref=str(ref), **decision.model_dump(mode="json"))
                )
                if decision.action != "reselect":
                    return dict(report, status=decision.action, reason=decision.reason)
                assert decision.next_selection
                history.append(evidence)
                selection = decision.next_selection
                continue
            with self._authorized(self.ctx("manager", "cycle"), Scope.ADMIN) as (db, _, _):
                guard(db)
            result: dict[str, Any] = study.run_selected(selection)
            if result["status"] == "waiting":
                if result["reason"] in {
                    "forbidden",
                    "stale_generation",
                    "material_scope",
                    "gate_closed",
                    "withdrawn_reference",
                }:
                    raise Rejected(result["reason"])
                with self._authorized(self.ctx("manager", "pending"), Scope.RESEARCH_READ) as (
                    db,
                    _,
                    _,
                ):
                    guard(db)
                return dict(report, status="waiting", reason=result["reason"], pending=result)
            manifest = UUID(result["manifest_ref"])
            viewer = replace(
                self.ctx("counter-reviewer", str(manifest) + "/continuation"),
                grant=uuid5(manifest, "counter-reviewer/None"),
            )
            evidence = Evidence(manifest, UUID(result["finding_ref"]), viewer)
            history.append(evidence)
            decision = self._decision(root, selection, number, result, evidence)
            if decision.action == "reselect":
                _, visible = agenda.freeze(viewer, spec)
                replay = public_counter_replay(visible, test_plateau=number == 2)
                if replay is None:
                    decision = decision.model_copy(
                        update=dict(action="wait", reason="no_public_extrapolation")
                    )
                else:
                    following = agenda.replay(viewer, spec, replay)
                    try:
                        agenda.selected(viewer, self.goal, following)
                    except Rejected as exc:
                        if str(exc) != "agenda_selection_unavailable":
                            raise
                        decision = decision.model_copy(
                            update=dict(action="wait", reason="no_eligible_direction")
                        )
                    decision = decision.model_copy(update=dict(next_selection=following))
            ref = self._save(decision, viewer, UUID(result["unit_version_ref"]), guard)
            rounds.append(dict(decision_version_ref=str(ref), **decision.model_dump(mode="json")))
            if decision.action != "reselect":
                return dict(report, status=decision.action, reason=decision.reason)
            assert decision.next_selection
            history[-1] = replace(evidence, decision=ref)
            selection = decision.next_selection
        raise AssertionError("last opportunity must terminate")

    def run_until_wait(self, root: UUID) -> dict[str, Any]:
        """Wait only for the two original worker deliveries; restart derives the same keys."""
        while True:
            result = self.advance(root)
            if result.get("reason") != "awaiting_validation_events":
                return result
            try:
                deadline, _ = self._root(root)
                history = []
                for row in result["rounds"]:
                    manifest = UUID(row["manifest_ref"])
                    ctx = replace(
                        self.ctx("counter-reviewer", "wait-for-events"),
                        grant=uuid5(manifest, "counter-reviewer/None"),
                    )
                    history.append(
                        Evidence(
                            manifest,
                            UUID(row["finding_ref"]),
                            ctx,
                            UUID(row["decision_version_ref"]),
                        )
                    )
                while True:
                    with self._authorized(ctx, Scope.RESEARCH_READ) as (db, _, _):
                        self._guard(db, deadline, history)
                        events = db.execute(
                            """SELECT f.event_id FROM research_append r
                            JOIN event_followup f ON (f.project_id,f.consumer,f.aggregate_type,f.aggregate_id)=
                            (r.project_id,'Research','artifact',(r.payload->'counter_result'->>'artifact_ref')::uuid)
                            WHERE (r.project_id,r.version_ref,r.operation)=(%s,%s,'receipt')""",
                            (ctx.project, manifest),
                        ).fetchall()
                    if len(events) == 2:
                        break
                    sleep(1)
            except Rejected as exc:
                return _fenced(root, exc)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=UUID)
    parser.add_argument("selection", type=UUID)
    args = parser.parse_args()
    host = Deployment.load()
    if args.project != host.config.ref("project") or environ.get("EUREKA_PRIVATE_PREVIEW") == "1":
        raise Rejected("private_development_only")
    host.check()
    cycles = AgendaCycles(host.connections.pg, host.store, host.config)
    print(json.dumps(cycles.run_until_wait(args.selection)))


if __name__ == "__main__":
    main()
