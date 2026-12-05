"""Entry point for the independent worker process."""

import logging
import signal
from argparse import ArgumentParser
from os import environ
from time import sleep
from types import FrameType
from uuid import UUID

import psycopg
from psycopg.conninfo import make_conninfo

from eureka.dare.postgres_events import EventWorker, LostLease, worker_role

logger = logging.getLogger(__name__)


def main() -> None:
    """Run the persistent event dispatcher with the dedicated service identity."""
    parser = ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action")
    rebuild = actions.add_parser("rebuild", help="schedule an isolated projection snapshot")
    rebuild.add_argument("project", type=UUID)
    rebuild.add_argument("namespace", type=UUID)
    repair = actions.add_parser("repair", help="requeue an acknowledged or parked event")
    repair.add_argument("project", type=UUID)
    repair.add_argument("event", type=UUID)
    repair.add_argument("--namespace", type=UUID, help="repair only this projection rebuild")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    stopped = False

    def stop(_signum: int, _frame: FrameType | None) -> None:
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, stop)

    database = environ["POSTGRES_DB"]
    worker = EventWorker(
        make_conninfo(
            host=environ["POSTGRES_HOST"],
            dbname=database,
            user=worker_role(database),
            password=environ["EVENT_WORKER_PASSWORD"],
        )
    )
    if args.action == "rebuild":
        worker.rebuild(args.project, args.namespace)
        return
    if args.action == "repair":
        destination = "projection:" + args.namespace.hex if args.namespace else "domain"
        if not worker.repair(args.project, args.event, destination):
            parser.exit(1, "No parked or acknowledged delivery matched.\n")
        return
    logger.info("worker_started")
    # A bounded wait allows Python to dispatch console signals on Windows.
    while not stopped:
        try:
            if not worker.step():
                sleep(0.25)
        except LostLease as error:
            logger.info("delivery_fenced job_id=%s", error)
        except psycopg.OperationalError as error:
            logger.warning("worker_database_unavailable sqlstate=%s", error.sqlstate)
            sleep(1)
    logger.info("worker_stopped")


if __name__ == "__main__":
    main()
