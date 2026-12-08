"""Bounded intervention design, measurement and EVP analysis for the private counter study."""

import hashlib
import json
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from uuid import UUID

from eureka.dare.counter_contracts import (
    Assignment,
    Cohort,
    CounterPanel,
    CounterRegime,
    CounterResult,
    Observation,
)
from eureka.dare.domain.authority import Rejected
from eureka.dare.domain.materials import IssuedContext
from eureka.dare.research_foundation import (
    Arm,
    Condition,
    ExperimentPlan,
    Forecast,
    MechanismHypothesis,
)
from eureka.hypothesis_engine import Observations, Rule, fit, predictions
from eureka.research_sdk import evp, intervenable_counter
from eureka.research_sdk.analyzer_v1 import digest
from eureka.research_sdk.intervenable_counter import ARMS
from eureka.research_sdk.private_method import signed_plan

METHOD = "counter-intervention@1"
TASKS: dict[Cohort, str] = {"primary": "counter_panel", "replication": "counter_replication"}
SCOPE = "Synthetic two-per-item counter, fresh lists of lengths 3 through 62"


def code_archive() -> dict[str, str]:
    return {
        "language": "python",
        "path": "intervenable_counter.py",
        "source": Path(intervenable_counter.__file__).read_text("utf8"),
    }


def method_digest(task_type: str, requirements: Mapping[str, object]) -> str:
    return digest(
        [
            METHOD,
            task_type,
            requirements,
            digest(code_archive()),
            hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            signed_plan("behavior")["manifest"]["image_sha256"],
        ]
    )


def delivery_bytes(output: Mapping[str, int]) -> bytes:
    return json.dumps(delivery(output), sort_keys=True, separators=(",", ":")).encode()


def output_fields(task_type: str) -> dict[str, str]:
    if task_type not in TASKS.values():
        raise Rejected("unknown_counter_template")
    start = 3 if task_type == TASKS["primary"] else 4
    return {
        **{f"n{n}_{arm}": "integer" for n in range(start, 63, 2) for arm in ARMS},
        "visits": "integer",
    }


def delivery(output: Mapping[str, int]) -> dict[str, int]:
    """The closed S3 record carries every measured value and total resource consumption."""
    return {
        **{k: v for k, v in output.items() if not k.endswith("_ticks")},
        "visits": sum(v for k, v in output.items() if k.endswith("_ticks")),
    }


def conditions() -> tuple[Condition, ...]:
    return tuple(Condition(id=f"n{n}", features={"input": n}) for n in range(3, 63))


def expand_forecast(
    h: MechanismHypothesis, obs: Observations, previous: Sequence[Condition]
) -> Forecast:
    """Resolve the retained WP-02 rule and rivals by exact identity; no expression evaluation."""
    if (
        h.forecast is None
        or h.scope != obs.scope
        or tuple(r.features for r in obs.rows) != ({"input": 1}, {"input": 2})
        or any(c.features.keys() != {"input"} for c in previous)
    ):
        raise Rejected("counter_source_or_exposure_mismatch")
    anchor = obs.rows[0]
    exact = fit(obs.rows)
    candidates = [
        *exact,
        Rule((), Fraction(0), Fraction(anchor.value)),
        Rule((("input", 1),), Fraction(1), Fraction(anchor.value - 1)),
    ]
    candidates.extend(replace(r, ceiling=2) for r in exact if r.terms)
    by_text = {r.describe(obs.outcome): r for r in candidates}
    labels = [h.prediction, *(r.prediction for r in h.alternatives)]
    if any(label not in by_text for label in labels):
        raise Rejected("counter_rule_unavailable")
    rules = [by_text[label] for label in labels]
    if [predictions(r, previous) for r in rules] != [
        h.forecast.predictions,
        *h.forecast.alternative_predictions,
    ]:
        raise Rejected("counter_forecast_mismatch")
    return h.forecast.model_copy(
        update={
            "predictions": predictions(rules[0], conditions()),
            "alternative_predictions": tuple(predictions(r, conditions()) for r in rules[1:]),
        }
    )


