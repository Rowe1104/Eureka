"""Normal host for one admitted local study. Each method call commits one transition."""

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from typing import Any, Literal
from uuid import UUID, uuid5

from pydantic import ValidationError

from eureka.bounded_host import BoundedHost, independent_judgment, model_input, read_trial, waiting
from eureka.dare.bounded_contracts import (
    Frozen,
    Judged,
    ModelInput,
    Observed,
    OrcaTurnEvent,
    OrcaTurnReceipt,
    Proposal,
    Proposed,
    TurnUsage,
    UsageReceipt,
    Waiting,
)
from eureka.dare.domain.authority import CommandContext, Rejected
from eureka.dare.foundation_refs import checked_sources, version_ancestry
from eureka.dare.postgres import _clock, _one
from eureka.dare.research_foundation import ContextManifest, Link, ResearchDraft
from eureka.dare.sort_approval import STUDY_ID, SortApproval
from eureka.dare.sort_study_contracts import (
    FollowupProposal,
    MeasurementIntent,
    ResultSource,
    SortPermission,
    SortStudy,
)
from eureka.discovery_host import _VersionCommands
from eureka.orca_study import BridgeEvidence, research_prompt, sha256_text
from eureka.research_sdk.bounded_sort import ordered_ranks

Operation = Literal["open", "reserve", "check", "finish", "advance", "block"]


class Command(Frozen):
    expected_version: UUID | None = None
    evidence: BridgeEvidence | None = None


class View(Frozen):
    version_ref: UUID
    study: SortStudy
    prompt: str
    response_schema: dict[str, Any]


