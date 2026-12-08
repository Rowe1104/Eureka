import json
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from eureka.counter_experiment import analyze, conditions, plan, run_panel
from eureka.dare.counter_contracts import CounterEnvironment, CounterPanel, CounterRegime
from eureka.dare.counter_planning import parse_counter_environment
from eureka.dare.domain.authority import Rejected
from eureka.dare.research_foundation import Forecast


@pytest.fixture
def study() -> tuple[UUID, UUID, CounterPanel, dict[str, int]]:
    forecast = Forecast(
        effect="effect",
        predictions={c.id: 2 * c.features["input"] for c in conditions()},
        alternative_predictions=({c.id: 2 for c in conditions()}, {c.id: 4 for c in conditions()}),
        falsifiers={c.id: 4 for c in conditions()},
    )
    panel = plan(uuid4(), uuid4(), forecast).counter_panel
    assert panel is not None
    output = run_panel(
        [(a.unit, a.length, tuple(a.order)) for a in panel.assignments if a.cohort == "primary"]
    )
    return uuid4(), uuid4(), panel, json.loads(output)


def test_zero_effect_and_recovery(study: tuple[UUID, UUID, CounterPanel, dict[str, int]]) -> None:
    project, manifest, panel, observed = study
    identical = dict(observed)
    for a in panel.assignments:
        if a.cohort == "primary":
            identical[a.unit + "_removed"] = observed[a.unit + "_intact"]
    run = uuid4()
    result = analyze(project, manifest, "primary", panel, run, identical)
    assert result.verdict == "challenge" and result.received_slots == result.planned_slots == 150
    assert result.interval is not None and result.interval[1] < 0.5
    assert analyze(project, manifest, "primary", panel, run, identical) == result
    observed["n3_restored"] = -1
    assert (
        analyze(project, manifest, "primary", panel, run, observed).reason == "restoration_failed"
    )


def test_missing_confound_and_competitor(
    study: tuple[UUID, UUID, CounterPanel, dict[str, int]],
) -> None:
    project, manifest, panel, observed = study
    for changed in ({"n3_sham": -1}, {"n3_removed_ticks": 0}, {"n3_competitor": 6}):
        result = analyze(project, manifest, "primary", panel, uuid4(), observed | changed)
        assert result.verdict == "inconclusive" and result.planned_slots == 150
    del observed["n3_intact"]
    incomplete = analyze(project, manifest, "primary", panel, uuid4(), observed)
    assert incomplete.missing == ("n3_intact",) and incomplete.received_slots == 149
    assert incomplete.effective_units == 29 and incomplete.verdict == "inconclusive"
    empty = analyze(project, manifest, "primary", panel, None, {})
    assert empty.interval is None and empty.effective_units == 0 and len(empty.missing) == 150


def test_frozen_scope_and_full_denominator(
    study: tuple[UUID, UUID, CounterPanel, dict[str, int]],
) -> None:
    project, manifest, panel, observed = study
    with pytest.raises(Rejected, match="unallocated"):
        analyze(project, manifest, "primary", panel, uuid4(), observed | {"sealed_truth": 1})
    with pytest.raises(Rejected, match="analysis_version_mismatch"):
        analyze(
            project,
            manifest,
            "primary",
            panel.model_copy(update={"analysis_code_sha256": "0" * 64}),
            uuid4(),
            observed,
        )
    with pytest.raises(ValidationError):
        CounterPanel.model_validate(panel.model_dump() | {"assignments": panel.assignments[:-1]})
    with pytest.raises(ValidationError):
        CounterPanel.model_validate(panel.model_dump() | {"minimum_effect_bp": 1})


