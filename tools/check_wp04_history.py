"""Reconcile one run's two independently collected histories using the frozen WP-04 types."""

import argparse
import json
from collections import Counter
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Literal, Self
from uuid import UUID, uuid5

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from eureka.dare.bounded_contracts import (
    BoundedStudy,
    Judged,
    Observed,
    OrcaStudy,
    OrcaTurnReceipt,
    Proposal,
    Proposed,
    Trial,
    TurnUsage,
    UsageReceipt,
    Waiting,
)


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version_ref: UUID
    recorded_at: AwareDatetime | None = None
    bounded_study: Annotated[BoundedStudy | OrcaStudy, Field(discriminator="schema_version")]


class TransportEvidence(BaseModel):
    """Private independent egress log and Orca receipt for one closed observation window."""

    model_config = ConfigDict(extra="forbid")
    run_ref: UUID
    request_ref: UUID
    request_sha256: str
    # One timestamp per outbound submit (including retransmissions). Null denotes missing logs.
    submit_attempts: list[AwareDatetime] | None
    confirmed_submissions: Annotated[int, Field(strict=True, ge=0)] | None
    actual_model: str | None
    orca_session_ref: str | None
    orca_terminal_ref: str | None
    thread_ref: str | None
    turn_ref: str | None
    ended_at: AwareDatetime | None
    response_sha256: str | None
    stop_outcome: Literal["not_needed", "confirmed", "unknown"] | None
    # Independent extraction from the exact answer bytes referenced by response_sha256.
    proposal: Proposal | None
    usage: TurnUsage


class Snapshot(BaseModel):
    """One complete run, extracted after quiescence. Private input, aggregate-only output."""

    model_config = ConfigDict(extra="forbid")
    candidate_sha: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
    project_id: UUID
    goal_ref: UUID
    run_ref: UUID
    records: Annotated[list[Record], Field(min_length=1)]
    predecessor: Record | None = None

    @model_validator(mode="after")
    def complete_chain(self) -> Self:
        rows = {row.version_ref: row for row in self.records}
        if len(rows) != len(self.records):
            raise ValueError("duplicate version")
        by_parent: dict[UUID | None, Record] = {}
        for row in self.records:
            study = row.bounded_study
            if study.run_ref != self.run_ref or study.previous_version_ref in by_parent:
                raise ValueError("foreign run or fork")
            by_parent[study.previous_version_ref] = row
        ordered: list[Record] = []
        first_parent = None
        product_run = uuid5(self.goal_ref, "C1-130-e1529")
        if self.run_ref == product_run and self.predecessor is None:
            raise ValueError("missing previous-run authority anchor")
        if self.predecessor is not None:
            anchor = self.predecessor
            old = anchor.bounded_study
            if (
                not isinstance(old, BoundedStudy)
                or old.run_ref != uuid5(self.goal_ref, "bounded-study@1/product")
                or not isinstance(old.detail, Waiting)
                or old.permission.status != "blocked"
                or self.run_ref != product_run
                or anchor.version_ref in rows
            ):
                raise ValueError("invalid previous-run authority anchor")
            first_parent = anchor.version_ref
        current = by_parent.get(first_parent)
        if self.predecessor is not None and (
            current is None or not isinstance(current.bounded_study, OrcaStudy)
        ):
            raise ValueError("the new run does not extend the anchored version")
        while current is not None:
            ordered.append(current)
            current = by_parent.get(current.version_ref)
        if len(ordered) != len(rows):
            raise ValueError("missing predecessor or disconnected cycle")
        last_time = self.predecessor.recorded_at if self.predecessor else None
        for record in ordered:
            timestamp = record.recorded_at
            if timestamp is None:
                if self.run_ref == product_run:
                    raise ValueError("missing chronology for product run")
                continue
            if last_time is not None and timestamp < last_time:
                raise ValueError("version chronology disagrees with its predecessor")
            last_time = timestamp
        self.records = ordered
        return self


