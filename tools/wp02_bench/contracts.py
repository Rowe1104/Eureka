"""Closed formats for the public handoff and the holder's private key."""

from hashlib import sha256
from typing import Annotated, Literal, Self
from unicodedata import normalize
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, model_validator

from eureka.dare.research_foundation import MechanismHypothesis

Version = Literal["wp02.benchmark.v1"]
VERSION: Version = "wp02.benchmark.v1"
Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
Description = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4096)
]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Integer = Annotated[int, Field(strict=True)]
Quantity = Annotated[int, Field(strict=True, ge=0)]
Arm = Literal["random", "fixed_rule", "single_model", "full_system"]
ARMS: tuple[Arm, ...] = ("random", "fixed_rule", "single_model", "full_system")
Category = Literal["mechanism", "competition", "null", "alternative", "transfer", "counterexample"]
Partition = Literal["development", "holdout"]
Failure = Literal["timeout", "runner_error", "invalid_output", "budget", "unknown"]
Features = Annotated[dict[Identifier, Integer], Field(min_length=1, max_length=32)]
Predictions = Annotated[dict[Identifier, Integer], Field(max_length=64)]


def digest(content: bytes) -> str:
    return sha256(content).hexdigest()


def mechanism_key(description: str) -> str:
    return " ".join(normalize("NFKC", description).casefold().split())


class Contract(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, allow_inf_nan=False, hide_input_in_errors=True
    )


class Observation(Contract):
    features: Features
    value: Integer


class Observations(Contract):
    schema_version: Literal["wp02.observations.v1"]
    outcome: Identifier
    rows: tuple[Observation, ...] = Field(min_length=1, max_length=256)


class Condition(Contract):
    id: Identifier
    features: Features


class Assignment(Contract):
    id: Identifier
    observations: Observations
    conditions: tuple[Condition, ...] = Field(min_length=1, max_length=64)
    source_refs: tuple[UUID, ...] = Field(min_length=1, max_length=100)
    methods: tuple[Description, ...] = Field(max_length=100)

    @model_validator(mode="after")
    def distinct_unseen_conditions(self) -> Self:
        known = {tuple(sorted(row.features.items())) for row in self.observations.rows}
        queries = {tuple(sorted(condition.features.items())) for condition in self.conditions}
        columns = self.observations.rows[0].features.keys()
        if (
            len(queries) != len(self.conditions)
            or len({condition.id for condition in self.conditions}) != len(self.conditions)
            or known & queries
            or any(row.features.keys() != columns for row in self.observations.rows)
            or any(condition.features.keys() != columns for condition in self.conditions)
            or len(set(self.source_refs)) != len(self.source_refs)
        ):
            raise ValueError("duplicate, exposed, or incompatible conditions or sources")
        return self


class Budget(Contract):
    candidate_slots: Annotated[int, Field(strict=True, ge=1, le=8)]
    model_calls: Quantity
    input_tokens: Quantity
    output_tokens: Quantity
    cost_units: Quantity
    wall_ms: Quantity


class Allocation(Contract):
    schema_version: Version
    partition: Partition
    dataset_version: Identifier
    enabled_arms: frozenset[Arm]
    budget: Budget
    assignments: tuple[Assignment, ...] = Field(min_length=1, max_length=512)

    @model_validator(mode="after")
    def unique_assignments(self) -> Self:
        if len({assignment.id for assignment in self.assignments}) != len(self.assignments):
            raise ValueError("assignment identities must be unique")
        return self


class Candidate(Contract):
    hypothesis: MechanismHypothesis
    source_refs: tuple[UUID, ...] = Field(min_length=1, max_length=100)
    effect: Literal["effect", "no_effect"]
    predictions: Predictions
    alternative_predictions: tuple[Predictions, ...] = Field(min_length=1, max_length=32)
    falsifiers: Predictions


class Usage(Contract):
    model_calls: Quantity | None
    input_tokens: Quantity | None
    output_tokens: Quantity | None
    cost_units: Quantity | None
    wall_ms: Quantity | None


class Attempt(Contract):
    assignment_id: Identifier
    arm: Arm
    status: Literal["submitted", "abstained", "failed"]
    failure: Failure | None = None
    usage: Usage | None
    candidates: tuple[JsonValue, ...] = ()

    @model_validator(mode="after")
    def consistent_status(self) -> Self:
        if (self.status == "failed") != (self.failure is not None):
            raise ValueError("only failed attempts have a failure code")
        if (self.status == "submitted") != bool(self.candidates):
            raise ValueError("only submitted attempts carry candidates")
        return self


class Receipts(Contract):
    schema_version: Version
    allocation_sha256: Digest
    attempts: tuple[Attempt, ...]


class Freeze(Contract):
    schema_version: Version
    partition: Partition
    allocation_sha256: Digest
    truth_sha256: Digest


class MechanismGroup(Contract):
    aliases: tuple[Description, ...] = Field(min_length=1, max_length=128)
    supported: bool


class Answer(Contract):
    assignment_id: Identifier
    unit_id: Identifier
    category: Category
    outcomes: Predictions
    mechanisms: tuple[MechanismGroup, ...] = Field(max_length=128)

    @model_validator(mode="after")
    def unambiguous_aliases(self) -> Self:
        aliases = [mechanism_key(alias) for group in self.mechanisms for alias in group.aliases]
        if len(set(aliases)) != len(aliases):
            raise ValueError("aliases must identify exactly one group")
        if self.category == "null" and any(group.supported for group in self.mechanisms):
            raise ValueError("null scenario cannot have a supported effect")
        return self


class Truth(Contract):
    schema_version: Version
    partition: Partition
    dataset_version: Identifier
    answers: tuple[Answer, ...]
