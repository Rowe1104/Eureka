import json
from pathlib import Path
from uuid import uuid4

import pytest

from eureka.dare.domain.authority import Rejected
from eureka.dare.domain.workflow import (
    TASK_RULES,
    TERMINAL,
    Condition,
    Dependency,
    NewNode,
    Revision,
    TaskState,
    task_transition,
)


def test_every_contract_edge_guard_and_illegal_command() -> None:
    path = Path("docs/standards/contracts/kernel-state-machines.json")
    contract = json.loads(path.read_text(encoding="utf8"))["models"]["Task"]
    assert contract["initial"] == TaskState.CREATED
    assert set(contract["terminal"]) == TERMINAL
    expected = {(edge["from"], edge["command"]): edge for edge in contract["edges"]}
    assert set(TASK_RULES) == {command for _, command in expected}
    for state in TaskState:
        for command, rule in TASK_RULES.items():
            edge = expected.get((state, command))
            if edge is None:
                with pytest.raises(Rejected, match="illegal_task_transition"):
                    task_transition(state, command, set(rule.guards))
                continue
            guards = set(edge["guards"])
            assert guards == set(rule.guards)
            result = task_transition(state, command, guards)
            assert (result.target, result.event) == (edge["to"], edge["event"])
            for guard in guards:
                with pytest.raises(Rejected, match=guard):
                    task_transition(state, command, guards - {guard})


def test_revision_validation() -> None:
    a, b, c = (NewNode(uuid4(), uuid4(), "a" * 64) for _ in range(3))
    ab, bc, ca = (
        Dependency(x.task, y.task, Condition.SUCCESS) for x, y in ((a, b), (b, c), (c, a))
    )
    Revision("linear", (a, b, c), edges=(ab, bc)).validate()
    for graph, reason in [
        (Revision("cycle", (a, b, c), edges=(ab, bc, ca)), "cyclic_workflow"),
        (
            Revision("self", (a,), edges=(Dependency(a.task, a.task, Condition.SUCCESS),)),
            "cyclic_workflow",
        ),
        (Revision("missing", (a,), edges=(ab,)), "unknown_endpoint"),
        (Revision("duplicate", (a, b), edges=(ab, ab)), "invalid_dependency"),
        (Revision("retarget", (a,), references=(b.task,), edges=(ab,)), "existing_task_binding"),
        (Revision("twice", (a,), references=(a.task,)), "duplicate_node"),
    ]:
        with pytest.raises(Rejected, match=reason):
            graph.validate()
