"""Private, one-submission DARE reservation for the native Codex transport."""

import hashlib
import hmac
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from uuid import UUID, uuid5

from psycopg import Connection

from eureka.agenda import AgendaRequest, CapturedTurn, Replay, ReplayProposer, parse_answer
from eureka.agenda_host import AgendaHost, _context, _public_sources, _Records
from eureka.dare.agenda_admission import AgendaRelease, NativeMeter, Submission
from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.foundation_refs import ancestors, checked_sources
from eureka.dare.postgres import _authorize, _clock, _one
from eureka.dare.research_foundation import ContextManifest, Link

Operation = Literal["reserve", "check", "finish"]


@dataclass(frozen=True)
class DispatchView:
    reservation: UUID
    submission: Submission
    prompt: str | None


def release_record(raw: bytes, pin: str, candidate: str) -> AgendaRelease:
    if len(raw) > 8192 or not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), pin):
        raise Rejected("agenda_release_pin_mismatch")
    record = AgendaRelease.model_validate_json(raw)
    if record.candidate != candidate:
        raise Rejected("agenda_candidate_changed")
    return record


def _submission(db: Connection, ctx: CommandContext, run: UUID) -> tuple[UUID, Submission] | None:
    row = db.execute(
        """SELECT version_ref,payload->'agenda_submission' FROM research_version
        WHERE (project_id,record_id,kind)=(%s,%s,'context_manifest') ORDER BY revision DESC LIMIT 1""",
        (ctx.project, uuid5(run, "submission")),
    ).fetchone()
    return (row[0], Submission.model_validate(row[1])) if row else None


def _matches_meter(
    meter: NativeMeter, release: AgendaRelease, pin: str, captured: CapturedTurn, prompt_digest: str
) -> bool:
    return (
        meter.request_ref == release.request_ref
        and meter.release_sha256 == pin
        and meter.prompt_sha256 == captured.prompt_sha256 == prompt_digest
        and meter.thread_ref == captured.thread_ref
        and meter.turn_ref == captured.turn_ref
        and meter.model == captured.model == release.model
        and meter.local_requests <= release.max_requests
        and meter.input_tokens + meter.output_tokens <= release.max_tokens
    )


