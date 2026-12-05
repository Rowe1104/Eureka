"""Versioned inputs to the private goal and proposal commands."""

from dataclasses import dataclass
from datetime import datetime
from graphlib import CycleError, TopologicalSorter
from typing import Literal
from uuid import UUID

from eureka.dare.domain.authority import Rejected
from eureka.dare.domain.execution import Attempt


def known_condition(value: object) -> bool:
    """Blanks and the case-insensitive unknown marker cannot establish a scientific condition."""
    return isinstance(value, str) and value.strip().casefold() not in ("", "unknown")


@dataclass(frozen=True)
class Coverage:
    subject_config: str
    window: str
    due_at: datetime
    source: UUID
    subject_version: str | None


@dataclass(frozen=True)
class Goal:
    id: UUID
    question: str
    pack: UUID
    coverage: tuple[Coverage, ...]


@dataclass(frozen=True)
class Explanation:
    statement: str
    prediction: str


@dataclass(frozen=True)
class Step:
    local_id: str
    task_type: str
    output_schema: str
    max_runtime_seconds: int
    resource_caps: dict[str, int]
    depends_on: tuple[str, ...] = ()
    keep_conditions: tuple[str, ...] = ()
    independent_conditions: tuple[str, ...] = ()
    phase: Literal["pilot", "formal"] = "pilot"
    snapshot: UUID | None = None


@dataclass(frozen=True)
class Proposal:
    question: str
    sources: tuple[UUID, ...]
    explanations: tuple[Explanation, ...]
    discriminator: str
    requested_tasks: tuple[Step, ...] = ()
    reason: str = "unexpected_observation"

    def ordered_steps(self, *, baseline: bool = False) -> tuple[Step, ...]:
        if not (0 < len(self.question.strip()) <= 4096 and 0 < len(self.reason.strip()) <= 4096):
            raise Rejected("invalid_proposal")
        if not 1 <= len(self.sources) <= 100 or len(set(self.sources)) != len(self.sources):
            raise Rejected("invalid_sources")
        if len(self.explanations) > 16 or len(self.discriminator) > 4096:
            raise Rejected("invalid_explanation")
        if any(
            not 0 < len(s.strip()) <= 4096
            for e in self.explanations
            for s in (e.statement, e.prediction)
        ) or len({e.statement.strip() for e in self.explanations}) != len(self.explanations):
            raise Rejected("invalid_explanation")
        steps = {s.local_id: s for s in self.requested_tasks}
        if len(steps) != len(self.requested_tasks) or len(steps) > 32:
            raise Rejected("invalid_nodes")
        graph: TopologicalSorter[str] = TopologicalSorter()
        for s in steps.values():
            refs = (
                s.local_id,
                s.task_type,
                s.output_schema,
                *s.resource_caps,
                *s.depends_on,
                *s.keep_conditions,
                *s.independent_conditions,
            )
            if (
                any(not 0 < len(ref.strip()) <= 128 for ref in refs)
                or s.phase not in ("pilot", "formal")
                or type(s.max_runtime_seconds) is not int
                or s.max_runtime_seconds < 1
                or len(s.resource_caps) > 128
                or (not s.resource_caps and not baseline)
                or any(type(n) is not int or n < 0 for n in s.resource_caps.values())
                or any(
                    len(values) > 100 or len(set(values)) != len(values)
                    for values in (s.depends_on, s.keep_conditions, s.independent_conditions)
                )
                or set(s.keep_conditions) & set(s.independent_conditions)
            ):
                raise Rejected("invalid_step")
            if set(s.depends_on) - steps.keys():
                raise Rejected("unknown_dependency")
            graph.add(s.local_id, *s.depends_on)
        try:
            return tuple(steps[key] for key in graph.static_order())
        except CycleError as error:
            raise Rejected("cyclic_workflow") from error


@dataclass(frozen=True)
class TaskOrigin:
    task: UUID
    version: int
    attempt: Attempt


@dataclass(frozen=True)
class ProposalReceipt:
    event: UUID
    proposal: UUID
    leads: tuple[UUID, ...]
    steps: tuple[tuple[str, UUID, str], ...]
