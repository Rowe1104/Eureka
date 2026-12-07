import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from eureka.dare.domain.research import Proposal
from eureka.proposal_quality import DEVELOPMENT, HOLDOUT, attempt, compare, scenario
from eureka.rescore_margin_proposer import RescoreMarginProposer
from eureka.synthetic_proposer import ResearchContext, SyntheticProposer


def test_candidate_only_changes_borderline_formal_request() -> None:
    context = scenario("exact", 1).context
    for value in (-3, -2, -1, 0, 1, 2, 3):
        for operation in ("observe", "rescore"):
            for comparable in (True, False):
                given = replace(
                    context, observation=value, operation=operation, comparable=comparable
                )
                baseline = attempt(SyntheticProposer(), given)
                candidate = attempt(RescoreMarginProposer(), given)
                if comparable and operation == "rescore" and abs(value) == 2:
                    assert baseline.action == "confirm" and candidate.action == "wait"
                else:
                    assert baseline == candidate
                assert not candidate.failure


def test_split_and_matched_outcomes() -> None:
    assert set(DEVELOPMENT).isdisjoint(HOLDOUT)
    baseline = SyntheticProposer()
    candidate = RescoreMarginProposer()
    result = compare("development", baseline, candidate)
    reverse = compare("development", candidate, baseline)
    assert result == compare("development", baseline, candidate)
    assert result["difference"] < 0  # Exact meters expose missed real changes.
    assert result["paired"]["loss"] == reverse["paired"]["win"]
    assert reverse["difference"] == -result["difference"]
    assert compare("development", baseline, baseline)["paired"] == {"win": 0, "loss": 0, "tie": 64}
    assert (
        len({row["context"]["source"] for row in result["rows"]}) == result["assigned_pairs"] == 64
    )
    assert all(c["valid"] == c["calls"] == 64 for c in result["counts"].values())


class BrokenProposer(SyntheticProposer):
    def propose(self, context: ResearchContext) -> Proposal:
        if context.operation == "observe":
            raise RuntimeError("offline fixture")
        return replace(super().propose(context), sources=(context.artifact,))


def test_frozen_holdout_replays_every_pair() -> None:
    protocol = (
        Path("docs/research-protocols/合成提案质量-1.0.0.md.frozen").read_text("utf8").encode()
    )
    assert (
        hashlib.sha256(protocol).hexdigest()
        == "6fb092fca2cda86f0efa7562ccf89371449bb20c39970a2706f7b0e0e0cce129"
    )
    report = compare("holdout", SyntheticProposer(), RescoreMarginProposer())
    assert (
        report["roster_sha256"]
        == "b279747dbf65e3f82529fc93e0e63ea4e3b0159d534ad45f4856f1af3f875763"
    )
    assert report["assigned_pairs"] == sum(report["paired"].values()) == 128
    assert report["paired"] == {"win": 1, "loss": 7, "tie": 120}
    for arm, expected in (("baseline", 106), ("candidate", 100)):
        tally = report["counts"][arm]
        assert tally["valid"] == tally["calls"] == 128
        assert tally["correct"] == expected
        assert tally["wrong_action"] == 128 - expected


def test_failed_calls_remain_in_denominator() -> None:
    report = compare("development", SyntheticProposer(), BrokenProposer())
    counts = report["counts"]["candidate"]
    assert counts["calls"] == report["assigned_pairs"] == 64
    assert counts["invalid"] == counts["errors"] == 32
    assert counts["correct"] == counts["valid"] == 0
    assert all(row["answers"]["candidate"]["failure"] for row in report["rows"])


@pytest.mark.parametrize("violation", ["snapshot", "budget", "phase", "steps"])
def test_out_of_scope_requests_are_invalid(violation: str) -> None:
    class OffScope(SyntheticProposer):
        def propose(self, context: ResearchContext) -> Proposal:
            proposal = super().propose(context)
            (step,) = proposal.requested_tasks
            steps = {
                "snapshot": (replace(step, snapshot=context.artifact),),
                "budget": (replace(step, resource_caps={"action": 3, "world_tick": 1}),),
                "phase": (replace(step, phase="formal"),),
                "steps": (step, replace(step, local_id="second")),
            }[violation]
            return replace(proposal, requested_tasks=steps)

    context = replace(scenario("exact", 2).context, observation=5)
    assert attempt(OffScope(), context).action == "invalid"
