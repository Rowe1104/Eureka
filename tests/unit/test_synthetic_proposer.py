from dataclasses import replace
from uuid import uuid4

import pytest

from eureka.synthetic_proposer import ResearchContext, SyntheticProposer


@pytest.mark.parametrize(
    ("op", "value", "comparable", "expected"),
    [
        ("observe", 7, True, "rescore"),
        ("observe", -7, True, "rescore"),
        ("rescore", 4, True, "confirm"),
        ("observe", 1, True, None),
        ("rescore", 0, True, None),
        ("observe", 7, False, "recover_configuration"),
    ],
)
def test_committed_result_selects_next_probe(
    op: str, value: int, comparable: bool, expected: str | None
) -> None:
    context = ResearchContext("score?", uuid4(), "v1", uuid4(), "v2", value, op, comparable)
    rule = SyntheticProposer()
    proposal = rule.propose(context)
    assert proposal == rule.propose(context)
    assert proposal.sources == (context.source,)
    assert context.artifact_version in proposal.reason and str(context.artifact) in proposal.reason
    assert [step.task_type for step in proposal.ordered_steps()] == ([expected] if expected else [])
    if expected == "confirm":
        assert proposal.requested_tasks[0].phase == "formal"
        assert rule.propose(replace(context, observation=0)).requested_tasks == ()
