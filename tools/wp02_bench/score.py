"""Score sealed development allocations in the holder's process."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from random import Random
from typing import Literal

from pydantic import ValidationError

from tools.wp02_bench.contracts import (
    ARMS,
    VERSION,
    Allocation,
    Answer,
    Arm,
    Assignment,
    Attempt,
    Budget,
    Candidate,
    Receipts,
    Truth,
    mechanism_key,
)

USAGE_FIELDS = ("model_calls", "input_tokens", "output_tokens", "cost_units", "wall_ms")
Pair = tuple[int, int]
BudgetStatus = Literal["in_budget", "unknown", "over_budget"]


@dataclass(frozen=True)
class Row:
    assignment_id: str
    unit_id: str
    category: str
    arm: Arm
    status: str
    failure: str | None
    budget_status: BudgetStatus | None
    submitted: int
    invalid: int
    usage: dict[str, int | None]
    metrics: dict[str, Pair]


def checked_candidates(assignment: Assignment, attempt: Attempt) -> list[Candidate | None]:
    conditions = {condition.id for condition in assignment.conditions}
    sources = set(assignment.source_refs)
    methods = set(assignment.methods)
    result: list[Candidate | None] = []
    for raw in attempt.candidates:
        try:
            item = Candidate.model_validate(raw)
        except ValidationError:
            result.append(None)
            continue
        alternatives = item.alternative_predictions
        if (
            len(set(item.source_refs)) != len(item.source_refs)
            or not set(item.source_refs) <= sources
            or not set(item.hypothesis.methods) <= methods
            or len(alternatives) != len(item.hypothesis.alternatives)
            or any(
                not table.keys() <= conditions
                for table in (item.predictions, item.falsifiers, *alternatives)
            )
            or any(
                not any(
                    item.predictions[key] != table[key]
                    for key in item.predictions.keys() & table.keys()
                )
                for table in alternatives
            )
        ):
            result.append(None)
            continue
        result.append(item)
    return result


def assess_budget(attempt: Attempt, budget: Budget) -> tuple[BudgetStatus, dict[str, int | None]]:
    usage = {name: getattr(attempt.usage, name) if attempt.usage else None for name in USAGE_FIELDS}
    limits = budget.model_dump()
    if attempt.arm == "single_model":
        limits["model_calls"] = min(limits["model_calls"], 1)
    if attempt.arm in {"random", "fixed_rule"}:
        limits.update(model_calls=0, input_tokens=0, output_tokens=0, cost_units=0)
    if len(attempt.candidates) > budget.candidate_slots or any(
        value is not None and value > limits[name] for name, value in usage.items()
    ):
        return "over_budget", usage
    if None in usage.values():
        return "unknown", usage
    return "in_budget", usage


def score_assignment(
    assignment: Assignment,
    key: Answer,
    arm: Arm,
    allocation: Allocation,
    attempt: Attempt | None,
) -> Row:
    aliases = {
        mechanism_key(alias): index
        for index, group in enumerate(key.mechanisms)
        for alias in group.aliases
    }
    targets = {index for index, group in enumerate(key.mechanisms) if group.supported}
    slots = allocation.budget.candidate_slots
    queries = len(key.outcomes)
    status = "missing" if arm in allocation.enabled_arms else "NOT RUN"
    budget_status = None
    usage: dict[str, int | None] = dict.fromkeys(USAGE_FIELDS)
    candidates: list[Candidate | None] = []
    if attempt is not None:
        budget_status, usage = assess_budget(attempt, allocation.budget)
        status = attempt.status
        if budget_status == "over_budget":
            status = "over_budget"
        elif attempt.status == "submitted":
            if budget_status == "unknown":
                status = "unverified_budget"
            elif arm == "single_model" and usage["model_calls"] != 1:
                status = "invalid_execution"
            else:
                candidates = checked_candidates(assignment, attempt)

    seen: set[int | str] = set()
    duplicate = valid = falsifiable = discoveries = false_discoveries = correct = covered = 0
    recovered = False
    for slot, candidate in enumerate(candidates):
        if candidate is None:
            continue
        name = mechanism_key(candidate.hypothesis.mechanism)
        identity: int | str = aliases[name] if name in aliases else name
        if identity in seen:
            duplicate += 1
            continue
        seen.add(identity)
        valid += 1
        if not candidate.falsifiers or not all(
            condition in candidate.predictions and candidate.predictions[condition] != outcome
            for condition, outcome in candidate.falsifiers.items()
        ):
            continue
        falsifiable += 1
        if candidate.effect == "effect":
            discoveries += 1
            if identity in targets:
                recovered = True
            else:
                false_discoveries += 1
        if slot == 0:
            covered = len(candidate.predictions)
            correct = sum(
                candidate.predictions.get(condition) == outcome
                for condition, outcome in key.outcomes.items()
            )

    null = key.category == "null"
    return Row(
        assignment_id=assignment.id,
        unit_id=key.unit_id,
        category=key.category,
        arm=arm,
        status=status,
        failure=attempt.failure if attempt else None,
        budget_status=budget_status,
        submitted=len(attempt.candidates) if attempt else 0,
        invalid=candidates.count(None),
        usage=usage,
        metrics={
            "valid": (valid, slots),
            "duplicate": (duplicate, slots),
            "falsifiable": (falsifiable, slots),
            "recovery": (int(recovered), int(bool(targets))),
            "false_discovery": (false_discoveries, discoveries),
            "null_false_discovery": (int(null and false_discoveries > 0), int(null)),
            "prediction": (correct, queries),
            "prediction_coverage": (covered, queries),
        },
    )


def estimate(pairs: list[tuple[str, Pair]], *, observed: bool) -> dict[str, object]:
    grouped: dict[str, list[Pair]] = defaultdict(list)
    for unit, pair in pairs:
        grouped[unit].append(pair)
    units = [
        (sum(n for n, _ in rows), sum(d for _, d in rows)) for _, rows in sorted(grouped.items())
    ]
    units = [(n, d) for n, d in units if d]
    numerator = sum(n for n, _ in units)
    denominator = sum(d for _, d in units)
    interval = None
    if observed and len(units) >= 2:
        rng = Random(2026)
        samples: list[float] = []
        for _ in range(1000):
            sampled = rng.choices(units, k=len(units))
            samples.append(sum(n for n, _ in sampled) / sum(d for _, d in sampled))
        samples.sort()
        interval = [samples[24], samples[974]]
    return {
        "numerator": numerator,
        "denominator": denominator,
        "estimate": numerator / denominator if observed and denominator else None,
        "interval_95": interval,
        "units_with_denominator": len(units),
    }


def summarize(rows: list[Row]) -> dict[str, object]:
    statuses = Counter(row.status for row in rows)
    observed = any(row.status not in {"missing", "NOT RUN"} for row in rows)
    costs: dict[str, object] = {}
    for name in USAGE_FIELDS:
        measured = [(r.unit_id, (value, 1)) for r in rows if (value := r.usage[name]) is not None]
        costs[name] = {**estimate(measured, observed=observed), "allocated": len(rows)}
    return {
        "allocations": len(rows),
        "units": len({row.unit_id for row in rows}),
        "statuses": dict(statuses),
        "failures": dict(Counter(row.failure for row in rows if row.failure is not None)),
        "budget_statuses": dict(
            Counter(row.budget_status for row in rows if row.budget_status is not None)
        ),
        "submitted_candidates": sum(row.submitted for row in rows),
        "invalid_candidates": sum(row.invalid for row in rows),
        "metrics": {
            name: estimate([(row.unit_id, row.metrics[name]) for row in rows], observed=observed)
            for name in rows[0].metrics
        },
        "usage": costs,
    }


def validated_keys(allocation: Allocation, answers: Truth) -> dict[str, Answer]:
    if allocation.partition != "development" or answers.partition != "development":
        raise ValueError("partition disabled")
    if answers.dataset_version != allocation.dataset_version:
        raise ValueError("dataset binding mismatch")
    identifiers = {assignment.id for assignment in allocation.assignments}
    keys = {answer.assignment_id: answer for answer in answers.answers}
    if (
        len(keys) != len(answers.answers)
        or keys.keys() != identifiers
        or any(
            keys[assignment.id].outcomes.keys()
            != {condition.id for condition in assignment.conditions}
            for assignment in allocation.assignments
        )
    ):
        raise ValueError("incomplete or duplicated truth coverage")
    return keys


def score(
    allocation: Allocation, answers: Truth, receipts: Receipts, allocation_sha256: str
) -> dict[str, object]:
    keys = validated_keys(allocation, answers)
    if receipts.allocation_sha256 != allocation_sha256:
        raise ValueError("allocation binding mismatch")
    attempts: dict[tuple[str, Arm], Attempt] = {}
    for attempt in receipts.attempts:
        index = attempt.assignment_id, attempt.arm
        if (
            index in attempts
            or attempt.assignment_id not in keys
            or attempt.arm not in allocation.enabled_arms
        ):
            raise ValueError("unscheduled or duplicate attempt")
        attempts[index] = attempt

    rows = [
        score_assignment(
            assignment, keys[assignment.id], arm, allocation, attempts.get((assignment.id, arm))
        )
        for assignment in allocation.assignments
        for arm in ARMS
    ]
    return {
        "schema_version": VERSION,
        "partition": allocation.partition,
        "dataset_version": allocation.dataset_version,
        "allocation_sha256": allocation_sha256,
        "budget": allocation.budget.model_dump(),
        "arms": {
            arm: {
                "overall": summarize([row for row in rows if row.arm == arm]),
                "by_category": {
                    category: summarize(
                        [row for row in rows if row.arm == arm and row.category == category]
                    )
                    for category in sorted({row.category for row in rows})
                },
            }
            for arm in ARMS
        },
        "assignments": [vars(row) for row in rows],
    }
