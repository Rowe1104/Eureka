"""Recompute the WP-03 finite-cohort result from an authorized persistence export."""

import argparse
import json
import math
from pathlib import Path
from typing import Any

ARMS = ("intact", "removed", "sham", "restored", "competitor")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def check(export: dict[str, Any], command: dict[str, Any]) -> dict[str, Any]:
    require(
        all(export[key] == command[key] for key in ("project_id", "tested_candidate_sha")),
        "Export and command refer to different previews",
    )
    (goal,) = export["goals"]
    require(goal["item"]["goal_ref"] == command["goal_ref"], "Goal differs")
    records = {row["version_ref"]: row for row in goal["records"]}
    hypothesis = records[command["hypothesis_ref"]]
    context = records[command["context_ref"]]
    plan = records[command["plan_ref"]]
    manifest = records[command["manifest_ref"]]
    finding = records[command["finding_ref"]]
    panel = plan["payload"]["counter_panel"]
    review = records[panel["review_ref"]]
    require(
        hypothesis["kind"] == "mechanism_hypothesis"
        and {"role": "context_manifest", "version_ref": context["version_ref"]}
        in hypothesis["links"]
        and review["payload"]["disposition"] == "retain"
        and {"role": "mechanism_hypothesis", "version_ref": hypothesis["version_ref"]}
        in review["links"]
        and panel["hypothesis_ref"] == hypothesis["version_ref"]
        and plan["payload"]["mode"] == "exploratory"
        and {"role": "experiment_plan", "version_ref": plan["version_ref"]} in manifest["links"]
        and {"role": "research_manifest", "version_ref": manifest["version_ref"]}
        in finding["links"],
        "Frozen experiment is not bound to the retained WP-02 candidate and private finding",
    )
    require(
        (panel["minimum_effect_bp"], panel["alpha_bp"], panel["comparisons"]) == (5000, 500, 1)
        and tuple(arm["name"] for arm in plan["payload"]["arms"]) == ARMS,
        "Prespecified arms or decision parameters differ",
    )
    require(
        [row["length"] for row in panel["assignments"]] == list(range(3, 63)),
        "Frozen finite population differs",
    )
    for index, row in enumerate(panel["assignments"]):
        length = index + 3
        offset = index % len(ARMS)
        require(
            row["unit"] == f"n{length}"
            and row["cohort"] == ("primary" if length % 2 else "replication")
            and tuple(row["order"]) == ARMS[offset:] + ARMS[:offset]
            and row["primary_prediction"] == length * 2
            and set(row["competing_predictions"]) == {2, 4},
            f"Allocation or WP-02 forecast differs for length {length}",
        )
    receipts = [
        row for row in goal["receipts"] if row["manifest_version_ref"] == manifest["version_ref"]
    ]
    require(
        [row["payload"]["counter_result"]["cohort"] for row in receipts]
        == ["primary", "replication"],
        "Expected one sealed receipt per prespecified cohort",
    )
    cohorts = {}
    for receipt in receipts:
        execution = receipt["payload"]
        reported = execution["counter_result"]
        cohort = reported["cohort"]
        require(manifest["recorded_at"] < receipt["recorded_at"], "Receipt predates freeze")
        require(execution["cost_units"] == 0, "External execution cost must be zero")
        require(
            command["cohorts"][cohort]
            == {key: value for key, value in reported.items() if key != "observations"},
            f"Command and persisted {cohort} result differ",
        )
        assignments = [row for row in panel["assignments"] if row["cohort"] == cohort]
        cohorts[cohort] = recompute(assignments, reported)

    directions = {row["verdict"] for row in cohorts.values()}
    direction = next(iter(directions)) if len(directions) == 1 else "inconclusive"
    require(
        command["verdict"] == direction
        and finding["kind"] == "research_finding"
        and finding["payload"]["outcome"]
        == {"support": "positive", "challenge": "negative", "inconclusive": "undetermined"}[
            direction
        ]
        and finding["payload"]["publication_ref"] is None
        and finding["payload"]["knowledge_version_ref"] is None
        and finding["publication_state"] == "private"
        and "lengths 3 through 62" in finding["payload"]["summary"],
        "Finding differs from the two cohort judgments or exceeds the rehearsal scope",
    )
    return {"finding_ref": command["finding_ref"], "verdict": direction, "cohorts": cohorts}


def recompute(assignments: list[dict[str, Any]], result: dict[str, Any]) -> dict[str, Any]:
    planned = {(row["unit"], arm) for row in assignments for arm in ARMS}
    observed = {(row["unit"], row["arm"]): row for row in result["observations"]}
    require(
        len(observed) == len(result["observations"]) and observed.keys() <= planned,
        "Duplicate or unallocated observation",
    )
    missing = sorted(f"{unit}_{arm}" for unit, arm in planned - observed.keys())
    paired = []
    mismatch = False
    restored = True
    distinguished = True
    primary_hits = dict.fromkeys(ARMS, 0)
    for row in assignments:
        if any((row["unit"], arm) not in observed for arm in ARMS):
            continue
        outcomes = {arm: observed[row["unit"], arm] for arm in ARMS}
        if any(observation["ticks"] != row["length"] for observation in outcomes.values()):
            mismatch = True
            continue
        values = {arm: observation["value"] for arm, observation in outcomes.items()}
        hits = {arm: value == row["primary_prediction"] for arm, value in values.items()}
        for arm, hit in hits.items():
            primary_hits[arm] += int(hit)
        paired.append(int(hits["intact"]) - int(hits["removed"]))
        mismatch |= values["sham"] != values["intact"]
        restored &= values["restored"] == values["intact"]
        distinguished &= (
            values["competitor"] in row["competing_predictions"] and not hits["competitor"]
        )

    effect = sum(paired) / len(paired) if paired else None
    interval = None
    direction = "inconclusive"
    if effect is not None:
        radius = math.sqrt(2 * math.log(40) / len(paired))
        interval = [max(-1.0, effect - radius), min(1.0, effect + radius)]
        if not missing and not mismatch:
            if not restored or interval[1] < 0.5:
                direction = "challenge"
            elif interval[0] >= 0.5 and distinguished:
                direction = "support"

    expected = {
        "planned_slots": len(planned),
        "received_slots": len(observed),
        "effective_units": len(paired),
        "missing": missing,
        "effect": effect,
        "interval": interval,
        "verdict": direction,
    }
    for key, value in expected.items():
        actual = sorted(result[key]) if key == "missing" else result[key]
        require(value == actual, f"{result['cohort']} {key}: independent={value}, stored={actual}")
    return {**expected, "primary_prediction_hits_by_arm": primary_hits}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path)
    parser.add_argument("receipt", type=Path)
    args = parser.parse_args()
    export = json.loads(args.export.read_bytes())
    receipt = json.loads(args.receipt.read_bytes())
    print(json.dumps(check(export, receipt), indent=2))


if __name__ == "__main__":
    main()
