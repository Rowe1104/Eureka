"""Deterministic claim lifecycle, ancestry acyclicity, and scientific judgment rules."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from graphlib import CycleError, TopologicalSorter
from typing import Any
from uuid import UUID

from eureka.dare.domain.authority import Rejected


class LeadState(StrEnum):
    CANDIDATE = "candidate"
    INVESTIGATING = "investigating"
    CONTINUED = "continued"
    DEFERRED = "deferred"
    ARCHIVED = "archived"


class LeadDisposition(StrEnum):
    INITIAL = "initial"
    INVESTIGATE = "investigate"
    CONTINUE = "continue"
    DEFER = "defer"
    ARCHIVE = "archive"
    REOPEN = "reopen"


class Assessment(StrEnum):
    SUPPORTS = "supports"
    CHALLENGES = "challenges"
    INCONCLUSIVE = "inconclusive"


class JudgmentDisposition(StrEnum):
    CONTINUE = "continue"
    ARCHIVE = "archive"
    DEFER = "defer"
    REOPEN = "reopen"


class AnalysisMode(StrEnum):
    PREREGISTERED = "preregistered"
    POST_HOC = "post_hoc"


class ClaimRelationKind(StrEnum):
    COMPETES = "competes"
    COMPATIBLE = "compatible"
    EQUIVALENT = "equivalent"
    CHALLENGES = "challenges"
    DERIVES_FROM = "derives_from"
    SYNTHESIZES = "synthesizes"


ANCESTRY_RELATIONS = frozenset(
    {
        ClaimRelationKind.DERIVES_FROM,
        ClaimRelationKind.SYNTHESIZES,
    }
)


class RecordKind(StrEnum):
    ARTIFACT = "artifact"
    OBSERVATION = "observation"
    ANALYSIS = "analysis"
    SNAPSHOT = "snapshot"
    VALIDATION = "validation"
    REVIEW = "review"
    RUN = "run"
    CONDITION = "condition"
    SCHEMA = "schema"
    POLICY = "policy"
    RECEIPT = "receipt"
    EVENT = "event"
    CONTEXT = "context"
    PROPOSAL = "proposal"
    PUBLICATION = "publication"
    OTHER = "other"


class ProvenanceKind(StrEnum):
    DERIVED_FROM = "derived_from"
    RECOMPUTES = "recomputes"
    REPLICATES = "replicates"
    CHALLENGES = "challenges"
    SUPPORTS = "supports"
    SUPERSEDES = "supersedes"
    REOPENS = "reopens"
    SUMMARIZES = "summarizes"
    VALIDATES = "validates"
    EVIDENCE_FOR = "evidence_for"


class Visibility(StrEnum):
    PUBLIC = "public"
    RESTRICTED = "restricted"
    HIDDEN = "hidden"


_LEAD_TRANSITIONS: dict[tuple[LeadState, LeadDisposition], LeadState] = {
    (LeadState.CANDIDATE, LeadDisposition.INVESTIGATE): LeadState.INVESTIGATING,
    (LeadState.CANDIDATE, LeadDisposition.CONTINUE): LeadState.CONTINUED,
    (LeadState.CANDIDATE, LeadDisposition.DEFER): LeadState.DEFERRED,
    (LeadState.CANDIDATE, LeadDisposition.ARCHIVE): LeadState.ARCHIVED,
    (LeadState.INVESTIGATING, LeadDisposition.CONTINUE): LeadState.CONTINUED,
    (LeadState.INVESTIGATING, LeadDisposition.DEFER): LeadState.DEFERRED,
    (LeadState.INVESTIGATING, LeadDisposition.ARCHIVE): LeadState.ARCHIVED,
    (LeadState.CONTINUED, LeadDisposition.INVESTIGATE): LeadState.INVESTIGATING,
    (LeadState.CONTINUED, LeadDisposition.CONTINUE): LeadState.CONTINUED,
    (LeadState.CONTINUED, LeadDisposition.DEFER): LeadState.DEFERRED,
    (LeadState.CONTINUED, LeadDisposition.ARCHIVE): LeadState.ARCHIVED,
    (LeadState.DEFERRED, LeadDisposition.REOPEN): LeadState.INVESTIGATING,
    (LeadState.ARCHIVED, LeadDisposition.REOPEN): LeadState.INVESTIGATING,
}


def _non_empty(text: str, limit: int = 4096) -> bool:
    return isinstance(text, str) and 0 < len(text.strip()) <= limit


def _clean_items(
    values: tuple[str, ...], *, limit: int = 100, item_limit: int = 256
) -> tuple[str, ...]:
    if len(values) > limit:
        raise Rejected("invalid_claim")
    cleaned = tuple(v.strip() for v in values)
    if any(not 0 < len(v) <= item_limit for v in cleaned) or len(set(cleaned)) != len(cleaned):
        raise Rejected("invalid_claim")
    return cleaned


def lead_transition(
    current: LeadState,
    disposition: LeadDisposition,
    *,
    discriminator: str,
    reason: str,
    reopen_conditions: tuple[str, ...] = (),
    reopens_rev: int | None = None,
    satisfied_conditions: tuple[str, ...] = (),
    existing_reopen_conditions: tuple[str, ...] = (),
    has_new_sources: bool = False,
) -> LeadState:
    """Validate lead lifecycle transitions and required scientific/disposition fields."""
    target = _LEAD_TRANSITIONS.get((current, disposition))
    if target is None:
        raise Rejected("illegal_lead_transition")
    if not _non_empty(reason):
        raise Rejected("missing_reason")
    if disposition == LeadDisposition.CONTINUE and not _non_empty(discriminator):
        raise Rejected("missing_discriminator")
    if disposition == LeadDisposition.DEFER:
        conditions = _clean_items(reopen_conditions)
        if not conditions:
            raise Rejected("missing_reopen_conditions")
    if disposition == LeadDisposition.REOPEN:
        if reopens_rev is None or not has_new_sources:
            raise Rejected("reopen_condition_unmet")
        required = {c.strip() for c in existing_reopen_conditions if c.strip()}
        provided = {c.strip() for c in satisfied_conditions if c.strip()}
        if required and not required <= provided:
            raise Rejected("reopen_condition_unmet")
    elif reopens_rev is not None:
        raise Rejected("illegal_lead_transition")
    return target


def validate_ancestry_acyclic(
    existing_edges: Iterable[tuple[UUID, UUID]],
    new_edges: Iterable[tuple[UUID, UUID]],
) -> None:
    """Ensure derives_from / synthesizes ancestry remains strictly acyclic with no self-loops."""
    graph: TopologicalSorter[UUID] = TopologicalSorter()
    for child, parent in (*existing_edges, *new_edges):
        if child == parent:
            raise Rejected("cyclic_claim_ancestry")
        graph.add(child, parent)
    try:
        graph.prepare()
    except CycleError as exc:
        raise Rejected("cyclic_claim_ancestry") from exc


@dataclass(frozen=True)
class ClaimDraft:
    goal_id: UUID
    family_ref: UUID
    statement: str
    prediction: str
    scope: str
    alternative: str
    discriminator: str
    reason: str
    source_refs: tuple[UUID, ...]
    origin_proposal_id: UUID | None = None
    first_seen_at: datetime | None = None
    visibility: Visibility = Visibility.PUBLIC

    def validate(self) -> None:
        if not (
            _non_empty(self.statement)
            and _non_empty(self.prediction)
            and _non_empty(self.scope)
            and _non_empty(self.alternative)
            and _non_empty(self.reason)
            and len(self.discriminator) <= 4096
        ):
            raise Rejected("invalid_claim")
        if not 1 <= len(self.source_refs) <= 100 or len(set(self.source_refs)) != len(
            self.source_refs
        ):
            raise Rejected("invalid_sources")
        if self.first_seen_at is not None and self.first_seen_at.utcoffset() is None:
            raise Rejected("invalid_claim")
        if self.visibility not in tuple(Visibility):
            raise Rejected("invalid_claim")


@dataclass(frozen=True)
class ClaimRevisionSpec:
    disposition: LeadDisposition
    statement: str
    prediction: str
    scope: str
    alternative: str
    discriminator: str
    reason: str
    source_refs: tuple[UUID, ...]
    reopen_conditions: tuple[str, ...] = ()
    counter_evidence_refs: tuple[UUID, ...] = ()
    analysis_id: UUID | None = None
    reopens_rev: int | None = None
    satisfied_conditions: tuple[str, ...] = ()
    visibility: Visibility = Visibility.PUBLIC

    def validate(self) -> None:
        if not (
            _non_empty(self.statement)
            and _non_empty(self.prediction)
            and _non_empty(self.scope)
            and _non_empty(self.alternative)
            and _non_empty(self.reason)
            and len(self.discriminator) <= 4096
        ):
            raise Rejected("invalid_claim")
        if not 1 <= len(self.source_refs) <= 100 or len(set(self.source_refs)) != len(
            self.source_refs
        ):
            raise Rejected("invalid_sources")
        if len(self.counter_evidence_refs) > 100 or len(set(self.counter_evidence_refs)) != len(
            self.counter_evidence_refs
        ):
            raise Rejected("invalid_sources")
        _clean_items(self.reopen_conditions)
        _clean_items(self.satisfied_conditions)
        if self.visibility not in tuple(Visibility):
            raise Rejected("invalid_claim")


@dataclass(frozen=True)
class ClaimRelationSpec:
    family_ref: UUID
    kind: ClaimRelationKind
    from_lead_id: UUID
    from_rev: int
    to_lead_id: UUID
    to_rev: int
    reason: str
    source_refs: tuple[UUID, ...]
    proposal_id: UUID | None = None
    analysis_id: UUID | None = None
    visibility: Visibility = Visibility.PUBLIC

    def validate(self) -> None:
        if self.kind not in tuple(ClaimRelationKind):
            raise Rejected("invalid_relation")
        if self.from_lead_id == self.to_lead_id:
            raise Rejected("cyclic_claim_ancestry")
        if self.from_rev < 1 or self.to_rev < 1 or not _non_empty(self.reason):
            raise Rejected("invalid_relation")
        if len(self.source_refs) > 100 or len(set(self.source_refs)) != len(self.source_refs):
            raise Rejected("invalid_sources")


@dataclass(frozen=True)
class ConflictSpec:
    lead_id: UUID
    lead_rev: int
    source_refs: tuple[UUID, ...]
    alternative: str
    discriminator: str
    reason: str
    analysis_id: UUID | None = None
    rule_version: str = "conflict@1"
    visibility: Visibility = Visibility.PUBLIC

    def validate(self) -> None:
        if self.lead_rev < 1 or not (
            _non_empty(self.alternative)
            and _non_empty(self.discriminator)
            and _non_empty(self.reason)
            and _non_empty(self.rule_version, 128)
        ):
            raise Rejected("invalid_conflict")
        if not 1 <= len(self.source_refs) <= 100 or len(set(self.source_refs)) != len(
            self.source_refs
        ):
            raise Rejected("invalid_sources")


@dataclass(frozen=True)
class ParentRevision:
    lead_id: UUID
    expected_rev: int


@dataclass(frozen=True)
class SynthesisSpec:
    goal_id: UUID
    family_ref: UUID
    parents: tuple[ParentRevision, ...]
    analysis_id: UUID
    source_refs: tuple[UUID, ...]
    counter_evidence_refs: tuple[UUID, ...]
    scope: str
    reason: str
    statement: str = ""
    new_prediction: str | None = None
    discriminator: str = ""
    rule_version: str = "synthesis@1"
    visibility: Visibility = Visibility.PUBLIC

    def validate(self) -> None:
        if len(self.parents) < 2 or len({p.lead_id for p in self.parents}) != len(self.parents):
            raise Rejected("invalid_synthesis")
        if any(p.expected_rev < 1 for p in self.parents):
            raise Rejected("invalid_synthesis")
        if not (
            _non_empty(self.scope)
            and _non_empty(self.reason)
            and _non_empty(self.rule_version, 128)
        ):
            raise Rejected("invalid_synthesis")
        if not 1 <= len(self.source_refs) <= 100 or len(set(self.source_refs)) != len(
            self.source_refs
        ):
            raise Rejected("invalid_sources")
        if len(self.counter_evidence_refs) > 100 or len(set(self.counter_evidence_refs)) != len(
            self.counter_evidence_refs
        ):
            raise Rejected("invalid_sources")
        if self.new_prediction is not None:
            if not (
                _non_empty(self.statement)
                and _non_empty(self.new_prediction)
                and _non_empty(self.discriminator)
            ):
                raise Rejected("missing_discriminator")


@dataclass(frozen=True)
class JudgmentSpec:
    claim_ref: UUID
    analysis_ref: UUID
    snapshot_ref: UUID
    criteria_ref: str
    source_refs: tuple[UUID, ...]
    base_version: int
    assessment: Assessment
    disposition: JudgmentDisposition
    analysis_mode: AnalysisMode
    reason: str
    alternative: str
    next_question: str
    scope: str
    independent_units: int
    unit_definition_ref: str
    cost_units: int
    missing_conditions: tuple[str, ...]
    previous_judgment_ref: UUID | None = None
    visibility: Visibility = Visibility.PUBLIC
    satisfied_reopen_conditions: tuple[str, ...] = ()

    def validate(self, analysis_meta: dict[str, Any] | None = None) -> None:
        if (
            self.base_version < 0
            or self.independent_units < 0
            or self.cost_units < 0
            or not _non_empty(self.criteria_ref, 128)
            or not _non_empty(self.unit_definition_ref, 128)
            or not _non_empty(self.reason)
            or not _non_empty(self.alternative)
            or not _non_empty(self.next_question)
            or not _non_empty(self.scope)
        ):
            raise Rejected("schema_invalid")
        if not 1 <= len(self.source_refs) <= 100 or len(set(self.source_refs)) != len(
            self.source_refs
        ):
            raise Rejected("schema_invalid")
        _clean_items(self.missing_conditions)
        _clean_items(self.satisfied_reopen_conditions)
        if self.base_version == 0 and self.previous_judgment_ref is not None:
            raise Rejected("schema_invalid")
        if self.base_version >= 1 and self.previous_judgment_ref is None:
            raise Rejected("schema_invalid")
        if self.assessment == Assessment.SUPPORTS and self.missing_conditions:
            raise Rejected("incomparable_conditions")
        if (
            self.analysis_mode == AnalysisMode.PREREGISTERED
            and self.assessment == Assessment.SUPPORTS
            and self.independent_units < 1
        ):
            raise Rejected("independence_unmet")
        if analysis_meta is not None:
            mode = analysis_meta.get("mode")
            if self.analysis_mode == AnalysisMode.PREREGISTERED and mode != "formal":
                raise Rejected("invalid_analysis_mode")
            if mode == "recompute" and self.independent_units != 0:
                raise Rejected("independence_unmet")
            new_units = analysis_meta.get("new_units")
            if isinstance(new_units, int) and self.independent_units > new_units:
                raise Rejected("independence_unmet")
            incomparable = analysis_meta.get("incomparable_count")
            included = analysis_meta.get("included")
            if (
                self.assessment == Assessment.SUPPORTS
                and isinstance(incomparable, int)
                and incomparable > 0
                and isinstance(included, int)
                and included == 0
            ):
                raise Rejected("incomparable_conditions")
            verdict = analysis_meta.get("verdict")
            if (
                self.analysis_mode == AnalysisMode.PREREGISTERED
                and self.assessment == Assessment.SUPPORTS
                and verdict in ("insufficient", "challenge")
            ):
                raise Rejected("independence_unmet")


@dataclass(frozen=True)
class KnowledgeSpec:
    claim_id: UUID
    summary: str
    scope: str
    source_refs: tuple[UUID, ...]
    judgment_id: UUID | None = None
    knowledge_id: UUID | None = None
    expected_rev: int = 0
    visibility: Visibility = Visibility.PUBLIC

    def validate(self) -> None:
        if not (_non_empty(self.summary) and _non_empty(self.scope)):
            raise Rejected("invalid_knowledge")
        if len(self.source_refs) > 100 or len(set(self.source_refs)) != len(self.source_refs):
            raise Rejected("invalid_sources")
        if self.expected_rev < 0 or (self.knowledge_id is None and self.expected_rev != 0):
            raise Rejected("version_conflict")


@dataclass(frozen=True)
class ClaimRevisionView:
    lead_id: UUID
    rev: int
    version_ref: UUID
    state: LeadState
    disposition: LeadDisposition
    statement: str
    prediction: str
    scope: str
    alternative: str
    discriminator: str
    reason: str
    reopen_conditions: tuple[str, ...]
    counter_evidence_refs: tuple[UUID, ...]
    source_refs: tuple[UUID, ...]
    analysis_id: UUID | None
    reopens_rev: int | None
    recorded_at: datetime
    visibility: Visibility


@dataclass(frozen=True)
class ClaimRelationView:
    id: UUID
    family_ref: UUID
    kind: ClaimRelationKind
    from_lead_id: UUID
    from_rev: int
    to_lead_id: UUID
    to_rev: int
    reason: str
    source_refs: tuple[UUID, ...]
    analysis_id: UUID | None
    recorded_at: datetime


@dataclass(frozen=True)
class ConflictView:
    id: UUID
    lead_id: UUID
    lead_rev: int
    version_ref: UUID
    analysis_id: UUID | None
    source_refs: tuple[UUID, ...]
    alternative: str
    discriminator: str
    reason: str
    recorded_at: datetime


@dataclass(frozen=True)
class SynthesisReceipt:
    event_id: UUID
    relation_ids: tuple[UUID, ...]
    synthesized_claim_id: UUID | None
    synthesis_dispatchable: bool
    independent_units: int


@dataclass(frozen=True)
class JudgmentView:
    judgment_ref: UUID
    version: int
    recorded_at: datetime
    record: JudgmentSpec

    def to_arp(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "claim_ref": str(self.record.claim_ref),
            "analysis_ref": str(self.record.analysis_ref),
            "snapshot_ref": str(self.record.snapshot_ref),
            "criteria_ref": self.record.criteria_ref,
            "source_refs": [str(ref) for ref in self.record.source_refs],
            "base_version": self.record.base_version,
            "assessment": str(self.record.assessment),
            "disposition": str(self.record.disposition),
            "analysis_mode": str(self.record.analysis_mode),
            "reason": self.record.reason,
            "alternative": self.record.alternative,
            "next_question": self.record.next_question,
            "scope": self.record.scope,
            "independent_units": self.record.independent_units,
            "unit_definition_ref": self.record.unit_definition_ref,
            "cost_units": self.record.cost_units,
            "missing_conditions": list(self.record.missing_conditions),
        }
        if self.record.previous_judgment_ref is not None:
            payload["previous_judgment_ref"] = str(self.record.previous_judgment_ref)
        return {
            "judgment_ref": str(self.judgment_ref),
            "record": payload,
            "recorded_at": self.recorded_at.isoformat(),
            "version": self.version,
        }


@dataclass(frozen=True)
class KnowledgeItemView:
    revision_ref: UUID
    knowledge_id: UUID
    rev: int
    claim_ref: UUID
    summary: str
    source_refs: tuple[UUID, ...]
    first_observed_at: datetime
    scope: str

    def to_arp(self) -> dict[str, Any]:
        return {
            "revision_ref": str(self.revision_ref),
            "claim_ref": str(self.claim_ref),
            "summary": self.summary,
            "source_refs": [str(ref) for ref in self.source_refs],
            "first_observed_at": self.first_observed_at.isoformat(),
            "scope": self.scope,
        }


@dataclass(frozen=True)
class RecordViewData:
    ref: UUID
    kind: RecordKind
    version: str
    sha256: str
    recorded_at: datetime
    source_refs: tuple[UUID, ...]
    authorized_content: str | None = None

    def to_arp(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "ref": str(self.ref),
            "kind": str(self.kind),
            "version": self.version,
            "sha256": self.sha256,
            "recorded_at": self.recorded_at.isoformat(),
            "source_refs": [str(ref) for ref in self.source_refs],
        }
        if self.authorized_content:
            data["authorized_content"] = self.authorized_content
        return data


@dataclass(frozen=True)
class EvidenceGraphSummary:
    lead_id: UUID
    goal_id: UUID
    family_ref: UUID
    first_seen_at: datetime
    current_rev: int
    current_state: LeadState
    current_judgment_version: int
    revisions: tuple[ClaimRevisionView, ...]
    relations: tuple[ClaimRelationView, ...]
    conflicts: tuple[ConflictView, ...]
    judgments: tuple[JudgmentView, ...]
    independent_units: int
