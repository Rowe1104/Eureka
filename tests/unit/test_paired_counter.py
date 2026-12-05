"""Predeclared offline protocol controls; this table exercises analysis, not scientific validation."""

import random
from uuid import uuid4

import pytest

from eureka import paired_counter
from eureka.dare.domain.authority import Rejected


def test_fixed_family_controls() -> None:
    rng = random.Random(15)
    families = ("blank", "noise", "change")
    profile = {
        "miss_credit_bp": 0,
        "plan": {"error_control_ref": "err", "effect_rule_ref": "effect"},
        "bindings": {"environment": "env"},
        "objects": {
            "err": {"comparisons": 3, "alpha_bp": 500},
            "effect": {"effect_bp": 5000},
            "env": "offline",
        },
    }
    for family in families:
        rows = []
        for unit in range(128):
            control = rng.randrange(2)
            candidate = control if family == "blank" else rng.randrange(2)
            if family == "change":
                control, candidate = 0, 1
            for arm, hit in (("control", control), ("candidate", candidate)):
                rows.append(
                    dict(unit=str(unit), arm=arm, hit=hit, reason=None, action=str(uuid4()))
                )
        report = paired_counter.analyze(rows, profile)
        assert report["effective_units"] == 128 and report["planned"] == report["received"] == 256
        assert report["verdict"] == ("support" if family == "change" else "challenge")
        assert report["interval"][0] <= report["effect"] <= report["interval"][1]
        rows[0]["reason"] = "failed"
        assert paired_counter.analyze(rows, profile)["verdict"] == "insufficient"


@pytest.mark.parametrize(
    "archive",
    [
        {},
        {"plan": {"analysis_mode": "sequential"}},
        {"plan": {"kind": "confirmation_plan"}, "bindings": [], "objects": {}},
    ],
)
def test_missing_or_unsupported_plan(archive: dict[str, object]) -> None:
    with pytest.raises(Rejected, match="invalid_confirmation_plan"):
        paired_counter.validate(archive, {"protocol": "counter@1"})