def preserves_answer(previous: OrcaTurnReceipt, current: OrcaTurnReceipt) -> bool:
    if previous.model_dump(exclude={"usage"}) != current.model_dump(exclude={"usage"}):
        return False
    latest = current.usage.model_dump()
    return all(
        amount is None or latest[field] == amount
        for field, amount in previous.usage.model_dump().items()
    )


def verify_turn(pg: Snapshot, evidence: TransportEvidence | None) -> dict[str, int | None]:
    first = pg.records[0].bounded_study
    assert isinstance(first, OrcaStudy)
    prior: OrcaTurnReceipt | None = None
    reservation_recorded_at = None
    accepted: Proposal | None = None
    for index, record in enumerate(pg.records):
        study = record.bounded_study
        if not isinstance(study, OrcaStudy) or study.permission != first.permission:
            raise ValueError("mixed authority or deadline in a single turn")
        turn = study.turn
        if turn.slots_consumed:
            if turn.reserved_at is None or not (
                timedelta(0) < study.permission.deadline - turn.reserved_at <= timedelta(minutes=30)
            ):
                raise ValueError("reservation outside the authorized window")
            if turn.ended_at is not None and turn.ended_at < turn.reserved_at:
                raise ValueError("completion predates reservation")
            if reservation_recorded_at is None:
                if (
                    turn.state != "reserved"
                    or turn.confirmed_submissions == 1
                    or record.recorded_at is None
                    or not turn.reserved_at <= record.recorded_at < study.permission.deadline
                ):
                    raise ValueError("missing or untimely durable reservation")
                reservation_recorded_at = record.recorded_at
        if prior is not None and prior.slots_consumed:
            if (
                turn.slots_consumed != 1
                or turn.request_ref != prior.request_ref
                or turn.request_sha256 != prior.request_sha256
                or turn.reserved_at != prior.reserved_at
                or turn.account_ref != prior.account_ref
                or turn.coverage_ref != prior.coverage_ref
                or (prior.confirmed_submissions == 1 and turn.confirmed_submissions != 1)
                or (
                    prior.state in {"send_unknown", "submitted", "answered"}
                    and turn.state == "reserved"
                )
                or (prior.state == "answered" and not preserves_answer(prior, turn))
                or (
                    prior.response_sha256 is not None
                    and prior.response_sha256 != turn.response_sha256
                )
                or (prior.turn_ref is not None and prior.turn_ref != turn.turn_ref)
                or (prior.thread_ref is not None and prior.thread_ref != turn.thread_ref)
            ):
                raise ValueError("original reservation, submission or answer was replaced")
        intervention = index > 0 and isinstance(study.detail, Observed)
        if intervention or isinstance(study.detail, Proposed):
            if (
                turn.state != "answered"
                or turn.ended_at is None
                or record.recorded_at is None
                or not (turn.ended_at <= record.recorded_at < study.permission.deadline)
            ):
                raise ValueError("intervention lacks a timely completed answer")
        if index > 0 and isinstance(study.detail, Observed):
            preceding = pg.records[index - 1].bounded_study.detail
            if (
                not isinstance(preceding, Proposed)
                or len(study.detail.observations) != 1
                or study.detail.observations[0].trial != preceding.proposal.trial
            ):
                raise ValueError("measurement lacks its own immediately preceding proposal")
        if isinstance(study.detail, Proposed):
            if accepted is not None:
                raise ValueError("the same single-turn answer generated multiple proposals")
            receipt = study.detail.receipt
            if (
                turn.usage.incremental_cost != 0
                or receipt.channel != "product_gpt"
                or receipt.request_ref != turn.request_ref
                or receipt.account_ref != turn.account_ref
                or receipt.coverage_ref != turn.coverage_ref
                or receipt.model != turn.actual_model
                or receipt.provider_receipt_ref != turn.turn_ref
                or receipt.input_tokens != turn.usage.input_tokens
                or receipt.output_tokens != turn.usage.output_tokens
            ):
                raise ValueError("intervention lacks the covered product turn")
            accepted = study.detail.proposal
        prior = turn
    assert prior is not None
    if evidence is not None:
        if (
            evidence.run_ref != pg.run_ref
            or evidence.request_ref != prior.request_ref
            or evidence.request_sha256 != prior.request_sha256
            or evidence.confirmed_submissions != prior.confirmed_submissions
            or evidence.response_sha256 != prior.response_sha256
            or evidence.stop_outcome != prior.stop_outcome
            or evidence.ended_at != prior.ended_at
            or evidence.actual_model != prior.actual_model
            or evidence.orca_session_ref != prior.orca_session_ref
            or evidence.orca_terminal_ref != prior.orca_terminal_ref
            or evidence.thread_ref != prior.thread_ref
            or evidence.turn_ref != prior.turn_ref
            or evidence.usage != prior.usage
            or (accepted is not None and accepted != evidence.proposal)
        ):
            raise ValueError("independent transport receipt or actual proposal differs")
        attempts = evidence.submit_attempts
        if attempts is not None:
            if len(attempts) > prior.slots_consumed or (
                prior.confirmed_submissions == 1 and not attempts
            ):
                raise ValueError("missing or duplicate host-to-Orca submission")
            for attempt in attempts:
                if (
                    reservation_recorded_at is None
                    or not reservation_recorded_at <= attempt < first.permission.deadline
                    or (prior.ended_at is not None and attempt > prior.ended_at)
                ):
                    raise ValueError("submission outside the durable reservation window")
    return {
        "slots_consumed": prior.slots_consumed,
        "confirmed_submissions": prior.confirmed_submissions,
        "observed_submit_attempts": (
            len(evidence.submit_attempts)
            if evidence is not None and evidence.submit_attempts is not None
            else None
        ),
        **prior.usage.model_dump(),
    }


