"""Private development allocation and anonymous readout for the installed sort."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import UUID4, Field, field_validator, model_validator

from eureka.dare.bounded_contracts import Comparisons, Frozen
from eureka.research_sdk.bounded_sort import validate_ranks

PRACTICE: Literal["bounded-practice@1"] = "bounded-practice@1"
Purpose = Literal["development_practice"]
Rank = Annotated[int, Field(strict=True, ge=0, le=15)]
Ranks = Annotated[tuple[Rank, ...], Field(min_length=2, max_length=16)]


class Predictions(Frozen):
    primary: Comparisons
    rival: Comparisons

    @model_validator(mode="after")
    def distinguish(self) -> Self:
        if self.primary == self.rival:
            raise ValueError("predictions must differ")
        return self


class PracticeInput(Frozen):
    purpose: Purpose
    slot: UUID4
    ranks: Ranks
    predictions: Predictions

    @field_validator("ranks")
    @classmethod
    def permutation(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        return validate_ranks(value)


class PracticeAllocation(PracticeInput):
    schema_version: Literal["bounded-practice@1"] = PRACTICE
    event: Literal["allocated"] = "allocated"


class PracticeResult(Frozen):
    schema_version: Literal["bounded-practice@1"] = PRACTICE
    event: Literal["measured"] = "measured"
    purpose: Purpose
    slot: UUID4
    allocation_version: UUID
    comparisons: Comparisons


PracticeEvent = Annotated[PracticeAllocation | PracticeResult, Field(discriminator="event")]


class BlindReading(Frozen):
    purpose: Purpose
    slot: UUID4
    predictions: Predictions
    comparisons: Comparisons
    verdict: Literal["primary_only", "rival_only", "neither"]
