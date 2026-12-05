"""Internal PostgreSQL delivery, consumer receipts and versioned projection rebuilds."""

import hashlib
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.resources import files
from uuid import UUID

import psycopg
from psycopg import Connection
from psycopg.rows import class_row
from psycopg.types.json import Jsonb

# Package the frozen contract with the installed worker. A parity test compares
# the complete document to the approved source, including the feedback exclusions.
REGISTRY = json.loads(files(__package__).joinpath("event-registry.json").read_text("utf-8"))
VERSION: str = REGISTRY["schema_version"]
SUBSCRIBERS: dict[str, tuple[str, ...]] = {
    event: tuple(name for name, types in REGISTRY["consumers"].items() if event in types)
    for event in REGISTRY["event_types"]
}
MAX_ATTEMPTS = 5
BATCH = 64


def worker_role(database: str) -> str:
    return "eureka_events_" + hashlib.sha256(database.encode()).hexdigest()[:32]


@dataclass(frozen=True)
class Delivery:
    id: UUID
    project_id: UUID
    event_id: UUID
    destination: str
    lease_token: UUID
    attempts: int


class Isolated(ValueError):
    """A received fact cannot safely advance a consumer."""


class LostLease(RuntimeError):
    """Another attempt owns the job or its database-clock lease has expired."""


class EventWorker:
    def __init__(self, conninfo: str):
        self.conninfo = conninfo

    @contextmanager
    def _transaction(self, project: UUID | None = None) -> Iterator[Connection]:
        with psycopg.connect(self.conninfo, connect_timeout=5) as db:
            db.execute("SELECT set_config('role',%s,true)", (worker_role(db.info.dbname),))
            db.execute("SET LOCAL lock_timeout='3s'")
            db.execute("SET LOCAL statement_timeout='30s'")
            if project is not None:
                db.execute("SELECT set_config('eureka.project_id',%s,true)", (str(project),))
            yield db

    def claim(self) -> Delivery | None:
        """Commit ownership before consuming. A fresh token fences every attempt."""
        with self._transaction() as db:
            row = db.execute("""SELECT id,attempts FROM outbox
                WHERE delivered_at IS NULL AND terminal_reason IS NULL
                    AND available_at<=statement_timestamp()
                    AND (leased_until IS NULL OR leased_until<=statement_timestamp())
                ORDER BY available_at,id LIMIT 1 FOR UPDATE SKIP LOCKED""").fetchone()
            if row is None:
                return None
            key, attempts = row
            if attempts >= MAX_ATTEMPTS:
                db.execute(
                    """UPDATE outbox SET terminal_reason='retry_exhausted',
                    last_error=coalesce(last_error,'lease_expired'),lease_token=NULL,
                    leased_until=NULL WHERE id=%s""",
                    (key,),
                )
                return None
            with db.cursor(row_factory=class_row(Delivery)) as cur:
                cur.execute(
                    """UPDATE outbox SET attempts=attempts+1,lease_token=gen_random_uuid(),
                    leased_until=clock_timestamp()+interval '30 seconds' WHERE id=%s
                    RETURNING id,project_id,event_id,destination,lease_token,attempts""",
                    (key,),
                )
                return cur.fetchone()

    @staticmethod
    def _fence(db: Connection, job: Delivery) -> None:
        if (
            db.execute(
                """SELECT id FROM outbox WHERE id=%s AND project_id=%s AND event_id=%s
            AND destination=%s AND lease_token=%s AND leased_until>clock_timestamp()
            FOR UPDATE""",
                (job.id, job.project_id, job.event_id, job.destination, job.lease_token),
            ).fetchone()
            is None
        ):
            raise LostLease(job.id)

    def envelope(self, job: Delivery) -> dict[str, object]:
        with self._transaction(job.project_id) as db:
            return self._source(db, job)

    @staticmethod
    def _source(db: Connection, job: Delivery) -> dict[str, object]:
        (source,) = db.execute(
            "SELECT envelope FROM event_envelope WHERE project_id=%s AND id=%s",
            (job.project_id, job.event_id),
        ).fetchall()[0]
        if not isinstance(source, dict):
            raise Isolated("invalid_envelope")
        return source

    def consume(self, job: Delivery, received: dict[str, object]) -> bool:
        """Commit receipts, follow-ups and projection together; acknowledge separately.

        Each pass fills at most BATCH missing predecessors from immutable committed
        facts. A genuine hole stops the aggregate. Other projects continue.
        """
        with self._transaction(job.project_id) as db:
            self._fence(db, job)
            source = self._source(db, job)
            _validate(received)
            if json.dumps(source, sort_keys=True) != json.dumps(received, sort_keys=True):
                raise Isolated("envelope_mismatch")
            if job.destination != "domain" and not re.fullmatch(
                r"projection:[a-f0-9]{32}", job.destination
            ):
                raise Isolated("unknown_destination")
            aggregate, entity = str(source["aggregate_type"]), UUID(str(source["aggregate_id"]))
            version = source["aggregate_version"]
            assert type(version) is int
            stream = (job.project_id, job.destination, aggregate, entity)
            db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                (json.dumps(stream, default=str),),
            )
            head = db.execute(
                """SELECT version FROM event_projection
                WHERE (project_id,namespace,aggregate_type,aggregate_id)=(%s,%s,%s,%s)""",
                stream,
            ).fetchone()
            previous = int(head[0]) if head else 0
            if previous >= version:
                # Business repair keeps the original inbox and natural keys.
                _record(db, job, source)
                return True
            upper = min(previous + BATCH, version)
            rows = db.execute(
                """SELECT v.envelope FROM domain_event e JOIN event_envelope v
                ON (v.project_id,v.id)=(e.project_id,e.id) JOIN outbox membership
                ON (membership.project_id,membership.event_id)=(e.project_id,e.id)
                AND membership.destination=%s WHERE e.project_id=%s
                AND e.aggregate_type=%s AND e.aggregate_id=%s AND e.aggregate_version BETWEEN %s AND %s
                ORDER BY e.aggregate_version""",
                (job.destination, job.project_id, aggregate, entity, previous + 1, upper),
            ).fetchall()
            if len(rows) != upper - previous:
                raise Isolated("missing_predecessor")
            for (event,) in rows:
                _validate(event)
                _record(db, job, event)
            db.execute(
                """INSERT INTO event_projection(project_id,namespace,aggregate_type,aggregate_id,version,event_id)
                VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(project_id,namespace,aggregate_type,aggregate_id)
                DO UPDATE SET version=excluded.version,event_id=excluded.event_id""",
                (*stream, upper, rows[-1][0]["event_id"]),
            )
            return upper == version

    def acknowledge(self, job: Delivery, *, complete: bool = True) -> None:
        with self._transaction(job.project_id) as db:
            self._fence(db, job)
            db.execute(
                """UPDATE outbox SET delivered_at=CASE WHEN %s THEN clock_timestamp() END,
                attempts=CASE WHEN %s THEN attempts ELSE 0 END,leased_until=NULL,lease_token=NULL,
                last_error=NULL WHERE id=%s""",
                (complete, complete, job.id),
            )

    def deliver(self, job: Delivery, received: dict[str, object]) -> None:
        """Persist bounded failure or quarantine independently of the rolled-back consume."""
        try:
            complete = self.consume(job, received)
        except (Isolated, psycopg.DatabaseError) as error:
            reason = (
                str(error) if isinstance(error, Isolated) else error.sqlstate or "database_error"
            )
            with self._transaction(job.project_id) as db:
                self._fence(db, job)
                terminal = None
                if isinstance(error, Isolated):
                    terminal = reason
                    db.execute(
                        """INSERT INTO event_quarantine(project_id,event_id,namespace,
                        lease_token,reason,received) VALUES (%s,%s,%s,%s,%s,%s)""",
                        (
                            job.project_id,
                            job.event_id,
                            job.destination,
                            job.lease_token,
                            reason,
                            Jsonb(received),
                        ),
                    )
                elif job.attempts >= MAX_ATTEMPTS:
                    terminal = "retry_exhausted"
                db.execute(
                    """UPDATE outbox SET last_error=%s,terminal_reason=%s,
                    available_at=clock_timestamp()+make_interval(secs=>%s),leased_until=NULL,lease_token=NULL
                    WHERE id=%s""",
                    (reason, terminal, 2**job.attempts, job.id),
                )
            return
        self.acknowledge(job, complete=complete)

    def step(self) -> bool:
        if job := self.claim():
            self.deliver(job, self.envelope(job))
            return True
        return False

    def rebuild(self, project: UUID, namespace: UUID) -> None:
        """Freeze membership once. Repeating the same request resumes that snapshot."""
        destination = "projection:" + namespace.hex
        with self._transaction(project) as db:
            if db.execute(
                """INSERT INTO projection_rebuild(project_id,namespace) VALUES (%s,%s)
                ON CONFLICT DO NOTHING RETURNING namespace""",
                (project, namespace),
            ).fetchone():
                db.execute(
                    """INSERT INTO outbox(project_id,event_id,destination)
                    SELECT project_id,id,%s FROM domain_event WHERE project_id=%s""",
                    (destination, project),
                )

    def repair(self, project: UUID, event: UUID, destination: str = "domain") -> bool:
        """Redeliver a parked or acknowledged job with its original identity."""
        with self._transaction(project) as db:
            row = db.execute(
                """UPDATE outbox SET delivered_at=NULL,terminal_reason=NULL,attempts=0,
                available_at=clock_timestamp(),leased_until=NULL,lease_token=NULL
                WHERE project_id=%s AND event_id=%s AND destination=%s
                AND (delivered_at IS NOT NULL OR terminal_reason IS NOT NULL) RETURNING id""",
                (project, event, destination),
            ).fetchone()
            return row is not None


