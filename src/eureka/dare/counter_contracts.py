"""Frozen, private data passed between the offline plan, executor and independent analysis."""

import re
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from eureka.research_sdk.intervenable_counter import ARMS, ArmName, ConfoundMode

Cohort = Literal["primary", "replication"]
Direction = Literal["support", "challenge", "inconclusive"]


class Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class CounterRegime(Frozen):
    gain: int = Field(default=2, strict=True, ge=0, le=10)
    confound: ConfoundMode = "none"

    @property
    def is_default(self) -> bool:
        return self.gain == 2 and self.confound == "none"


class CounterEnvironment(Frozen):
    initial: CounterRegime = CounterRegime()
    shifted: CounterRegime | None = None
    shift_after_invocations: int | None = Field(default=None, strict=True, ge=1, le=5)

    @model_validator(mode="after")
    def check_shift(self) -> Self:
        if (self.shifted is None) != (self.shift_after_invocations is None):
            raise ValueError("shifted regime and shift_after_invocations must be paired")
        if self.shifted is not None and self.shifted == self.initial:
            raise ValueError("shifted regime must differ from initial regime")
        return self

    @property
    def is_default(self) -> bool:
        return self.initial.is_default and self.shifted is None

    def regime_for_invocation(self, invocation_number: int) -> CounterRegime:
        if type(invocation_number) is not int or invocation_number < 1:
            raise ValueError("invocation number must be a positive integer")
        if (
            self.shifted is not None
            and self.shift_after_invocations is not None
            and invocation_number > self.shift_after_invocations
        ):
            return self.shifted
        return self.initial

    def to_ref(self) -> str:
        base = f"counter-env@1:g{self.initial.gain}-c{self.initial.confound}"
        if self.shifted is None or self.shift_after_invocations is None:
            return base
        return (
            f"{base}>{self.shift_after_invocations}:g{self.shifted.gain}-c{self.shifted.confound}"
        )

    @classmethod
    def from_ref(cls, ref: str) -> "CounterEnvironment":
        match = _COUNTER_ENV_RE.fullmatch(ref)
        if match is None:
            raise ValueError("invalid counter environment ref")
        gain_s, confound_s, after_s, sgain_s, sconfound_s = match.groups()
        initial = CounterRegime.model_validate({"gain": int(gain_s), "confound": confound_s})
        if after_s is None:
            return cls(initial=initial)
        return cls(
            initial=initial,
            shifted=CounterRegime.model_validate({"gain": int(sgain_s), "confound": sconfound_s}),
            shift_after_invocations=int(after_s),
        )


_COUNTER_ENV_RE = re.compile(
    r"^counter-env@1:g([0-9]|10)-c(none|sham_leak|removed_short_circuit)"
    r"(?:>([1-5]):g([0-9]|10)-c(none|sham_leak|removed_short_circuit))?$"
)


class Assignment(Frozen):
    unit: str
    cohort: Cohort
    length: int = Field(strict=True, ge=3, le=64)
    primary_prediction: int
    competing_predictions: tuple[int, ...]
    order: tuple[ArmName, ...]


class CounterMethod(Frozen):
    method_ref: UUID
    method_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    template_ref: UUID
    template_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class CounterPanel(Frozen):
    version: Literal["counter-intervention@1"] = "counter-intervention@1"
    hypothesis_ref: UUID
    analysis_code_sha256: str
    review_ref: UUID
    assignments: tuple[Assignment, ...]
    methods: dict[Cohort, CounterMethod] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    minimum_effect_bp: Literal[5000] = 5000
    alpha_bp: Literal[500] = 500
    comparisons: Literal[1] = 1

    @model_validator(mode="after")
    def check_roster(self) -> Self:
        if self.methods is not None and self.methods.keys() != {"primary", "replication"}:
            raise ValueError("both counter methods must be frozen")
        if len(self.assignments) != 60:
            raise ValueError("require the complete finite counter roster")
        for i, a in enumerate(self.assignments):
            offset = i % len(ARMS)
            if (
                a.length != i + 3
                or a.unit != f"n{a.length}"
                or a.cohort != ("primary" if i % 2 == 0 else "replication")
                or a.order != ARMS[offset:] + ARMS[:offset]
                or not a.competing_predictions
            ):
                raise ValueError("invalid counter allocation")
        return self


class Observation(Frozen):
    unit: str
    arm: ArmName
    value: int
    ticks: int


class CounterResult(Frozen):
    version: Literal["counter-intervention-result@1"] = "counter-intervention-result@1"
    cohort: Cohort
    manifest_ref: UUID
    run_ref: UUID | None
    delivery_run_ref: UUID | None = None
    executor_ref: UUID | None = None
    validator_ref: UUID | None = None
    permit_ref: UUID | None = None
    method_ref: UUID | None = None
    artifact_ref: UUID | None = None
    observations: tuple[Observation, ...]
    planned_slots: int
    received_slots: int
    effective_units: int
    missing: tuple[str, ...]
    effect: float | None
    interval: tuple[float, float] | None
    verdict: Direction
    reason: str
    evp_analysis_sha256: str
