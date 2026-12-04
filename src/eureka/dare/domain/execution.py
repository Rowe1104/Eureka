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
