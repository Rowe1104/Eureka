"""Private global operations. Both credentials originate in the trusted operator host."""

from dataclasses import replace
from typing import cast
from uuid import UUID

from eureka.dare.application import DenyCheckpoint, DenyLedger, deny
from eureka.dare.domain.authority import CommandContext, Denial, Rejected, Scope
from eureka.dare.postgres import (
    GLOBAL_GATE,
    PostgresAuthority,
    _audit,
    _authorize,
    _event,
    _fence,
    _global,
    _grants,
    _one,
    _project,
    _replay,
    _request,
    _retry_contention,
)


class GlobalOperations(PostgresAuthority):
    def stop_all(self, ctx: CommandContext, ledger: DenyLedger) -> UUID:
        return deny(self, ledger, ctx, Denial.STOP_ALL, GLOBAL_GATE)

    @_retry_contention
    def approve_resume(self, ctx: CommandContext, reason: str, ledger: DenyCheckpoint) -> UUID:
        lineage, inventory = ledger.checkpoint()
        if not reason.strip() or len(reason) > 1024:
            raise Rejected("reason_required")
        with self._transaction(ctx.project, ctx.actor) as db:
            gate = _global(db, exclusive=True)
            project = _project(db, ctx.project)
            _fence(ctx, gate, project)
            _authorize(db, ctx, _grants(db, ctx)[ctx.grant], Scope.ADMIN)
            if not _one(db.execute("SELECT may_stop_all FROM actor WHERE id=%s", (ctx.actor,)))[0]:
                raise Rejected("forbidden")
            epoch = _one(
                db.execute(
                    """SELECT epoch FROM recovery_control,recovery_risk
                WHERE phase IN ('live','verified') AND NOT pending AND lineage=%s AND inventory_sha=%s""",
                    (lineage, inventory),
                )
            )[0]
            if gate.state != "stopped" or gate.generation != ctx.expected_version:
                raise Rejected("gate_closed")
            prior = db.execute(
                """SELECT actor_id,grant_id,generation,epoch,inventory_sha,reason FROM resume_approval
              WHERE project_id=%s AND id=%s""",
                (ctx.project, ctx.command_id),
            ).fetchone()
            if prior:
                if prior != (ctx.actor, ctx.grant, gate.generation, epoch, inventory, reason):
                    raise Rejected("command_conflict")
            else:
                db.execute(
                    """INSERT INTO resume_approval VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                         clock_timestamp()+interval '10 minutes')""",
                    (
                        ctx.project,
                        ctx.command_id,
                        ctx.actor,
                        ctx.grant,
                        ctx.consent_version,
                        gate.generation,
                        project.generation,
                        epoch,
                        inventory,
                        reason,
                    ),
                )
            return ctx.command_id

    @_retry_contention
    def resume_all(self, ctx: CommandContext, approval: UUID, ledger: DenyCheckpoint) -> UUID:
        lineage, inventory = ledger.checkpoint()
        request = _request(ctx, "resume_all", approval)
        with self._transaction(ctx.project, ctx.actor) as db:
            gate = _global(db, exclusive=True)
            project = _project(db, ctx.project)
            reviewer, grant_id, consent = _one(
                db.execute(
                    """SELECT a.actor_id,a.grant_id,a.consent_version
              FROM resume_approval a JOIN recovery_control r ON a.epoch=r.epoch CROSS JOIN recovery_risk v
              JOIN actor executor ON executor.id=%s AND executor.may_stop_all
              JOIN actor reviewer ON reviewer.may_stop_all
              WHERE reviewer.id=a.actor_id AND reviewer.team_id<>executor.team_id AND a.id=%s
                AND a.project_id=%s AND a.generation=%s AND a.project_generation=%s
                AND r.phase IN ('live','verified') AND NOT pending AND a.expires_at>clock_timestamp()
                AND r.lineage=%s AND v.inventory_sha=a.inventory_sha AND a.inventory_sha=%s""",
                    (
                        ctx.actor,
                        approval,
                        ctx.project,
                        ctx.expected_version,
                        project.generation,
                        lineage,
                        inventory,
                    ),
                )
            )
            grants = _grants(db, ctx, grant_id)
            _authorize(db, ctx, grants[ctx.grant], Scope.ADMIN)
            _authorize(
                db,
                replace(ctx, actor=reviewer, grant=grant_id, consent_version=consent),
                grants[grant_id],
                Scope.ADMIN,
            )
            _fence(ctx, gate, project)
            replay = _replay(db, ctx, request, grants[ctx.grant])
            if replay:
                return replay
            if (
                gate.state != "stopped"
                or gate.generation != ctx.expected_version
                or project.state not in ("open", "paused")
            ):
                raise Rejected("gate_closed")
            version = cast(
                int,
                _one(
                    db.execute("""UPDATE global_gate SET state='open',
                generation=generation+1 WHERE singleton RETURNING generation""")
                )[0],
            )
            event = _event(
                db,
                ctx,
                event_type="GlobalGate.Changed",
                aggregate="global_gate",
                entity=GLOBAL_GATE,
                version=version,
                policy=project.policy_id,
                payload=dict(state="open", approval=approval, generation=version),
            )
            _audit(db, ctx, "resume_all", request, "independent_approval", event)
            return event
