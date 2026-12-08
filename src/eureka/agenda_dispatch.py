"""Private, one-submission DARE reservation for the native Codex transport."""

import hashlib
import hmac
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from uuid import UUID, uuid5

from psycopg import Connection

from eureka.agenda import AgendaRequest, Replay, ReplayProposer, parse_answer
from eureka.agenda_host import AgendaHost, _context, _Records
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
                    update=dict(state="settled_loopback", meter=meter, selection_version=selection)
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
