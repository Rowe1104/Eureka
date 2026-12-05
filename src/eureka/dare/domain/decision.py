"""Version 1 decision policy. All inputs, including the clock-dependent guards, are frozen."""

from typing import Any, NotRequired, TypedDict

from eureka.dare.domain.authority import Rejected


class Candidate(TypedDict):
    intent: str
    entered: str
    lane: str
    actions: list[str]
    gap: str
    urgency: str
    cost: int | None
    blocked: str | None
    facts: dict[str, Any]


class Snapshot(TypedDict):
    ranker: NotRequired[str]
    policy: str
    global_generation: int
    project_generation: int
    strategy: str
    primary_unit: str
    ttl_seconds: int
    cooldown_seconds: int
    rotation: list[str]
    low_max: int
    middle_max: int
    cursor: int
    watermarks: list[list[str | int]]
    candidates: list[Candidate]


class Choice(TypedDict):
    winner: str | None
    position: int | None
    intents: dict[str, dict[str, Any]]


def choose(snapshot: Snapshot) -> Choice:
    ranker = snapshot.get("ranker", "score@1")
    if ranker not in {"score@1", "cost-aware@1", "fifo@1"}:
        raise Rejected("unknown_decision_ranker")
    rotation = snapshot["rotation"]
    by_lane: dict[str, list[tuple[int, str, str]]] = {}
    results: dict[str, dict[str, Any]] = {}
    for candidate in snapshot["candidates"]:
        intent = candidate["intent"]
        cost = candidate["cost"]
        parts = score = None
        if cost is not None:
            d = min(len(set(candidate["actions"])), 2)
            g = {"control": 1, "coverage": 2, "independent": 2}.get(candidate["gap"], 0)
            u = {"conflict": 1, "confirmation": 2}.get(candidate["urgency"], 0)
            c = int(cost > snapshot["low_max"]) + int(cost > snapshot["middle_max"])
            parts = {"D": d, "G": g, "U": u, "C": c}
            score = 4 * d + 2 * g + u - c
            if ranker == "cost-aware@1":
                score -= 2 * c
            elif ranker == "fifo@1":
                score = 0
        reason = candidate["blocked"]
        if cost is None and reason is None:
            reason = "budget"
        if reason is None and score is not None:
            by_lane.setdefault(candidate["lane"], []).append((-score, candidate["entered"], intent))
        results[intent] = {
            "score_parts": parts,
            "score": score,
            "reason_code": reason or "other_lane",
            "outcome": "ineligible" if reason else "deferred",
        }
    for offset in range(len(rotation)):
        position = (snapshot["cursor"] + offset) % len(rotation)
        ranked = sorted(by_lane.get(rotation[position], ()))
        if ranked:
            for _, _, intent in ranked:
                results[intent]["reason_code"] = "lower_rank"
            winner = ranked[0][2]
            results[winner].update(outcome="selected", reason_code="selected_by_policy")
            return {"winner": winner, "position": position, "intents": results}
    return {"winner": None, "position": None, "intents": results}
