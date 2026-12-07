"""Private composition root for bounded discovery over authorized immutable source versions."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Annotated, Literal
from uuid import UUID, uuid5

from psycopg import Connection
from pydantic import Field, ValidationError

from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.domain.materials import MaterialObject
from eureka.dare.foundation_refs import (
    ancestors,
    checked_sources,
    discovery_knowledge,
    discovery_method,
    readable,
)
from eureka.dare.postgres import _authorize, _clock, _digest, _one, _retry_contention
from eureka.dare.postgres_research_foundation import PostgresResearchFoundation
from eureka.dare.research_foundation import (
    ContextManifest,
    Contract,
    Discovery,
    Forecast,
    Link,
    Payload,
    Program,
    ResearchDraft,
    ResearchUnit,
)
from eureka.hypothesis_engine import (
    VERSION,
    Condition,
    DiscoveryInput,
    Integer,
    Observation,
    Observations,
    SourceRef,
    discover,
)


class DiscoveryRequest(Contract):
    goal: UUID
    event_ref: UUID | None = None
    sources: tuple[UUID, ...] = Field(min_length=1, max_length=16)
    counterexample_refs: tuple[UUID, ...] = Field(default=(), max_length=16)
    knowledge_versions: tuple[UUID, ...] = Field(default=(), max_length=32)
    conditions: tuple[Condition, ...] = Field(default=(), max_length=64)
    method_ref: UUID | None = None
    max_rows: Annotated[int, Field(strict=True, ge=1, le=256)] = 256
    cost_state: Literal["local_zero", "unknown"] = "local_zero"


class _PairedObservation(Contract):
    """Adapter for the private host's existing public, two-row observation material."""

    previous: Integer
    current: Integer
    previous_score: Integer
    current_score: Integer
    previous_config: str = Field(min_length=1, max_length=64)
    current_config: str = Field(min_length=1, max_length=64)


def _parse(raw: str) -> Observations:
    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        if len(dict(pairs)) != len(pairs):
            raise ValueError("duplicate field")
        return dict(pairs)

    try:
        data = json.loads(raw, object_pairs_hook=unique)
        if not isinstance(data, dict):
            raise ValueError("observation object required")
        if "schema_version" in data:
            return Observations.model_validate(data)
        pair = _PairedObservation.model_validate(data)
        if pair.previous_config == "unknown" or pair.previous_config != pair.current_config:
            raise Rejected("incomparable_observation_versions")
        return Observations(
            schema_version="wp02.observations.v1",
            outcome="score",
            rows=(
                Observation(features={"input": pair.previous}, value=pair.previous_score),
                Observation(features={"input": pair.current}, value=pair.current_score),
            ),
        )
    except (ValueError, RecursionError):
        raise Rejected("invalid_visible_observations") from None


class _VersionCommands(PostgresResearchFoundation):
    """Host-scoped WP-01 commands inside one project-locked discovery transaction."""

    def __init__(self, db: Connection) -> None:
        self.db = db

    @contextmanager
    def _transaction(self, project: UUID, actor: UUID | None) -> Iterator[Connection]:
        with self.db.transaction():
            yield self.db


