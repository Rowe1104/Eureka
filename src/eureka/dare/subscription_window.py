"""Owner-bound, time-only ordinary subscription admission for public synthetic sorting."""

import hashlib
import hmac
from datetime import timedelta
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from eureka.dare.bounded_contracts import Frozen, Proposal, Text
from eureka.dare.domain.authority import Rejected
from eureka.dare.sort_approval import Digest


class SubscriptionApproval(Frozen):
    schema_version: Literal["subscription-window@1"]
    decision: Literal["owner_released_local_subscription"]
    owner_event: Text
    study: UUID
    project: UUID
    goal: UUID
    grant: UUID
    goal_sha256: Digest
    candidate: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
    runtime_image: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
    client: Literal["local_orca_codex_cli"]
    client_version: Literal["0.174.0"]
    client_sha256: Digest
    account_ref: Text
    orca_account: UUID
    model: Literal["gpt-6.2-sol"]
    effort: Literal["medium"]
    destination: Literal["existing_chatgpt_subscription"]
    inputs: Literal["public_synthetic_sort_counts_and_verified_results"]
    incremental_cost_limit: Literal[0]
    issued_at: AwareDatetime
    not_after: AwareDatetime
    window_seconds: Annotated[int, Field(strict=True, ge=1, le=1800)]

    @model_validator(mode="after")
    def bounded(self) -> Self:
        if (
            not self.issued_at
            < self.not_after
            <= self.issued_at + timedelta(seconds=self.window_seconds)
        ):
            raise ValueError("release must include queuing in its absolute window")
        return self

    @classmethod
    def verify(cls, raw: bytes, pin: str, project: UUID, goal: UUID, candidate: str) -> Self:
        if len(raw) > 8192 or not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), pin):
            raise Rejected("owner_approval_pin_mismatch")
        release = cls.model_validate_json(raw)
        if (release.project, release.goal, release.candidate) != (project, goal, candidate):
            raise Rejected("owner_approval_binding_mismatch")
        return release


class SubscriptionPermission(Frozen):
    channel: Literal["ordinary_codex_subscription"] = "ordinary_codex_subscription"
    approval_sha256: Digest
    owner_event: Text
    candidate: Text
    opened_at: AwareDatetime
    deadline: AwareDatetime
    window_seconds: Annotated[int, Field(strict=True, ge=1, le=1800)]


class ResearchChoice(Frozen):
    action: Literal["experiment", "stop", "wait"]
    reason: Text
    measured_version: UUID | None
    observed_comparisons: Annotated[int, Field(strict=True, ge=0, le=120)] | None
    proposal: Proposal | None

    @model_validator(mode="after")
    def valid_action(self) -> Self:
        if (self.action == "experiment") != (self.proposal is not None):
            raise ValueError("only an experiment may contain a proposal")
        return self