def test_development_regimes_produce_program_measurements(
    study: tuple[UUID, UUID, CounterPanel, dict[str, int]],
) -> None:
    project, manifest, panel, default_observed = study
    primary = [
        (a.unit, a.length, tuple(a.order)) for a in panel.assignments if a.cohort == "primary"
    ]
    assert json.loads(run_panel(primary, CounterRegime())) == default_observed

    null_observed = json.loads(run_panel(primary, CounterRegime(gain=0)))
    assert all(
        null_observed[f"{unit}_{arm}"] == 0 and null_observed[f"{unit}_{arm}_ticks"] == length
        for unit, length, arms in primary
        for arm in arms
    )
    zero_panel = plan(
        uuid4(),
        uuid4(),
        Forecast(
            effect="no_effect",
            predictions={c.id: 0 for c in conditions()},
            alternative_predictions=({c.id: c.features["input"] for c in conditions()},),
            falsifiers={},
        ),
    ).counter_panel
    assert zero_panel is not None
    null_result = analyze(project, manifest, "primary", zero_panel, uuid4(), null_observed)
    assert (
        null_result.verdict == "challenge" and null_result.reason == "preregistered_paired_interval"
    )
    assert null_result.effect == 0.0 and null_result.effective_units == 30
    assert null_result.interval is not None and null_result.interval[1] < 0.5

    sham_observed = json.loads(run_panel(primary, CounterRegime(gain=2, confound="sham_leak")))
    assert all(
        sham_observed[f"{unit}_intact"] == 2 * length
        and sham_observed[f"{unit}_sham"] != sham_observed[f"{unit}_intact"]
        and sham_observed[f"{unit}_sham_ticks"] == length
        for unit, length, _ in primary
    )
    sham_result = analyze(project, manifest, "primary", panel, uuid4(), sham_observed)
    assert sham_result.verdict == "inconclusive"
    assert sham_result.reason == "missing_slots_or_control_mismatch"
    assert sham_result.effective_units == 30 and sham_result.effect == 1.0

    work_observed = json.loads(
        run_panel(primary, CounterRegime(gain=2, confound="removed_short_circuit"))
    )
    assert all(
        work_observed[f"{unit}_removed"] == 0
        and work_observed[f"{unit}_removed_ticks"] == 1
        and work_observed[f"{unit}_intact_ticks"] == length
        for unit, length, _ in primary
    )
    work_result = analyze(project, manifest, "primary", panel, uuid4(), work_observed)
    assert work_result.verdict == "inconclusive"
    assert work_result.reason == "missing_slots_or_control_mismatch"
    assert work_result.effective_units == 0 and work_result.effect is None
    assert work_result.received_slots == work_result.planned_slots == 150

    shifted_observed = json.loads(run_panel(primary, CounterRegime(gain=3)))
    assert shifted_observed["n3_intact"] == 9 and shifted_observed["n3_competitor"] == 6
    shifted_result = analyze(project, manifest, "primary", panel, uuid4(), shifted_observed)
    assert shifted_result.verdict == "challenge" and shifted_result.effect == 0.0
    assert shifted_result.effective_units == 30


def test_counter_environment_validation_and_shift() -> None:
    assert CounterEnvironment().is_default
    assert parse_counter_environment({}) is None
    assert parse_counter_environment({"outcome_rules": "branch@1"}) is None
    with pytest.raises(Rejected, match="counter_freeze_mismatch"):
        parse_counter_environment({"outcome_rules": CounterEnvironment().to_ref()})
    with pytest.raises(Rejected, match="counter_freeze_mismatch"):
        parse_counter_environment({"outcome_rules": "counter-env@1:g99-cnone"})
    with pytest.raises(Rejected, match="counter_freeze_mismatch"):
        parse_counter_environment({"outcome_rules": "unexpected@1"})
    with pytest.raises(ValidationError):
        CounterEnvironment(shifted=CounterRegime(gain=3))
    with pytest.raises(ValidationError):
        CounterEnvironment(shift_after_invocations=2)
    with pytest.raises(ValidationError):
        CounterEnvironment(
            initial=CounterRegime(gain=2),
            shifted=CounterRegime(gain=2),
            shift_after_invocations=2,
        )
    env = CounterEnvironment(
        initial=CounterRegime(gain=2),
        shifted=CounterRegime(gain=3),
        shift_after_invocations=2,
    )
    assert not env.is_default
    assert env.to_ref() == "counter-env@1:g2-cnone>2:g3-cnone"
    assert parse_counter_environment({"outcome_rules": env.to_ref()}) == env
    assert env.regime_for_invocation(1) == CounterRegime(gain=2)
    assert env.regime_for_invocation(2) == CounterRegime(gain=2)
    assert env.regime_for_invocation(3) == CounterRegime(gain=3)
    with pytest.raises(ValueError, match="positive"):
        env.regime_for_invocation(0)
