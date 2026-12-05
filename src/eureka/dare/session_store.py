"""Transaction participants. The caller holds the project fence across reads and writes."""

from dataclasses import dataclass, replace
from datetime import datetime
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.rows import class_row

from eureka.dare.confirmation_store import formal_session
from eureka.dare.domain.authority import CommandContext, Rejected
from eureka.dare.domain.sessions import ActionReceipt, SessionView
from eureka.dare.postgres import _event, _one
from eureka.dare.postgres_budget import Entry, _balance, _post, settle_evidence


@dataclass(frozen=True)
class Session:
    id: UUID
    run_id: UUID
    world_id: UUID
    expires_at: datetime
    state: str
    world_version: int
    observation: int
    last_seq: int
    action_limit: int
    attempt_limit: int
    version: int
    suspension: UUID | None

    def view(self) -> SessionView:
        return SessionView(
            self.id,
            self.run_id,
            self.world_id,
            self.expires_at,
            self.state,
            self.world_version,
            self.last_seq + 1,
            self.action_limit - self.last_seq,
            self.observation,
        )


@dataclass(frozen=True)
class Action:
    id: UUID
    session_id: UUID
    seq: int
    digest: str
    delta: int
    before_version: int
    attempt: int
    version: int
    state: str
    receipt: UUID | None
    observation: int | None

    def result(self, s: Session) -> ActionReceipt:
        if self.receipt is None or self.observation is None:
            raise Rejected("execution_uncertain")
        remaining = s.action_limit - self.seq
        return ActionReceipt(
            s.id,
            self.receipt,
            self.seq,
            self.before_version + 1,
            remaining,
            self.observation,
            remaining == 0,
        )


def session(db: Connection, project: UUID, sid: UUID) -> Session:
    with db.cursor(row_factory=class_row(Session)) as cur:
        return _one(
            cur.execute(
                """SELECT id,run_id,world_id,expires_at,state,world_version,observation,
            last_seq,action_limit,attempt_limit,version,suspension FROM experiment_session
            WHERE project_id=%s AND id=%s""",
                (project, sid),
            )
        )


def action(db: Connection, project: UUID, command: UUID) -> Action:
    with db.cursor(row_factory=class_row(Action)) as cur:
        return _one(
            cur.execute(
                """SELECT id,session_id,seq,digest,delta,before_version,attempt,version,
            state,receipt,observation FROM experiment_action WHERE project_id=%s AND id=%s""",
                (project, command),
            )
        )


def fact(
    db: Connection,
    ctx: CommandContext,
    policy: UUID,
    kind: str,
    entity: UUID,
    version: int,
    data: object,
) -> UUID:
    return _event(
        db,
        ctx,
        event_type=kind,
        aggregate=kind.split(".")[0].lower(),
        entity=entity,
        version=version,
        policy=policy,
        payload=data,
    )


def session_state(
    db: Connection,
    ctx: CommandContext,
    policy: UUID,
    s: Session,
    target: str,
    reason: str,
    command: UUID | None = None,
) -> UUID:
    db.execute(
        """UPDATE experiment_session SET state=%s,suspension=%s,version=version+1
                WHERE project_id=%s AND id=%s""",
        (target, command if target == "suspended" else None, ctx.project, s.id),
    )
    kind = {
        "suspended": "Session.Interrupted",
        "expired": "Session.Interrupted",
        "closed": "Session.Closed",
        "open": "Session.Resumed",
    }[target]
    return fact(
        db,
        ctx,
        policy,
        kind,
        s.id,
        s.version + 1,
        {
            "state": target,
            "reason": reason,
            "action": command,
            "last_seq": s.last_seq,
            "world_version": s.world_version,
        },
    )


def replay_view(db: Connection, project: UUID, s: Session, event: UUID) -> SessionView:
    """Return the original acknowledged prefix even after a subsequent late settlement."""
    state, seq, version, position = _one(
        db.execute(
            """WITH response AS (
        SELECT convert_from(payload_bytes,'UTF8')::jsonb AS v FROM domain_event WHERE
        project_id=%s AND id=%s AND aggregate_id=%s)
        SELECT v->>'state',(v->>'last_seq')::integer,(v->>'world_version')::bigint,
               coalesce(a.observation,base.observation,0) FROM response,experiment_session s
        LEFT JOIN experiment_action base ON (base.project_id,base.id)=(s.project_id,s.checkpoint)
        LEFT JOIN experiment_action a ON (a.project_id,a.session_id)=(s.project_id,s.id)
            AND a.seq=(SELECT (v->>'last_seq')::integer FROM response)
        WHERE s.project_id=%s AND s.id=%s""",
            (project, event, s.id, project, s.id),
        )
    )
    return replace(s, state=state, last_seq=seq, world_version=version, observation=position).view()


def uncertain(db: Connection, ctx: CommandContext, policy: UUID, s: Session, a: Action) -> None:
    if a.state == "INTENT":
        db.execute(
            """UPDATE experiment_action SET state='UNKNOWN',version=version+1
                   WHERE project_id=%s AND id=%s""",
            (ctx.project, a.id),
        )
        fact(db, ctx, policy, "Action.Uncertain", a.id, a.version + 1, {"attempt": a.attempt})
        if s.state == "open":
            session_state(db, ctx, policy, s, "suspended", "missing_receipt", a.id)


def close_sessions(
    db: Connection, ctx: CommandContext, policy: UUID, run: UUID, reason: str
) -> None:
    row = db.execute(
        """SELECT id FROM experiment_session WHERE project_id=%s AND run_id=%s
                   AND state IN ('open','suspended')""",
        (ctx.project, run),
    ).fetchone()
    if row:
        s = session(db, ctx.project, row[0])
        close_session(db, ctx, policy, s, reason)


