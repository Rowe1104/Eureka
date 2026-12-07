"""Private WP-04 host projections and proposal-only model boundary."""

from datetime import datetime
from typing import Annotated, Literal, Protocol, Self, runtime_checkable
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from eureka.research_sdk.bounded_sort import Order

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]
Comparisons = Annotated[int, Field(strict=True, ge=0, le=120)]
Nonnegative = Annotated[int, Field(strict=True, ge=0)]


class Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class Trial(Frozen):
    length: int = Field(strict=True, ge=2, le=16)
    order: Order


class Reading(Frozen):
    trial: Trial
    comparisons: Comparisons


class Proposal(Frozen):
    question: Text
    explanation: Text
    rival: Text
    trial: Trial
    predicted: Comparisons
    rival_predicted: Comparisons
    falsifier: Text

    @model_validator(mode="after")
    def discriminates(self) -> Self:
        if self.predicted == self.rival_predicted or self.explanation == self.rival:
            raise ValueError("distinct explanations and predictions required")
        return self


class Judgment(Frozen):
    proposal: Proposal
    actual: Reading
    verdict: Literal["primary_only", "rival_only", "neither"]


class ModelInput(Frozen):
    goal: Text
    observations: tuple[Reading, ...] = Field(min_length=1, max_length=16)
    judgments: tuple[Judgment, ...] = Field(max_length=8)


class UsageReceipt(Frozen):
    request_ref: UUID
    channel: Literal["product_gpt", "engineering_double"]
    disposition: Literal["not_sent", "settled", "unknown"]
    model: Text | None
    account_ref: Text | None
    coverage_ref: Text | None
    provider_receipt_ref: Text | None
    input_tokens: Nonnegative | None
    output_tokens: Nonnegative | None
    incremental_cost: Literal[0] | None

    @field_validator("incremental_cost", mode="before")
    @classmethod
    def explicit_zero(cls, value: object) -> object:
        if value is not None and type(value) is not int:
            raise ValueError("cost requires an integer amount or explicit unknown")
        return value

    @model_validator(mode="after")
    def metered(self) -> Self:
        if self.disposition == "settled" and (
            not all((self.model, self.account_ref, self.coverage_ref, self.provider_receipt_ref))
            or None in (self.input_tokens, self.output_tokens, self.incremental_cost)
        ):
            raise ValueError("settlement requires attributable coverage and metered usage")
        if self.disposition == "unknown" and self.incremental_cost is not None:
            raise ValueError("unreconciled cost must be unknown")
        if self.disposition == "not_sent" and (
            self.input_tokens,
            self.output_tokens,
            self.incremental_cost,
        ) != (0, 0, 0):
            raise ValueError("unsent request has zero usage")
        return self


class ModelReply(Frozen):
    proposal: Proposal | None
    receipt: UsageReceipt

    @model_validator(mode="after")
    def requires_settlement(self) -> Self:
        if self.proposal and self.receipt.disposition != "settled":
            raise ValueError("a candidate requires a settled response")
        return self


class ResearchChannel(Protocol):
    def propose(self, request_ref: UUID, context: ModelInput) -> ModelReply: ...


@runtime_checkable
class ReceiptLookup(Protocol):
    def lookup(self, request_ref: UUID) -> ModelReply | None:
        """Read the original receipt without dispatching another request."""
        ...


class Observed(Frozen):
    event: Literal["observed"] = "observed"
    observations: tuple[Reading, ...] = Field(min_length=1, max_length=16)


class Proposed(Frozen):
    event: Literal["proposed"] = "proposed"
    proposal: Proposal
    receipt: UsageReceipt


class Judged(Frozen):
    event: Literal["judged"] = "judged"
    judgment: Judgment


class Waiting(Frozen):
    event: Literal["waiting"] = "waiting"
    reason: Text
    restart_condition: Text
    receipt: UsageReceipt | None


class ChannelPermission(Frozen):
    """Observed authorization and shared meter at the transition; null represents missing evidence."""

    authority: Literal["C1-129"] = "C1-129"
    status: Literal["blocked", "engineering_only", "covered"]
    grant_ref: UUID | None
    calls_used: Annotated[int, Field(strict=True, ge=0, le=8)] | None
    call_limit: Literal[8] = 8
    time_limit_seconds: Literal[1800] = 1800
    deadline: datetime | None


class BoundedStudy(Frozen):
    """research_foundation(goal).records[].payload.bounded_study on context_manifest."""

    schema_version: Literal["bounded-study@1"] = "bounded-study@1"
    subject: Literal["integer-insertion-sort@1"] = "integer-insertion-sort@1"
    run_ref: UUID
    previous_version_ref: UUID | None
    round_number: int = Field(strict=True, ge=0, le=8)
    permission: ChannelPermission
    detail: Annotated[Observed | Proposed | Judged | Waiting, Field(discriminator="event")]
