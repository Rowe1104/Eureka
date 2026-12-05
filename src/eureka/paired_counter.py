"""Offline fixed-sample protocol for paired binary predictions from controlled counter sessions."""

import hashlib
import hmac
import math
import platform
from pathlib import Path
from typing import Any
from uuid import UUID

from eureka.dare.domain.authority import Rejected

PROFILE_REFS = {
    "family_ref",
    "claim_ref",
    "exploration_ledger_ref",
    "exposure_ledger_ref",
    "comparator_ref",
    "effect_rule_ref",
    "unit_rule_ref",
    "sampling_plan_ref",
    "comparison_family_ref",
    "error_control_ref",
    "stopping_rule_ref",
    "analysis_code_ref",
    "holdout_allocation_rule_ref",
}
EXTRA_REFS = {"subject", "conditions", "generator", "scorer", "environment", "plugin"}
IMPLEMENTATION = Path(__file__).read_text(encoding="utf-8")
IMPLEMENTATION_SHA256 = hashlib.sha256(IMPLEMENTATION.encode()).hexdigest()
ANALYSIS_ENVIRONMENT = f"{platform.python_implementation()}@{platform.python_version()}/{platform.system()}/{platform.machine()}"


def validate(archive: dict[str, Any], package: dict[str, Any]) -> None:
    """Resolve every reference against the approved, content-addressed archive."""
    try:
        plan, extra, objects = (archive[k] for k in ("plan", "bindings", "objects"))
        refs = [*(plan[k] for k in PROFILE_REFS), *extra.values()]
        ok = (
            set(plan) == PROFILE_REFS | {"analysis_mode", "kind"}
            and plan["kind"] == "confirmation_plan"
            and plan["analysis_mode"] == "fixed_sample"
            and set(extra) == EXTRA_REFS
            and all(isinstance(r, str) and 0 < len(r) <= 128 and objects[r] for r in refs)
            and archive["protocol"] == package["protocol"]
            and objects[plan["analysis_code_ref"]] == "paired-counter-difference@1"
            and objects[plan["unit_rule_ref"]] == "paired-world@1"
            and objects[plan["holdout_allocation_rule_ref"]] == "roster-order-control-first@1"
            and objects[plan["comparator_ref"]] == ["control", "candidate"]
            and objects[extra["generator"]] == "keyed-world-bit@1"
            and objects[extra["scorer"]] == "first-counter-action-hit@1"
            and type(archive["miss_credit_bp"]) is int
            and 0 <= archive["miss_credit_bp"] < 10000
            and objects[extra["plugin"]] == "paired-counter@1"
            and archive["implementation_sha256"] == IMPLEMENTATION_SHA256
            and archive["implementation"] == IMPLEMENTATION
            and objects[extra["environment"]] == ANALYSIS_ENVIRONMENT
        )
        rule = objects[plan["effect_rule_ref"]]
        error = objects[plan["error_control_ref"]]
        stop = objects[plan["stopping_rule_ref"]]
        roster = objects[plan["sampling_plan_ref"]]
        conditions = objects[extra["conditions"]]
        exposure = objects[plan["exposure_ledger_ref"]]
        exploration = objects[plan["exploration_ledger_ref"]]
        ok &= (
            isinstance(roster, list)
            and 0 < len(roster) <= 512
            and len({str(UUID(r["source"])) for r in roster}) == len(roster)
            and all(
                (r["unit"] is None or str(UUID(r["unit"])) == r["unit"])
                and r["history"] in ("sealed", "unknown", "exposed")
                and isinstance(r["factors"], dict)
                for r in roster
            )
            and type(rule["effect_bp"]) is int
            and 0 < rule["effect_bp"] <= 10000
            and type(rule["tolerance_bp"]) is int
            and 0 <= rule["tolerance_bp"] <= 10000
            and type(error["alpha_bp"]) is int
            and 0 < error["alpha_bp"] < 10000
            and type(error["comparisons"]) is int
            and 1 <= error["comparisons"] <= 1024
            and isinstance(objects[plan["comparison_family_ref"]], list)
            and len(set(objects[plan["comparison_family_ref"]])) == error["comparisons"]
            and isinstance(exploration, dict)
            and isinstance(exploration["branches"], list)
            and all(
                b["state"] in ("selected", "aborted", "screened") and b["direction"] and b["reason"]
                for b in exploration["branches"]
            )
            and isinstance(exposure, dict)
            and all(
                isinstance(exposure[k], list) and all(str(UUID(v)) == v for v in exposure[k])
                for k in ("sources", "units")
            )
            and stop == "all-slots-or-terminal-task@1"
            and set(conditions)
            >= {
                "team",
                "grader",
                "environment",
                "model",
                "tools",
                "prompt",
                "memory",
                "network",
                "human_assistance",
                "independent",
            }
            and isinstance(conditions["independent"], list)
            and 0 < len(conditions["independent"]) <= len(conditions)
            and all(
                isinstance(v, str) and v.strip() and v.casefold() != "unknown"
                for k, v in conditions.items()
                if k != "independent"
            )
            and set(conditions["independent"]) <= conditions.keys() - {"independent"}
            and isinstance(archive["key_sha256"], str)
            and len(bytes.fromhex(archive["key_sha256"])) == 32
        )
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise Rejected("invalid_confirmation_plan") from exc
    if not ok:
        raise Rejected("invalid_confirmation_plan")


def truth(key: bytes, project: UUID, source: UUID) -> int:
    return 1 if hmac.digest(key, project.bytes + source.bytes, hashlib.sha256)[0] & 1 else -1


def analyze(inputs: list[dict[str, Any]], archive: dict[str, Any]) -> dict[str, Any]:
    plan, objects = archive["plan"], archive["objects"]
    pairs: dict[str, dict[str, float]] = {}
    for row in inputs:
        if row["reason"] is None:
            points = 1.0 if row["hit"] else archive["miss_credit_bp"] / 10000
            pairs.setdefault(row["unit"], {})[row["arm"]] = points
    effects = [p["candidate"] - p["control"] for p in pairs.values() if len(p) == 2]
    n = len(effects)
    effect = sum(effects) / n if n else None
    error = objects[plan["error_control_ref"]]
    # Paired differences lie in [-1,1]. Bonferroni-adjusted two-sided Hoeffding interval.
    radius = (
        math.sqrt(2 * math.log(2 * error["comparisons"] * 10000 / error["alpha_bp"]) / n)
        if n
        else 0
    )
    interval = [max(-1, effect - radius), min(1, effect + radius)] if effect is not None else None
    threshold = objects[plan["effect_rule_ref"]]["effect_bp"] / 10000
    verdict = "insufficient"
    if interval and n * 2 == len(inputs):
        if interval[0] >= threshold:
            verdict = "support"
        elif interval[1] < threshold:
            verdict = "challenge"
    return dict(
        planned=len(inputs),
        received=sum(r["action"] is not None for r in inputs),
        excluded=sum(r["reason"] is not None for r in inputs),
        effective_units=n,
        effect=effect,
        interval=interval,
        verdict=verdict,
        environment=ANALYSIS_ENVIRONMENT,
        execution_environments=sorted(
            {v for r in inputs if isinstance(v := r.get("factors", {}).get("environment"), str)}
        ),
    )
