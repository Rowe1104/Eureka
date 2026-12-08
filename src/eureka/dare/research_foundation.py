"""Closed, private research contracts. All links point to exact immutable versions."""

from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from eureka.dare.agenda_admission import Submission
from eureka.dare.agenda_contracts import AgendaAudit
from eureka.dare.agenda_cycle_contracts import CycleDecision
from eureka.dare.bounded_contracts import BoundedStudy, OrcaStudy
from eureka.dare.counter_contracts import CounterPanel, CounterResult
from eureka.dare.practice_contracts import PracticeEvent
from eureka.dare.sort_study_contracts import SortStudy, SubscriptionStudy

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4096)]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,39}$")]
Integer = Annotated[int, Field(strict=True, ge=-1_000_000, le=1_000_000)]
Features = Annotated[dict[Identifier, Integer], Field(min_length=1, max_length=8)]
Texts = Annotated[tuple[Text, ...], Field(min_length=1, max_length=100)]
Kind = Literal[
    "program",
    "research_unit",
    "mechanism_hypothesis",
    "context_manifest",
    "hypothesis_review",
    "experiment_plan",
    "research_manifest",
    "evidence_profile",
    "research_finding",
]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class Program(Contract):
    kind: Literal["program"] = "program"
    scope: Text
    category: Literal["primary", "derived"]
    account_refs: tuple[UUID, ...] = Field(max_length=100)
    goal_event_ref: UUID | None = Field(default=None, exclude_if=lambda value: value is None)


class ResearchUnit(Contract):
    kind: Literal["research_unit"] = "research_unit"
    question: Text
    phenomenon: Text
    intent_refs: tuple[UUID, ...] = Field(default=(), max_length=100)


class Prediction(Contract):
    explanation: Text
    prediction: Text


class Forecast(Contract):
    effect: Literal["effect", "no_effect"] | None
    predictions: dict[str, int]
    alternative_predictions: tuple[dict[str, int], ...]
    falsifiers: dict[str, int]


class MechanismHypothesis(Contract):
    kind: Literal["mechanism_hypothesis"] = "mechanism_hypothesis"
    mechanism: Text
    inputs: Texts
    states: Texts
    operations: Texts
    outputs: Texts
    measurable_properties: Texts
    scope: Text
    prediction: Text
    alternatives: tuple[Prediction, ...] = Field(min_length=1, max_length=32)
    falsifier: Text
    interventions: Texts
    held_conditions: Texts
    independence: Text
    prior_difference: Text
    resources: Texts
    methods: Texts
    forecast: Forecast | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def differentiates(self) -> Self:
        if any(alt.prediction == self.prediction for alt in self.alternatives):
            raise ValueError("each alternative needs a discriminating prediction")
        return self


class DiscoveryBarrier(Contract):
    category: Literal[
        "theoretical_conflict",
        "unobservable",
        "unidentifiable",
        "missing_method",
        "resource_authorization",
        "existing_research",
    ]
    reason: Text
    restart_condition: Text


class Condition(Contract):
    id: Identifier
    features: Features


class KnowledgeInput(Contract):
    revision_ref: UUID
    scope: Text
    summary: Text


class Discovery(Contract):
    engine_version: Text
    mode: Literal["offline_synthetic"] = "offline_synthetic"
    actual_cost: Literal[0] | None
    status: Literal["candidate", "rejected", "waiting"]
    barrier: DiscoveryBarrier | None
    knowledge_versions: tuple[UUID, ...] = Field(default=(), max_length=32)
    request_sha256: Digest
    method_ref: UUID | None
    conditions: tuple[Condition, ...] = Field(max_length=64)


class ContextManifest(Contract):
    kind: Literal["context_manifest"] = "context_manifest"
    event_ref: UUID
    retrieved_at: datetime
    query: Text
    counterexamples: tuple[Text, ...] = Field(max_length=100)
    inclusion: Text
    exclusion: Text
    visible_summary: Text
    exposure: Text
    limit: int = Field(strict=True, ge=1)
    discovery: Discovery | None = Field(default=None, exclude_if=lambda value: value is None)
    bounded_study: (
        Annotated[
            BoundedStudy | OrcaStudy | SortStudy | SubscriptionStudy,
            Field(discriminator="schema_version"),
        ]
        | None
    ) = Field(default=None, exclude_if=lambda value: value is None)
    agenda_submission: Submission | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    agenda: AgendaAudit | None = Field(default=None, exclude_if=lambda value: value is None)
    bounded_practice: PracticeEvent | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class HypothesisReview(Contract):
    kind: Literal["hypothesis_review"] = "hypothesis_review"
    generator: Text
    reviewer: Text
    structure: Text
    sources: Text
    discrimination: Text
    duplication: Text
    feasibility: Text
    rebuttal: Text
    disposition: Literal["revise", "reject", "retain", "wait"]
    reason: Text


class Arm(Contract):
    name: Text
    allocation: Text
    intervention: Text