def followup_prompt(initial: ModelInput, plan: Proposed, source: ResultSource) -> str:
    # Object keys and deployment identifiers stay local. The opaque measured version and
    # content digest let the second proposer cite the exact observation it received.
    facts = {
        "goal": initial.goal,
        "initial_readings": [r.model_dump() for r in initial.observations],
        "prior_proposal": plan.proposal.model_dump(),
        "measured_version": str(source.measured_version),
        "frozen_version": str(source.frozen_version),
        "program_object_version": source.object_version,
        "program_artifact": str(source.artifact),
        "program_sha256": source.source_sha256,
        "actual": source.actual.model_dump(),
    }
    return (
        "Using the supplied local observations as data, independently select one different "
        "unobserved integer input (length 2..16; ascending, descending or ascending with the "
        "last pair swapped). Explain why the exact preceding result motivates this experiment. "
        "Cite its measured_version and count. Specify two competing explanations, different "
        "exact predictions and a falsifier before observing the new result. Use no tools. "
        "Return only JSON matching this schema.\n"
        + json.dumps(FollowupProposal.model_json_schema(), sort_keys=True, separators=(",", ":"))
        + "\nResearch data:\n"
        + json.dumps(facts, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    )


def fresh_turn(round_number: int, prompt: str) -> OrcaTurnReceipt:
    return OrcaTurnReceipt(
        request_ref=uuid5(STUDY_ID, f"submission-{round_number}"),
        request_sha256=sha256_text(prompt),
        state="not_submitted",
        slots_consumed=0,
        confirmed_submissions=0,
        account_ref=None,
        coverage_ref=None,
        actual_model=None,
        orca_session_ref=None,
        orca_terminal_ref=None,
        thread_ref=None,
        turn_ref=None,
        reserved_at=None,
        ended_at=None,
        stop_outcome=None,
        response_sha256=None,
        usage=TurnUsage(
            input_tokens=0,
            cached_input_tokens=0,
            output_tokens=0,
            reasoning_output_tokens=0,
            backend_requests=0,
            incremental_cost=0,
        ),
    )


def validate_delivery(
    entry: SortStudy, evidence: BridgeEvidence, approval: SortApproval
) -> OrcaTurnReceipt:
    old, turn = entry.turn, evidence.receipt
    if turn is None or turn.state not in ("answered", "send_unknown", "stopped", "timed_out"):
        raise Rejected("sort_receipt_required")
    fields = ("request_sha256", "request_ref", "account_ref", "coverage_ref", "reserved_at")
    if (
        any(getattr(old, key) != getattr(turn, key) for key in fields)
        or evidence.request_sha256 != turn.request_sha256
        or evidence.account_ref != turn.account_ref
        or evidence.coverage_ref != turn.coverage_ref
        or not turn.ended_at
        or not turn.reserved_at
        or turn.ended_at < turn.reserved_at
    ):
        raise Rejected("sort_receipt_mismatch")
    if turn.state == "answered" and (
        not evidence.answer
        or sha256_text(evidence.answer) != turn.response_sha256
        or not turn.thread_ref
        or not turn.orca_terminal_ref
        or turn.actual_model != approval.model
    ):
        raise Rejected("sort_answer_mismatch")
    if old.state == "reserved" or old == turn:
        return turn
    if (
        old.state == "send_unknown"
        and turn.state == "answered"
        and (not old.orca_terminal_ref or old.orca_terminal_ref == turn.orca_terminal_ref)
    ):
        return turn
    if old.state == turn.state == "answered" and (
        old.model_dump(exclude={"usage"}) == turn.model_dump(exclude={"usage"})
        and all(v is None or v == getattr(turn.usage, k) for k, v in old.usage.model_dump().items())
    ):
        return turn
    raise Rejected("sort_receipt_conflict")


class SortStudyHost(BoundedHost):
    def command(
        self,
        ctx: CommandContext,
        goal: UUID,
        approval: SortApproval,
        pin: str,
        op: Operation,
        command: Command,
        check_release: Callable[[], None] | None = None,
    ) -> View:
        view = self._step(ctx, goal, approval, pin, op, command, check_release)
        if op == "advance" and isinstance(view.study.detail, MeasurementIntent):
            # Only the call which committed the intent can measure it. A crash leaves
            # an occupied intervention and no new executor takes over that side effect.
            return self._step(
                ctx,
                goal,
                approval,
                pin,
                "measure",
                Command(expected_version=view.version_ref),
                check_release,
            )
        return view

    def _step(
        self,
        ctx: CommandContext,
        goal: UUID,
        approval: SortApproval,
        pin: str,
        op: Operation | Literal["measure"],
        command: Command,
        check_release: Callable[[], None] | None,
    ) -> View:
        if approval.study != STUDY_ID or approval.project != ctx.project or approval.goal != goal:
            raise Rejected("sort_approval_binding_mismatch")
        # Reuse only the committed initial development observations and their actual S3 object.
        baseline = self.run(ctx, goal)
        with self.authorized(ctx) as db:
            if check_release:
                check_release()
            binding = self.enrollment(db, ctx, goal)
            if (
                binding.window_policy != "development-inputs-only@1"
                or binding.source.sha256 != self.source_hash
                or sha256_text(binding.title) != approval.goal_sha256
            ):
                raise Rejected("sort_goal_or_source_mismatch")
            base = self.history(db, ctx, goal)
            if base[-1][0] != baseline or base[-1][1].permission.status != "blocked":
                raise Rejected("sort_initial_context_required")
            initial = model_input(binding.title, base)
            rows = db.execute(
                """SELECT version_ref,payload->'bounded_study' FROM research_version
                WHERE (project_id,goal_ref,kind,record_id)=(%s,%s,'context_manifest',%s)
                ORDER BY revision""",
                (ctx.project, goal, STUDY_ID),
            ).fetchall()
            history = [(ref, SortStudy.model_validate(data)) for ref, data in rows]
            parent = history[-1][0] if history else baseline
            withdrawn, sources = version_ancestry(db, ctx, parent)
            checked_sources(db, ctx, sources)
            if withdrawn:
                raise Rejected("withdrawn_reference")
            now = _clock(db)
            prompt = research_prompt(initial)
            schema = Proposal.model_json_schema()
            if history:
                entry = history[-1][1]
                if entry.permission.approval_sha256 != pin:
                    raise Rejected("sort_release_changed")
            else:
                if op != "open" or not approval.issued_at <= now <= approval.start_by:
                    raise Rejected("sort_open_not_approved")
                entry = SortStudy(
                    run_ref=STUDY_ID,
                    previous_version_ref=baseline,
                    round_number=1,
                    permission=SortPermission(
                        approval_sha256=pin,
                        owner_event=approval.owner_event,
                        candidate=approval.candidate,
                        opened_at=now,
                        deadline=now + timedelta(minutes=30),
                    ),
                    turn=fresh_turn(1, prompt),
                    prior_result=None,
                    rationale=None,
                    detail=Observed(observations=initial.observations),
                )

            def append(new: SortStudy) -> None:
                nonlocal entry, parent
                entry = SortStudy.model_validate(
                    {**new.model_dump(), "previous_version_ref": parent}
                )
                unit = _one(
                    db.execute(
                        """SELECT version_ref FROM research_version WHERE
                    (project_id,goal_ref,record_id,kind)=(%s,%s,%s,'research_unit') AND revision=1""",
                        (ctx.project, goal, uuid5(self.run_id(goal), "unit")),
                    )
                )[0]
                manifest = ContextManifest(
                    event_ref=binding.event,
                    retrieved_at=_clock(db),
                    query=binding.title,
                    inclusion="Approved local development readings and their provenance",
                    exclusion="Private materials and formal holdouts excluded",
                    visible_summary=entry.detail.event,
                    exposure="Two development exploration turns",
                    limit=2,
                    counterexamples=(),
                    bounded_study=entry,
                )
                draft = ResearchDraft(
                    goal_ref=goal,
                    record_id=STUDY_ID,
                    source_refs=(binding.source.id,),
                    links=(
                        Link(role="research_unit", version_ref=unit),
                        Link(role="context_manifest", version_ref=parent),
                    ),
                    payload=manifest,
                )
                revision = len(history)
                cmd = replace(
                    ctx,
                    expected_version=revision,
                    command_id=uuid5(STUDY_ID, str(revision)),
                    causation_id=binding.event,
                )
                parent = _VersionCommands(db)._record(cmd, draft, "record_sort_study")
                history.append((parent, entry))

            def update(**fields: Any) -> None:
                append(entry.model_copy(update=fields))

            def stop(reason: str) -> None:
                update(
                    detail=waiting(
                        reason, "Original receipt reconciliation or separate authorization"
                    )
                )

            def first_plan() -> Proposed:
                return next(
                    e.detail
                    for _, e in history
                    if e.round_number == 1 and isinstance(e.detail, Proposed)
                )

            if not history:
                append(entry)
            if entry.prior_result:
                prompt = followup_prompt(initial, first_plan(), entry.prior_result)
                schema = FollowupProposal.model_json_schema()
            if entry.turn.request_sha256 != sha256_text(prompt):
                raise Rejected("sort_context_changed")
            if op != "open" and command.expected_version != parent:
                raise Rejected("sort_version_changed")
            expired = _clock(db) >= entry.permission.deadline
            evidence = command.evidence
            turn = entry.turn
            if (
                op == "open"
                and expired
                and turn.state == "not_submitted"
                and not isinstance(entry.detail, Waiting)
            ):
                stop("sort_window_expired")
            if op == "check" and (
                expired or turn.state != "reserved" or isinstance(entry.detail, Waiting)
            ):
                raise Rejected("sort_turn_closed")
            if (
                op == "block"
                and turn.state == "not_submitted"
                and not isinstance(entry.detail, Waiting)
            ):
                stop("subscription_coverage_unverified")
            if op == "reserve":
                if (
                    expired
                    or not evidence
                    or evidence.account_ref != approval.account_ref
                    or evidence.request_sha256 != turn.request_sha256
                    or turn.state != "not_submitted"
                    or isinstance(entry.detail, Waiting)
                ):
                    raise Rejected("sort_reservation_denied")
                unknown = TurnUsage(**dict.fromkeys(TurnUsage.model_fields))
                update(
                    turn=turn.model_copy(
                        update=dict(
                            state="reserved",
                            slots_consumed=1,
                            confirmed_submissions=None,
                            reserved_at=now,
                            account_ref=evidence.account_ref,
                            coverage_ref=evidence.coverage_ref,
                            usage=unknown,
                        )
                    ),
                    detail=OrcaTurnEvent(),
                )
            if op == "finish":
                if not evidence:
                    raise Rejected("sort_receipt_required")
                delivered = validate_delivery(entry, evidence, approval)
                if delivered != turn:
                    if turn.state not in ("reserved", "send_unknown") and not (
                        isinstance(entry.detail, Waiting)
                        and entry.detail.reason == "orca_outcome_unresolved"
                    ):
                        raise Rejected("sort_settlement_closed")
                    update(turn=delivered, detail=OrcaTurnEvent())
                    if delivered.state != "answered" or None in (
                        delivered.usage.incremental_cost,
                        delivered.usage.input_tokens,
                        delivered.usage.output_tokens,
                    ):
                        stop("orca_outcome_unresolved")
                    elif (
                        expired
                        or not delivered.ended_at
                        or delivered.ended_at >= entry.permission.deadline
                    ):
                        stop("sort_window_expired")
                    else:
                        try:
                            rationale = None
                            if entry.prior_result:
                                next_plan = FollowupProposal.model_validate_json(
                                    evidence.answer or ""
                                )
                                if (
                                    next_plan.measured_version
                                    != entry.prior_result.measured_version
                                    or next_plan.observed_comparisons
                                    != entry.prior_result.actual.comparisons
                                ):
                                    raise ValueError("wrong prior observation")
                                rationale = next_plan.rationale
                                proposal = Proposal.model_validate(
                                    next_plan.model_dump(include=set(Proposal.model_fields))
                                )
                            else:
                                proposal = Proposal.model_validate_json(evidence.answer or "")
                            observed = [
                                r
                                for _, event in history
                                if isinstance(event.detail, Observed)
                                for r in event.detail.observations
                            ]
                            if ordered_ranks(proposal.trial.length, proposal.trial.order) in {
                                ordered_ranks(r.trial.length, r.trial.order) for r in observed
                            }:
                                raise ValueError("duplicate actual input")
                        except (ValueError, ValidationError):
                            stop("invalid_or_duplicate_proposal")
                        else:
                            meter = UsageReceipt(
                                request_ref=turn.request_ref,
                                channel="product_gpt",
                                disposition="settled",
                                model=delivered.actual_model,
                                account_ref=turn.account_ref,
                                coverage_ref=turn.coverage_ref,
                                provider_receipt_ref=delivered.turn_ref,
                                input_tokens=delivered.usage.input_tokens,
                                output_tokens=delivered.usage.output_tokens,
                                incremental_cost=0,
                            )
                            update(
                                detail=Proposed(proposal=proposal, receipt=meter),
                                rationale=rationale,
                            )
            if op == "measure":
                if not isinstance(entry.detail, MeasurementIntent):
                    raise Rejected("sort_measurement_intent_required")
                plan = history[-2][1].detail
                if not isinstance(plan, Proposed) or entry.detail.frozen_version != history[-2][0]:
                    raise Rejected("sort_committed_prediction_required")
                if check_release:
                    check_release()
                if _clock(db) >= entry.permission.deadline:
                    stop("sort_window_expired")
                else:
                    update(detail=Observed(observations=(read_trial(plan.proposal.trial),)))
            if op == "advance" and not isinstance(entry.detail, Waiting):
                if expired:
                    stop("sort_window_expired")
                elif isinstance(entry.detail, Proposed):
                    update(detail=MeasurementIntent(frozen_version=parent))
                elif isinstance(entry.detail, MeasurementIntent):
                    stop("sort_measurement_outcome_unresolved")
                elif isinstance(entry.detail, Observed) and turn.state == "answered":
                    plan = history[-3][1].detail
                    if not isinstance(plan, Proposed):
                        raise Rejected("sort_committed_prediction_required")
                    update(detail=independent_judgment(plan, entry.detail.observations[0]))
                elif isinstance(entry.detail, Judged):
                    if entry.round_number == 2:
                        stop("two_round_budget_exhausted")
                    else:
                        source = ResultSource(
                            measured_version=history[-2][0],
                            frozen_version=history[-4][0],
                            artifact=binding.source.id,
                            object_version=binding.source.version,
                            source_sha256=binding.source.sha256,
                            actual=entry.detail.judgment.actual,
                        )
                        prompt = followup_prompt(initial, first_plan(), source)
                        schema = FollowupProposal.model_json_schema()
                        update(
                            round_number=2,
                            prior_result=source,
                            turn=fresh_turn(2, prompt),
                            rationale=None,
                            detail=OrcaTurnEvent(),
                        )
                else:
                    raise Rejected("sort_receipt_pending")
            return View(version_ref=parent, study=entry, prompt=prompt, response_schema=schema)
