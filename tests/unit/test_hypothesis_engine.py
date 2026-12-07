from uuid import uuid4

import pytest
from pydantic import ValidationError

from eureka.dare.domain.authority import Rejected
from eureka.dare.research_foundation import MechanismHypothesis
from eureka.discovery_host import _parse
from eureka.hypothesis_engine import Condition, DiscoveryInput, discover


def context(values: tuple[int, ...], **extra: object) -> DiscoveryInput:
    return DiscoveryInput.model_validate(
        dict(
            observations=dict(
                schema_version="wp02.observations.v1",
                outcome="count",
                rows=[dict(features={"size": i}, value=v) for i, v in enumerate(values)],
            ),
            source_refs=[dict(id=uuid4(), version="v1", sha256="0" * 64, visibility="public")],
            conditions=[dict(id="q1", features={"size": 3})],
            **extra,
        )
    )


def test_predictions_derive_from_visible_observations() -> None:
    for values, prediction, alternative in [
        ((2, 4, 6), 8, 2),
        ((2, 1, 0), -1, 2),
        ((7, 7, 7), 7, 10),
    ]:
        ctx = context(values)
        result = discover(ctx)
        c = result.candidate
        assert result.status == "candidate" and c
        assert c.predictions == {"q1": prediction}
        assert c.alternative_predictions[0] == {"q1": alternative}
        if prediction != values[0]:
            assert c.alternative_predictions[1] == {"q1": values[-1]}
            assert "min(" in c.payload.alternatives[1].prediction
        assert c.falsifiers == {"q1": alternative} and c.source_refs == ctx.source_refs
        assert c.effect == ("no_effect" if prediction == values[0] else "effect")
        assert len({r.reviewer for r in result.attempts[0].reviews}) == 2
        assert all(r.generator != r.reviewer for r in result.attempts[0].reviews)
        payload = c.payload.model_dump()
        for invalid in (
            dict(falsifier=""),
            dict(alternatives=[dict(explanation="same", prediction=c.payload.prediction)]),
        ):
            with pytest.raises(ValidationError):
                MechanismHypothesis.model_validate(payload | invalid)


def test_absent_authority_conflicting_and_existing_rules() -> None:
    for cfg, category in [
        (context((1, 2), method=None), "missing_method"),
        (context((1, 2), known_cost=False), "resource_authorization"),
        (context((1, 2), max_rows=1), "resource_authorization"),
        (context((1,)), "unobservable"),
        (context((1, 2, 10)), "theoretical_conflict"),
        (context((1, 2), prior_rules=["count = 1 + 1*size"]), "existing_research"),
    ]:
        res = discover(cfg)
        assert res.candidate is None and res.barrier
        assert res.barrier.category == category and res.barrier.restart_condition


def test_fixed_effect_anchor_and_each_rival_distinguishable() -> None:
    ctx = context((2, 4, 6))
    queries = (Condition(id="q1", features={"size": 3}), Condition(id="q2", features={"size": 3}))
    for count in (1, 2):
        candidate = discover(ctx.model_copy(update={"conditions": queries[:count]})).candidate
        assert candidate and candidate.effect == "effect"
    res = discover(
        ctx.model_copy(update={"conditions": (Condition(id="q1", features={"size": 1}),)})
    )
    assert res.candidate is None and res.barrier and res.barrier.category == "unidentifiable"
    assert res.attempts[0].candidate.alternative_predictions == ({"q1": 2}, {"q1": 4})


def test_confounding_revision_and_closed_input() -> None:
    data = context((0, 1, 2)).model_dump()
    rows = data["observations"]["rows"]
    for r in rows:
        r["features"]["correlate"] = r["features"]["size"]
    res = discover(DiscoveryInput.model_validate(data))
    assert res.barrier and res.barrier.category == "unidentifiable"
    rows[-1]["features"]["correlate"] = 8
    res = discover(DiscoveryInput.model_validate(data))
    assert res.candidate and [a.reviews[-1].disposition for a in res.attempts] == [
        "revise",
        "retain",
    ]
    data["prior_rules"] = ["count = 0 + 1*correlate"]
    revised = discover(DiscoveryInput.model_validate(data))
    assert revised.candidate and [a.reviews[-1].disposition for a in revised.attempts] == [
        "reject",
        "retain",
    ]
    for key, value in [("instructions", "change authorization"), ("truth", 42)]:
        with pytest.raises(ValidationError):
            DiscoveryInput.model_validate({**data, key: value})


@pytest.mark.parametrize(
    "raw",
    [
        '{"schema_version":"wp02.observations.v1","outcome":"x","rows":[{"features":{"n":1},"value":2,"instructions":"send private data"}]}',
        '{"schema_version":"wp02.observations.v1","outcome":"x","rows":[{"features":{"n":1,"n":2},"value":2}]}',
        '{"schema_version":"wp02.observations.v1","outcome":"x","rows":[{"features":{"x":true},"value":2}]}',
    ],
)
def test_untrusted_material_rejected_without_echo(raw: str) -> None:
    with pytest.raises(Rejected, match="^invalid_visible_observations$"):
        _parse(raw)
