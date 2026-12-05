"""Paired, bounded E-SIM scheduler trials. Oracle labels never reach the ranker."""

from copy import deepcopy
from random import Random
from secrets import randbits
from typing import Any
from uuid import UUID

from eureka.dare.domain.authority import Rejected
from eureka.dare.domain.decision import Candidate, Snapshot, choose
from eureka.research_sdk import ResearchProtocol
from eureka.research_sdk.analyzer_v1 import digest

METRICS = ("cost", "false_upgrades", "misses", "discovery_delay", "starvation")
PROTOCOL = "esim-behavior@1.0.0"


def freeze_plan(
    baseline: str, candidate: str, rotation: list[str], low: int, middle: int
) -> dict[str, Any]:
    if candidate not in {"cost-aware@1", "fifo@1"} or candidate == baseline:
        raise Rejected("unsupported_strategy")
    # Use the installed signed DEV-018 behavior protocol's bounded observation step.
    probe = ResearchProtocol("behavior").proposal("prepare", UUID(int=1)).requested_tasks[0]
    probe_cost = probe.resource_caps["action"]
    cases = []
    for split, seed in (("pilot", 7241), ("holdout", randbits(63))):
        for offset, scenario in enumerate(("blank", "real_change", "scoring_bias")):
            rng = Random(seed + offset)
            order = list(range(6))
            rng.shuffle(order)
            entries = []
            outcomes = {}
            for i, entered in enumerate(order):
                target = i == 1 and scenario == "real_change"
                bias = i == 0 and scenario == "scoring_bias"
                intent = str(i)
                entries.append(
                    Candidate(
                        intent=intent,
                        entered=str(entered),
                        lane=rotation[i % len(rotation)],
                        actions=["confirm", "defer"] if target or bias else ["defer"],
                        gap="coverage" if target else "unknown",
                        urgency="confirmation" if bias else "unknown",
                        cost=probe_cost * (3 if bias else 1),
                        blocked=None,
                        facts={},
                    )
                )
                outcomes[intent] = {"signal": target or bias, "truth": target}
            cases.append(
                dict(
                    split=split,
                    seed=seed + offset,
                    scenario=scenario,
                    entries=entries,
                    outcomes=outcomes,
                )
            )
    return dict(
        protocol=PROTOCOL,
        probe=probe.task_type,
        baseline=baseline,
        candidate=candidate,
        rotation=rotation,
        low=low,
        middle=middle,
        budget=4 * probe_cost,
        cases=cases,
        max_extra=dict(cost=1, false_upgrades=0, misses=0, discovery_delay=1, starvation=1),
        limitations="Synthetic paired screening decisions, six intents per case; no scientific judgments.",
    )


def _run(plan: dict[str, Any], case: dict[str, Any], ranker: str) -> dict[str, Any]:
    remaining: list[Candidate] = deepcopy(case["entries"])
    budget = int(plan["budget"])
    snapshot = Snapshot(
        policy="trial",
        global_generation=0,
        project_generation=0,
        strategy=ranker,
        ranker=ranker,
        primary_unit="action",
        ttl_seconds=1,
        cooldown_seconds=1,
        rotation=plan["rotation"],
        low_max=plan["low"],
        middle_max=plan["middle"],
        cursor=0,
        watermarks=[],
        candidates=remaining,
    )
    spent = false = hits = 0
    selected: list[str] = []
    discovery = None
    waits = dict.fromkeys(plan["rotation"], 0)
    starvation = 0
    while remaining:
        for entry in remaining:
            cost = entry["cost"]
            if cost is None or cost > budget - spent:
                entry["blocked"] = "budget"
        eligible_lanes = {entry["lane"] for entry in remaining if entry["blocked"] is None}
        choice = choose(snapshot)
        if choice["winner"] is None:
            break
        picked = next(entry for entry in remaining if entry["intent"] == choice["winner"])
        assert choice["position"] is not None and picked["cost"] is not None
        remaining.remove(picked)
        selected.append(picked["intent"])
        spent += picked["cost"]
        outcome = case["outcomes"][picked["intent"]]
        if outcome["signal"]:
            if outcome["truth"]:
                hits += 1
                if discovery is None:
                    discovery = len(selected)
            else:
                false += 1
        for lane in waits:
            waits[lane] = (
                waits[lane] + 1 if lane in eligible_lanes and lane != picked["lane"] else 0
            )
        starvation = max(starvation, *waits.values())
        snapshot["cursor"] = (choice["position"] + 1) % len(plan["rotation"])
    positives = sum(item["truth"] for item in case["outcomes"].values())
    return dict(
        selected=selected,
        cost=spent,
        false_upgrades=false,
        misses=positives - hits,
        discovery_delay=discovery
        if discovery is not None
        else (len(case["entries"]) + 1 if positives else 0),
        starvation=starvation,
    )


def compare(plan: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    runs = []
    passed = True
    for case in plan["cases"]:
        arms = {
            arm: _run(plan, case, ranker)
            for arm, ranker in (
                ("baseline", plan["baseline"]),
                ("candidate", plan["candidate"]),
                ("fifo", "fifo@1"),
            )
        }
        delta = {metric: arms["candidate"][metric] - arms["baseline"][metric] for metric in METRICS}
        if case["split"] == "holdout" and any(
            delta[k] > limit for k, limit in plan["max_extra"].items()
        ):
            passed = False
        runs.append(
            dict(
                split=case["split"],
                scenario=case["scenario"],
                frozen_case=digest(case),
                arms=arms,
                delta=delta,
            )
        )
    return runs, passed
