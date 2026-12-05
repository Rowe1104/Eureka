"""Typed private session grants and projections for the transport adapter."""

from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID


@dataclass(frozen=True)
class SessionGrant:
    session_id: UUID
    run_id: UUID
    world_id: UUID
    expires_at: datetime
    token: str = field(repr=False)
    next_action_seq: int = 1
    action_schema_ref: str = "counter-delta@1"
    observation_schema_ref: str = "counter-position@1"


@dataclass(frozen=True)
class SessionView:
    session_id: UUID
    run_id: UUID
    world_id: UUID
    expires_at: datetime
    status: str
    state_version: int
    next_action_seq: int
    remaining_actions: int
    observation: int


@dataclass(frozen=True)
class ActionReceipt:
    session_id: UUID
    receipt_id: UUID
    action_seq: int
    state_version: int
    remaining_actions: int
    observation: int
    done: bool