def close_session(
    db: Connection,
    ctx: CommandContext,
    policy: UUID,
    s: Session,
    reason: str,
    *,
    abort: bool | None = None,
) -> UUID:
    # Lifecycle callers use the typed Run-close cause. A client reason is only audit text.
    target = "expired" if abort is None and reason == "expired" else "closed"
    normal = reason == "completed" if abort is None else not abort
    if normal and (
        s.state != "open"
        or db.execute(
            """SELECT 1 FROM experiment_action
        WHERE project_id=%s AND session_id=%s AND state IN ('INTENT','UNKNOWN','NOT_EXECUTED')""",
            (ctx.project, s.id),
        ).fetchone()
    ):
        raise Rejected("pending_action")
    event = session_state(db, ctx, policy, s, target, reason, s.suspension)
    if formal_session(db, ctx.project, s.id):
        db.execute(
            """INSERT INTO sample_terminal SELECT project_id,session_id,%s,%s FROM sample_session
                WHERE project_id=%s AND session_id=%s""",
            (normal, reason, ctx.project, s.id),
        )
    row = db.execute(
        """SELECT id FROM experiment_action WHERE project_id=%s AND session_id=%s
                   AND state='INTENT'""",
        (ctx.project, s.id),
    ).fetchone()
    if row:
        uncertain(db, ctx, policy, session(db, ctx.project, s.id), action(db, ctx.project, row[0]))
    return event


def reserve_attempt(
    db: Connection, ctx: CommandContext, policy: UUID, s: Session, a: Action
) -> UUID:
    """Counter v1 consumes at most one logical action and one processing tick per attempt.
    Charge every applicable account for each unit, including per-domain accounts.
    """
    effect = uuid4()
    rows = db.execute(
        """SELECT r.account_id,b.unit_ref,b.starts_at<=clock_timestamp()
                AND clock_timestamp()<b.ends_at FROM reservation r JOIN budget_account b
                ON (b.project_id,b.id)=(r.project_id,r.account_id) WHERE r.project_id=%s AND
                r.run_id=%s AND b.kind='resource' AND b.unit_ref IN ('action','world_tick')
                ORDER BY r.account_id FOR UPDATE OF r,b""",
        (ctx.project, s.run_id),
    ).fetchall()
    if {r[1] for r in rows} != {"action", "world_tick"}:
        raise Rejected("budget_bounds_unknown")
    for account, _, active in rows:
        remaining, held, closed = _balance(db, ctx.project, s.run_id, account)
        if closed or not active or remaining - held < 1:
            raise Rejected("exposure_exceeds_reservation")
        db.execute(
            """UPDATE reservation SET unknown_held=unknown_held+1 WHERE
                   project_id=%s AND run_id=%s AND account_id=%s""",
            (ctx.project, s.run_id, account),
        )
        _post(db, ctx, policy, s.run_id, account, Entry("unknown", effect, 1, unknown=1))
    db.execute(
        "INSERT INTO action_dispatch VALUES (%s,%s,%s,%s)", (ctx.project, a.id, a.attempt, effect)
    )
    return fact(
        db,
        ctx,
        policy,
        "Action.IntentRegistered",
        a.id,
        a.version,
        {
            "session": s.id,
            "world": s.world_id,
            "run": s.run_id,
            "seq": a.seq,
            "digest": a.digest,
            "before": a.before_version,
            "attempt": a.attempt,
            "effect": effect,
        },
    )


def settle(
    db: Connection,
    ctx: CommandContext,
    policy: UUID,
    s: Session,
    effect: UUID,
    report: UUID,
    executed: bool,
    ticks: int | None,
) -> None:
    rows = db.execute(
        """SELECT l.account_id,b.unit_ref FROM budget_ledger l JOIN budget_account b
         ON (b.project_id,b.id)=(l.project_id,l.account_id) WHERE l.project_id=%s AND l.run_id=%s
         AND l.effect_id=%s AND l.kind='unknown' ORDER BY l.account_id""",
        (ctx.project, s.run_id, effect),
    ).fetchall()
    for account, unit in rows:
        actual = int(executed) if unit == "action" else ticks
        if actual is None:
            continue
        key = (ctx.project, s.run_id, account, effect)
        if db.execute(
            """SELECT 1 FROM budget_ledger WHERE project_id=%s AND run_id=%s
                AND account_id=%s AND effect_id=%s AND kind='settle'""",
            key,
        ).fetchone():
            continue
        evidence = uuid4()
        db.execute("SELECT session_meter_evidence(%s,%s,%s)", (report, account, evidence))
        settle_evidence(db, ctx, policy, evidence)


def check_dispatch_budget(db: Connection, project: UUID, a: Action) -> None:
    row = db.execute(
        """SELECT count(DISTINCT b.unit_ref),
        bool_and(NOT r.closed AND b.starts_at<=clock_timestamp() AND clock_timestamp()<b.ends_at)
        FROM action_dispatch d JOIN budget_ledger l ON (l.project_id,l.effect_id)=(d.project_id,d.effect_id)
        JOIN budget_account b ON (b.project_id,b.id)=(l.project_id,l.account_id)
        JOIN reservation r ON (r.project_id,r.run_id,r.account_id)=(l.project_id,l.run_id,l.account_id)
        WHERE d.project_id=%s AND d.action_id=%s AND d.attempt=%s AND l.kind='unknown'""",
        (project, a.id, a.attempt),
    ).fetchone()
    if row != (2, True):
        raise Rejected("budget_window_closed")
