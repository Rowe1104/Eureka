"""Independent deterministic challenger. Receives only public observations and candidate rules."""

from itertools import combinations

from eureka.dare.research_foundation import DiscoveryBarrier
from eureka.hypothesis_engine import Candidate, DiscoveryInput, Rule, barrier


def _confounded(ctx: DiscoveryInput, rule: Rule) -> bool:
    """Search independently for equal-complexity rival axes using exact centered moments."""
    rows = ctx.observations.rows
    names = sorted(rows[0].features)
    axes: list[tuple[tuple[str, int], ...]] = [((name, 1),) for name in names] if rule.terms else []
    if len(rule.terms) > 1:
        axes.extend(((a, 1), (b, sign)) for a, b in combinations(names, 2) for sign in (1, -1))
    y = [r.value for r in rows]
    n = len(rows)
    yy = n * sum(v * v for v in y) - sum(y) ** 2
    for axis in axes:
        if axis == rule.terms:
            continue
        x = [sum(row.features[k] * s for k, s in axis) for row in rows]
        xx = n * sum(v * v for v in x) - sum(x) ** 2
        xy = n * sum(a * b for a, b in zip(x, y, strict=True)) - sum(x) * sum(y)
        if xx and yy and xy * xy == xx * yy:
            return True
    return False


def challenge(ctx: DiscoveryInput, rule: Rule, candidate: Candidate) -> DiscoveryBarrier | None:
    for i, row in enumerate(ctx.observations.rows):
        coordinate = sum(row.features[k] * s for k, s in rule.terms)
        if row.value - rule.intercept != coordinate * rule.scale:
            return barrier(
                "theoretical_conflict",
                f"Visible row {i + 1} contradicts the proposed function",
                "Revise the function or collect an independent repeat",
            )
    if _confounded(ctx, rule):
        return barrier(
            "unidentifiable",
            "Multiple equally simple functions fit the visible observations",
            "Vary one correlated input independently",
        )
    for index, alternative in enumerate(candidate.alternative_predictions):
        if not ctx.conditions or any(
            key in alternative and value != alternative[key]
            for key, value in candidate.predictions.items()
        ):
            continue
        return barrier(
            "unidentifiable",
            f"No supplied query distinguishes competing explanation {index + 1}",
            "Supply an observable condition that distinguishes each competing explanation",
        )
    return None