class AgendaDispatchHost(AgendaHost):
    def native(
        self,
        ctx: CommandContext,
        spec: AgendaRequest,
        operation: Operation,
        approved: Callable[[], tuple[str, AgendaRelease]],
        *,
        reservation: UUID | None = None,
        replay: Replay | None = None,
        meter: NativeMeter | None = None,
    ) -> DispatchView:
        pin, release = approved()
        if release.destination == "existing_chatgpt_subscription":
            # Native 0.174 exec cannot enforce a total inference-request or token ceiling.
            # An old WP-04 release or a new optimistic declaration cannot confer this guarantee.
            raise Rejected("codex_hard_meter_unavailable")
        run = uuid5(ctx.actor, "agenda/" + str(ctx.command_id))
        if (release.project, release.goal, release.grant, release.request_ref, release.account) != (
            ctx.project,
            spec.goal,
            ctx.grant,
            run,
            "no_credentials",
        ):
            raise Rejected("agenda_release_binding_mismatch")
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, _, grant):
            _authorize(db, ctx, grant, Scope.RESEARCH_READ)
            now = _clock(db)
            if now < release.valid_from:
                raise Rejected("agenda_release_expired")
            late = now >= release.deadline
            old = _submission(db, ctx, run) if late else None
            legacy = bool(
                old
                and operation == "finish"
                and old[1].state == "reserved_unknown"
                and old[1].prompt_sha256 is None
            )
            if late and not legacy:
                result = self._after_deadline(
                    db, ctx, spec, operation, pin, release, approved, reservation, replay, meter
                )
                _authorize(db, ctx, grant, Scope.RESEARCH_READ)
                return result
        frozen, visible = self.freeze(ctx, spec)
        if (
            release.project,
            release.goal,
            release.grant,
            release.request_ref,
            release.context_sha256,
        ) != (
            ctx.project,
            spec.goal,
            ctx.grant,
            visible.request_ref,
            visible.digest,
        ) or release.account != "no_credentials":
            raise Rejected("agenda_release_binding_mismatch")
        if legacy:
            # Older reservations did not persist the full prompt hash. Resolve the original
            # input outside locks and require its context hash to match the frozen release.
            with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, _, grant):
                _authorize(db, ctx, grant, Scope.RESEARCH_READ)
                result = self._after_deadline(
                    db,
                    ctx,
                    spec,
                    operation,
                    pin,
                    release,
                    approved,
                    reservation,
                    replay,
                    meter,
                    legacy_prompt_digest=hashlib.sha256(visible.prompt().encode()).hexdigest(),
                )
                _authorize(db, ctx, grant, Scope.RESEARCH_READ)
                return result
        parsed = None
        if operation == "finish" and replay:
            if replay.format != "codex_thread_read":
                raise Rejected("native_turn_required")
            origin, text = ReplayProposer(replay).response(visible)
            try:
                answer = parse_answer(visible, text)
            except (ValueError, RecursionError, Rejected):
                # The native effect is known even when the proposal itself must be rejected.
                answer = None
            parsed = origin, answer
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, project, grant):
            _authorize(db, ctx, grant, Scope.RESEARCH_READ)
            current, event = _context(db, ctx, project.policy_id, spec, visible.sources)
            if current != visible or approved() != (pin, release):
                raise Rejected("agenda_release_changed")
            now = _clock(db)
            if not release.valid_from <= now < release.deadline:
                raise Rejected("agenda_release_expired")
            run = visible.request_ref
            previous = _submission(db, ctx, run)
            if previous:
                ref, entry = previous
                if (entry.release_sha256, entry.context_version) != (pin, frozen):
                    raise Rejected("agenda_reservation_conflict")
                withdrawn, ids = ancestors(db, ctx.project, ref)
                checked_sources(db, ctx, ids)
                if withdrawn:
                    raise Rejected("withdrawn_reference")
                if operation == "reserve":
                    # An interrupted prepare may already have launched. Never return another send right.
                    return DispatchView(ref, entry, None)
                if entry.state == "settled_loopback":
                    if (
                        operation != "finish"
                        or meter != entry.meter
                        or not parsed
                        or not entry.selection_version
                    ):
                        raise Rejected("agenda_reservation_closed")
                    initial = _one(
                        db.execute(
                            """SELECT version_ref FROM research_version WHERE
                        (project_id,kind,record_id,revision)=(%s,'context_manifest',%s,1)""",
                            (ctx.project, uuid5(run, "submission")),
                        )
                    )[0]
                    if initial != reservation:
                        raise Rejected("agenda_reservation_mismatch")
                    row = _one(
                        db.execute(
                            """SELECT payload->'agenda'->'origin' FROM research_version
                        WHERE (project_id,version_ref)=(%s,%s)""",
                            (ctx.project, entry.selection_version),
                        )
                    )
                    if row[0] != parsed[0].model_dump(mode="json"):
                        raise Rejected("command_conflict")
                    return DispatchView(ref, entry, None)
                if reservation != ref:
                    raise Rejected("agenda_reservation_mismatch")
                if operation == "check":
                    return DispatchView(ref, entry, None)
            elif operation != "reserve":
                raise Rejected("agenda_reservation_required")
            elif db.execute(
                """SELECT 1 FROM research_version v WHERE v.project_id=%s
                AND v.kind='context_manifest' AND v.revision=1
                AND v.payload->'agenda_submission'->>'state'='reserved_unknown'
                AND NOT EXISTS (SELECT FROM research_version settled WHERE
                    (settled.project_id,settled.kind,settled.record_id,settled.revision)=
                    (v.project_id,v.kind,v.record_id,2)) LIMIT 1""",
                (ctx.project,),
            ).fetchone():
                raise Rejected("agenda_original_request_unsettled")
            existing = db.execute(
                """SELECT 1 FROM research_version WHERE (project_id,record_id,kind,revision)=
                (%s,%s,'context_manifest',2)""",
                (ctx.project, uuid5(run, "manifest")),
            ).fetchone()
            if existing:
                raise Rejected("agenda_already_completed")
            unit = _one(
                db.execute(
                    """SELECT (links->0->>'version_ref')::uuid FROM research_version
                WHERE (project_id,version_ref)=(%s,%s)""",
                    (ctx.project, frozen),
                )
            )[0]
            records = _Records(db, ctx, spec, run)
            links: tuple[Link, ...] = (
                Link(role="research_unit", version_ref=unit),
                Link(role="context_manifest", version_ref=frozen),
            )
            entry = Submission(
                request_ref=run,
                context_version=frozen,
                release_sha256=pin,
                state="reserved_unknown",
                prompt_sha256=hashlib.sha256(visible.prompt().encode()).hexdigest(),
            )
            revision = 1
            if previous:
                if (
                    not parsed
                    or not meter
                    or meter.release_sha256 != pin
                    or meter.request_ref != run
                    or meter.prompt_sha256 != hashlib.sha256(visible.prompt().encode()).hexdigest()
                    or meter.thread_ref != parsed[0].thread_ref
                    or meter.turn_ref != parsed[0].turn_ref
                    or meter.model != parsed[0].reported_model
                    or meter.local_requests > release.max_requests
                    or meter.input_tokens + meter.output_tokens > release.max_tokens
                ):
                    raise Rejected("agenda_meter_mismatch")
                # Selection and settlement use this one project transaction, including retry/recovery.
                selection = self._record_selection(
                    db,
                    ctx,
                    project.policy_id,
                    spec,
                    frozen,
                    visible,
                    *parsed,
                    mode="codex_native_loopback",
                    reservation=previous[0],
                )
                links = (
                    *links,
                    Link(role="context_manifest", version_ref=previous[0]),
                    Link(role="context_manifest", version_ref=selection),
                )
                entry = entry.model_copy(
                    update=dict(
                        state="settled_loopback",
                        meter=meter,
                        selection_version=selection,
                        response_sha256=parsed[0].content_sha256,
                    )
                )
                revision = 2
            written = records.write(
                "submission",
                ContextManifest(
                    event_ref=event,
                    retrieved_at=now,
                    query=visible.mission,
                    counterexamples=(),
                    inclusion="Frozen public pilot observations",
                    exclusion="No external destination",
                    visible_summary=entry.state,
                    exposure="Credential-free loopback only",
                    limit=1,
                    agenda_submission=entry,
                ),
                links,
                revision=revision,
            )
            _authorize(db, ctx, grant, Scope.RESEARCH_READ)
            if approved() != (pin, release) or _clock(db) >= release.deadline:
                raise Rejected("agenda_release_changed")
            return DispatchView(
                written.version_ref, entry, visible.prompt() if revision == 1 else None
            )

    def _after_deadline(
        self,
        db: Connection,
        ctx: CommandContext,
        spec: AgendaRequest,
        operation: Operation,
        pin: str,
        release: AgendaRelease,
        approved: Callable[[], tuple[str, AgendaRelease]],
        reservation: UUID | None,
        replay: Replay | None,
        meter: NativeMeter | None,
        legacy_prompt_digest: str | None = None,
    ) -> DispatchView:
        """Reconcile an existing effect without granting any proposal, selection or send right."""
        run = release.request_ref
        previous = _submission(db, ctx, run)
        if operation == "check" or not previous:
            raise Rejected("agenda_release_expired")
        ref, entry = previous
        first, sources, frozen_digest, event, title, unit = _one(
            db.execute(
                """
            SELECT initial.version_ref,frozen.source_refs,frozen.payload->'agenda'->>'context_sha256',
              (frozen.payload->>'event_ref')::uuid,frozen.payload->>'query',(frozen.links->0->>'version_ref')::uuid
            FROM research_version initial JOIN research_version frozen ON
              (frozen.project_id,frozen.goal_ref,frozen.version_ref)=
              (initial.project_id,initial.goal_ref,%s)
            WHERE (initial.project_id,initial.goal_ref,initial.kind,initial.record_id,initial.revision)=
              (%s,%s,'context_manifest',%s,1)""",
                (entry.context_version, ctx.project, spec.goal, uuid5(run, "submission")),
            )
        )
        if (
            entry.release_sha256 != pin
            or frozen_digest != release.context_sha256
            or checked_sources(db, ctx, spec.sources) != sources
        ):
            raise Rejected("agenda_reservation_conflict")
        withdrawn, ids = ancestors(db, ctx.project, ref)
        checked_sources(db, ctx, ids)
        _public_sources(db, ctx, tuple(ids))
        if withdrawn or approved() != (pin, release):
            raise Rejected("agenda_release_changed")
        if operation == "reserve":
            return DispatchView(ref, entry, None)
        if reservation != first or not replay or not meter:
            raise Rejected("agenda_reservation_mismatch")
        captured = CapturedTurn.read(replay)
        if entry.state != "reserved_unknown":
            if entry.meter != meter:
                raise Rejected("command_conflict")
            digest = entry.response_sha256
            if digest is None and entry.selection_version:
                digest = _one(
                    db.execute(
                        """SELECT payload->'agenda'->'origin'->>'content_sha256'
                    FROM research_version WHERE (project_id,version_ref)=(%s,%s)""",
                        (ctx.project, entry.selection_version),
                    )
                )[0]
            if digest != replay.digest:
                raise Rejected("command_conflict")
            return DispatchView(ref, entry, None)
        expected_prompt = entry.prompt_sha256 or legacy_prompt_digest
        if not expected_prompt or not _matches_meter(
            meter, release, pin, captured, expected_prompt
        ):
            raise Rejected("agenda_meter_mismatch")
        result = entry.model_copy(
            update=dict(
                state="reconciled_after_deadline", meter=meter, response_sha256=replay.digest
            )
        )
        written = _Records(db, ctx, spec, run).write(
            "submission",
            ContextManifest(
                event_ref=event,
                retrieved_at=_clock(db),
                query=title,
                counterexamples=(),
                inclusion="Original reserved turn and confirmed native output",
                exclusion="Deadline closed to new proposals and selections",
                visible_summary=result.state,
                exposure="Credential-free loopback only",
                limit=1,
                agenda_submission=result,
            ),
            (
                Link(role="research_unit", version_ref=unit),
                Link(role="context_manifest", version_ref=entry.context_version),
                Link(role="context_manifest", version_ref=first),
            ),
            revision=2,
        )
        if approved() != (pin, release):
            raise Rejected("agenda_release_changed")
        return DispatchView(written.version_ref, result, None)
