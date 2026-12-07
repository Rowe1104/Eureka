"""Zero-model baseline runners. Their sole dataset input is the public allocation."""

from random import Random
from time import perf_counter_ns
from typing import Literal

from eureka.dare.research_foundation import MechanismHypothesis, Prediction
from tools.wp02_bench.contracts import (
    VERSION,
    Allocation,
    Assignment,
    Attempt,
    Candidate,
    Receipts,
    Usage,
)

Baseline = Literal["random", "fixed_rule"]
BASELINES: tuple[Baseline, ...] = ("random", "fixed_rule")


def propose(assignment: Assignment, arm: Baseline, rng: Random) -> Candidate:
    rows = assignment.observations.rows
    values = sorted({row.value for row in rows})
    if arm == "random":
        mechanism = "Output is sampled uniformly from the distinct observed values."
        predictions = {q.id: rng.choice(values) for q in assignment.conditions}
    else:
        mechanism = "Output equals the value of the nearest observation in Manhattan distance."
        predictions = {
            q.id: min(
                rows,
                key=lambda row: sum(abs(row.features[name] - x) for name, x in q.features.items()),
            ).value
            for q in assignment.conditions
        }
    constant = values[0]
    if set(predictions.values()) == {constant}:
        constant = values[-1] if len(values) > 1 else constant + 1
    distinguishing_query = next(query for query, value in predictions.items() if value != constant)
    hypothesis = MechanismHypothesis(
        mechanism=mechanism,
        inputs=tuple(rows[0].features),
        states=("Visible observation table",),
        operations=(mechanism,),
        outputs=(assignment.observations.outcome,),
        measurable_properties=("Integer outcome at the query conditions",),
        scope="Frozen development query conditions",
        prediction="Integer outcomes in the primary prediction table",
        alternatives=(
            Prediction(explanation="Constant response", prediction="Same value at each query"),
        ),
        falsifier="At the distinguishing query, observe the response predicted by the constant alternative.",
        interventions=("Set the input features to the declared query condition",),
        held_conditions=("Hold the measurement and observation source fixed",),
        independence="Use the holder's independent assignment units.",
        prior_difference="Unknown",
        resources=("Offline local computation",),
        methods=assignment.methods[:1],
    )
    return Candidate(
        hypothesis=hypothesis,
        source_refs=assignment.source_refs,
        effect="effect" if len(set(predictions.values())) > 1 else "no_effect",
        predictions=predictions,
        alternative_predictions=({query: constant for query in predictions},),
        falsifiers={distinguishing_query: constant},
    )


def run_baselines(allocation: Allocation, allocation_sha256: str) -> Receipts:
    if allocation.partition != "development":
        raise ValueError("partition disabled")
    attempts: list[Attempt] = []
    for assignment in allocation.assignments:
        for arm in BASELINES:
            if arm not in allocation.enabled_arms:
                continue
            started = perf_counter_ns()
            rng = Random(f"{allocation_sha256}:{assignment.id}:{arm}")
            candidate = propose(assignment, arm, rng) if assignment.methods else None
            elapsed = (perf_counter_ns() - started + 999_999) // 1_000_000
            attempts.append(
                Attempt(
                    assignment_id=assignment.id,
                    arm=arm,
                    status="submitted" if candidate else "abstained",
                    usage=Usage(
                        model_calls=0,
                        input_tokens=0,
                        output_tokens=0,
                        cost_units=0,
                        wall_ms=elapsed,
                    ),
                    candidates=(candidate.model_dump(mode="json"),) if candidate else (),
                )
            )
    return Receipts(
        schema_version=VERSION, allocation_sha256=allocation_sha256, attempts=tuple(attempts)
    )
