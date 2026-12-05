"""Private S1 release and project-scoped reconciliation of due lease and retry records."""

from dataclasses import asdict, replace
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID, uuid5

from psycopg import Connection

from eureka.dare.controlled_world import recover_pending
from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.domain.execution import Attempt
from eureka.dare.domain.workflow import TaskState, task_transition
from eureka.dare.postgres import (
    _audit,
    _authorize,
    _clock,
    _event,
    _one,
    _replay,
    _request,
    _retry_contention,
)
from eureka.dare.postgres_budget import close_reservations
from eureka.dare.postgres_materials import PostgresMaterials, live_attempt
from eureka.dare.postgres_workflow import _lock_head
from eureka.dare.session_store import close_sessions

CloseReason = Literal["released", "expired", "revoked"]


def close_run(
    db: Connection,
    ctx: CommandContext,
    task: UUID,
    attempt: Attempt,
    policy: UUID,
    reason: Literal["completed", "released", "expired", "revoked"],
) -> None:
    """Lifecycle, release accounting and canonical Run fact share the enclosing transaction."""
    db.execute(
        "UPDATE lease SET closed_at=clock_timestamp(),close_reason=%s WHERE project_id=%s AND id=%s",
        (reason, ctx.project, attempt.lease),
    )
    db.execute(
        "UPDATE run SET state='closed' WHERE project_id=%s AND id=%s", (ctx.project, attempt.run)
    )
    close_sessions(db, ctx, policy, attempt.run, reason)
    close_reservations(db, ctx, attempt.run, policy)
    _event(
        db,
        ctx,
        event_type="Run.Closed",
        aggregate="run",
        entity=attempt.run,
        version=1,
        policy=policy,
        payload={"task": task, **asdict(attempt), "reason": reason},
    )


CANCEL_GUARDS = {"authorized_cancel", "fence_any_live_lease", "preserve_material", "retain_unknown"}


def _close(
    db: Connection,
    ctx: CommandContext,
    task: UUID,
    attempt: Attempt,
    policy: UUID,
    state: TaskState,
    expires: datetime,
    reason: CloseReason,
    request: str,
    *,
    superseded: bool = False,
    release_reason: str | None = None,
) -> UUID:
    limit, base = _one(
        db.execute(
            "SELECT attempt_limit,retry_seconds FROM policy_version WHERE project_id=%s AND id=%s",
            (ctx.project, policy),
        )
    )
    now = _clock(db)
    if reason == "expired" and now < expires:
        raise Rejected("lease_current")
    category = {"released": "USER_EXIT", "expired": "NODE_OFFLINE", "revoked": "AUTH_REVOKED"}[
        reason
    ]
    facts = {"close_lease", "settle_known", "retain_unknown"}
    due = None
    if superseded:
        category = "policy_changed"
        command = "cancel_task"
        facts = CANCEL_GUARDS
    elif attempt.generation < limit:
        command = "expire_retry" if reason == "expired" else "release_retry"
        facts.add("retry_allowed")
        if reason == "expired":
            facts.add("db_clock_expired")
        # Stable spread within one base interval, bound exponential growth to one day.
        delay = min(86400, base * 2 ** min(attempt.generation - 1, 16) + task.int % base)
        due = now + timedelta(seconds=delay)
    else:
        command = "fail_attempt"
        facts.add("terminal_failure")
    rule = task_transition(state, command, facts)
    close_run(db, ctx, task, attempt, policy, reason)
    db.execute(
        "UPDATE task SET state=%s,retry_at=%s,row_version=row_version+1 WHERE project_id=%s AND id=%s",
        (rule.target, due, ctx.project, task),
    )
    payload = {
        "task": task,
        **asdict(attempt),
        "cause": category,
        **({"release_reason": release_reason} if release_reason is not None else {}),
        "retry_at": due,
        "attempt_limit": limit,
    }
    _event(
        db,
        ctx,
        event_type="Lease.Expired" if reason == "expired" else "Lease.Released",
        aggregate="lease",
        entity=attempt.lease,
        version=1,
        policy=policy,
        payload=payload,
    )
    event = _event(
        db,
        ctx,
        event_type=rule.event,
        aggregate="task",
        entity=task,
        version=ctx.expected_version + 1,
        policy=policy,
        payload=payload,
    )
    db.execute(
        "INSERT INTO receipt VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (ctx.project, ctx.actor, ctx.command_id, request, attempt.run, event, expires),
    )
    _audit(
        db,
        ctx,
        command,
        request,
        "attempt_limit_reached" if command == "fail_attempt" else category,
        event,
    )
    return event


