"""Private, event-driven composition for one installed, finite development subject."""

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from uuid import UUID, uuid5

import psycopg
from psycopg import Connection

from eureka.dare.bounded_contracts import (
    BoundedStudy,
    ChannelPermission,
    Judged,
    Judgment,
    ModelInput,
    ModelReply,
    Observed,
    Proposed,
    Reading,
    ReceiptLookup,
    ResearchChannel,
    Trial,
    UsageReceipt,
    Waiting,
)
from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.domain.materials import MaterialObject
from eureka.dare.foundation_refs import checked_sources, version_ancestry
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres import _authorize, _clock, _one
from eureka.dare.postgres_research_foundation import PostgresResearchFoundation
from eureka.dare.research_foundation import (
    ContextManifest,
    Link,
    Payload,
    Program,
    ResearchDraft,
    ResearchUnit,
)
from eureka.discovery_host import _VersionCommands
from eureka.private_bounded_setup import LEGACY_SOURCE_SHA256, PROTOCOL, archive
from eureka.research_sdk.bounded_sort import SUBJECT, measure

Detail = Observed | Proposed | Judged | Waiting
History = list[tuple[UUID, BoundedStudy]]


@dataclass(frozen=True)
class Enrollment:
    goal: UUID
    title: str
    event: UUID
    source: MaterialObject
    window_policy: str


def read_trial(trial: Trial) -> Reading:
    return Reading(trial=trial, comparisons=measure(trial.length, trial.order))


def independent_judgment(proposed: Proposed, observed: Reading) -> Judged:
    proposal = proposed.proposal
    if observed.trial != proposal.trial:
        raise Rejected("bounded_measurement_mismatch")
    if observed.comparisons == proposal.predicted:
        verdict = Judgment(proposal=proposal, actual=observed, verdict="primary_only")
    elif observed.comparisons == proposal.rival_predicted:
        verdict = Judgment(proposal=proposal, actual=observed, verdict="rival_only")
    else:
        verdict = Judgment(proposal=proposal, actual=observed, verdict="neither")
    return Judged(judgment=verdict)


def model_input(title: str, history: History) -> ModelInput:
    observations: list[Reading] = []
    judgments: list[Judgment] = []
    for _, entry in history:
        if isinstance(entry.detail, Observed):
            observations.extend(entry.detail.observations)
        elif isinstance(entry.detail, Judged):
            judgments.append(entry.detail.judgment)
    return ModelInput(goal=title, observations=tuple(observations), judgments=tuple(judgments))


def waiting(reason: str, restart: str, receipt: UsageReceipt | None = None) -> Waiting:
    return Waiting(reason=reason, restart_condition=restart, receipt=receipt)


def receipt(request: UUID, *, engineering: bool, unknown: bool = False) -> UsageReceipt:
    amount = None if unknown else 0
    return UsageReceipt(
        request_ref=request,
        channel="engineering_double" if engineering else "product_gpt",
        disposition="unknown" if unknown else "not_sent",
        model=None,
        account_ref=None,
        coverage_ref=None,
        provider_receipt_ref=None,
        input_tokens=amount,
        output_tokens=amount,
        incremental_cost=None if unknown else 0,
    )


@dataclass(frozen=True)
class Dispatch:
    request: UUID
    parent: UUID
    context: ModelInput
    slot: int
    reconcile: bool = False


