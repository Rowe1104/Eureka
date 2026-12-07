"""DARE side of the e1529 trial. Only the local operator bridge transports the single prompt."""

import hashlib
import json
from dataclasses import replace
from datetime import timedelta
from typing import Annotated, Any, Literal
from uuid import UUID, uuid5

from psycopg import Connection
from pydantic import Field, ValidationError

from eureka.bounded_host import (
    BoundedHost,
    Detail,
    Enrollment,
    independent_judgment,
    model_input,
    read_trial,
    waiting,
)
from eureka.dare.bounded_contracts import (
    Frozen,
    ModelInput,
    Observed,
    OrcaPermission,
    OrcaStudy,
    OrcaTurnEvent,
    OrcaTurnReceipt,
    Proposal,
    Proposed,
    Text,
    TurnUsage,
    UsageReceipt,
    Waiting,
)
from eureka.dare.domain.authority import CommandContext, Rejected
from eureka.dare.foundation_refs import checked_sources, version_ancestry
from eureka.dare.postgres import _clock, _one
from eureka.dare.practice_contracts import PRACTICE
from eureka.dare.research_foundation import ContextManifest, Link, ResearchDraft
from eureka.discovery_host import _VersionCommands

AUTHORITY = "C1-130-e1529"
Operation = Literal["open", "reserve", "check", "finish", "block"]
Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def research_prompt(context: ModelInput) -> str:
    """Only the goal and integer development readings are exported, without source or local IDs."""
    return (
        "Independently propose one falsifiable question about a local program's measured key "
        "comparisons. Use only the following observations. Suggest two competing explanations "
        "and different exact integer predictions for one previously unobserved test. Choose an "
        "integer length 2..16 and one ordering: ascending, descending or adjacent_swap "
        "(swap the final pair of an ascending input). Do not call tools or ask follow-up questions. "
        "Return only one JSON object matching this schema.\n"
        + json.dumps(Proposal.model_json_schema(), sort_keys=True, separators=(",", ":"))
        + "\nGoal and measurements:\n"
        + json.dumps(
            {"goal": context.goal, "observations": [r.model_dump() for r in context.observations]},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )


class BridgeEvidence(Frozen):
    request_sha256: Hash
    account_ref: Text
    coverage_ref: Hash
    receipt: OrcaTurnReceipt | None = None
    answer: Annotated[str, Field(max_length=16384)] | None = None


class TurnView(Frozen):
    version_ref: UUID
    study: OrcaStudy
    prompt: str | None = None
    response_schema: dict[str, Any] | None = None


class OrcaStudyHost(BoundedHost):
    def enrollment(self, db: Connection, ctx: CommandContext, goal: UUID) -> Enrollment:
        binding = super().enrollment(db, ctx, goal)
        if binding.window_policy == PRACTICE:
            raise Rejected("practice_channel_forbidden")
        return binding

    def command(
        self, ctx: CommandContext, goal: UUID, op: Operation, evidence: BridgeEvidence | None = None
    ) -> TurnView:
        old_ref = self.run(ctx, goal)
        with self.authorized(ctx) as db:
            binding = self.enrollment(db, ctx, goal)
            old = self.history(db, ctx, goal)
            if old_ref != old[-1][0] or old[-1][1].permission.status != "blocked":
                raise Rejected("bounded_product_context_required")
            context = model_input(binding.title, old)
            prompt = research_prompt(context)
            digest = sha256_text(prompt)
            now = _clock(db)
            run = uuid5(goal, AUTHORITY)
            request = uuid5(run, "submission-1")
            found = db.execute(
                """SELECT version_ref,revision,payload->'bounded_study'
                FROM research_version WHERE (project_id,goal_ref,record_id,kind)=(%s,%s,%s,'context_manifest')
                ORDER BY revision DESC LIMIT 1""",
                (ctx.project, goal, run),
            ).fetchone()
            unit = _one(
                db.execute(
                    """SELECT version_ref FROM research_version WHERE
                (project_id,goal_ref,record_id,kind)=(%s,%s,%s,'research_unit') AND revision=1""",
                    (ctx.project, goal, uuid5(self.run_id(goal), "unit")),
                )
            )[0]
            previous, revision = (found[0], found[1]) if found else (old_ref, 0)
            withdrawn, sources = version_ancestry(db, ctx, previous)
            checked_sources(db, ctx, sources)
            if withdrawn:
                raise Rejected("withdrawn_reference")
            permission = OrcaPermission(deadline=now + timedelta(minutes=30))
            zero = TurnUsage(
                input_tokens=0,
                cached_input_tokens=0,
                output_tokens=0,
                reasoning_output_tokens=0,
                backend_requests=0,
                incremental_cost=0,
            )
            entry = OrcaStudy(
                run_ref=run,
                previous_version_ref=previous,
                round_number=0,
                permission=permission,
                detail=Observed(observations=context.observations),
                turn=OrcaTurnReceipt(
                    request_ref=request,
                    state="not_submitted",
                    slots_consumed=0,
                    confirmed_submissions=0,
                    request_sha256=digest,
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
                    usage=zero,
                ),
            )
            if found:
                entry = OrcaStudy.model_validate(found[2])
            if entry.turn.request_sha256 != digest:
                raise Rejected("bounded_input_changed")

            def write(turn: OrcaTurnReceipt, detail: Detail | OrcaTurnEvent) -> None:
                nonlocal previous, revision, entry
                entry = OrcaStudy.model_validate(
                    {
                        **entry.model_dump(),
                        "turn": turn,
                        "previous_version_ref": previous,
                        "detail": detail,
                        "round_number": int(turn.confirmed_submissions == 1),
                    }
                )
                manifest = ContextManifest(
                    event_ref=binding.event,
                    retrieved_at=now,
                    query=binding.title,
                    inclusion="Approved goal and local integer readings",
                    exclusion="No private or holdout materials",
                    visible_summary=entry.detail.event,
                    exposure="One development proposal turn",
                    limit=1,
                    counterexamples=(),
                    bounded_study=entry,
                )
                draft = ResearchDraft(
                    goal_ref=goal,
                    record_id=run,
                    source_refs=(binding.source.id,),
                    links=(
                        Link(role="research_unit", version_ref=unit),
                        Link(role="context_manifest", version_ref=previous),
                    ),
                    payload=manifest,
                )
                cmd = replace(
                    ctx,
                    expected_version=revision,
                    command_id=uuid5(run, str(revision)),
                    causation_id=binding.event,
                )
                previous = _VersionCommands(db)._record(cmd, draft, "record_orca_turn")
                revision += 1

            if not found:
                write(entry.turn, entry.detail)
            if (
                op == "block"
                and entry.turn.state == "not_submitted"
                and entry.detail.event != "waiting"
            ):
                write(
                    entry.turn,
                    waiting(
                        "subscription_coverage_unverified",
                        "Verify active ChatGPT account, included quota and disabled paid continuation",
                    ),
                )
            if op == "check" and (
                entry.turn.state != "reserved" or now >= entry.permission.deadline
            ):
                raise Rejected("orca_turn_closed")
            if op == "reserve":
                if (
                    not evidence
                    or evidence.request_sha256 != digest
                    or now >= entry.permission.deadline
                ):
                    raise Rejected("orca_preflight_required")
                if entry.turn.state != "not_submitted":
                    raise Rejected("orca_submission_already_reserved")
                unknown = TurnUsage(
                    input_tokens=None,
                    cached_input_tokens=None,
                    output_tokens=None,
                    reasoning_output_tokens=None,
                    backend_requests=None,
                    incremental_cost=None,
                )
                turn = OrcaTurnReceipt.model_validate(
                    {
                        **entry.turn.model_dump(),
                        "state": "reserved",
                        "slots_consumed": 1,
                        "confirmed_submissions": None,
                        "reserved_at": now,
                        "usage": unknown,
                        "account_ref": evidence.account_ref,
                        "coverage_ref": evidence.coverage_ref,
                    }
                )
                write(turn, OrcaTurnEvent())
            if op == "finish":
                if not evidence or not evidence.receipt:
                    raise Rejected("orca_receipt_required")
                turn = evidence.receipt
                if (
                    turn.request_ref != request
                    or turn.request_sha256 != digest
                    or evidence.request_sha256 != digest
                    or turn.account_ref != entry.turn.account_ref
                    or turn.coverage_ref != entry.turn.coverage_ref
                    or turn.reserved_at != entry.turn.reserved_at
                    or turn.state not in ("answered", "timed_out", "stopped", "send_unknown")
                    or turn.ended_at is None
                    or turn.reserved_at is None
                    or turn.ended_at < turn.reserved_at
                    or (turn.state == "answered" and turn.ended_at > entry.permission.deadline)
                ):
                    raise Rejected("orca_receipt_mismatch")
                if turn.state == "answered" and (
                    not evidence.answer or sha256_text(evidence.answer) != turn.response_sha256
                ):
                    raise Rejected("orca_answer_mismatch")
                enrich = (
                    entry.turn.state == turn.state == "answered"
                    and entry.turn != turn
                    and entry.turn.model_dump(exclude={"usage"})
                    == turn.model_dump(exclude={"usage"})
                    and all(
                        value is None or value == getattr(turn.usage, key)
                        for key, value in entry.turn.usage.model_dump().items()
                    )
                )
                reconcile = (
                    entry.turn.state == "send_unknown" and turn.state == "answered"
                ) or enrich
                if (
                    enrich
                    and isinstance(entry.detail, Waiting)
                    and entry.detail.reason not in ("orca_outcome_unresolved", "orca_usage_unknown")
                ):
                    # Supplemental measurements cannot reopen an already completed experiment.
                    write(turn, entry.detail)
                    return TurnView(version_ref=previous, study=entry)
                if entry.turn.state != "reserved" and not reconcile:
                    if entry.turn != turn:
                        raise Rejected("orca_receipt_conflict")
                else:
                    write(turn, OrcaTurnEvent())
                    reason = "single_submission_exhausted"
                    if turn.state != "answered" or turn.usage.incremental_cost != 0:
                        reason = "orca_outcome_unresolved"
                    elif now >= entry.permission.deadline:
                        reason = "orca_window_expired"
                    elif turn.usage.input_tokens is None or turn.usage.output_tokens is None:
                        reason = "orca_usage_unknown"
                    else:
                        try:
                            proposal = Proposal.model_validate_json(evidence.answer or "")
                        except ValidationError:
                            reason = "invalid_orca_proposal"
                        else:
                            if any(o.trial == proposal.trial for o in context.observations):
                                reason = "duplicate_condition"
                            else:
                                meter = UsageReceipt(
                                    request_ref=request,
                                    channel="product_gpt",
                                    disposition="settled",
                                    model=turn.actual_model,
                                    account_ref=turn.account_ref,
                                    coverage_ref=turn.coverage_ref,
                                    provider_receipt_ref=turn.turn_ref,
                                    input_tokens=turn.usage.input_tokens,
                                    output_tokens=turn.usage.output_tokens,
                                    incremental_cost=0,
                                )
                                proposed = Proposed(proposal=proposal, receipt=meter)
                                write(turn, proposed)
                                reading = read_trial(proposal.trial)
                                write(turn, Observed(observations=(reading,)))
                                write(turn, independent_judgment(proposed, reading))
                    write(
                        turn, waiting(reason, "Separate authorization or reconciliation required")
                    )
            export = op in ("open", "reserve")
            return TurnView(
                version_ref=previous,
                study=entry,
                prompt=prompt if export else None,
                response_schema=Proposal.model_json_schema() if export else None,
            )
