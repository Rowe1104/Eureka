"""Private development exercises on the installed WP-04 sorting subject."""

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid5

from psycopg import Connection
from pydantic import TypeAdapter

from eureka.bounded_host import BoundedHost, Enrollment
from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.foundation_refs import checked_sources, version_ancestry
from eureka.dare.postgres import _authorize, _clock
from eureka.dare.practice_contracts import (
    PRACTICE,
    BlindReading,
    PracticeAllocation,
    PracticeEvent,
    PracticeInput,
    PracticeResult,
)
from eureka.dare.research_foundation import ContextManifest, Link, ResearchDraft
from eureka.discovery_host import _VersionCommands
from eureka.research_sdk.bounded_sort import measure_permutation

_EVENT = TypeAdapter[PracticeEvent](PracticeEvent)
_LIMIT = 10


@dataclass(frozen=True)
class Recorded:
    version: UUID
    event: PracticeEvent
    recorded_at: datetime


def _record_id(goal: UUID, slot: UUID) -> UUID:
    return uuid5(goal, f"{PRACTICE}/{slot}")


class PracticeHost(BoundedHost):
    def _binding(self, db: Connection, ctx: CommandContext, goal: UUID) -> Enrollment:
        binding = self.enrollment(db, ctx, goal)
        if binding.window_policy != PRACTICE:
            raise Rejected("development_practice_required")
        return binding

    def _records(
        self, db: Connection, ctx: CommandContext, goal: UUID, record_id: UUID | None = None
    ) -> list[Recorded]:
        records = []
        for version, payload, timestamp in db.execute(
            """SELECT version_ref,payload->'bounded_practice',recorded_at FROM research_version
            WHERE (project_id,goal_ref,kind)=(%s,%s,'context_manifest')
            AND payload ? 'bounded_practice'
            AND (%s::uuid IS NULL OR record_id=%s)
            ORDER BY record_id,revision""",
            (ctx.project, goal, record_id, record_id),
        ):
            withdrawn, sources = version_ancestry(db, ctx, version)
            checked_sources(db, ctx, sources)
            if withdrawn:
                raise Rejected("withdrawn_reference")
            records.append(Recorded(version, _EVENT.validate_python(payload), timestamp))
        return records

    def _append_practice(
        self,
        db: Connection,
        ctx: CommandContext,
        binding: Enrollment,
        event: PracticeEvent,
    ) -> UUID:
        unit = db.execute(
            """SELECT version_ref FROM research_version
            WHERE (project_id,goal_ref,kind,record_id,revision)=(%s,%s,'research_unit',%s,1)""",
            (ctx.project, binding.goal, uuid5(self.run_id(binding.goal), "unit")),
        ).fetchone()
        if unit is None:
            raise Rejected("practice_requires_bounded_observation")
        record = _record_id(binding.goal, event.slot)
        links: tuple[Link, ...] = (Link(role="research_unit", version_ref=unit[0]),)
        if isinstance(event, PracticeResult):
            links += (Link(role="context_manifest", version_ref=event.allocation_version),)
        command = replace(
            ctx,
            command_id=uuid5(record, event.event),
            expected_version=int(isinstance(event, PracticeResult)),
            causation_id=binding.event,
        )
        return _VersionCommands(db)._record(
            command,
            ResearchDraft(
                goal_ref=binding.goal,
                record_id=record,
                source_refs=(binding.source.id,),
                links=links,
                payload=ContextManifest(
                    event_ref=binding.event,
                    retrieved_at=_clock(db),
                    query=binding.title,
                    inclusion="Operator-supplied development practice",
                    exclusion="Exclude this condition from formal sampling",
                    exposure="Private development contact",
                    visible_summary=event.event,
                    counterexamples=(),
                    limit=_LIMIT,
                    bounded_practice=event,
                ),
            ),
            "record_bounded_practice",
        )

    def allocate(self, ctx: CommandContext, goal: UUID, spec: PracticeInput) -> UUID:
        allocation = PracticeAllocation(**PracticeInput.model_validate(spec).model_dump())
        with self.authorized(ctx) as db:
            binding = self._binding(db, ctx, goal)
            allocations = [
                entry
                for entry in self._records(db, ctx, goal)
                if isinstance(entry.event, PracticeAllocation)
            ]
            for entry in allocations:
                prior = entry.event
                assert isinstance(prior, PracticeAllocation)
                if prior.slot == allocation.slot:
                    if prior != allocation:
                        raise Rejected("practice_slot_conflict")
                    return entry.version
            if binding.source.sha256 != self.source_hash:
                raise Rejected("practice_source_mismatch")
            if any(
                isinstance(entry.event, PracticeAllocation)
                and entry.event.ranks == allocation.ranks
                for entry in allocations
            ):
                raise Rejected("duplicate_practice_condition")
            if len(allocations) >= _LIMIT:
                raise Rejected("practice_limit")
            return self._append_practice(db, ctx, binding, allocation)

    def _slot(
        self, db: Connection, ctx: CommandContext, goal: UUID, slot: UUID
    ) -> tuple[UUID, PracticeAllocation, Recorded | None]:
        entries = self._records(db, ctx, goal, _record_id(goal, slot))
        if not entries:
            raise Rejected("practice_slot_not_found")
        allocated = entries[0]
        if not isinstance(allocated.event, PracticeAllocation) or allocated.event.slot != slot:
            raise Rejected("practice_history_mismatch")
        result = entries[1] if len(entries) == 2 else None
        if len(entries) > 2 or (
            result is not None
            and (
                not isinstance(result.event, PracticeResult)
                or result.event.slot != slot
                or result.event.allocation_version != allocated.version
            )
        ):
            raise Rejected("practice_history_mismatch")
        return allocated.version, allocated.event, result

    def measure(
        self, ctx: CommandContext, goal: UUID, slot: UUID, allocation_version: UUID
    ) -> UUID:
        with self.authorized(ctx) as db:
            binding = self._binding(db, ctx, goal)
            version, _, result = self._slot(db, ctx, goal, slot)
            if version != allocation_version:
                raise Rejected("practice_allocation_mismatch")
            if result:
                return result.version
            if binding.source.sha256 != self.source_hash:
                raise Rejected("practice_source_mismatch")
        self.store.verify_version(ctx.project, binding.source)
        with self.authorized(ctx) as db:
            if self._binding(db, ctx, goal) != binding:
                raise Rejected("bounded_enrollment_changed")
            version, allocation, result = self._slot(db, ctx, goal, slot)
            if version != allocation_version:
                raise Rejected("practice_allocation_mismatch")
            if result:
                return result.version
            return self._append_practice(
                db,
                ctx,
                binding,
                PracticeResult(
                    purpose=allocation.purpose,
                    slot=slot,
                    allocation_version=version,
                    comparisons=measure_permutation(allocation.ranks),
                ),
            )

    def exposure(self, ctx: CommandContext, goal: UUID) -> dict[str, object]:
        with self.authorized(ctx) as db:
            binding = self._binding(db, ctx, goal)
            return {
                "project_id": str(ctx.project),
                "goal_ref": str(goal),
                "source": checked_sources(db, ctx, [binding.source.id])[0],
                "records": [
                    {
                        "version_ref": str(entry.version),
                        "recorded_at": entry.recorded_at.isoformat(),
                        **entry.event.model_dump(mode="json"),
                    }
                    for entry in self._records(db, ctx, goal)
                ],
            }

    def blind(self, ctx: CommandContext, goal: UUID, slot: UUID) -> BlindReading:
        with self._authorized(ctx, Scope.OPERATIONS_READ) as (db, _, grant):
            _authorize(db, ctx, grant, Scope.RESEARCH_READ)
            self._binding(db, ctx, goal)
            _, allocation, result = self._slot(db, ctx, goal, slot)
            if result is None or not isinstance(result.event, PracticeResult):
                raise Rejected("practice_reading_pending")
            comparisons = result.event.comparisons
            predicted = allocation.predictions
            verdict: Literal["primary_only", "rival_only", "neither"] = "neither"
            if comparisons == predicted.primary:
                verdict = "primary_only"
            elif comparisons == predicted.rival:
                verdict = "rival_only"
            _authorize(db, ctx, grant, Scope.OPERATIONS_READ)
            _authorize(db, ctx, grant, Scope.RESEARCH_READ)
            return BlindReading(
                purpose=allocation.purpose,
                slot=slot,
                predictions=predicted,
                comparisons=comparisons,
                verdict=verdict,
            )
