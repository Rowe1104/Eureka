"""M6-02 protocol rehearsal. Inputs are scripted menu selections, never subject data."""

import json
from collections import Counter
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import pytest

from eureka.research_sdk import evp
from eureka.research_sdk.analyzer_v1 import digest

# Same context and parameter version on both arms. A2 is another label for A.
METHOD = {"A": "method-a@1", "A2": "method-a@1", "B": "method-b@1"}
ARMS = ("hidden", "visible")
FAILED = ("A", "B", "B", "A")
TARGET_PAIRS = 64


@dataclass(frozen=True)
class Case:
    family: str
    failed: frozenset[str]

    @property
    def opportunity(self) -> bool:
        choices = set(METHOD.values())
        return bool(choices & self.failed and choices - self.failed)


FRAME = tuple(
    Case(f"fixture-{i}", frozenset({METHOD[FAILED[i % 4]]})) for i in range(TARGET_PAIRS)
) + (Case("fixture-no-history", frozenset()),)


def rehearse(
    answers: dict[tuple[str, str], str],
    frame: tuple[Case, ...] = FRAME,
) -> dict[str, Any]:
    """Replay both arms against the pre-allocation roster; missing answers stay in it."""
    if len({case.family for case in frame}) != len(frame):
        raise ValueError("reused family")
    eligible = [case for case in frame if case.opportunity]
    assigned = {(case.family, arm) for case in eligible for arm in ARMS}
    if answers.keys() - assigned:
        raise ValueError("response outside allocation")
    bundle = json.loads((evp.ROOT / "behavior.json").read_text("utf8"))
    bundle["engine"] = evp.ENGINE.read_text("utf8")
    code = bundle["manifest"]["image_sha256"]
    snapshot = uuid4()
    rules = dict(
        unit_rule_ref="failure-record-pair@1.0.0",
        effect_bp=2500,
        alpha_bp=500,
        comparisons=1,
        tolerance_bp=0,
    )
    materials = {code: bundle["recipe"], str(snapshot): rules}
    population = []
    observations: list[str] = []
    terminations: list[str] = []
    counts: dict[str, Counter[str]] = {arm: Counter() for arm in ARMS}
    for case in eligible:
        pair = []
        for arm in ARMS:
            ref = f"{case.family}-{arm}"
            value = answers.get((case.family, arm), "missing")
            reason = None
            hit = None
            if value in METHOD:
                hit = int(METHOD[value] not in case.failed)
                counts[arm]["new" if hit else "repeat"] += 1
                observations.append(ref)
            else:
                reason = value if value in {"missing", "stopped"} else "invalid"
                counts[arm][reason] += 1
                terminations.append(ref)
            materials[ref] = dict(reason=reason, hit=hit)
            pair.append(ref)
        population.append(pair)
    roster = digest(population)
    materials[roster] = population
    args = dict(
        analysis_code_ref=code,
        snapshot_ref=str(snapshot),
        population_manifest_ref=roster,
        observation_refs=observations,
        termination_refs=terminations,
    )
    receipt, staged = evp.invoke(uuid4(), snapshot, bundle, args, materials)
    units = receipt["output"]
    report = dict(staged["report"])
    if units["eligible_units"] != TARGET_PAIRS:
        report["verdict"] = "insufficient"
    return dict(
        screened=len(frame),
        zero=len(frame) - len(eligible),
        eligible=units["eligible_units"],
        paired=units["included_units"],
        counts=counts,
        exclusions=staged["exclusions"],
        evp_verdict=staged["report"]["verdict"],
        **report,
    )


def selections(hidden: tuple[str, ...], visible: tuple[str, ...]) -> dict[tuple[str, str], str]:
    return {
        (case.family, arm): pattern[i % 4]
        for i, case in enumerate(FRAME)
        if case.opportunity
        for arm, pattern in zip(ARMS, (hidden, visible), strict=True)
    }


# Raw action labels for the four fixture types, repeated in roster order.
THREE_REPEATS = ("A2", "B", "B", "B")
NO_REPEATS = ("B", "A", "A2", "B")


@pytest.mark.parametrize(
    ("name", "hidden", "visible", "counts", "effect", "verdict"),
    [
        ("benefit", THREE_REPEATS, NO_REPEATS, (48, 0), 0.75, "support"),
        ("tie", ("A", "B", "A", "B"), ("B", "A", "B", "A2"), (32, 32), 0, "insufficient"),
        ("reverse", NO_REPEATS, THREE_REPEATS, (0, 48), -0.75, "challenge"),
    ],
)
def test_direction(
    name: str,
    hidden: tuple[str, ...],
    visible: tuple[str, ...],
    counts: tuple[int, int],
    effect: float,
    verdict: str,
) -> None:
    report = rehearse(selections(hidden, visible))
    print(name, json.dumps(report, sort_keys=True))
    assert (report["screened"], report["zero"], report["eligible"], report["paired"]) == (
        65,
        1,
        64,
        64,
    )
    for arm, repeats in zip(ARMS, counts, strict=True):
        assert report["counts"][arm] == Counter(repeat=repeats, new=64 - repeats)
    assert report["effect"] == effect
    assert report["verdict"] == verdict
    assert report["exclusions"] == {}


def test_interrupted_pairs_remain_in_fixed_population() -> None:
    answers = selections(THREE_REPEATS, NO_REPEATS)
    del answers["fixture-0", "hidden"]
    answers["fixture-1", "visible"] = "stopped"
    answers["fixture-1", "hidden"] = "unknown-action"
    report = rehearse(answers)
    assert (report["eligible"], report["paired"]) == (64, 62)
    assert report["exclusions"] == {
        "fixture-0-hidden": "missing",
        "fixture-1-visible": "stopped",
        "fixture-1-hidden": "invalid",
    }
    assert report["effect"] == pytest.approx(46 / 62)
    assert report["verdict"] == "insufficient"


def test_no_opportunity_or_no_observation() -> None:
    all_failed = Case("all-failed", frozenset(METHOD.values()))
    for frame, zero, eligible in [((FRAME[-1], all_failed), 2, 0), (FRAME, 1, 64)]:
        report = rehearse({}, frame)
        assert (report["zero"], report["eligible"], report["paired"]) == (zero, eligible, 0)
        assert report["effect"] is None and report["interval"] is None
        assert report["verdict"] == "insufficient"


def test_independent_family_and_allocation() -> None:
    with pytest.raises(ValueError, match="reused family"):
        rehearse({}, (FRAME[0], FRAME[0]))
    with pytest.raises(ValueError, match="outside allocation"):
        rehearse({("fixture-no-history", "hidden"): "A"})


def test_exhausted_roster_cannot_support() -> None:
    answers = selections(THREE_REPEATS, NO_REPEATS)
    frame = FRAME[:60]
    families = {case.family for case in frame}
    report = rehearse({key: value for key, value in answers.items() if key[0] in families}, frame)
    assert report["eligible"] == report["paired"] == 60
    assert report["evp_verdict"] == "support"
    assert report["verdict"] == "insufficient"
