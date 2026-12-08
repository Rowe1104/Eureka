"""Public development comparisons; scenario labels and expected outcomes stay outside the input."""

import hashlib
from uuid import UUID

import pytest

from eureka.agenda import AgendaInput, ReplayProposer, VisibleMaterial
from eureka.agenda_counter import TOTAL_RESOURCES
from eureka.agenda_cycle import public_counter_replay
from eureka.hypothesis_engine import (
    VERSION,
    Condition,
    DiscoveryInput,
    Observation,
    Observations,
    SourceRef,
    discover,
)


@pytest.mark.parametrize(
    ("case", "values", "b0", "public_proposal"),
    [
        ("mechanism", (2, 4, 6), "candidate", True),
        ("confound", (2, 4, 6), "rejected", False),
        ("zero_effect", (0, 0, 0), "candidate", True),
        ("competition", (2, 4), "candidate", True),
        ("changed_observation", (2, 4, 3), "rejected", False),
        ("missing_method", (2, 4), "waiting", False),
    ],
)
def test_visible_development_cases(
    case: str, values: tuple[int, ...], b0: str, public_proposal: bool
) -> None:
    rows = tuple(
        Observation(
            features=({"input": n, "batch": n} if case == "confound" else {"input": n}), value=value
        )
        for n, value in enumerate(values, 1)
    )
    observations = Observations(schema_version="wp02.observations.v1", outcome="count", rows=rows)
    source = SourceRef(
        id=UUID(int=1),
        version="public-development",
        sha256=hashlib.sha256(observations.model_dump_json().encode()).hexdigest(),
        visibility="public",
    )
    mission = "Study the public counter."
    result = discover(
        DiscoveryInput(
            observations=observations,
            goal_question=mission,
            source_refs=(source,),
            conditions=(Condition(id="extend", features={"input": len(rows) + 1}),),
            method=None if case == "missing_method" else VERSION,
        )
    )
    assert result.status == b0
    if result.candidate:
        assert result.candidate.source_refs == (source,)
    else:
        assert (
            result.barrier
            and result.barrier.category
            == {
                "confound": "unidentifiable",
                "changed_observation": "theoretical_conflict",
                "missing_method": "missing_method",
            }[case]
        )
    visible = AgendaInput(
        request_ref=UUID(int=2),
        mission=mission,
        sources=(VisibleMaterial(source=source, observations=observations),),
        approved_methods={} if case == "missing_method" else {UUID(int=3): "counter_panel"},
        resource_caps=TOTAL_RESOURCES,
        max_seconds=60,
    )
    replay = public_counter_replay(visible)
    assert (replay is not None) == public_proposal
    if replay:
        origin, answer = ReplayProposer(replay).propose(visible)
        assert origin.format == "synthetic_json" and len(answer.candidates) == 2
        assert all(c.source_refs == (source.id,) for c in answer.candidates)
