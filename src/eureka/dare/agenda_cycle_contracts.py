"""Private offline continuation audit. Raw observations stay with their execution receipts."""

from typing import Literal
from uuid import UUID

from eureka.dare.bounded_contracts import Frozen
from eureka.dare.counter_contracts import Cohort, Direction


class CycleDecision(Frozen):
    policy: Literal["public-counter-continuation@1"] = "public-counter-continuation@1"
    root_selection: UUID
    round_number: Literal[1, 2, 3]
    selection_ref: UUID
    manifest_ref: UUID
    finding_ref: UUID
    receipts: dict[Cohort, UUID]
    validation_events: tuple[UUID, ...]
    verdict: Direction
    planned_arms: int
    received_arms: int
    action: Literal["reselect", "stop", "wait"]
    reason: str
    next_selection: UUID | None = None
    itemized_human_interventions: Literal[0] = 0
    intervention_counting_scope: Literal["after_root_selection"] = "after_root_selection"
    research_model_calls: Literal[0] = 0
