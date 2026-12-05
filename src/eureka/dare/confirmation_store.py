"""Trusted reads used by formal admission and private session allocation."""

from typing import Any
from uuid import UUID, uuid4

from psycopg import Connection

from eureka.dare.domain.authority import CommandContext, Rejected
from eureka.dare.domain.research import known_condition
from eureka.dare.postgres import _digest, _one


def formal_package(
    db: Connection, project: UUID, policy: UUID, pkg: dict[str, Any], *, allow_scored: bool = False
) -> bool:
    binding = {k: v for k, v in pkg.items() if k not in ("batch", "sampling_plan")}
    row = db.execute(
        """SELECT s.archive,s.digest,p.sha256,s.package,p.archive FROM frozen_snapshot s JOIN confirmation_batch b
                ON (b.project_id,b.snapshot_id)=(s.project_id,s.id)
            JOIN intent_freeze f ON (f.project_id,f.id,f.batch_ref)=(s.project_id,s.id,b.id)
            JOIN confirmation_protocol p ON (p.project_id,p.id)=(s.project_id,s.protocol_id)
            WHERE s.project_id=%s AND s.id=%s AND b.id=%s AND p.policy_id=%s
            AND f.binding_sha256=%s AND f.sampling_plan_ref=%s
            AND NOT EXISTS(SELECT 1 FROM confirmation_withdrawal w
                WHERE (w.project_id,w.protocol_id)=(p.project_id,p.id))
            AND (%s OR (NOT confirmation_closed(b.id) AND EXISTS(SELECT FROM confirmation_admission a
                WHERE (a.project_id,a.batch_id)=(b.project_id,b.id) AND a.reason IS NULL)))""",
        (
            project,
            pkg.get("snapshot"),
            pkg.get("batch"),
            policy,
            _digest(binding),
            pkg.get("sampling_plan"),
            allow_scored,
        ),
    ).fetchone()
    return bool(
        row
        and all(
            known_condition(v)
            for k, v in row[0]["objects"][row[0]["bindings"]["conditions"]].items()
            if k != "independent"
        )
        and row[3] == binding
        and row[4] == row[0]
        and _digest(row[0]) == row[2]
        and _digest([row[0], binding]) == row[1]
    )


def task_batch(
    db: Connection, project: UUID, task: UUID, policy: UUID, *, allow_scored: bool = False
) -> UUID:
    row = db.execute(
        """SELECT i.package,t.package_sha256 FROM decision_task d JOIN research_intent i
            ON (i.project_id,i.id)=(d.project_id,d.intent_id) JOIN task t
            ON (t.project_id,t.id,t.package_ref)=(d.project_id,d.task_id,i.id)
            WHERE d.project_id=%s AND t.id=%s AND t.formal""",
        (project, task),
    ).fetchone()
    if (
        not row
        or row[1] != _digest(row[0])
        or not formal_package(db, project, policy, row[0], allow_scored=allow_scored)
    ):
        raise Rejected("freeze_required")
    return UUID(row[0]["batch"])


def blind_executor(db: Connection, project: UUID, actor: UUID) -> bool:
    return not db.execute(
        "SELECT 1 FROM confirmation_role WHERE project_id=%s AND actor_id=%s", (project, actor)
    ).fetchone()


def formal_session(db: Connection, project: UUID, session: UUID) -> bool:
    return (
        db.execute(
            """SELECT 1 FROM experiment_session s JOIN run r ON (r.project_id,r.id)=(s.project_id,s.run_id)
        JOIN task t ON (t.project_id,t.id)=(r.project_id,r.task_id)
        WHERE s.project_id=%s AND s.id=%s AND t.formal""",
            (project, session),
        ).fetchone()
        is not None
    )


def require_blind_session(db: Connection, ctx: CommandContext, session: UUID) -> None:
    if not formal_session(db, ctx.project, session):
        return
    if db.execute(
        """SELECT 1 FROM sample_session s JOIN confirmation_admission a
        ON (a.project_id,a.id)=(s.project_id,s.sample_id) WHERE s.project_id=%s AND s.session_id=%s
        AND (a.reason IS NOT NULL OR confirmation_closed(a.batch_id))""",
        (ctx.project, session),
    ).fetchone():
        raise Rejected("sample_ineligible")


def bind_session(
    db: Connection,
    ctx: CommandContext,
    policy: UUID,
    task: UUID,
    sid: UUID,
    checkpoint: UUID | None,
) -> None:
    (formal,) = _one(
        db.execute("SELECT formal FROM task WHERE project_id=%s AND id=%s", (ctx.project, task))
    )
    if not formal:
        return
    batch = task_batch(db, ctx.project, task, policy)
    if checkpoint or not blind_executor(db, ctx.project, ctx.actor):
        raise Rejected("blind_assignment_required")
    row = db.execute(
        """SELECT a.id,a.source_id,a.unit_id FROM confirmation_sample a
                WHERE project_id=%s AND batch_id=%s AND NOT EXISTS(SELECT 1 FROM sample_session b
                JOIN experiment_session s ON (s.project_id,s.id)=(b.project_id,b.session_id)
                WHERE (b.project_id,b.sample_id)=(a.project_id,a.id) AND (s.run_id=(
                    SELECT run_id FROM experiment_session WHERE project_id=a.project_id AND id=%s)
                    OR EXISTS(SELECT FROM experiment_action z WHERE z.project_id=s.project_id
                        AND z.session_id=s.id AND z.seq=1 AND z.state='COMMITTED')))
                AND EXISTS(SELECT FROM confirmation_admission ok WHERE (ok.project_id,ok.id)=(a.project_id,a.id)
                    AND ok.reason IS NULL)
                ORDER BY ordinal,arm DESC LIMIT 1""",
        (ctx.project, batch, sid),
    ).fetchone()
    if not row:
        raise Rejected("sample_plan_exhausted")
    sample, source, unit = row
    bound = db.execute(
        """INSERT INTO sample_session SELECT e.project_id,s.id,%s,e.conditions,s.run_id
              FROM executor_profile e JOIN experiment_session s ON s.project_id=e.project_id AND s.id=%s
              JOIN run_executor r ON (r.project_id,r.run_id,r.kind,r.attestation)=(s.project_id,s.run_id,e.kind,e.attestation)
              WHERE (e.project_id,e.grant_id,e.consent_version)=(%s,%s,%s)
              AND e.kind='controlled_program' RETURNING session_id""",
        (sample, sid, ctx.project, ctx.grant, ctx.consent_version),
    ).fetchone()
    if not bound:
        raise Rejected("blind_assignment_required")
    db.execute(
        "INSERT INTO sample_exposure VALUES (%s,%s,%s,%s,%s,'blind_assignment')",
        (ctx.project, uuid4(), source, unit, ctx.actor),
    )
