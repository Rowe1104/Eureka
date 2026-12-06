"""Experiment host commands. Only the host may reconcile or register another dispatch."""

import hashlib
import hmac
from dataclasses import asdict, replace
from datetime import timedelta
from uuid import UUID, uuid4, uuid5

from psycopg import Connection

from eureka.dare import controlled_world as world
from eureka.dare.confirmation_store import bind_session, require_blind_session
from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.domain.execution import Attempt
from eureka.dare.domain.sessions import ActionReceipt, SessionGrant, SessionView
from eureka.dare.domain.workflow import TaskState, task_transition
from eureka.dare.postgres import (
    PostgresAuthority,
    _audit,
    _authorize,
    _clock,
    _digest,
    _grants,
    _one,
    _replay,
    _request,
    _retry_contention,
)
from eureka.dare.postgres_materials import live_attempt
from eureka.dare.session_store import (
    Action,
    Session,
    action,
    check_dispatch_budget,
    close_session,
    fact,
    replay_view,
    reserve_attempt,
    session,
    session_state,
    uncertain,
)


def _origin(
    db: Connection, ctx: CommandContext, policy: UUID, s: Session, *, host: bool = False
) -> CommandContext:
    """Revalidate the original delegation, including both stop generations, after locking the project."""
    workflow, task, version, lease, generation, actor, grant_id, consent, gg, pg = _one(
        db.execute(
            """
        SELECT t.workflow_id,t.id,t.row_version,l.id,l.generation,l.actor_id,l.grant_id,
               l.consent_version,l.global_generation,l.project_generation FROM run r
        JOIN task t ON (t.project_id,t.id)=(r.project_id,r.task_id)
        JOIN lease l ON (l.project_id,l.id)=(r.project_id,r.lease_id)
        WHERE r.project_id=%s AND r.id=%s""",
            (ctx.project, s.run_id),
        )
    )
    if (not host and (ctx.actor, ctx.grant, ctx.consent_version) != (actor, grant_id, consent)) or (
        ctx.global_generation,
        ctx.project_generation,
    ) != (gg, pg):
        raise Rejected("stale_session")
    origin = replace(
        ctx, actor=actor, grant=grant_id, consent_version=consent, expected_version=version
    )
    grant = _grants(db, origin)[grant_id]
    _authorize(db, origin, grant, Scope.READ)
    _authorize(db, origin, grant, Scope.SESSIONS_MANAGE)
    live_attempt(db, origin, policy, grant, workflow, task, Attempt(lease, s.run_id, generation))
    if s.expires_at <= _clock(db):
        raise Rejected("stale_session")
    return origin


