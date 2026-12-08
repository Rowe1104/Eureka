"""Private agenda proposals and audit records. Only the host creates the selection record."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, StringConstraints

from eureka.dare.bounded_contracts import Frozen, Text
from eureka.dare.domain.decision import Choice, Snapshot

Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Estimate = Annotated[int, Field(strict=True, ge=1, le=1_000_000)]
Amount = Annotated[int, Field(strict=True, ge=-1_000_000, le=1_000_000)]


class Explanation(Frozen):
    mechanism: Text
    prediction: Amount
    falsifier: Text
    scope: Text
    uncertainty: Text


class Discriminator(Frozen):
    intervention: Text
    control: Text
    measurement: Text
    stop_condition: Text


class Direction(Frozen):
    question: Text
    why_now: Text
    novelty_or_gap: Text
    source_refs: tuple[UUID, ...] = Field(min_length=1, max_length=16)
    hypotheses: tuple[Explanation, Explanation]
    experiment: Discriminator
    required_method: UUID
    resource_estimate: dict[Text, Estimate] | None = Field(max_length=16)
    next_action: Text


class AgendaAnswer(Frozen):
    request_ref: UUID
    context_sha256: Digest
    candidates: tuple[Direction, ...] = Field(min_length=2, max_length=8)


class ReplayOrigin(Frozen):
    format: Literal["synthetic_json", "codex_exec_jsonl", "codex_thread_read"]
    content_sha256: Digest
    thread_ref: UUID | None = None
    turn_ref: UUID | None = None
    reported_model: Text | None = None


class AgendaAudit(Frozen):
    schema_version: Literal["agenda@1"] = "agenda@1"
    mode: Literal["offline_replay", "codex_native_loopback"] = "offline_replay"
    request_ref: UUID
    context_sha256: Digest
    status: Literal["awaiting_replay", "selected", "waiting", "rejected"]
    reason: Text
    origin: ReplayOrigin | None = None
    # A recorded transcript is untrusted proposal material, never a provider settlement.
    provider_receipt: None = None
    research_calls: Literal[0] = 0
    incremental_cost: Literal[0] = 0
    candidates: tuple[Direction, ...] = ()
    snapshot: Snapshot | None = None
    choice: Choice | None = None