def reconcile(
    pg: Snapshot, studio: Snapshot, evidence: TransportEvidence | None = None
) -> dict[str, int | None]:
    if pg != studio:
        raise ValueError("candidate, scope or exact Studio history differs from PostgreSQL")
    totals: Counter[str] = Counter(
        observation_rows=0,
        initial_observation_rows=0,
        judged_trials=0,
        proposals=0,
        waits=0,
        engineering_double_settled=0,
        engineering_double_unknown=0,
        engineering_double_not_sent=0,
        engineering_double_reconciled=0,
        product_gpt_settled=0,
        product_gpt_unknown=0,
        product_gpt_not_sent=0,
        product_gpt_reconciled=0,
    )
    requests: dict[UUID, UsageReceipt] = {}
    pending: UUID | None = None
    sent_count = 0
    last_meter = 0
    shared_deadline = None
    observed_trials: set[Trial] = set()
    for index, record in enumerate(pg.records):
        study = record.bounded_study
        detail = study.detail
        if isinstance(study, BoundedStudy):
            permission = study.permission
            if permission.calls_used is not None:
                if permission.calls_used < last_meter:
                    raise ValueError("legacy shared call meter decreased")
                last_meter = permission.calls_used
            if permission.deadline is not None:
                if permission.deadline.utcoffset() is None or (
                    shared_deadline is not None and shared_deadline != permission.deadline
                ):
                    raise ValueError("invalid legacy shared deadline")
                shared_deadline = permission.deadline
            if isinstance(detail, Proposed) or (index > 0 and isinstance(detail, Observed)):
                if (
                    permission.status == "blocked"
                    or permission.grant_ref is None
                    or permission.calls_used is None
                    or permission.deadline is None
                    or record.recorded_at is None
                    or not timedelta(0)
                    < permission.deadline - record.recorded_at
                    <= timedelta(seconds=permission.time_limit_seconds)
                ):
                    raise ValueError("legacy experiment lacks an authorized active window")
        if isinstance(detail, Observed):
            observed_trials.update(row.trial for row in detail.observations)
            totals["observation_rows"] += len(detail.observations)
            if index == 0:
                totals["initial_observation_rows"] = len(detail.observations)
        if isinstance(detail, Judged):
            judgment = detail.judgment
            proposal = judgment.proposal
            if index < 2:
                raise ValueError("judgment lacks its proposal and measurement")
            plan = pg.records[index - 2].bounded_study.detail
            observed = pg.records[index - 1].bounded_study.detail
            if not isinstance(plan, Proposed) or plan.proposal != proposal:
                raise ValueError("judgment lacks its preceding exact proposal")
            if not isinstance(observed, Observed) or observed.observations != (judgment.actual,):
                raise ValueError("judgment lacks its preceding exact measurement")
            if judgment.actual.trial != proposal.trial:
                raise ValueError("measurement used a different trial")
            actual = judgment.actual.comparisons
            verdict = "neither"
            if actual == proposal.predicted:
                verdict = "primary_only"
            elif actual == proposal.rival_predicted:
                verdict = "rival_only"
            if judgment.verdict != verdict:
                raise ValueError("verdict disagrees with the recorded measurement")
            totals["judged_trials"] += 1
        if isinstance(detail, (Proposed, Waiting)):
            receipt = detail.receipt
            if isinstance(detail, Proposed):
                if detail.proposal.trial in observed_trials:
                    raise ValueError("proposed trial was already observed")
                if receipt is None or receipt.disposition != "settled":
                    raise ValueError("proposal without settlement")
                totals["proposals"] += 1
            else:
                totals["waits"] += 1
            if receipt is not None and isinstance(study, BoundedStudy):
                if (
                    pending is not None
                    and receipt.disposition != "not_sent"
                    and receipt.request_ref != pending
                ):
                    raise ValueError("another request remains unreconciled")
                prior = requests.get(receipt.request_ref)
                if prior is None and receipt.disposition != "not_sent":
                    sent_count += 1
                    if sent_count > study.permission.call_limit or (
                        study.permission.calls_used is not None
                        and sent_count > study.permission.calls_used
                    ):
                        raise ValueError("sent requests exceed the shared call limit or meter")
                if prior is not None:
                    if (
                        prior.disposition != "unknown"
                        or receipt.disposition != "settled"
                        or prior.channel != receipt.channel
                        or (
                            prior.account_ref is not None
                            and prior.account_ref != receipt.account_ref
                        )
                        or (prior.model is not None and prior.model != receipt.model)
                    ):
                        raise ValueError("invalid receipt transition for the same request")
                    totals[f"{receipt.channel}_unknown"] -= 1
                    totals[f"{receipt.channel}_reconciled"] += 1
                elif receipt.channel == "product_gpt" and receipt.disposition != "not_sent":
                    if study.permission.status != "covered":
                        raise ValueError("product dispatch without recorded coverage")
                requests[receipt.request_ref] = receipt
                if receipt.disposition == "unknown":
                    pending = receipt.request_ref
                elif receipt.disposition == "settled":
                    pending = None
                totals[f"{receipt.channel}_{receipt.disposition}"] += 1
    if isinstance(pg.records[0].bounded_study, OrcaStudy):
        # The same whole-turn receipt can appear on many scientific records.
        return {
            **{
                key: totals[key]
                for key in (
                    "observation_rows",
                    "initial_observation_rows",
                    "judged_trials",
                    "proposals",
                    "waits",
                )
            },
            **verify_turn(pg, evidence),
        }
    if evidence is not None or any(isinstance(r.bounded_study, OrcaStudy) for r in pg.records):
        raise ValueError("unexpected single-turn evidence or mixed study versions")
    return dict(totals)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("postgres", type=Path)
    parser.add_argument("studio", type=Path)
    parser.add_argument("--orca-evidence", type=Path)
    args = parser.parse_args()
    pg = Snapshot.model_validate_json(args.postgres.read_bytes())
    studio = Snapshot.model_validate_json(args.studio.read_bytes())
    evidence = (
        TransportEvidence.model_validate_json(args.orca_evidence.read_bytes())
        if args.orca_evidence
        else None
    )
    print(json.dumps(reconcile(pg, studio, evidence), sort_keys=True))


if __name__ == "__main__":
    main()