class PostgresSessions(PostgresAuthority):
    """Host with an injected private signing key shared only between trusted host instances."""

    def __init__(self, conninfo: str, signing_key: bytes) -> None:
        super().__init__(conninfo, runtime_key=("sessions", signing_key))
        if len(signing_key) < 32:
            raise ValueError("session signing key must contain at least 32 bytes")
        self._key = signing_key

    def _token(self, ctx: CommandContext, s: Session) -> str:
        binding = _digest(
            [
                "observe/step@1",
                ctx.project,
                ctx.actor,
                ctx.grant,
                ctx.consent_version,
                ctx.global_generation,
                ctx.project_generation,
                s.id,
                s.run_id,
                s.world_id,
                s.expires_at,
            ]
        )
        return hmac.new(self._key, binding.encode(), hashlib.sha256).hexdigest()

    def _reader(
        self, db: Connection, ctx: CommandContext, policy: UUID, sid: UUID, token: str
    ) -> Session:
        s = session(db, ctx.project, sid)
        if not token.isascii() or not hmac.compare_digest(self._token(ctx, s), token):
            raise Rejected("forbidden")
        _origin(db, ctx, policy, s)
        world.safe_world(db, ctx.project, s)
        return s

    @_retry_contention
    def create_session(
        self,
        ctx: CommandContext,
        workflow: UUID,
        task: UUID,
        attempt: Attempt,
        world_ref: str,
        checkpoint: UUID | None = None,
        *,
        current_task_version: bool = False,
        max_seconds: int | None = None,
    ) -> SessionGrant:
        binding: list[object] = [workflow, task, asdict(attempt), world_ref, checkpoint]
        if max_seconds is not None:
            if type(max_seconds) is not int or not 1 <= max_seconds <= 86400:
                raise Rejected("invalid_session_duration")
            binding.append(max_seconds)
        request = _request(ctx, "create_session", binding)
        with self._authorized(ctx, Scope.READ, write_project=True) as (db, project, grant):
            _authorize(db, ctx, grant, Scope.SESSIONS_MANAGE)
            if original := _replay(db, ctx, request, grant):
                (sid,) = _one(
                    db.execute(
                        "SELECT aggregate_id FROM domain_event WHERE project_id=%s AND id=%s",
                        (ctx.project, original),
                    )
                )
                s = session(db, ctx.project, sid)
                _origin(db, ctx, project.policy_id, s)
                if s.state not in ("open", "suspended"):
                    raise Rejected("stale_session")
                return SessionGrant(s.id, s.run_id, s.world_id, s.expires_at, self._token(ctx, s))
            # ARP carries a Run binding rather than a task row version. Resolve the
            # current version under the project fence, after matching any original receipt.
            if current_task_version:
                (version,) = _one(
                    db.execute(
                        "SELECT row_version FROM task WHERE project_id=%s AND workflow_id=%s AND id=%s",
                        (ctx.project, workflow, task),
                    )
                )
                ctx = replace(ctx, expected_version=version)
            live = live_attempt(db, ctx, project.policy_id, grant, workflow, task, attempt)
            limits = db.execute(
                """SELECT p.action_limit,p.attempt_limit FROM session_plan p JOIN execution_plan x
                   USING(project_id,template_ref) JOIN run_executor e ON e.project_id=p.project_id
                   WHERE p.project_id=%s AND x.task_id=%s AND p.policy_id=%s AND p.world_ref=%s
                   AND e.run_id=%s AND e.kind='controlled_program'""",
                (ctx.project, task, live.policy, world_ref, attempt.run),
            ).fetchone()
            if limits is None:
                raise Rejected("world_not_delegated")
            per_unit = db.execute(
                """SELECT b.unit_ref,min(r.remaining-r.unknown_held) FROM
                reservation r JOIN budget_account b ON (b.project_id,b.id)=(r.project_id,r.account_id)
                WHERE r.project_id=%s AND r.run_id=%s AND NOT r.closed AND b.kind='resource'
                AND b.unit_ref IN ('action','world_tick') GROUP BY b.unit_ref""",
                (ctx.project, attempt.run),
            ).fetchall()
            if len(per_unit) != 2 or min(amount for _, amount in per_unit) < 1:
                raise Rejected("budget_bounds_unknown")
            limits = (min(limits[0], *(amount for _, amount in per_unit)), limits[1])
            if db.execute(
                """SELECT 1 FROM experiment_session WHERE project_id=%s AND run_id=%s
                          AND state IN ('open','suspended')""",
                (ctx.project, attempt.run),
            ).fetchone():
                raise Rejected("session_exists")
            before = position = 0
            if checkpoint:
                if not db.execute(
                    """SELECT 1 FROM session_checkpoint_grant WHERE
                        (project_id,action_id,grant_id,consent_version)=(%s,%s,%s,%s)""",
                    (ctx.project, checkpoint, ctx.grant, ctx.consent_version),
                ).fetchone():
                    raise Rejected("unverified_checkpoint")
                previous = action(db, ctx.project, checkpoint)
                source = session(db, ctx.project, previous.session_id)
                if (
                    source.state not in ("closed", "expired")
                    or previous.state != "COMMITTED"
                    or previous.seq != source.last_seq
                    or not db.execute(
                        """SELECT 1 FROM run WHERE project_id=%s AND id=%s AND task_id=%s""",
                        (ctx.project, source.run_id, task),
                    ).fetchone()
                    or db.execute(
                        """SELECT 1 FROM experiment_action WHERE project_id=%s AND session_id=%s
                        AND state<>'COMMITTED'""",
                        (ctx.project, source.id),
                    ).fetchone()
                ):
                    raise Rejected("unverified_checkpoint")
                world.verified_world(db, ctx.project, source)
                before, position = source.world_version, source.observation
            sid = uuid4()
            db.execute(
                """INSERT INTO experiment_session(project_id,id,world_id,run_id,expires_at,
                    action_limit,attempt_limit,world_version,observation,checkpoint)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    ctx.project,
                    sid,
                    uuid4(),
                    attempt.run,
                    min(live.expires, _clock(db) + timedelta(seconds=max_seconds))
                    if max_seconds is not None
                    else live.expires,
                    *limits,
                    before,
                    position,
                    checkpoint,
                ),
            )
            db.execute(
                "INSERT INTO controlled_world(project_id,session_id,version,position) VALUES (%s,%s,%s,%s)",
                (ctx.project, sid, before, position),
            )
            bind_session(db, ctx, live.policy, task, sid, checkpoint)
            if live.state == TaskState.LEASED:
                rule = task_transition(live.state, "start_run", {"live_lease", "fence"})
                db.execute(
                    "UPDATE task SET state=%s,row_version=row_version+1 WHERE project_id=%s AND id=%s",
                    (rule.target, ctx.project, task),
                )
                db.execute(
                    "UPDATE run SET state='running' WHERE project_id=%s AND id=%s",
                    (ctx.project, attempt.run),
                )
                fact(
                    db,
                    ctx,
                    live.policy,
                    rule.event,
                    task,
                    live.version + 1,
                    {"run": attempt.run, "session": sid},
                )
            s = session(db, ctx.project, sid)
            event = fact(
                db,
                ctx,
                live.policy,
                "Session.Opened",
                sid,
                1,
                {"world": s.world_id, "run": attempt.run, "checkpoint": checkpoint},
            )
            _audit(db, ctx, "create_session", request, "run_delegated", event)
            _origin(db, ctx, live.policy, s)
            return SessionGrant(s.id, s.run_id, s.world_id, s.expires_at, self._token(ctx, s))

    def observe(self, ctx: CommandContext, sid: UUID, token: str) -> SessionView:
        with self._authorized(ctx, Scope.READ) as (db, p, _):
            return self._reader(db, ctx, p.policy_id, sid, token).view()

    def assigned_arm(self, ctx: CommandContext, sid: UUID, token: str) -> str:
        """Return the authorized treatment label for this participant's blinded session."""
        with self._authorized(ctx, Scope.READ) as (db, p, _):
            self._reader(db, ctx, p.policy_id, sid, token)
            require_blind_session(db, ctx, sid)
            (arm,) = _one(
                db.execute(
                    """SELECT a.arm FROM sample_session x JOIN confirmation_sample a
                ON (a.project_id,a.id)=(x.project_id,x.sample_id) WHERE x.project_id=%s AND x.session_id=%s""",
                    (ctx.project, sid),
                )
            )
            return str(arm)

    @_retry_contention
    def close(
        self, ctx: CommandContext, sid: UUID, reason: str, *, abort: bool = False
    ) -> SessionView:
        if not reason or len(reason) > 4096:
            raise Rejected("invalid_reason")
        request = _request(ctx, "close_session", [sid, reason, abort])
        with self._authorized(ctx, Scope.READ, write_project=True) as (db, p, g):
            s = session(db, ctx.project, sid)
            _origin(db, ctx, p.policy_id, s)
            if prior := _replay(db, ctx, request, g):
                world.safe_world(db, ctx.project, s)
                return replay_view(db, ctx.project, s, prior)
            if s.state not in ("open", "suspended"):
                raise Rejected("stale_session")
            event = close_session(db, ctx, p.policy_id, s, reason, abort=abort)
            _audit(db, ctx, "close_session", request, "session_closed", event)
            return session(db, ctx.project, sid).view()

    def step(
        self, ctx: CommandContext, sid: UUID, token: str, seq: int, payload: dict[str, object]
    ) -> ActionReceipt:
        delta = payload.get("delta")
        if set(payload) != {"delta"} or type(delta) is not int or delta not in (-1, 1):
            raise Rejected("action_schema")
        if type(seq) is not int or seq < 1:
            raise Rejected("action_sequence")
        # Transport keys belong to the authenticated session subject, even for the same Run owner.
        ctx = replace(ctx, command_id=uuid5(sid, str(ctx.command_id)))
        result = self._register(ctx, sid, token, seq, delta)
        if isinstance(result, ActionReceipt):
            return result
        return self._deliver(ctx, sid, result.id, result.attempt)

    @_retry_contention
    def _register(
        self, ctx: CommandContext, sid: UUID, token: str, seq: int, delta: int
    ) -> Action | ActionReceipt:
        digest = _digest({"delta": delta})
        request = _request(ctx, "step", [sid, seq, digest])
        with self._authorized(ctx, Scope.READ, write_project=True) as (db, p, g):
            s = self._reader(db, ctx, p.policy_id, sid, token)
            replay = _replay(db, ctx, request, g)
            old = db.execute(
                "SELECT id FROM experiment_action WHERE project_id=%s AND session_id=%s AND seq=%s",
                (ctx.project, sid, seq),
            ).fetchone()
            if old:
                a = action(db, ctx.project, old[0])
                if a.digest != digest:
                    raise Rejected("action_sequence")
                if not replay:
                    (event,) = _one(
                        db.execute(
                            """SELECT id FROM domain_event WHERE project_id=%s AND aggregate_type='action'
                        AND aggregate_id=%s AND aggregate_version=1""",
                            (ctx.project, a.id),
                        )
                    )
                    _audit(db, ctx, "step", request, "read_registered_action", event)
                # Commit the transport-key binding even if the durable action is still pending.
                existing = a
            else:
                if (
                    s.state != "open"
                    or s.suspension
                    or seq != s.last_seq + 1
                    or seq > s.action_limit
                ):
                    raise Rejected("action_sequence")
                world.verified_world(db, ctx.project, s)
                require_blind_session(db, ctx, sid)
                command = uuid4()
                db.execute(
                    """INSERT INTO experiment_action(project_id,id,session_id,seq,digest,delta,before_version,
                    attempt,version,state) VALUES (%s,%s,%s,%s,%s,%s,%s,1,1,'INTENT')""",
                    (ctx.project, command, sid, seq, digest, delta, s.world_version),
                )
                a = action(db, ctx.project, command)
                event = reserve_attempt(db, ctx, p.policy_id, s, a)
                _audit(db, ctx, "step", request, "registered_action", event)
                check_dispatch_budget(db, ctx.project, a)
                _origin(db, ctx, p.policy_id, s)
                return a
        return existing.result(s)

    def _deliver(
        self, ctx: CommandContext, sid: UUID, command: UUID, attempt: int
    ) -> ActionReceipt:
        try:
            self._send(ctx, sid, command, attempt)
        except TimeoutError as exc:
            with self._authorized(ctx, Scope.READ, write_project=True) as (db, p, _):
                a = action(db, ctx.project, command)
                if a.attempt == attempt:
                    uncertain(db, ctx, p.policy_id, session(db, ctx.project, sid), a)
            raise Rejected("execution_uncertain") from exc
        with self._authorized(ctx, Scope.READ, write_project=True) as (db, p, _):
            s = session(db, ctx.project, sid)
            _origin(db, ctx, p.policy_id, s)
            a = action(db, ctx.project, command)
            if s.state != "open" or a.state != "INTENT" or a.attempt != attempt:
                return a.result(s)
            state = world.apply_reports(db, ctx, p.policy_id, s, a, attempt)
            result = action(db, ctx.project, command)
            _origin(db, ctx, p.policy_id, s)
        if state == "QUARANTINED":
            raise Rejected("world_quarantined")
        return result.result(s)

    @_retry_contention
    def _send(self, ctx: CommandContext, sid: UUID, command: UUID, attempt: int) -> None:
        with self._authorized(ctx, Scope.READ, write_project=True) as (db, p, _):
            s = session(db, ctx.project, sid)
            _origin(db, ctx, p.policy_id, s)
            a = action(db, ctx.project, command)
            if (s.state, a.state, a.session_id, a.attempt, a.before_version) != (
                "open",
                "INTENT",
                sid,
                attempt,
                s.world_version,
            ):
                raise Rejected("dispatch_fenced")
            require_blind_session(db, ctx, sid)
            world.execute(db, ctx, s, a)
            check_dispatch_budget(db, ctx.project, a)
            _origin(db, ctx, p.policy_id, s)

    @_retry_contention
    def reconcile(
        self, ctx: CommandContext, command: UUID, attempt: int, *, fence_missing: bool = False
    ) -> str:
        """Private receipt query. Local absence can be certified only after atomically fencing the attempt."""
        with self._maintenance(ctx) as (db, _, p, _grant):
            a = action(db, ctx.project, command)
            s = session(db, ctx.project, a.session_id)
            if a.attempt == attempt and a.state == "INTENT":
                uncertain(db, ctx, p.policy_id, s, a)
                s = session(db, ctx.project, s.id)
                a = action(db, ctx.project, command)
            if (
                fence_missing
                and a.attempt == attempt
                and a.state == "UNKNOWN"
                and not world.reports(db, ctx.project, command, attempt)
            ):
                db.execute(
                    "INSERT INTO world_report VALUES (%s,%s,%s,%s,false,true,%s,NULL,0)",
                    (ctx.project, uuid4(), command, attempt, a.before_version),
                )
            return world.apply_reports(db, ctx, p.policy_id, s, a, attempt)

    @_retry_contention
    def resume_after_reconcile(self, ctx: CommandContext, command: UUID) -> SessionView:
        request = _request(ctx, "resume_after_reconcile", command)
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, p, g):
            a = action(db, ctx.project, command)
            s = session(db, ctx.project, a.session_id)
            _origin(db, ctx, p.policy_id, s, host=True)
            if prior := _replay(db, ctx, request, g):
                world.safe_world(db, ctx.project, s)
                return replay_view(db, ctx.project, s, prior)
            if (s.state, s.suspension, a.state, s.last_seq, s.world_version) != (
                "suspended",
                command,
                "COMMITTED",
                a.seq,
                a.before_version + 1,
            ):
                raise Rejected("resume_guard")
            world.verified_world(db, ctx.project, s)
            event = session_state(db, ctx, p.policy_id, s, "open", "reconciled", command)
            _audit(db, ctx, "resume_after_reconcile", request, "reconciled", event)
            _origin(db, ctx, p.policy_id, s, host=True)
            return session(db, ctx.project, s.id).view()

    def retry_same_command(
        self, ctx: CommandContext, command: UUID, prior_attempt: int
    ) -> ActionReceipt:
        request = _request(ctx, "retry_same_command", [command, prior_attempt])
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, p, g):
            a = action(db, ctx.project, command)
            s = session(db, ctx.project, a.session_id)
            origin = _origin(db, ctx, p.policy_id, s, host=True)
            if _replay(db, ctx, request, g):
                world.safe_world(db, ctx.project, s)
                return a.result(s)
            if (s.state, s.suspension, a.state, s.last_seq + 1, s.world_version, a.attempt) != (
                "suspended",
                command,
                "NOT_EXECUTED",
                a.seq,
                a.before_version,
                prior_attempt,
            ) or a.attempt >= s.attempt_limit:
                raise Rejected("retry_guard")
            evidence = world.reports(db, ctx.project, command, prior_attempt)
            if not any(r.fenced and not r.executed for r in evidence):
                raise Rejected("dispatch_not_fenced")
            state = world.apply_reports(db, ctx, p.policy_id, s, a, prior_attempt)
            if state != "QUARANTINED":
                world.verified_world(db, ctx.project, s)
                db.execute(
                    """UPDATE experiment_action SET state='INTENT',version=version+1,attempt=attempt+1
                           WHERE project_id=%s AND id=%s""",
                    (ctx.project, command),
                )
                new_attempt = action(db, ctx.project, command)
                reserve_attempt(db, ctx, p.policy_id, s, new_attempt)
                event = session_state(
                    db, ctx, p.policy_id, s, "open", "retry_same_command", command
                )
                _audit(db, ctx, "retry_same_command", request, "prior_attempt_fenced", event)
                check_dispatch_budget(db, ctx.project, new_attempt)
                _origin(db, ctx, p.policy_id, s, host=True)
        if state == "QUARANTINED":
            raise Rejected("world_quarantined")
        return self._deliver(origin, s.id, command, prior_attempt + 1)

    @_retry_contention
    def abandon(self, ctx: CommandContext, command: UUID, reason: str) -> None:
        if not reason or len(reason) > 4096:
            raise Rejected("invalid_reason")
        request = _request(ctx, "abandon_action", [command, reason])
        with self._maintenance(ctx) as (db, _, p, g):
            if _replay(db, ctx, request, g):
                return
            a = action(db, ctx.project, command)
            if a.state not in ("UNKNOWN", "NOT_EXECUTED"):
                raise Rejected("abandon_guard")
            s = session(db, ctx.project, a.session_id)
            db.execute(
                "UPDATE experiment_action SET state='ABANDONED',version=version+1 WHERE project_id=%s AND id=%s",
                (ctx.project, command),
            )
            event = fact(
                db,
                ctx,
                p.policy_id,
                "Action.Reconciled" if a.state == "UNKNOWN" else "Action.NotExecuted",
                command,
                a.version + 1,
                {"state": "ABANDONED", "reason": reason, "attempt": a.attempt},
            )
            if s.state in ("open", "suspended"):
                session_state(db, ctx, p.policy_id, s, "closed", "abandoned", command)
                db.execute(
                    """INSERT INTO sample_terminal SELECT project_id,session_id,false,'abandoned'
                    FROM sample_session WHERE project_id=%s AND session_id=%s""",
                    (ctx.project, s.id),
                )
            _audit(db, ctx, "abandon_action", request, "retain_unsettled_exposure", event)
