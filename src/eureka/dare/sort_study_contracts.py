"""Private, append-only projections for the approved pair of exploration turns."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field

from eureka.dare.bounded_contracts import (
    Frozen,
    Judged,
    Observed,
    OrcaTurnEvent,
    OrcaTurnReceipt,
    Proposal,
    Proposed,
    Reading,
    Text,
    Waiting,
)
from eureka.dare.sort_approval import Digest
from eureka.dare.subscription_window import SubscriptionPermission


class ResultSource(Frozen):
    measured_version: UUID
    frozen_version: UUID
    artifact: UUID
    object_version: Text
    source_sha256: Digest
    actual: Reading


class FollowupProposal(Proposal):
    measured_version: UUID
    observed_comparisons: int = Field(strict=True, ge=0, le=120)
    rationale: Text


class MeasurementIntent(Frozen):
    event: Literal["measurement_reserved"] = "measurement_reserved"
    frozen_version: UUID


class SortPermission(Frozen):
    authority: Literal["WP04-132"] = "WP04-132"
    channel: Literal["orca_codex"] = "orca_codex"
    scope: Literal["one_private_study"] = "one_private_study"
    approval_sha256: Digest
    owner_event: Text
    candidate: Text
    opened_at: AwareDatetime
    deadline: AwareDatetime
    submission_limit: Literal[2] = 2
    intervention_limit: Literal[2] = 2
    time_limit_seconds: Literal[1800] = 1800


class SortStudy(Frozen):
    schema_version: Literal["bounded-study@3"] = "bounded-study@3"
    subject: Literal["integer-insertion-sort@1"] = "integer-insertion-sort@1"
    run_ref: UUID
    previous_version_ref: UUID
    round_number: Literal[1, 2]
    permission: SortPermission
    turn: OrcaTurnReceipt
    prior_result: ResultSource | None
    rationale: Text | None
    detail: Annotated[
        Observed | Proposed | Judged | Waiting | OrcaTurnEvent | MeasurementIntent,
        Field(discriminator="event"),
    ]


class SubscriptionStudy(Frozen):
    schema_version: Literal["sort-subscription@1"] = "sort-subscription@1"
    subject: Literal["integer-insertion-sort@1"] = "integer-insertion-sort@1"
    run_ref: UUID
    previous_version_ref: UUID
    round_number: int = Field(strict=True, ge=1)
    permission: SubscriptionPermission
    turn: OrcaTurnReceipt
    prior_result: ResultSource | None
    rationale: Text | None
    detail: Annotated[
        Observed | Proposed | MeasurementIntent | Judged | Waiting | OrcaTurnEvent,
        Field(discriminator="event"),
    ]