class DiscoveryHost(PostgresResearchFoundation):
    def _objects(
        self, ctx: CommandContext, spec: DiscoveryRequest
    ) -> tuple[list[SourceRef], list[MaterialObject]]:
        with self._authorized(ctx, Scope.RESEARCH_READ) as (db, _, grant):
            sources = [SourceRef.model_validate(s) for s in checked_sources(db, ctx, spec.sources)]
            if len(sources) != len(spec.sources):
                raise Rejected("duplicate_reference")
            objects = []
            for s in sources:
                row = _one(
                    db.execute(
                        """SELECT a.id,coalesce(r.physical_version,a.object_version),a.sha256,
                    a.byte_length,a.media_type,a.schema_id FROM artifact_version a
                    JOIN material_schema m ON (m.project_id,m.id)=(a.project_id,a.schema_id)
                    LEFT JOIN restored_object r ON (r.project_id,r.id)=(a.project_id,a.id)
                    WHERE (a.project_id,a.id)=(%s,%s) AND m.kind='structured_observation'
                    AND EXISTS (SELECT FROM planned_window w WHERE
                    (w.project_id,w.goal_id,w.source_id)=(a.project_id,%s,a.id))""",
                        (ctx.project, s.id, spec.goal),
                    )
                )
                objects.append(MaterialObject(*row))
            if sum(o.length for o in objects) > 131072:
                raise Rejected("discovery_material_limit")
            _authorize(db, ctx, grant, Scope.RESEARCH_READ)
        return sources, objects

    def run(self, ctx: CommandContext, spec: DiscoveryRequest) -> UUID:
        if not set(spec.counterexample_refs) <= set(spec.sources) or len(
            set(spec.counterexample_refs)
        ) != len(spec.counterexample_refs):
            raise Rejected("invalid_counterexample_reference")
        sources, objects = self._objects(ctx, spec)
        # Present selected counterexamples after the primary observations to challenge the initial fit.
        materials = [
            _parse(self.store.read(ctx.project, obj))
            for obj in sorted(objects, key=lambda o: o.id in spec.counterexample_refs)
        ]
        if len({m.outcome for m in materials}) != 1:
            raise Rejected("incompatible_observations")
        try:
            observations = Observations(
                schema_version="wp02.observations.v1",
                outcome=materials[0].outcome,
                rows=tuple(row for m in materials for row in m.rows),
            )
        except ValidationError:
            raise Rejected("invalid_visible_observations") from None
        return self._submit(ctx, spec, tuple(sources), observations)

    @_retry_contention
    def _submit(
        self,
        ctx: CommandContext,
        spec: DiscoveryRequest,
        sources: tuple[SourceRef, ...],
        obs: Observations,
    ) -> UUID:
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, _, grant):
            _authorize(db, ctx, grant, Scope.RESEARCH_READ)
            if [s.model_dump(mode="json") for s in sources] != checked_sources(
                db, ctx, spec.sources
            ):
                raise Rejected("source_version_mismatch")
            knowledge, knowledge_sources = discovery_knowledge(
                db, ctx, spec.goal, spec.knowledge_versions
            )
            # Command identity is actor-scoped. The immutable context version is the batch receipt.
            run = uuid5(ctx.actor, str(ctx.command_id))
            request = _digest(
                [
                    VERSION,
                    spec.model_dump(mode="json"),
                    [s.model_dump(mode="json") for s in sources],
                ]
            )
            old = db.execute(
                """SELECT version_ref,payload FROM research_version WHERE
                (project_id,kind,record_id)=(%s,'context_manifest',%s) AND revision=1""",
                (ctx.project, uuid5(run, "context")),
            ).fetchone()
            if old:
                if old[1].get("discovery", {}).get("request_sha256") != request:
                    raise Rejected("command_conflict")
                withdrawn, ids = ancestors(db, ctx.project, old[0])
                checked_sources(db, ctx, ids)
                if withdrawn:
                    raise Rejected("withdrawn_reference")
                _authorize(db, ctx, grant, Scope.RESEARCH_READ)
                return UUID(str(old[0]))
            event, title = _one(
                db.execute(
                    "SELECT created_event,question FROM research_goal WHERE (project_id,id)=(%s,%s)",
                    (ctx.project, spec.goal),
                )
            )
            prior_links: list[Link] = []
            known: list[str] = []
            # Compare retained rules over the same input scope, preserving exact prior versions.
            for ref, mechanism in db.execute(
                """SELECT h.version_ref,v.payload->>'mechanism' FROM research_version v
                JOIN research_version h ON (h.project_id,h.goal_ref,h.kind)=(v.project_id,v.goal_ref,'hypothesis_review')
                AND h.links @> jsonb_build_array(jsonb_build_object('role','mechanism_hypothesis','version_ref',v.version_ref))
                WHERE (v.project_id,v.goal_ref,v.kind)=(%s,%s,'mechanism_hypothesis')
                AND v.payload->>'scope'=%s AND h.payload->>'reviewer'='independent-contrast-audit@1'
                AND h.payload->>'disposition'='retain'
                ORDER BY v.recorded_at,v.version_ref""",
                (
                    ctx.project,
                    spec.goal,
                    obs.scope,
                ),
            ):
                withdrawn, ids = ancestors(db, ctx.project, ref)
                if not withdrawn and readable(db, ctx, ids):
                    if len(known) >= 100 or len(prior_links) >= 98:
                        raise Rejected("discovery_context_limit")
                    known.append(mechanism)
                    prior_links.append(Link(role="hypothesis_review", version_ref=ref))
            method = discovery_method(db, ctx.project, spec.goal, spec.method_ref)
            data = DiscoveryInput(
                goal_question=title,
                event_ref=spec.event_ref or event,
                observations=obs,
                knowledge=tuple(knowledge),
                conditions=spec.conditions,
                source_refs=sources,
                method=VERSION if method else None,
                max_rows=spec.max_rows,
                known_cost=spec.cost_state == "local_zero",
                prior_rules=tuple(known),
            )
            result = discover(data)
            commands = _VersionCommands(db)
            source_ids = tuple(dict.fromkeys([*spec.sources, *knowledge_sources]))

            def write(
                label: str,
                payload: Payload,
                links: tuple[Link, ...] = (),
                *,
                stable: UUID | None = None,
                revision: int = 1,
                sources_for_record: tuple[UUID, ...] = source_ids,
            ) -> Link:
                draft = ResearchDraft(
                    goal_ref=spec.goal,
                    record_id=stable or uuid5(run, label),
                    source_refs=sources_for_record,
                    links=links,
                    payload=payload,
                )
                version = commands.record_research_version(
                    replace(ctx, command_id=uuid5(run, label), expected_version=revision - 1), draft
                )
                return Link(role=payload.kind, version_ref=version)

            program_row = db.execute(
                """SELECT version_ref FROM research_version WHERE
                (project_id,goal_ref,kind)=(%s,%s,'program') ORDER BY revision DESC LIMIT 1""",
                (ctx.project, spec.goal),
            ).fetchone()
            program = (
                Link(role="program", version_ref=program_row[0])
                if program_row
                else write(
                    "program",
                    Program(scope=title, category="primary", account_refs=(), goal_event_ref=event),
                    stable=spec.goal,
                    sources_for_record=(),
                )
            )
            unit = write(
                "unit",
                ResearchUnit(
                    question=result.question,
                    phenomenon=f"{len(obs.rows)} visible integer measurements of {obs.outcome}",
                ),
                (program,),
            )
            manifest = write(
                "context",
                ContextManifest(
                    event_ref=spec.event_ref or event,
                    retrieved_at=_clock(db),
                    query=title,
                    counterexamples=tuple(
                        [str(ref) for ref in spec.counterexample_refs]
                        + [
                            a.reviews[-1].reason
                            for a in result.attempts
                            if a.reviews[-1].disposition in ("revise", "reject")
                        ]
                    ),
                    inclusion="Exact authorized goal observation versions and selected knowledge revisions",
                    exclusion="Unselected, hidden and retracted inputs excluded",
                    visible_summary=f"{obs.outcome} from {len(obs.rows)} rows; {len(spec.conditions)} query conditions",
                    exposure=f"{len(sources)} source versions, {len(obs.rows)} rows, {len(known)} prior descriptions",
                    limit=spec.max_rows,
                    discovery=Discovery(
                        engine_version=VERSION,
                        actual_cost=0 if data.known_cost else None,
                        status=result.status,
                        barrier=result.barrier,
                        knowledge_versions=spec.knowledge_versions,
                        request_sha256=request,
                        method_ref=spec.method_ref if method else None,
                        conditions=spec.conditions,
                    ),
                ),
                (unit, *prior_links),
            )
            for i, attempt in enumerate(result.attempts, 1):
                c = attempt.candidate
                forecast = Forecast(
                    effect=c.effect,
                    predictions=c.predictions,
                    alternative_predictions=c.alternative_predictions,
                    falsifiers=c.falsifiers,
                )
                hyp = write(
                    f"hypothesis/{i}",
                    c.payload.model_copy(update={"forecast": forecast}),
                    (unit, manifest),
                    stable=uuid5(run, "hypothesis"),
                    revision=i,
                )
                for j, audit in enumerate(attempt.reviews):
                    write(f"review/{i}/{j}", audit, (hyp,))
            _authorize(db, ctx, grant, Scope.ADMIN)
            return manifest.version_ref
