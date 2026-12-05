"""EVP 1.0 fixed-sample analyzer for signed, declarative binary-pair score tables."""

import hashlib
import json
import math
import sys
from typing import Any


def digest(value: object) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def execute(call: dict[str, Any], materials: dict[str, Any]) -> dict[str, Any]:
    args = call["input"]
    population = materials[args["population_manifest_ref"]]
    method = materials[args["analysis_code_ref"]]
    rules = materials[args["snapshot_ref"]]
    rows = {r: materials[r] for r in args["observation_refs"] + args["termination_refs"]}
    effects: list[int] = []
    excluded = {}
    for left, right in population:
        control, candidate = rows[left], rows[right]
        for ref, row in ((left, control), (right, candidate)):
            if row["reason"] is not None:
                excluded[ref] = row["reason"]
        if left not in excluded and right not in excluded:
            effects.append(method["points"][2 * control["hit"] + candidate["hit"]])
    n = len(effects)
    effect = sum(effects) / n if n else None
    interval = None
    verdict = "insufficient"
    if effect is not None:
        radius = math.sqrt(2 * math.log(2 * rules["comparisons"] * 10000 / rules["alpha_bp"]) / n)
        interval = [max(-1, effect - radius), min(1, effect + radius)]
        if n == len(population):
            if interval[0] >= rules["effect_bp"] / 10000:
                verdict = "support"
            elif interval[1] < rules["effect_bp"] / 10000:
                verdict = "challenge"
    report = dict(effect=effect, interval=interval, verdict=verdict)
    output = dict(
        analysis_ref=digest(report),
        unit_definition_ref=rules["unit_rule_ref"],
        exclusion_manifest_ref=digest(excluded),
        eligible_units=len(population),
        included_units=n,
    )
    receipt = {
        k: call[k]
        for k in (
            "schema_version",
            "request_id",
            "project_ref",
            "plugin_id",
            "plugin_version",
            "method",
        )
    }
    return dict(
        receipt=dict(**receipt, kind="success", output=output), report=report, exclusions=excluded
    )


if __name__ == "__main__":
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (64 << 20, 64 << 20))
    request = json.load(sys.stdin)
    print(json.dumps(execute(request["call"], request["materials"]), allow_nan=False))
