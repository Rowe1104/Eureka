import json
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from eureka.counter_experiment import analyze, conditions, plan, run_panel
from eureka.dare.counter_contracts import CounterPanel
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