def plan(hypothesis: UUID, review: UUID, forecast: Forecast) -> ExperimentPlan:
    roster = conditions()
    ids = {row.id for row in roster}
    if (
        set(forecast.predictions) != ids
        or not forecast.alternative_predictions
        or any(set(alt) != ids for alt in forecast.alternative_predictions)
        or any(alt == forecast.predictions for alt in forecast.alternative_predictions)
    ):
        raise Rejected("counter_predictions_incomplete")
    assignments = []
    for index, condition in enumerate(roster):
        offset = index % len(ARMS)
        assignments.append(
            Assignment(
                unit=condition.id,
                cohort="primary" if index % 2 == 0 else "replication",
                length=condition.features["input"],
                primary_prediction=forecast.predictions[condition.id],
                competing_predictions=tuple(
                    alt[condition.id] for alt in forecast.alternative_predictions
                ),
                order=ARMS[offset:] + ARMS[:offset],
            )
        )
    panel = CounterPanel(
        hypothesis_ref=hypothesis,
        review_ref=review,
        analysis_code_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        assignments=tuple(assignments),
    )
    interventions = (
        "increment each item",
        "disconnect increment",
        "toggle unrelated scratch bit",
        "reconnect removed increment",
        "stop increment after two items",
    )
    return ExperimentPlan(
        mode="exploratory",
        counter_panel=panel,
        arms=tuple(
            Arm(name=arm, allocation="each unit; rotated order", intervention=intervention)
            for arm, intervention in zip(ARMS, interventions, strict=True)
        ),
        predictions=("Exact WP-02 candidate and rival integer forecasts by unit in counter_panel",),
        held_conditions=(
            "source image",
            "input length within each pair",
            "one tick per item per arm",
        ),
        controls=("sham", "removed", "competitor"),
        independent_unit="one distinct unseen list length",
        sample="odd lengths 3..61 primary; even lengths 4..62 independent repeat",
        denominator="30 lengths x 5 arms per cohort; all 300 assigned slots retained",
        blinding="executor receives allocation without forecasts; EVP receives paired hits or exclusions",
        metrics=("intact, sham and restored agree with forecast; removed differs",),
        scoring="Compare intact forecast hit to removed hit. Require sham and recovery integrity.",
        effect="paired difference in exact-hit rate; minimum one half",
        analysis="signed esim-paired-analysis behavior 1.0; two-sided Hoeffding bound on paired hits; interpretation limited to the enumerated deterministic lengths",
        criteria="Support requires lower bound >= 0.5 and restored/sham agreement plus rival separation. Challenge requires upper bound < 0.5 or failed restoration with intact sham and resource controls. Other results are inconclusive.",
        missing="Any missing arm or unequal resource count makes cohort inconclusive.",
        multiplicity="one prespecified paired contrast; conjunctive controls; require both cohorts",
        stopping="all allocated units once or terminal task failure; no optional extension",
        resources=(
            "zero network/model/currency",
            "150 arm calls per cohort",
            "at most 62 visits per arm",
        ),
        method_version=METHOD,
    )


class CounterProgram:
    """ExecutorPort for the installed script. No credentials, inherited descriptors or arbitrary code."""

    def __init__(
        self,
        assignments: Sequence[tuple[str, int, tuple[str, ...]]],
        *,
        regime: CounterRegime | None = None,
    ) -> None:
        self.assignments = assignments
        self.regime = regime

    def execute(self, context: IssuedContext) -> bytes:
        if context.truncated or len(context.items) != 1:
            raise Rejected("counter_material_mismatch")
        if self.regime is None or self.regime.is_default:
            return run_panel(self.assignments)
        return run_panel(self.assignments, self.regime)