class BoundedHost(PostgresResearchFoundation):
    """The normal host has no product transport. Only tests supply an in-process double."""

    def __init__(
        self,
        conninfo: str,
        store: MaterialStore,
        *,
        engineering_double: ResearchChannel | None = None,
    ) -> None:
        super().__init__(conninfo, store)
        self.double = engineering_double
        self.source_hash = hashlib.sha256(archive()).hexdigest()

    @contextmanager
    def authorized(self, ctx: CommandContext) -> Iterator[Connection]:
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, _, grant):
            _authorize(db, ctx, grant, Scope.RESEARCH_READ)
            yield db
            _authorize(db, ctx, grant, Scope.RESEARCH_READ)
            _authorize(db, ctx, grant, Scope.ADMIN)

    def enrollment(self, db: Connection, ctx: CommandContext, goal: UUID) -> Enrollment:
        row = db.execute(
            """SELECT g.question,g.created_event,a.id,coalesce(r.physical_version,a.object_version),
                a.sha256,a.byte_length,a.media_type,a.schema_id,p.profile->>'window_policy_ref'
            FROM research_goal g
            JOIN research_pack p ON (p.project_id,p.id)=(g.project_id,g.pack_id)
            JOIN project cur ON (cur.id,cur.policy_id)=(p.project_id,p.policy_id)
            JOIN approved_method m ON (m.project_id,m.policy_id,m.protocol,m.output_schema)=
                (p.project_id,p.policy_id,p.protocol,p.output_schema)
                AND m.phase='pilot' AND m.spec_sha256=p.profile->>'probe_ref'
            JOIN planned_window w ON (w.project_id,w.goal_id)=(g.project_id,g.id)
            JOIN artifact_version a ON (a.project_id,a.id)=(w.project_id,w.source_id)
            LEFT JOIN restored_object r ON (r.project_id,r.id)=(a.project_id,a.id)
            WHERE (g.project_id,g.id,p.protocol,w.subject_config,w.window_key,w.subject_version)
                =(%s,%s,%s,%s,'development',%s) AND a.visibility='public'
            AND a.sha256=p.profile->>'probe_ref' AND p.profile->>'budget_policy_ref'='C1-129'
            AND p.caps='{"action":10}'::jsonb AND p.derivation_limit=8 AND p.max_seconds=1800""",
            (ctx.project, goal, PROTOCOL, SUBJECT, SUBJECT),
        ).fetchone()
        if not row or row[4] not in (self.source_hash, LEGACY_SOURCE_SHA256):
            raise Rejected("bounded_enrollment_required")
        checked_sources(db, ctx, [row[2]])
        return Enrollment(goal, row[0], row[1], MaterialObject(*row[2:8]), row[8])

    def run_id(self, goal: UUID) -> UUID:
        return uuid5(goal, PROTOCOL + ("/engineering" if self.double is not None else "/product"))

    def history(self, db: Connection, ctx: CommandContext, goal: UUID) -> History:
        run = self.run_id(goal)
        rows = db.execute(
            """SELECT version_ref,payload->'bounded_study' FROM research_version
            WHERE (project_id,goal_ref,kind,record_id)=(%s,%s,'context_manifest',%s)
            ORDER BY revision""",
            (ctx.project, goal, run),
        ).fetchall()
        if rows:
            withdrawn, sources = version_ancestry(db, ctx, rows[-1][0])
            checked_sources(db, ctx, sources)
            if withdrawn:
                raise Rejected("withdrawn_reference")
        return [(ref, BoundedStudy.model_validate(payload)) for ref, payload in rows]

    def permission(self, db: Connection, ctx: CommandContext) -> ChannelPermission:
        if self.double is None:
            return ChannelPermission(
                status="blocked", grant_ref=None, calls_used=None, deadline=None
            )
        count, first = _one(
            db.execute("SELECT count(*),min(reserved_at) FROM bounded_engineering_slot")
        )
        return ChannelPermission(
            status="engineering_only",
            grant_ref=ctx.grant,
            calls_used=count,
            deadline=first + timedelta(minutes=30) if first else None,
        )

    def append(
        self,
        db: Connection,
        ctx: CommandContext,
        binding: Enrollment,
        history: History,
        detail: Detail,
        round_number: int,
    ) -> UUID:
        commands = _VersionCommands(db)
        run = self.run_id(binding.goal)
        previous = history[-1][0] if history else None
        source = binding.source.id

        def record(key: UUID, payload: Payload, links: tuple[Link, ...], revision: int = 0) -> Link:
            command = replace(
                ctx,
                expected_version=revision,
                command_id=uuid5(key, str(revision)),
                causation_id=binding.event,
            )
            draft = ResearchDraft(
                goal_ref=binding.goal,
                record_id=key,
                source_refs=() if isinstance(payload, Program) else (source,),
                links=links,
                payload=payload,
            )
            ref = commands._record(command, draft, "record_bounded_transition")
            return Link(role=payload.kind, version_ref=ref)

        if not history:
            root = db.execute(
                """SELECT version_ref FROM research_version WHERE
                (project_id,goal_ref,kind)=(%s,%s,'program') ORDER BY revision DESC LIMIT 1""",
                (ctx.project, binding.goal),
            ).fetchone()
            program = (
                Link(role="program", version_ref=root[0])
                if root
                else record(
                    binding.goal,
                    Program(
                        scope=binding.title,
                        category="primary",
                        account_refs=(),
                        goal_event_ref=binding.event,
                    ),
                    (),
                )
            )
            unit = record(
                uuid5(run, "unit"),
                ResearchUnit(
                    question=binding.title,
                    phenomenon="Measured comparison counts for finite local input permutations",
                ),
                (program,),
            )
        else:
            unit = Link(
                role="research_unit",
                version_ref=_one(
                    db.execute(
                        """SELECT version_ref
                FROM research_version WHERE (project_id,goal_ref,kind,record_id)=(%s,%s,'research_unit',%s)
                ORDER BY revision LIMIT 1""",
                        (ctx.project, binding.goal, uuid5(run, "unit")),
                    )
                )[0],
            )
        entry = BoundedStudy(
            run_ref=run,
            previous_version_ref=previous,
            round_number=round_number,
            permission=self.permission(db, ctx),
            detail=detail,
        )
        payload = ContextManifest(
            event_ref=binding.event,
            retrieved_at=_clock(db),
            query=binding.title,
            inclusion="Installed local object, public development inputs and prior observations",
            exclusion="Formal holdout and external materials excluded",
            visible_summary=detail.event,
            exposure="Development comparison counts only",
            limit=10,
            counterexamples=(),
            bounded_study=entry,
        )
        links = (unit, Link(role="context_manifest", version_ref=previous)) if previous else (unit,)
        return record(run, payload, links, len(history)).version_ref

    def prepare(
        self, db: Connection, ctx: CommandContext, binding: Enrollment, history: History
    ) -> UUID | Dispatch:
        if not history:
            if db.execute(
                """SELECT 1 FROM research_version WHERE project_id=%s AND goal_ref=%s
                    AND payload ? 'bounded_study' LIMIT 1""",
                (ctx.project, binding.goal),
            ).fetchone():
                raise Rejected("bounded_channel_mismatch")
            initial = tuple(
                read_trial(Trial(length=4, order=order)) for order in ("ascending", "descending")
            )
            return self.append(db, ctx, binding, history, Observed(observations=initial), 0)
        parent, latest = history[-1]
        detail = latest.detail
        if isinstance(detail, Waiting):
            if self.double is None or detail.receipt is None:
                return parent
            if detail.reason == "send_outcome_unknown":
                row = _one(
                    db.execute(
                        """SELECT slot FROM bounded_engineering_request
                    WHERE (project_id,goal_ref,request_ref)=(%s,%s,%s)""",
                        (ctx.project, binding.goal, detail.receipt.request_ref),
                    )
                )
                return Dispatch(
                    detail.receipt.request_ref,
                    parent,
                    model_input(binding.title, history),
                    row[0],
                    True,
                )
            if (
                detail.reason != "shared_request_unreconciled"
                or db.execute(
                    """SELECT 1 FROM bounded_engineering_slot s LEFT JOIN bounded_engineering_settlement k
                USING(slot) WHERE k.slot IS NULL LIMIT 1"""
                ).fetchone()
            ):
                return parent
        if isinstance(detail, Proposed):
            deadline = self.permission(db, ctx).deadline
            if deadline is None or _clock(db) >= deadline:
                return self.append(
                    db,
                    ctx,
                    binding,
                    history,
                    waiting("shared_budget_exhausted", "Separate authorization required"),
                    latest.round_number,
                )
            result = Observed(observations=(read_trial(detail.proposal.trial),))
            return self.append(db, ctx, binding, history, result, latest.round_number)
        if isinstance(detail, Observed) and len(history) > 1:
            plan = history[-2][1].detail
            if not isinstance(plan, Proposed) or len(detail.observations) != 1:
                raise Rejected("bounded_plan_required")
            judgment = independent_judgment(plan, detail.observations[0])
            return self.append(db, ctx, binding, history, judgment, latest.round_number)
        request = uuid5(parent, "propose")
        if self.double is None:
            blocked = waiting(
                "product_coverage_unavailable",
                "Verify the Orca GPT request bound and subscription spend settings; bind the shared C1 meter",
                receipt(request, engineering=False),
            )
            return self.append(db, ctx, binding, history, blocked, latest.round_number)

        # This lock serializes only the DB reservation, across every project and process.
        db.execute("SELECT pg_advisory_xact_lock(40129130)")
        permission = self.permission(db, ctx)
        previous = db.execute(
            "SELECT slot FROM bounded_engineering_request WHERE project_id=%s AND request_ref=%s",
            (ctx.project, request),
        ).fetchone()
        if previous:
            block = waiting(
                "send_outcome_unknown",
                "Reconcile the original request without resending",
                receipt(request, engineering=True, unknown=True),
            )
        elif db.execute("""SELECT 1 FROM bounded_engineering_slot s LEFT JOIN bounded_engineering_settlement k USING(slot)
                WHERE k.slot IS NULL LIMIT 1""").fetchone():
            block = waiting(
                "shared_request_unreconciled",
                "Reconcile the outstanding request first",
                receipt(request, engineering=True),
            )
        elif (
            permission.calls_used == 8 or permission.deadline and _clock(db) >= permission.deadline
        ):
            block = waiting(
                "shared_budget_exhausted",
                "Separate authorization required",
                receipt(request, engineering=True),
            )
        else:
            assert permission.calls_used is not None
            slot = permission.calls_used + 1
            db.execute("INSERT INTO bounded_engineering_slot(slot) VALUES (%s)", (slot,))
            db.execute(
                "INSERT INTO bounded_engineering_request VALUES (%s,%s,%s,%s,%s)",
                (ctx.project, request, binding.goal, slot, parent),
            )
            return Dispatch(request, parent, model_input(binding.title, history), slot)
        return self.append(db, ctx, binding, history, block, latest.round_number)

    def run(self, ctx: CommandContext, goal: UUID) -> UUID:
        with self.authorized(ctx) as db:
            binding = self.enrollment(db, ctx, goal)
            if not db.execute(
                """SELECT 1 FROM event_followup WHERE project_id=%s AND
                consumer='Research' AND event_id=%s AND aggregate_id=%s AND source_version=1""",
                (ctx.project, binding.event, goal),
            ).fetchone():
                raise Rejected("bounded_goal_event_pending")
        self.store.verify_version(ctx.project, binding.source)
        # Session ownership spans the external double without holding kernel/row locks.
        with psycopg.connect(self._conninfo, autocommit=True) as owner:
            owner.execute(
                "SELECT pg_advisory_lock(hashtextextended(%s,0))", (str(self.run_id(goal)),)
            )
            while True:
                with self.authorized(ctx) as db:
                    if binding != self.enrollment(db, ctx, goal):
                        raise Rejected("bounded_enrollment_changed")
                    history = self.history(db, ctx, goal)
                    step = self.prepare(db, ctx, binding, history)
                    if history and step == history[-1][0]:
                        if self.double is None:
                            db.execute(
                                """UPDATE event_followup SET terminal_reason='bounded:waiting'
                                WHERE project_id=%s AND event_id=%s AND consumer='Research'
                                AND terminal_reason='awaiting_handler'""",
                                (ctx.project, binding.event),
                            )
                        return history[-1][0]
                if isinstance(step, Dispatch):
                    if not self.submit(ctx, binding, step) and step.reconcile:
                        return step.parent

    def submit(self, ctx: CommandContext, binding: Enrollment, step: Dispatch) -> bool:
        assert self.double is not None
        # A crash after reservation is UNKNOWN. No code path dispatches that identity twice.
        with self.authorized(ctx) as db:
            self.enrollment(db, ctx, binding.goal)
            permission = self.permission(db, ctx)
            if not step.reconcile and (
                permission.deadline is None or _clock(db) >= permission.deadline
            ):
                return False
        try:
            if step.reconcile:
                if not isinstance(self.double, ReceiptLookup):
                    return False
                evidence = self.double.lookup(step.request)
                if evidence is None:
                    return False
            else:
                evidence = self.double.propose(step.request, step.context)
            reply = ModelReply.model_validate(evidence)
            meter = reply.receipt
            if (
                meter.request_ref != step.request
                or meter.channel != "engineering_double"
                or meter.disposition != "settled"
            ):
                raise ValueError("untrusted settlement")
        except (OSError, ValueError):
            return False
        with self.authorized(ctx) as db:
            self.enrollment(db, ctx, binding.goal)
            history = self.history(db, ctx, binding.goal)
            if history[-1][0] != step.parent:
                raise Rejected("bounded_parent_changed")
            db.execute("INSERT INTO bounded_engineering_settlement VALUES (%s)", (step.slot,))
            proposal = reply.proposal
            deadline = self.permission(db, ctx).deadline
            detail: Detail
            if deadline is None or _clock(db) >= deadline:
                detail = waiting(
                    "shared_budget_exhausted", "Separate authorization required", meter
                )
            elif proposal is None:
                detail = waiting("no_candidate", "New authorized observation required", meter)
            elif any(row.trial == proposal.trial for row in step.context.observations):
                detail = waiting(
                    "duplicate_condition", "New discriminating condition required", meter
                )
            else:
                detail = Proposed(proposal=proposal, receipt=meter)
            self.append(db, ctx, binding, history, detail, history[-1][1].round_number + 1)
            return True
