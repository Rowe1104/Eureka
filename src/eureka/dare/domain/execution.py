"""Private execution command values. A historical receipt conveys no execution authority."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID


@dataclass(frozen=True)
class Claim:
    workflow: UUID
    task: UUID
    policy: UUID
    permit: UUID
    permit_version: int


@dataclass(frozen=True)
class Attempt:
    lease: UUID
    run: UUID
    generation: int


@dataclass(frozen=True)
class ClaimReceipt:
    event: UUID
    attempt: Attempt
    expires_at: datetime


@dataclass(frozen=True)
class ResourceBound:
    unit_ref: str
    maximum: int | None
    estimate: int | None
    basis_ref: str


@dataclass(frozen=True)
class TaskResources:
    as_of: datetime
    claimable: bool
    reason_code: str
    max_runtime_seconds: int | None
    bounds: tuple[ResourceBound, ...]


@dataclass(frozen=True)
class TaskOffer:
    task_id: UUID
    policy_version: UUID
    row_version: int
    resources: TaskResources
    claim: Claim | None = None


@dataclass(frozen=True)
class ExecutorAssignment:
    executor_kind: str
    artifact_kind: str
    destination: str
    schema: UUID
    private_method: bool = False