def _validate(event: dict[str, object]) -> None:
    if event.get("schema_version") != VERSION:
        raise Isolated("unknown_version")
    kind = event.get("event_type")
    if not isinstance(kind, str) or kind not in SUBSCRIBERS:
        raise Isolated("unknown_type")
    # Remaining typed columns/constraints and the view form the canonical shape.
    # Only the free-form aggregate name and source array need extra bounds.
    aggregate, refs = event.get("aggregate_type"), event.get("source_refs")
    if not isinstance(aggregate, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}", aggregate
    ):
        raise Isolated("invalid_aggregate")
    if (
        not isinstance(refs, list)
        or len(refs) > 512
        or not all(isinstance(ref, str) for ref in refs)
    ):
        raise Isolated("invalid_source_refs")


def _record(db: Connection, job: Delivery, source: dict[str, object]) -> None:
    consumers = (
        SUBSCRIBERS[str(source["event_type"])] if job.destination == "domain" else ("Projection",)
    )
    for consumer in consumers:
        row = db.execute(
            """INSERT INTO event_inbox(project_id,namespace,consumer,event_id)
            VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING event_id""",
            (job.project_id, job.destination, consumer, source["event_id"]),
        ).fetchone()
        if row and consumer != "Projection":
            db.execute(
                """INSERT INTO event_followup(project_id,consumer,aggregate_type,aggregate_id,
                source_version,rule_version,event_id) VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                (
                    job.project_id,
                    consumer,
                    source["aggregate_type"],
                    source["aggregate_id"],
                    source["aggregate_version"],
                    VERSION,
                    source["event_id"],
                ),
            )
