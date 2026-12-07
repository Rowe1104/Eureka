"""Independent deterministic challenger. Receives only public observations and candidate rules."""

from eureka.dare.research_foundation import DiscoveryBarrier
from eureka.hypothesis_engine import Candidate, DiscoveryInput, Rule, barrier


def challenge(
    ctx: DiscoveryInput, rule: Rule, candidate: Candidate, fitted: list[Rule]
) -> DiscoveryBarrier | None:
    for i, row in enumerate(ctx.observations.rows):
        if rule.predict(row.features) != row.value:
            return barrier(
                "theoretical_conflict",
                f"Visible row {i + 1} contradicts the proposed function",
                "Revise the function or collect an independent repeat",
            )
    alternatives = [r for r in fitted if r != rule and len(r.terms) <= len(rule.terms)]
    if alternatives:
        return barrier(
            "unidentifiable",
            "Multiple equally simple functions fit the visible observations",
            "Vary one correlated input independently",
        )
    if ctx.conditions and not candidate.falsifiers:
        return barrier(
            "unidentifiable",
            "No supplied query separates the primary and competing predictions",
            "Supply a condition with distinguishable observable predictions",
        )
    return None
