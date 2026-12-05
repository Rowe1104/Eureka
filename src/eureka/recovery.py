"""Private DARE process for explicitly bound project-governance recovery scans."""

import hashlib
import logging
import signal
from datetime import datetime
from os import environ
from threading import Event
from time import monotonic
from types import FrameType
from uuid import UUID, uuid4

import psycopg
from psycopg.conninfo import make_conninfo

from eureka.dare.domain.authority import CommandContext, Rejected
from eureka.dare.postgres_decisions import PostgresDecisions
from eureka.dare.postgres_recovery import PostgresLeaseRecovery

logger = logging.getLogger(__name__)


def scanner_role(database: str) -> str:
    return "eureka_recovery_" + hashlib.sha256(database.encode()).hexdigest()[:32]


def _scan_project(
    db: psycopg.Connection,
    service: PostgresLeaseRecovery,
    ctx: CommandContext,
    previous_due: datetime | None,
    token: UUID,
) -> None:
    # The business transaction has its own connection. Its rollback completes before
    # this login commits the fault record. CAS fences reports from a replaced binding
    # or an earlier scan. The recovery command itself serializes on the project.
    predicate = """WHERE (project_id,actor_id,grant_id,consent_version,global_generation,project_generation)=
                         (%s,%s,%s,%s,%s,%s) AND progress_token=%s"""
    binding = (
        ctx.project,
        ctx.actor,
        ctx.grant,
        ctx.consent_version,
        ctx.global_generation,
        ctx.project_generation,
        token,
    )
    try:
        event = service.recover_one(ctx)
    except Rejected as denied:
        reason = str(denied)
    except psycopg.DatabaseError as error:
        reason = error.sqlstate or "database_unavailable"
    else:
        if event is not None or previous_due is not None:
            db.execute(
                "UPDATE recovery_binding SET failures=0,last_error=NULL,retry_at=NULL " + predicate,
                binding,
            )
        return
    # 2/4/8/16 seconds, then isolate for a minute between probes. The persistent
    # deadline also bounds retries after restarting or running concurrent scanners.
    row = db.execute(
        """UPDATE recovery_binding SET failures=least(failures+1,5), last_error=%s,
                    retry_at=clock_timestamp()+make_interval(secs => CASE WHEN failures>=4 THEN 60
                        ELSE (2 << failures) END) """
        + predicate
        + " RETURNING failures,retry_at",
        (reason, *binding),
    ).fetchone()
    if row is not None:
        logger.warning(
            "recovery_project_wait project=%s reason=%s failures=%d retry_at=%s",
            ctx.project,
            reason,
            *row,
        )


def _decision_scan(db: psycopg.Connection, service: PostgresDecisions, ctx: CommandContext) -> None:
    # Lock the current binding and the Decision progress row through the independent
    # business transaction. Peer scanners skip active probes or persisted backoff.
    with db.transaction():
        row = db.execute(
            """SELECT d.failures FROM recovery_binding b JOIN decision_scan_progress d USING(project_id)
               WHERE (b.project_id,b.actor_id,b.grant_id,b.consent_version,b.global_generation,b.project_generation)
                 =(%s,%s,%s,%s,%s,%s) AND (d.retry_at IS NULL OR d.retry_at<=clock_timestamp())
               FOR SHARE OF b SKIP LOCKED FOR UPDATE OF d SKIP LOCKED""",
            (
                ctx.project,
                ctx.actor,
                ctx.grant,
                ctx.consent_version,
                ctx.global_generation,
                ctx.project_generation,
            ),
        ).fetchone()
        if row is None:
            return
        try:
            service.run_pending(ctx)
        except Rejected as denied:
            reason = str(denied)
        except psycopg.DatabaseError as error:
            reason = error.sqlstate or "database_unavailable"
        else:
            if row[0]:
                db.execute(
                    "UPDATE decision_scan_progress SET failures=0,last_error=NULL,retry_at=NULL WHERE project_id=%s",
                    (ctx.project,),
                )
            return
        failures, due = db.execute(
            """UPDATE decision_scan_progress SET failures=failures+1,last_error=%s,
               retry_at=clock_timestamp()+make_interval(secs=>CASE WHEN failures>=4 THEN 60 ELSE 2<<failures END)
               WHERE project_id=%s RETURNING failures,retry_at""",
            (reason, ctx.project),
        ).fetchall()[0]
        logger.warning(
            "decision_project_wait project=%s reason=%s failures=%s retry_at=%s",
            ctx.project,
            reason,
            failures,
            due,
        )


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    stopped = Event()

    def stop(_signum: int, _frame: FrameType | None) -> None:
        stopped.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    database = environ["POSTGRES_DB"]
    conninfo = make_conninfo(
        host=environ["POSTGRES_HOST"],
        dbname=database,
        user=scanner_role(database),
        password=environ["RECOVERY_PASSWORD"],
        connect_timeout=5,
        application_name="eureka-recovery",
        options="-c lock_timeout=5s -c statement_timeout=10s",
    )
    service = PostgresLeaseRecovery(conninfo)
    decisions = PostgresDecisions(conninfo)
    last: UUID | None = None
    metadata_wait: dict[UUID, float] = {}
    logger.info("recovery_started")
    while not stopped.is_set():
        metadata_wait = {key: due for key, due in metadata_wait.items() if due > monotonic()}
        try:
            with psycopg.connect(conninfo, autocommit=True) as db:
                rows = db.execute(
                    """SELECT project_id,actor_id,grant_id,consent_version,
                        global_generation,project_generation,retry_at,progress_token,
                        retry_at IS NULL OR retry_at<=statement_timestamp() FROM recovery_binding
                        WHERE (%s::uuid IS NULL OR project_id>%s)
                        ORDER BY project_id LIMIT 32""",
                    (last, last),
                ).fetchall()
                for (
                    project,
                    actor,
                    grant,
                    consent,
                    global_gen,
                    project_gen,
                    previous_due,
                    token,
                    lease_due,
                ) in rows:
                    if stopped.is_set():
                        break
                    ctx = CommandContext(
                        project, actor, grant, consent, global_gen, project_gen, 0, uuid4(), uuid4()
                    )
                    if lease_due and project not in metadata_wait:
                        try:
                            _scan_project(db, service, ctx, previous_due, token)
                        except psycopg.DatabaseError as error:
                            metadata_wait[project] = monotonic() + 60
                            logger.warning(
                                "recovery_progress_unavailable project=%s sqlstate=%s",
                                project,
                                error.sqlstate,
                            )
                    try:
                        _decision_scan(db, decisions, ctx)
                    except psycopg.DatabaseError as error:
                        logger.warning(
                            "decision_progress_unavailable project=%s sqlstate=%s",
                            project,
                            error.sqlstate,
                        )
            last = rows[-1][0] if len(rows) == 32 else None
        except psycopg.OperationalError as error:
            logger.warning("recovery_database_unavailable sqlstate=%s", error.sqlstate)
        stopped.wait(1)
    logger.info("recovery_stopped")


if __name__ == "__main__":
    main()
