"""Deterministic development comparison using only the same public input as AgendaHost."""

from eureka.agenda import AgendaInput, Replay
from eureka.agenda_counter import CONSTANT, DISCRIMINATOR, PROPORTIONAL, TOTAL_RESOURCES
from eureka.dare.agenda_contracts import AgendaAnswer, Direction, Explanation


def public_counter_replay(visible: AgendaInput, *, test_plateau: bool = False) -> Replay | None:
    """Two testable extrapolations of a visible integer rate; never consume private outcomes."""
    method = next(
        (m for m, name in visible.approved_methods.items() if name == "counter_panel"), None
    )
    if method is None or len(visible.sources) != 1:
        return None
    material = visible.sources[0]
    rows = material.observations.rows
    if len(rows) < 2 or any(set(r.features) != {"input"} or r.features["input"] <= 0 for r in rows):
        return None
    if len({r.features["input"] for r in rows}) < 2:
        return None
    gain, remainder = divmod(rows[0].value, rows[0].features["input"])
    if remainder or any(r.value != gain * r.features["input"] for r in rows):
        return None
    anchor = 3 * gain
    if abs(anchor) > 999_996:
        return None
    candidates = []
    for adjustment, scope, question in (
        (3, PROPORTIONAL, "Does the observed per-item rate persist or increase by one per item?"),
        (
            1,
            CONSTANT,
            "Does the counter level off one unit above its extrapolated length-three total?",
        ),
    ):
        rival = anchor + adjustment
        observed = max(rows, key=lambda r: r.features["input"]).value
        if test_plateau and observed == rival:
            return None
        candidates.append(
            Direction(
                question=(
                    f"Does a plateau at the last public total ({observed}) explain the panel better than a {scope.lower()} anchored at {rival}?"
                    if test_plateau
                    else question
                ),
                why_now="A common integer rate fits the public lengths.",
                novelty_or_gap="The public lengths do not distinguish extrapolation from a change in rate.",
                source_refs=(material.source.id,),
                required_method=method,
                resource_estimate=TOTAL_RESOURCES,
                hypotheses=(
                    Explanation(
                        mechanism=(
                            f"Plateau at observed total {observed}"
                            if test_plateau
                            else f"Retain the observed rate of {gain} per item"
                        ),
                        prediction=observed if test_plateau else anchor,
                        scope=CONSTANT if test_plateau else PROPORTIONAL,
                        falsifier="A different intact total at length three",
                        uncertainty="Public lengths only",
                    ),
                    Explanation(
                        mechanism=f"Changed response with anchor {rival}",
                        prediction=rival,
                        scope=scope,
                        falsifier="An intact total inconsistent with this extrapolation",
                        uncertainty="Unobserved extrapolation",
                    ),
                ),
                experiment=DISCRIMINATOR,
                next_action="Independently test the complete assigned panel.",
            )
        )
    answer = AgendaAnswer(
        request_ref=visible.request_ref, context_sha256=visible.digest, candidates=tuple(candidates)
    )
    return Replay(format="synthetic_json", content=answer.model_dump_json())
