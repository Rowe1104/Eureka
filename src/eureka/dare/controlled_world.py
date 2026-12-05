"""Host-owned offline counter environment. No plugin SQL, hidden input or network I/O."""

from dataclasses import dataclass
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.rows import class_row

from eureka.dare.domain.authority import CommandContext, Rejected
from eureka.dare.postgres import _one
from eureka.dare.session_store import (
    Action,
    Session,
    action,
    close_session,
    fact,
    session,
    session_state,
    settle,
    uncertain,
)


@dataclass(frozen=True)
class Report:
    id: UUID
    executed: bool
    fenced: bool
    after_version: int
    observation: int | None
    ticks: int | None


def quarantined(db: Connection, project: UUID, session_id: UUID) -> bool:
    if db.execute(
        "SELECT 1 FROM world_dispute WHERE project_id=%s AND session_id=%s", (project, session_id)
    ).fetchone():
        return True
    # Stop sends even if the scanner has not yet consumed a late contradictory receipt.
    return (
        db.execute(
            """SELECT 1 FROM experiment_action a JOIN world_report r
       ON (r.project_id,r.action_id)=(a.project_id,a.id) WHERE a.project_id=%s AND a.session_id=%s
       AND (r.executed OR r.fenced) GROUP BY r.action_id,r.attempt
       HAVING count(DISTINCT (r.executed,r.after_version,r.observation))>1 OR count(DISTINCT r.ticks)>1
       LIMIT 1""",
            (project, session_id),
        ).fetchone()
        is not None
    )


def safe_world(db: Connection, project: UUID, s: Session) -> None:
    if quarantined(db, project, s.id):
        raise Rejected("world_quarantined")


def verified_world(db: Connection, project: UUID, s: Session) -> None:
    safe_world(db, project, s)
    if db.execute(
        "SELECT version,position FROM controlled_world WHERE project_id=%s AND session_id=%s",
        (project, s.id),
    ).fetchone() != (s.world_version, s.observation):
        raise Rejected("world_changed")


def execute(db: Connection, ctx: CommandContext, s: Session, a: Action) -> None:
    """Only the winner of the durable intent may call this private executor."""
    verified_world(db, ctx.project, s)
    key = (ctx.project, a.id, a.attempt)
    if db.execute(
        "SELECT 1 FROM world_report WHERE project_id=%s AND action_id=%s AND attempt=%s", key
    ).fetchone():
        raise Rejected("dispatch_fenced")
    (available,) = _one(
        db.execute(
            "SELECT available FROM controlled_world WHERE project_id=%s AND session_id=%s",
            (ctx.project, s.id),
        )
    )
    after = a.before_version + int(available)
    observation = None
    if available:
        observation = s.observation + a.delta
        db.execute(
            "UPDATE controlled_world SET version=%s,position=%s WHERE project_id=%s AND session_id=%s",
            (after, observation, ctx.project, s.id),
        )
    db.execute(
        "INSERT INTO world_report VALUES (%s,%s,%s,%s,%s,true,%s,%s,1)",
        (ctx.project, uuid4(), a.id, a.attempt, available, after, observation),
    )


def reports(db: Connection, project: UUID, command: UUID, attempt: int) -> list[Report]:
    with db.cursor(row_factory=class_row(Report)) as cur:
        return cur.execute(
            """SELECT id,executed,fenced,after_version,observation,ticks FROM world_report
             WHERE project_id=%s AND action_id=%s AND attempt=%s ORDER BY ticks NULLS LAST,id""",
            (project, command, attempt),
        ).fetchall()


def dispute(
    db: Connection, ctx: CommandContext, policy: UUID, s: Session, a: Action, report: Report
) -> None:
    db.execute(
        """INSERT INTO world_dispute VALUES (%s,%s,%s,'conflicting_world_receipt')
                  ON CONFLICT DO NOTHING""",
        (ctx.project, s.id, report.id),
    )
    if s.state == "open":
        session_state(db, ctx, policy, s, "suspended", "world_quarantined", a.id)


