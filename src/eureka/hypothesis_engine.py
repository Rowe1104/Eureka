"""Bounded offline discovery from visible integer observations. Pure proposal boundary."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from itertools import combinations
from typing import Final, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from eureka.dare.research_foundation import (
    Condition as Condition,
)
from eureka.dare.research_foundation import (
    Contract,
    Digest,
    DiscoveryBarrier,
    Features,
    HypothesisReview,
    Identifier,
    KnowledgeInput,
    MechanismHypothesis,
    Prediction,
    Text,
)
from eureka.dare.research_foundation import (
    Integer as Integer,
)
from eureka.proposer import ResearchProposer as ProposalPort

VERSION: Final = "integer-contrast@1"
STRUCTURE = "wp02-structure@1"


class Observation(Contract):
    features: Features
    value: Integer


class Observations(Contract):
    schema_version: Literal["wp02.observations.v1"]
    outcome: Identifier
    rows: tuple[Observation, ...] = Field(min_length=1, max_length=256)

    @property
    def scope(self) -> str:
        return f"Visible {self.outcome} under controlled variation of {', '.join(sorted(self.rows[0].features))}"

    @model_validator(mode="after")
    def same_variables(self) -> Self:
        if any(r.features.keys() != self.rows[0].features.keys() for r in self.rows):
            raise ValueError("inconsistent feature set")
        return self


class SourceRef(Contract):
    id: UUID
    version: Text
    sha256: Digest
    visibility: Literal["public", "restricted"]


class DiscoveryInput(Contract):
    observations: Observations
    goal_question: Text | None = None
    event_ref: UUID | None = None
    knowledge: tuple[KnowledgeInput, ...] = Field(default=(), max_length=32)
    conditions: tuple[Condition, ...] = Field(default=(), max_length=64)
    source_refs: tuple[SourceRef, ...] = Field(min_length=1, max_length=32)
    method: Literal["integer-contrast@1"] | None = VERSION
    max_rows: int = Field(default=256, strict=True, ge=1, le=256)
    known_cost: bool = Field(default=True, strict=True)
    # Canonical mechanism strings from authorized, exact knowledge/hypothesis versions.
    prior_rules: tuple[Text, ...] = Field(default=(), max_length=100)

    @model_validator(mode="after")
    def unique_ids(self) -> Self:
        if len({c.id for c in self.conditions}) != len(self.conditions):
            raise ValueError("duplicate condition id")
        if len({s.id for s in self.source_refs}) != len(self.source_refs):
            raise ValueError("duplicate source id")
        return self


@dataclass(frozen=True)
class Rule:
    """Integer-output affine rule on a single coordinate or a feature contrast."""

    terms: tuple[tuple[str, int], ...]
    scale: Fraction
    intercept: Fraction
    ceiling: int | None = None

    def predict(self, features: dict[str, int]) -> Fraction | None:
        if any(name not in features for name, _ in self.terms):
            return None
        coordinate = sum(features[k] * v for k, v in self.terms)
        if self.ceiling is not None:
            coordinate = min(coordinate, self.ceiling)
        return self.intercept + self.scale * coordinate

    def describe(self, outcome: str) -> str:
        if not self.terms:
            return f"{outcome} = {self.intercept}"
        if self.ceiling is not None:
            coordinate = " + ".join(f"{sign}*{name}" for name, sign in self.terms)
            return f"{outcome} = {self.intercept} + {self.scale}*min({coordinate}, {self.ceiling})"
        terms = " + ".join(f"{sign * self.scale}*{name}" for name, sign in self.terms)
        return f"{outcome} = {self.intercept} + {terms}"


def fit(rows: Sequence[Observation]) -> list[Rule]:
    anchor = rows[0]
    names = sorted(anchor.features)
    axes: list[tuple[tuple[str, int], ...]] = [((n, 1),) for n in names]
    axes.extend(((a, 1), (b, sign)) for a, b in combinations(names, 2) for sign in (1, -1))
    rules = [Rule((), Fraction(0), Fraction(anchor.value))]
    for terms in axes:
        origin = sum(anchor.features[n] * sign for n, sign in terms)
        for row in rows[1:]:
            dx = sum(row.features[n] * sign for n, sign in terms) - origin
            if dx:
                slope = Fraction(row.value - anchor.value, dx)
                if slope:
                    rules.append(Rule(terms, slope, anchor.value - slope * origin))
                break
    return [r for r in rules if all(r.predict(row.features) == row.value for row in rows)]


type ResearchProposer = ProposalPort[DiscoveryInput, tuple[Rule, ...]]


class ContrastProposer:
    version = VERSION

    def propose(self, context: DiscoveryInput) -> tuple[Rule, ...]:
        return tuple(fit(context.observations.rows[:2]))


def predictions(rule: Rule, conditions: Sequence[Condition]) -> dict[str, int]:
    result = {}
    for c in conditions:
        value = rule.predict(c.features)
        if value is not None and value.denominator == 1:
            result[c.id] = int(value)
    return result


class Candidate(Contract):
    payload: MechanismHypothesis
    source_refs: tuple[SourceRef, ...]
    effect: Literal["effect", "no_effect"] | None
    predictions: dict[str, int]
    alternative_predictions: tuple[dict[str, int], ...]
    falsifiers: dict[str, int]


class Attempt(Contract):
    candidate: Candidate
    reviews: tuple[HypothesisReview, ...]


class Result(Contract):
    question: Text
    status: Literal["candidate", "rejected", "waiting"]
    barrier: DiscoveryBarrier | None
    attempts: tuple[Attempt, ...] = ()
    candidate: Candidate | None = None


def barrier(category: str, reason: str, restart: str) -> DiscoveryBarrier:
    return DiscoveryBarrier.model_validate(
        dict(category=category, reason=reason, restart_condition=restart)
    )


def make_candidate(ctx: DiscoveryInput, rule: Rule, rivals: list[Rule]) -> Candidate:
    obs = ctx.observations
    anchor = obs.rows[0]
    primary = rule.describe(obs.outcome)
    reference = rule.predict(anchor.features)
    primary_values = predictions(rule, ctx.conditions)
    competitors = tuple(predictions(r, ctx.conditions) for r in rivals)
    falsifiers = {}
    for key, value in primary_values.items():
        for alternative in competitors:
            if key in alternative and alternative[key] != value:
                falsifiers[key] = alternative[key]
                break
    names = tuple(sorted(anchor.features))
    payload = MechanismHypothesis(
        mechanism=primary,
        inputs=names,
        states=("fixed coefficients across cases",),
        operations=(primary,),
        outputs=(obs.outcome,),
        measurable_properties=(obs.outcome,),
        scope=obs.scope,
        prediction=primary,
        alternatives=tuple(
            Prediction(explanation=r.describe(obs.outcome), prediction=r.describe(obs.outcome))
            for r in rivals
        ),
        falsifier=f"At a fixed input, an independently measured integer differing from {primary} refutes this exact rule.",
        interventions=tuple(f"Vary {name} separately" for name in names),
        held_conditions=("Keep the other inputs, program version and measurement procedure fixed",),
        independence="Repeat on separately acquired inputs and measurement",
        prior_difference="Unknown beyond the authorized versions",
        resources=("offline integer observations",),
        methods=(VERSION,),
    )
    effect: Literal["effect", "no_effect"] | None = None
    if len(primary_values) == len(ctx.conditions) and primary_values and reference is not None:
        control = next(iter(primary_values.values())) if len(primary_values) > 1 else reference
        effect = "effect" if any(v != control for v in primary_values.values()) else "no_effect"
    return Candidate(
        payload=payload,
        source_refs=ctx.source_refs,
        effect=effect,
        predictions=primary_values,
        alternative_predictions=competitors,
        falsifiers=falsifiers,
    )


def review(
    generator: str,
    reviewer: str,
    disposition: Literal["retain", "reject", "revise", "wait"],
    reason: str,
    rebuttal: str,
) -> HypothesisReview:
    return HypothesisReview(
        generator=generator,
        reviewer=reviewer,
        structure="closed typed candidate",
        sources="pinned visible source versions",
        discrimination="compare explicit functions under intervention",
        duplication="compared with supplied prior versions",
        feasibility="bounded integer observation method",
        rebuttal=rebuttal,
        disposition=disposition,
        reason=reason,
    )


def discover(context: DiscoveryInput, proposer: ResearchProposer | None = None) -> Result:
    from eureka.hypothesis_review import challenge

    ctx = context
    obs = ctx.observations
    names = sorted(obs.rows[0].features)
    question = f"How does {obs.outcome} respond to independent variation of {', '.join(names)}?"

    def waiting(problem: DiscoveryBarrier) -> Result:
        return Result(question=question, status="waiting", barrier=problem)

    if not ctx.known_cost:
        return waiting(
            barrier(
                "resource_authorization",
                "Actual cost is unknown",
                "Reconcile the cost receipt before starting a new discovery run",
            )
        )
    if len(obs.rows) > ctx.max_rows:
        return waiting(
            barrier(
                "resource_authorization",
                "Visible observation count exceeds the authorized limit",
                "Select fewer observations or approve sufficient exposure",
            )
        )
    if ctx.method is None:
        return waiting(
            barrier(
                "missing_method",
                "No approved observation method",
                "Supply an approved method version",
            )
        )
    if len({tuple(sorted(row.features.items())) for row in obs.rows}) < 2:
        return waiting(
            barrier(
                "unobservable",
                "No varying input observed",
                "Supply measurements at distinct inputs",
            )
        )
    provider = proposer or ContrastProposer()
    rules = provider.propose(ctx)
    if (
        not rules
        or len(rules) > 65
        or any(
            not isinstance(r, Rule)
            or r.ceiling is not None
            or len(r.terms) > 2
            or not all(n in names and sign in (-1, 1) for n, sign in r.terms)
            or len({n for n, _ in r.terms}) != len(r.terms)
            or (not r.terms and r.scale != 0)
            or (r.terms and r.scale == 0)
            for r in rules
        )
    ):
        return waiting(
            barrier(
                "unidentifiable",
                "Proposer returned no applicable bounded rule",
                "Collect contrasting observations",
            )
        )
    exact = fit(obs.rows)
    attempts = []
    initial = rules[0]
    for rule in dict.fromkeys([initial, *exact[:1]]):
        null = Rule((), Fraction(0), Fraction(obs.rows[0].value))
        if not rule.terms:
            feature = next(
                n for n in names if any(r.features[n] != obs.rows[0].features[n] for r in obs.rows)
            )
            competitors = [
                Rule(
                    ((feature, 1),),
                    Fraction(1),
                    Fraction(obs.rows[0].value - obs.rows[0].features[feature]),
                )
            ]
        else:
            competitors = [null]
            # Capacity-limited response competes with linear gain beyond the observed range.
            upper = max(sum(row.features[n] * s for n, s in rule.terms) for row in obs.rows)
            competitors.append(Rule(rule.terms, rule.scale, rule.intercept, ceiling=upper))
            competitors.extend(
                r for r in exact if r not in (rule, null) and len(r.terms) <= len(rule.terms)
            )
        candidate = make_candidate(ctx, rule, competitors[:8])
        problem = challenge(ctx, rule, candidate)
        revise = problem is not None and bool(exact) and rule != exact[0]
        duplicate = candidate.payload.mechanism in ctx.prior_rules or any(
            item.scope == candidate.payload.scope and item.summary == candidate.payload.mechanism
            for item in ctx.knowledge
        )
        if duplicate:
            problem = barrier(
                "existing_research",
                "This rule already exists in the authorized prior versions",
                "Supply a materially different prediction or scope",
            )
        disposition: Literal["retain", "revise", "reject"] = (
            "reject" if duplicate else "revise" if revise else "reject" if problem else "retain"
        )
        audits = (
            review(
                provider.version,
                STRUCTURE,
                "reject" if duplicate else "retain",
                "Duplicate mechanism"
                if duplicate
                else "Typed inputs, references and discriminating rules validated",
                candidate.payload.falsifier,
            ),
            review(
                provider.version,
                "independent-contrast-audit@1",
                disposition,
                problem.reason
                if problem
                else "Rule survives visible counterexamples and confounding checks",
                problem.restart_condition if problem else candidate.payload.falsifier,
            ),
        )
        attempts.append(Attempt(candidate=candidate, reviews=audits))
        if not problem:
            return Result(
                question=question,
                status="candidate",
                candidate=candidate,
                attempts=tuple(attempts),
                barrier=None,
            )
        if not revise:
            return Result(
                question=question, status="rejected", attempts=tuple(attempts), barrier=problem
            )
    raise RuntimeError("discovery exhausted without a disposition")