class PostgresLeaseRecovery(PostgresMaterials):
    @_retry_contention
    def release(
        self,
        ctx: CommandContext,
        workflow: UUID,
        task: UUID,
        attempt: Attempt,
        *,
        reason: str | None = None,
    ) -> UUID:
        if reason is not None and reason not in {"user_stop", "cannot_complete", "USER_EXIT"}:
            raise Rejected("material_scope")
        request = _request(
            ctx, "release", [workflow, task, asdict(attempt), *([reason] if reason else [])]
        )
        with self._authorized(ctx, Scope.READ, write_project=True) as (db, project, grant):
            if original := _replay(db, ctx, request, grant):
                return original
            live = live_attempt(
                db, ctx, project.policy_id, grant, workflow, task, attempt, releasing=True
            )
            event = _close(
                db,
                ctx,
                task,
                attempt,
                live.policy,
                live.state,
                live.expires,
                "released",
                request,
                release_reason=reason,
            )
            if live.expires <= _clock(db):
                raise Rejected("deadline_elapsed")
            return event

    @_retry_contention
    def recover_one(self, ctx: CommandContext) -> UUID | None:
        """One trusted scan tick. Lease generation or task version fixes the command identity."""
        with self._maintenance(ctx) as (db, gate, project, grant):
            active = gate.state == project.state == "open"
            # The exclusive project fence stabilizes child state until this transaction ends.
            # Cleanup remains possible under confirmed stops or after worker consent is lost.
            row = db.execute(
                """
                SELECT t.workflow_id,t.id,t.row_version,t.state,t.policy_id,l.id,r.id,l.generation,
                       l.expires_at,l.expires_at<=statement_timestamp()
                FROM lease l JOIN task t ON (t.project_id,t.id)=(l.project_id,l.task_id)
                JOIN run r ON (r.project_id,r.lease_id)=(l.project_id,l.id)
                JOIN grant_record g ON (g.project_id,g.id)=(l.project_id,l.grant_id)
                WHERE l.project_id=%s AND l.closed_at IS NULL AND t.generation=l.generation
                  AND t.state IN ('LEASED','RUNNING') AND r.state IN ('allocated','running')
                  AND (l.expires_at<=statement_timestamp() OR NOT %s OR g.revoked_at IS NOT NULL
                    OR g.pending OR g.consent_version<>l.consent_version OR g.expires_at<=statement_timestamp()
                    OR l.global_generation<>%s OR l.project_generation<>%s OR t.policy_id<>%s)
                ORDER BY l.expires_at,l.task_id LIMIT 1""",
                (ctx.project, active, gate.generation, project.generation, project.policy_id),
            ).fetchone()
            event: UUID | None
            if row:
                workflow, task, version, state, policy, lease, run, generation, expires, expired = (
                    row
                )
                _lock_head(db, ctx.project, workflow)
                _one(
                    db.execute(
                        "SELECT FROM task WHERE project_id=%s AND id=%s FOR UPDATE",
                        (ctx.project, task),
                    )
                )
                attempt = Attempt(lease, run, generation)
                command = replace(ctx, expected_version=version, command_id=uuid5(lease, "close"))
                request = _request(command, "recover_lease", asdict(attempt))
                event = _close(
                    db,
                    command,
                    task,
                    attempt,
                    policy,
                    TaskState(state),
                    expires,
                    "expired" if expired else "revoked",
                    request,
                    superseded=policy != project.policy_id,
                )
            elif active:
                event = self._ready_due(db, ctx, project.policy_id)
            else:
                event = None
            if event is None:
                event = recover_pending(db, ctx, project.policy_id)
            _authorize(db, ctx, grant, Scope.ADMIN)
            return event

    @staticmethod
    def _ready_due(db: Connection, ctx: CommandContext, policy: UUID) -> UUID | None:
        row = db.execute(
            """
            SELECT t.workflow_id,t.id,t.row_version,t.policy_id FROM task t
            JOIN workflow w ON (w.project_id,w.id)=(t.project_id,t.workflow_id)
            JOIN policy_version p ON (p.project_id,p.id)=(t.project_id,t.policy_id)
            WHERE t.project_id=%s AND t.state='RETRY' AND (t.policy_id<>%s OR (w.state='active'
                AND t.generation<p.attempt_limit AND t.retry_at<=statement_timestamp()))
            ORDER BY t.retry_at,t.id LIMIT 1""",
            (ctx.project, policy),
        ).fetchone()
        if row is None:
            return None
        workflow, task, version, original_policy = row
        _lock_head(db, ctx.project, workflow)
        command = replace(ctx, expected_version=version, command_id=uuid5(task, f"retry:{version}"))
        if original_policy != policy:
            operation, reason, facts = "cancel_task", "policy_changed", CANCEL_GUARDS
        else:
            operation, reason = "retry_ready", "backoff_due"
            facts = {"backoff_due", "authorized_project", "retry_allowed"}
        rule = task_transition(TaskState.RETRY, operation, facts)
        db.execute(
            "UPDATE task SET state=%s,retry_at=NULL,row_version=row_version+1 WHERE project_id=%s AND id=%s",
            (rule.target, ctx.project, task),
        )
        event = _event(
            db,
            command,
            event_type=rule.event,
            aggregate="task",
            entity=task,
            version=version + 1,
            policy=original_policy,
            payload={"task": task, "reason": reason},
        )
        _audit(db, command, operation, _request(command, operation, task), reason, event)
        return event
