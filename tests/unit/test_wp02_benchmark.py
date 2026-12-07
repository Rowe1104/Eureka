"""Test public handoffs and arithmetic without carrying a benchmark answer key."""

from pathlib import Path
from uuid import UUID

import pytest
from pydantic import ValidationError

with pytest.MonkeyPatch.context() as workspace:
    workspace.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from tools.wp02_bench.__main__ import InputError, private_path
    from tools.wp02_bench.baselines import run_baselines
    from tools.wp02_bench.contracts import (
        Allocation,
        Assignment,
        Attempt,
        Budget,
        Condition,
        Observation,
        Observations,
        Usage,
    )
    from tools.wp02_bench.score import assess_budget, checked_candidates, estimate


def _assignment() -> Assignment:
    return Assignment(
        id="assignment",
        observations=Observations(
            schema_version="wp02.observations.v1",
            outcome="response",
            rows=(Observation(features={"x": 0}, value=2), Observation(features={"x": 2}, value=4)),
        ),
        conditions=(Condition(id="a", features={"x": 1}), Condition(id="b", features={"x": 3})),
        source_refs=(UUID(int=1),),
        methods=("local arithmetic",),
    )


def _budget() -> Budget:
    return Budget(
        candidate_slots=2,
        model_calls=0,
        input_tokens=0,
        output_tokens=0,
        cost_units=0,
        wall_ms=2000,
    )


def _allocation() -> Allocation:
    return Allocation(
        schema_version="wp02.benchmark.v1",
        partition="development",
        dataset_version="public-contract-probe",
        enabled_arms=frozenset({"random", "fixed_rule"}),
        budget=_budget(),
        assignments=(_assignment(),),
    )


def test_public_schema_rejects_answer_fields_and_exposed_queries() -> None:
    data = _allocation().model_dump(mode="json")
    data["assignments"][0]["conditions"][0]["answer"] = 1
    with pytest.raises(ValidationError):
        Allocation.model_validate(data)
    with pytest.raises(ValidationError):
        Assignment.model_validate(
            {
                **_assignment().model_dump(),
                "conditions": [{"id": "reused", "features": {"x": 0}}],
            }
        )


def test_receipts_use_same_public_slots_and_repeatable_baseline_predictions() -> None:
    allocation = _allocation()
    first = run_baselines(allocation, "a" * 64)
    repeated = run_baselines(allocation, "a" * 64)
    assert first.allocation_sha256 == "a" * 64
    assert {r.arm for r in first.attempts} == {"random", "fixed_rule"}
    assert [r.candidates for r in first.attempts] == [r.candidates for r in repeated.attempts]
    for attempt in first.attempts:
        assert attempt.usage is not None
        assert attempt.usage.cost_units == 0
        assert attempt.usage.model_calls == 0
        assert checked_candidates(_assignment(), attempt)[0] is not None


def test_invalid_candidate_does_not_discard_later_usable_slots() -> None:
    attempt = run_baselines(_allocation(), "a" * 64).attempts[0]
    altered = attempt.model_copy(update={"candidates": (False, *attempt.candidates)})
    invalid, valid = checked_candidates(_assignment(), altered)
    assert invalid is None
    assert valid is not None
    new_source = valid.model_dump(mode="json")
    new_source["source_refs"] = [str(UUID(int=2))]
    same_predictions = valid.model_dump(mode="json")
    same_predictions["alternative_predictions"] = [same_predictions["predictions"]]
    assert checked_candidates(
        _assignment(), attempt.model_copy(update={"candidates": (new_source, same_predictions)})
    ) == [None, None]


def test_unknown_usage_and_overrun_are_distinct() -> None:
    attempt = Attempt(
        assignment_id="assignment",
        arm="full_system",
        status="failed",
        failure="timeout",
        usage=Usage(model_calls=0, input_tokens=0, output_tokens=0, cost_units=None, wall_ms=2000),
    )
    status, usage = assess_budget(attempt, _budget())
    assert status == "unknown"
    assert usage["cost_units"] is None
    assert (
        assess_budget(
            attempt.model_copy(
                update={
                    "usage": Usage(
                        model_calls=0,
                        input_tokens=0,
                        output_tokens=0,
                        cost_units=None,
                        wall_ms=2001,
                    )
                }
            ),
            _budget(),
        )[0]
        == "over_budget"
    )


def test_intervals_count_variants_as_one_unit_and_preserve_missing_denominator() -> None:
    clustered = estimate([("a", (1, 1)), ("a", (1, 1)), ("b", (0, 1))], observed=True)
    assert clustered == {
        "numerator": 2,
        "denominator": 3,
        "estimate": 2 / 3,
        "interval_95": [0, 1],
        "units_with_denominator": 2,
    }
    missing = estimate([("a", (0, 2)), ("b", (0, 1))], observed=False)
    assert missing["denominator"] == 3
    assert missing["estimate"] is None
    assert missing["interval_95"] is None
    singleton = estimate([("a", (1, 1)), ("a", (1, 1))], observed=True)
    assert singleton["units_with_denominator"] == 1
    assert singleton["interval_95"] is None


def test_private_artifacts_cannot_be_placed_in_checkout() -> None:
    with pytest.raises(InputError, match="private_path_in_checkout"):
        private_path(Path(__file__).resolve())
