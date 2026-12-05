"""Private DARE process for explicitly bound project-governance recovery scans."""

import hashlib
import logging
import signal
from os import environ
from threading import Event
from types import FrameType
from uuid import UUID, uuid4

import psycopg
from psycopg.conninfo import make_conninfo

from eureka.dare.domain.authority import CommandContext, Rejected
from eureka.dare.postgres_recovery import PostgresLeaseRecovery

logger = logging.getLogger(__name__)


def scanner_role(database: str) -> str:
    return "eureka_recovery_" + hashlib.sha256(database.encode()).hexdigest()[:32]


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
    )
    service = PostgresLeaseRecovery(conninfo)
    last: UUID | None = None
    logger.info("recovery_started")
    while not stopped.is_set():
        try:
            with psycopg.connect(conninfo) as db:
                rows = db.execute(
                    """SELECT project_id,actor_id,grant_id,consent_version,
                            global_generation,project_generation FROM recovery_binding
                            WHERE %s::uuid IS NULL OR project_id>%s ORDER BY project_id LIMIT 32""",
                    (last, last),
                ).fetchall()
            for project, actor, grant, consent, global_gen, project_gen in rows:
                if stopped.is_set():
                    break
                ctx = CommandContext(
                    project, actor, grant, consent, global_gen, project_gen, 0, uuid4(), uuid4()
                )
                try:
                    service.recover_one(ctx)
                except Rejected as error:
                    logger.info("recovery_denied project=%s reason=%s", project, error)
            last = rows[-1][0] if len(rows) == 32 else None
        except psycopg.OperationalError as error:
            logger.warning("recovery_database_unavailable sqlstate=%s", error.sqlstate)
        stopped.wait(1)
    logger.info("recovery_stopped")


if __name__ == "__main__":
    main()