def apply_reports(
    db: Connection, ctx: CommandContext, policy: UUID, s: Session, a: Action, attempt: int
) -> str:
    """Settle only the specified attempt. A late corroboration can settle a previously unknown fee."""
    (effect,) = _one(
        db.execute(
            """SELECT effect_id FROM action_dispatch WHERE project_id=%s
                AND action_id=%s AND attempt=%s""",
            (ctx.project, a.id, attempt),
        )
    )
    evidence = reports(db, ctx.project, a.id, attempt)
    with db.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO world_report_checked VALUES (%s,%s) ON CONFLICT DO NOTHING",
            [(ctx.project, r.id) for r in evidence],
        )
    conclusive = [r for r in evidence if r.executed or r.fenced]
    if not conclusive:
        return a.state
    r = conclusive[0]
    facts = {(v.executed, v.after_version, v.observation) for v in conclusive}
    costs = {v.ticks for v in conclusive if v.ticks is not None}
    if (
        len(facts) != 1
        or len(costs) > 1
        or r.after_version != a.before_version + int(r.executed)
        or (
            r.executed
            and a.state in ("INTENT", "UNKNOWN")
            and a.attempt == attempt
            and r.observation != s.observation + a.delta
        )
    ):
        dispute(db, ctx, policy, s, a, r)
        return "QUARANTINED"
    if db.execute(
        "SELECT 1 FROM world_dispute WHERE project_id=%s AND session_id=%s", (ctx.project, s.id)
    ).fetchone():
        return "QUARANTINED"
    settle(db, ctx, policy, s, effect, r.id, r.executed, r.ticks)
    if a.attempt != attempt or a.state not in ("INTENT", "UNKNOWN"):
        return a.state
    state = "COMMITTED" if r.executed else "NOT_EXECUTED"
    kind = (
        "Action.Reconciled"
        if a.state == "UNKNOWN"
        else ("Action.Committed" if r.executed else "Action.NotExecuted")
    )
    db.execute(
        """UPDATE experiment_action SET state=%s,version=version+1,receipt=%s,observation=%s
                  WHERE project_id=%s AND id=%s""",
        (state, r.id if r.executed else None, r.observation, ctx.project, a.id),
    )
    fact(
        db,
        ctx,
        policy,
        kind,
        a.id,
        a.version + 1,
        {"attempt": attempt, "state": state, "report": r.id},
    )
    if r.executed:
        if s.last_seq + 1 != a.seq or s.world_version != a.before_version:
            raise Rejected("action_sequence")
        db.execute(
            """UPDATE experiment_session SET last_seq=%s,world_version=%s,observation=%s,version=version+1
                   WHERE project_id=%s AND id=%s""",
            (a.seq, r.after_version, r.observation, ctx.project, s.id),
        )
        fact(
            db,
            ctx,
            policy,
            "Session.Stepped",
            s.id,
            s.version + 1,
            {"action": a.id, "seq": a.seq, "world_version": r.after_version},
        )
    elif s.state == "open":
        session_state(db, ctx, policy, s, "suspended", "not_executed", a.id)
    return state


def recover_pending(db: Connection, ctx: CommandContext, policy: UUID) -> UUID | None:
    """Bounded recovery tick. Quiesce interrupted sends and read late receipts without dispatch."""
    expired = db.execute(
        """SELECT id FROM experiment_session WHERE project_id=%s
               AND state IN ('open','suspended') AND expires_at<=clock_timestamp()
               ORDER BY expires_at,id LIMIT 1""",
        (ctx.project,),
    ).fetchone()
    if expired:
        return close_session(db, ctx, policy, session(db, ctx.project, expired[0]), "expired")
    row = db.execute(
        """SELECT a.id,d.attempt FROM experiment_action a JOIN action_dispatch d
        ON (d.project_id,d.action_id)=(a.project_id,a.id)
        WHERE a.project_id=%s AND NOT EXISTS(SELECT FROM world_dispute q WHERE
            (q.project_id,q.session_id)=(a.project_id,a.session_id))
        AND (a.state<>'INTENT' OR d.registered_at<=clock_timestamp()-interval '5 seconds')
        AND ((a.state='INTENT' AND a.attempt=d.attempt) OR EXISTS(
            SELECT FROM world_report r LEFT JOIN world_report_checked c
            ON (c.project_id,c.report_id)=(r.project_id,r.id)
            WHERE (r.project_id,r.action_id,r.attempt)=(d.project_id,d.action_id,d.attempt)
            AND c.report_id IS NULL))
        ORDER BY d.registered_at,a.id,d.attempt LIMIT 1""",
        (ctx.project,),
    ).fetchone()
    if row is None:
        return None
    command, attempt = row
    a = action(db, ctx.project, command)
    s = session(db, ctx.project, a.session_id)
    if a.state == "INTENT" and a.attempt == attempt:
        uncertain(db, ctx, policy, s, a)
        s = session(db, ctx.project, s.id)
        a = action(db, ctx.project, command)
    apply_reports(db, ctx, policy, s, a, attempt)
    event: UUID = _one(
        db.execute(
            """SELECT id FROM domain_event WHERE project_id=%s
        AND aggregate_type='action' AND aggregate_id=%s ORDER BY aggregate_version DESC LIMIT 1""",
            (ctx.project, command),
        )
    )[0]
    return event