def run_panel(
    assignments: Sequence[tuple[str, int, tuple[str, ...]]],
    regime: CounterRegime | None = None,
) -> bytes:
    payload: object = (
        assignments
        if regime is None or regime.is_default
        else {"roster": assignments, "gain": regime.gain, "confound": regime.confound}
    )
    raw = json.dumps(payload, separators=(",", ":")).encode()
    if len(raw) > 8192:
        raise Rejected("counter_allocation_mismatch")
    try:
        child = subprocess.run(
            [sys.executable, "-I", "-S", "-B", intervenable_counter.__file__],
            input=raw,
            capture_output=True,
            env={},
            cwd="/",
            timeout=3,
            check=True,
        )
    except (subprocess.SubprocessError, OSError) as error:
        raise Rejected("counter_executor_unavailable") from error
    if len(child.stdout) > 16384:
        raise Rejected("counter_executor_limit")
    return child.stdout


def analyze(
    project: UUID,
    manifest: UUID,
    cohort: Cohort,
    panel: CounterPanel,
    run: UUID | None,
    output: Mapping[str, int],
) -> CounterResult:
    if panel.analysis_code_sha256 != hashlib.sha256(Path(__file__).read_bytes()).hexdigest():
        raise Rejected("counter_analysis_version_mismatch")
    rows = [a for a in panel.assignments if a.cohort == cohort]
    roster = [[a.unit + ".removed", a.unit + ".intact"] for a in rows]
    rules = dict(
        unit_rule_ref="distinct-length@1",
        effect_bp=panel.minimum_effect_bp,
        alpha_bp=panel.alpha_bp,
        comparisons=panel.comparisons,
        tolerance_bp=0,
    )
    bundle = signed_plan("behavior")
    image = bundle["manifest"]["image_sha256"]
    population = digest(roster)
    materials = {image: bundle["recipe"], population: roster, str(manifest): rules}
    observed, terminated, missing = [], [], []
    raw: list[Observation] = []
    confounded = False
    restored = True
    rival_separated = True
    expected_keys: set[str] = set()
    for a, pair in zip(rows, roster, strict=True):
        values: dict[str, int] = {}
        valid = True
        for arm in a.order:
            key = f"{a.unit}_{arm}"
            expected_keys.update((key, key + "_ticks"))
            value, ticks = output.get(key), output.get(key + "_ticks")
            if type(value) is not int or type(ticks) is not int:
                missing.append(key)
                valid = False
                continue
            raw.append(Observation(unit=a.unit, arm=arm, value=value, ticks=ticks))
            values[arm] = value
            if ticks != a.length:
                valid = False
                confounded = True
        if valid:
            confounded |= values["sham"] != values["intact"]
            restored &= values["restored"] == values["intact"]
            rival_separated &= (
                values["competitor"] in a.competing_predictions
                and values["competitor"] != a.primary_prediction
            )
        for ref, name in zip(pair, ("removed", "intact"), strict=True):
            if valid:
                materials[ref] = dict(reason=None, hit=int(values[name] == a.primary_prediction))
                observed.append(ref)
            else:
                materials[ref] = dict(reason="incomplete_or_resource_mismatch", hit=None)
                terminated.append(ref)
    if set(output) - expected_keys:
        raise Rejected("counter_unallocated_observation")
    args = dict(
        snapshot_ref=str(manifest),
        analysis_code_ref=image,
        population_manifest_ref=population,
        observation_refs=observed,
        termination_refs=terminated,
    )
    receipt, staged = evp.invoke(project, manifest, bundle, args, materials)
    report = staged["report"]
    verdict = report["verdict"]
    if missing or confounded:
        verdict, reason = "inconclusive", "missing_slots_or_control_mismatch"
    elif not restored:
        verdict, reason = "challenge", "restoration_failed"
    elif verdict == "support" and not rival_separated:
        verdict, reason = "inconclusive", "competitor_not_distinguished"
    else:
        reason = "preregistered_paired_interval"
    return CounterResult(
        cohort=cohort,
        manifest_ref=manifest,
        run_ref=run,
        observations=tuple(raw),
        planned_slots=len(rows) * len(ARMS),
        received_slots=len(raw),
        effective_units=receipt["output"]["included_units"],
        missing=tuple(missing),
        effect=report["effect"],
        interval=report["interval"],
        verdict=verdict if verdict in ("support", "challenge") else "inconclusive",
        reason=reason,
        evp_analysis_sha256=receipt["output"]["analysis_ref"],
    )