class ExperimentPlan(Contract):
    kind: Literal["experiment_plan"] = "experiment_plan"
    mode: Literal["exploratory", "confirmation"]
    arms: tuple[Arm, ...] = Field(min_length=2, max_length=100)
    predictions: Texts
    held_conditions: Texts
    controls: Texts
    independent_unit: Text
    sample: Text
    denominator: Text
    blinding: Text
    metrics: Texts
    scoring: Text
    effect: Text
    analysis: Text
    criteria: Text
    missing: Text
    multiplicity: Text
    stopping: Text
    resources: Texts
    method_version: Text
    counter_panel: CounterPanel | None = Field(default=None, exclude_if=lambda value: value is None)


class CodeSnapshot(Contract):
    artifact_ref: UUID
    sha256: Digest
    object_version: Text
    form: Literal["full_source", "patch"]
    base_commit: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{40}$")] | None = None

    @model_validator(mode="after")
    def patch_base(self) -> Self:
        if self.form == "patch" and self.base_commit is None:
            raise ValueError("a patch requires its base commit")
        return self


class ResearchManifest(Contract):
    kind: Literal["research_manifest"] = "research_manifest"
    code: CodeSnapshot
    environment: Text
    dependencies: Text
    model_version: Text
    prompt_version: Text
    data_versions: tuple[UUID, ...] = Field(min_length=1, max_length=100)
    seeds: Texts
    method_version: Text
    protocol_version: Text
    scoring_version: Text
    resources: Texts
    snapshot_ref: UUID | None


ClaimClass = Literal[
    "association",
    "prediction",
    "local_causal",
    "constructible",
    "agi_mechanism_candidate",
    "agi_system_candidate",
]
REQUIRED_EVIDENCE: dict[str, frozenset[str]] = {
    "association": frozenset({"E1", "E2"}),
    "prediction": frozenset({"E3"}),
    "local_causal": frozenset({"E4"}),
    "constructible": frozenset({"E4", "E5"}),
    "agi_mechanism_candidate": frozenset({"E6"}),
    "agi_system_candidate": frozenset(
        {
            "E6",
            "interaction",
            "construction",
            "agi_criteria",
            "unseen_tasks",
            "resource_control",
            "independent_replication",
        }
    ),
}


class EvidenceProfile(Contract):
    kind: Literal["evidence_profile"] = "evidence_profile"
    claim_ref: UUID
    claim_version_ref: UUID | None = None  # Resolved by DARE when recording the profile.
    claim_class: ClaimClass
    scope: Text
    required: Texts
    independence: Text
    held_conditions: Texts
    comparisons: Texts
    supports: Text
    challenges: Text
    inconclusive: Text
    statistics: Text
    minimum_units: int = Field(strict=True, ge=1)

    @model_validator(mode="after")
    def minimum_evidence(self) -> Self:
        levels = set(self.required)
        if not REQUIRED_EVIDENCE[self.claim_class] <= levels or (
            self.claim_class == "agi_mechanism_candidate" and not levels & {"E3", "E4", "E5"}
        ):
            raise ValueError("claim class minimum evidence missing")
        return self


class ResearchFinding(Contract):
    kind: Literal["research_finding"] = "research_finding"
    finding_type: Literal["mechanism", "counterexample", "algorithm", "method", "data", "synthesis"]
    outcome: Literal["negative", "derived", "positive", "undetermined"]
    summary: Text
    claim_version_ref: UUID | None
    knowledge_version_ref: UUID | None
    analysis_ref: UUID | None
    novelty_search: Text
    value: Text
    limits: Texts
    reuse: Texts
    contributions: Texts
    # Public release remains exclusively owned by the publication aggregate.
    publication_ref: UUID | None = None
    cycle: CycleDecision | None = Field(default=None, exclude_if=lambda value: value is None)


Payload = Annotated[
    Program
    | ResearchUnit
    | MechanismHypothesis
    | ContextManifest
    | HypothesisReview
    | ExperimentPlan
    | ResearchManifest
    | EvidenceProfile
    | ResearchFinding,
    Field(discriminator="kind"),
]


class Link(Contract):
    role: Kind
    version_ref: UUID


# Each role names the linked record kind. All links are within one goal.
REQUIRED_LINKS: dict[str, set[str]] = {
    "program": set(),
    "research_unit": {"program"},
    "context_manifest": {"research_unit"},
    "mechanism_hypothesis": {"research_unit", "context_manifest"},
    "hypothesis_review": {"mechanism_hypothesis"},
    "experiment_plan": {"mechanism_hypothesis"},
    "evidence_profile": {"experiment_plan"},
    "research_manifest": {"experiment_plan", "evidence_profile"},
    "research_finding": {"research_unit"},
}


class ResearchDraft(Contract):
    schema_version: Literal["1.0.0"] = "1.0.0"
    goal_ref: UUID
    record_id: UUID
    source_refs: tuple[UUID, ...] = Field(max_length=100)
    links: tuple[Link, ...] = Field(default=(), max_length=100)
    payload: Payload

    @model_validator(mode="after")
    def requires_provenance(self) -> Self:
        if not self.source_refs and not (
            isinstance(self.payload, Program) and self.payload.goal_event_ref is not None
        ):
            raise ValueError("a material source or an exact Program root event is required")
        return self


class ManifestReceipt(Contract):
    actual_versions: Texts
    cost_units: Annotated[int, Field(strict=True, ge=0)] | Literal["unknown"]
    result: Text
    fault: Text | None
    source_refs: tuple[UUID, ...] = Field(min_length=1, max_length=100)
    counter_result: CounterResult | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
