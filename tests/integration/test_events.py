"""DEV-008: transport faults against committed PostgreSQL command records."""

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from os import environ
from time import monotonic, sleep
from typing import Literal
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import Connection
from sqlalchemy.exc import DBAPIError

from eureka.dare.domain.authority import CommandContext
from eureka.dare.domain.execution import Claim
from eureka.dare.postgres import PostgresAuthority
from eureka.dare.postgres_events import (
    BATCH,
    MAX_ATTEMPTS,
    Delivery,
    EventWorker,
    LostLease,
    worker_role,
)
from eureka.dare.postgres_execution import PostgresExecution

from .authority_support import actor, consent, create, manifest, new_context, next_command
from .execution_support import state


def claim_one(worker: EventWorker) -> Delivery:
    job = worker.claim()
    assert job is not None
    return job


def drain(worker: EventWorker) -> None:
    for _ in range(500):
        if not worker.step():
            return
    pytest.fail("event work did not quiesce")


def projection(db: Connection, project: UUID, namespace: str) -> list[tuple[object, ...]]:
    return db.execute(
        """SELECT aggregate_type,aggregate_id,version,event_id FROM event_projection
        WHERE project_id=%s AND namespace=%s ORDER BY aggregate_type,aggregate_id""",
        (project, namespace),
    ).fetchall()


def assert_closed_run_delivery(database: str, project: UUID, run: UUID) -> None:
    worker = EventWorker(database)
    with psycopg.connect(database, autocommit=True) as db:
        [(event, version)] = db.execute(
            """SELECT e.id,e.aggregate_version FROM domain_event e
                  JOIN outbox o ON o.event_id=e.id AND o.destination='domain'
                  WHERE e.project_id=%s AND e.aggregate_type='run' AND e.aggregate_id=%s
                    AND e.event_type='Run.Closed'""",
            (project, run),
        ).fetchall()
        assert version == 1
        drain(worker)
        effects = db.execute(
            "SELECT * FROM event_followup WHERE event_id=%s ORDER BY consumer", (event,)
        ).fetchall()
        assert db.execute(
            "SELECT count(*) FROM event_followup WHERE event_id=%s AND consumer='Recovery'",
            (event,),
        ).fetchone() == (1,)
        assert worker.repair(project, event)
        namespace = uuid4()
        worker.rebuild(project, namespace)
        drain(worker)
        assert db.execute(
            "SELECT namespace,version FROM event_projection WHERE event_id=%s ORDER BY namespace",
            (event,),
        ).fetchall() == [("domain", 1), ("projection:" + namespace.hex, 1)]
        assert (
            db.execute(
                "SELECT * FROM event_followup WHERE event_id=%s ORDER BY consumer", (event,)
            ).fetchall()
            == effects
        )


def test_real_claim_reorder_dedup_and_snapshot(
    database: str, ready: tuple[CommandContext, Claim], synthetic_admission: None
) -> None:
    ctx, claim = ready
    receipt = PostgresExecution(database).claim(ctx, claim)
    worker = EventWorker(database)
    with psycopg.connect(database, autocommit=True) as db:
        before = state(db)
        # Deliver Task.Claimed (v3) before its Task.Created and Task.Ready predecessors.
        db.execute("UPDATE outbox SET available_at='epoch' WHERE event_id=%s", (receipt.event,))
        newest = claim_one(worker)
        assert newest.event_id == receipt.event
        worker.deliver(newest, worker.envelope(newest))
        assert db.execute(
            """SELECT e.event_type FROM event_inbox i JOIN domain_event e ON e.id=i.event_id
            WHERE i.consumer='Projection' AND e.aggregate_id=%s ORDER BY e.aggregate_version""",
            (claim.task,),
        ).fetchall() == [("Task.Created",), ("Task.Ready",), ("Task.Claimed",)]
        drain(worker)
        followups = db.execute("SELECT * FROM event_followup ORDER BY event_id,consumer").fetchall()
        assert db.execute("""SELECT count(*) FROM event_followup f JOIN domain_event e ON e.id=f.event_id
            WHERE f.consumer='Decision' AND e.aggregate_type='budget_account'""").fetchone() == (6,)
        # The isolated DEV-006 fixture issued v1 directly; the real v2 close must
        # retain the gap until a legitimate v1 exists. Do not invent historical events.
        assert db.execute("""SELECT e.event_type,q.reason FROM event_quarantine q JOIN domain_event e
            ON e.id=q.event_id""").fetchall() == [("ResearchPermit.Closed", "missing_predecessor")]
        assert state(db) == before
        assert (
            projection(db, ctx.project, "domain")
            == db.execute(
                """SELECT DISTINCT ON (aggregate_type,aggregate_id)
                aggregate_type,aggregate_id,aggregate_version,id FROM domain_event
                WHERE project_id=%s AND aggregate_type<>'research_permit'
                ORDER BY aggregate_type,aggregate_id,aggregate_version DESC""",
                (ctx.project,),
            ).fetchall()
        )
        assert worker.repair(ctx.project, receipt.event)
        drain(worker)
        inbox = db.execute(
            "SELECT * FROM event_inbox WHERE namespace='domain' ORDER BY event_id,consumer"
        ).fetchall()
        snap = uuid4()
        worker.rebuild(ctx.project, snap)
        worker.rebuild(ctx.project, snap)
        drain(worker)
        assert projection(db, ctx.project, "domain") == projection(
            db, ctx.project, "projection:" + snap.hex
        )
        assert (
            db.execute("SELECT * FROM event_followup ORDER BY event_id,consumer").fetchall()
            == followups
        )
        assert (
            db.execute(
                "SELECT * FROM event_inbox WHERE namespace='domain' ORDER BY event_id,consumer"
            ).fetchall()
            == inbox
        )
        assert db.execute(
            "SELECT DISTINCT consumer FROM event_inbox WHERE namespace<>'domain'"
        ).fetchall() == [("Projection",)]
        # Rebuild queued only metadata; compare authority and ledger while accounting for replay jobs.
        after = state(db)
        assert before[:6] == after[:6] and before[7:] == after[7:]


@pytest.mark.parametrize(
    ("field", "bad", "reason"),
    [
        ("schema_version", "2.0", "unknown_version"),
        ("event_type", "Future.Event", "unknown_type"),
        ("project_id", "unbound", "envelope_mismatch"),
    ],
)
def test_quarantine_and_original_namespace_repair(
    database: str, field: str, bad: str, reason: str
) -> None:
    project = create(database)
    worker = EventWorker(database)
    job = claim_one(worker)
    original = worker.envelope(job)
    changed = {**original, field: bad}
    worker.deliver(job, changed)
    with psycopg.connect(database, autocommit=True) as db:
        assert db.execute("SELECT reason,received FROM event_quarantine").fetchall() == [
            (reason, changed)
        ]
        assert db.execute("SELECT count(*) FROM event_inbox").fetchone() == (0,)
        assert db.execute(
            "SELECT terminal_reason FROM outbox WHERE id=%s", (job.id,)
        ).fetchone() == (reason,)
        assert worker.repair(project.ctx.project, job.event_id)
        drain(worker)
        assert worker.envelope(job) == original
        assert db.execute("SELECT count(*) FROM event_quarantine").fetchone() == (1,)
        assert db.execute(
            "SELECT delivered_at IS NOT NULL FROM outbox WHERE id=%s", (job.id,)
        ).fetchone() == (True,)
        with pytest.raises(DBAPIError, match="retain it and forward-fix"):
            command.downgrade(Config("alembic.ini"), "m003_budget")


def test_consume_rollback_bounded_backoff_and_repair(database: str) -> None:
    project = create(database)
    worker = EventWorker(database)
    with psycopg.connect(database, autocommit=True) as db:
        db.execute("""CREATE FUNCTION abort_effect() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'injected after consumer effects'; END $$""")
        db.execute("""CREATE TRIGGER abort_effect AFTER INSERT ON event_projection
            FOR EACH ROW EXECUTE FUNCTION abort_effect()""")
        job = claim_one(worker)
        for attempt in range(1, MAX_ATTEMPTS + 1):
            assert job.attempts == attempt
            worker.deliver(job, worker.envelope(job))
            assert db.execute("""SELECT (SELECT count(*) FROM event_inbox),(SELECT count(*) FROM event_followup),
               (SELECT count(*) FROM event_projection)""").fetchone() == (0, 0, 0)
            assert db.execute(
                """SELECT last_error,available_at>clock_timestamp(),terminal_reason
                FROM outbox WHERE id=%s""",
                (job.id,),
            ).fetchone() == ("P0001", True, "retry_exhausted" if attempt == MAX_ATTEMPTS else None)
            if attempt < MAX_ATTEMPTS:
                db.execute("UPDATE outbox SET available_at='epoch' WHERE id=%s", (job.id,))
                job = claim_one(worker)
        db.execute("DROP TRIGGER abort_effect ON event_projection")
        assert worker.repair(project.ctx.project, job.event_id)
        drain(worker)
        assert db.execute(
            "SELECT count(*) FROM event_inbox WHERE event_id=%s", (job.event_id,)
        ).fetchone() == (2,)


def test_crash_between_consume_and_ack_and_concurrent_restart(database: str) -> None:
    create(database)
    worker = EventWorker(database)
    # This child commits its inbox and follow-up, then exits with no ACK or cleanup.
    prog = """import os
from eureka.dare.postgres_events import EventWorker
w=EventWorker(os.environ['TEST_EVENTS_DATABASE'])
j=w.claim()
assert j and w.consume(j,w.envelope(j))
os._exit(23)
"""
    proc = subprocess.run(
        [sys.executable, "-c", prog], env={**environ, "TEST_EVENTS_DATABASE": database}, timeout=15
    )
    assert proc.returncode == 23
    with psycopg.connect(database, autocommit=True) as db:
        row = db.execute("""SELECT id,project_id,event_id,destination,lease_token,attempts FROM outbox
            WHERE lease_token IS NOT NULL AND delivered_at IS NULL""").fetchall()[0]
        stale = Delivery(*row)
        assert db.execute(
            "SELECT count(*) FROM event_followup WHERE event_id=%s", (stale.event_id,)
        ).fetchone() == (1,)
        db.execute("UPDATE outbox SET leased_until='epoch' WHERE id=%s", (stale.id,))
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda _: drain(EventWorker(database)), range(2)))
        with pytest.raises(LostLease):
            worker.acknowledge(stale)
        assert db.execute(
            "SELECT attempts,delivered_at IS NOT NULL FROM outbox WHERE id=%s", (stale.id,)
        ).fetchone() == (2, True)
        assert db.execute(
            "SELECT count(*) FROM event_followup WHERE event_id=%s", (stale.event_id,)
        ).fetchone() == (1,)
        assert db.execute(
            "SELECT count(*) FROM event_inbox WHERE event_id=%s", (stale.event_id,)
        ).fetchone() == (2,)


@pytest.mark.parametrize("cut", ["before_consume", "before_commit", "after_ack"])
def test_process_loss_at_delivery_boundary(database: str, cut: str) -> None:
    create(database)
    # Exit a real process with its connection still open at the selected transaction boundary.
    prog = """import os
from contextlib import contextmanager
from eureka.dare.postgres_events import EventWorker
w=EventWorker(os.environ['TEST_EVENTS_DATABASE'])
job=w.claim()
assert job
cut=os.environ['TEST_EVENT_CUT']
if cut == 'before_consume':
    os._exit(23)
envelope=w.envelope(job)
if cut == 'before_commit':
    original=w._transaction
    @contextmanager
    def interrupted(project):
        with original(project) as db:
            yield db
            os._exit(23)
    w._transaction=interrupted
assert w.consume(job,envelope)
w.acknowledge(job)
os._exit(23)
"""
    proc = subprocess.run(
        [sys.executable, "-c", prog],
        env={**environ, "TEST_EVENTS_DATABASE": database, "TEST_EVENT_CUT": cut},
        timeout=15,
    )
    assert proc.returncode == 23
    with psycopg.connect(database, autocommit=True) as db:
        job, event, acknowledged = db.execute(
            "SELECT id,event_id,delivered_at IS NOT NULL FROM outbox WHERE attempts=1"
        ).fetchall()[0]
        assert acknowledged == (cut == "after_ack")

        def effects() -> tuple[object, ...]:
            return db.execute(
                """SELECT (SELECT count(*) FROM event_inbox WHERE event_id=%s),
                  (SELECT count(*) FROM event_projection WHERE event_id=%s),
                  (SELECT count(*) FROM event_followup WHERE event_id=%s)""",
                (event, event, event),
            ).fetchall()[0]

        assert effects() == ((2, 1, 1) if acknowledged else (0, 0, 0))
        if not acknowledged:
            db.execute("UPDATE outbox SET leased_until='epoch' WHERE id=%s", (job,))
        drain(EventWorker(database))
        assert effects() == (2, 1, 1)
        assert db.execute(
            "SELECT attempts,delivered_at IS NOT NULL FROM outbox WHERE id=%s", (job,)
        ).fetchone() == (1 if acknowledged else 2, True)


def test_worker_privileges_and_snapshot_membership(database: str) -> None:
    a, b = create(database), create(database)
    worker = EventWorker(database)
    snap = uuid4()
    worker.rebuild(a.ctx.project, snap)
    a.authority.update_policy(next_command(a.ctx, 1), manifest())
    worker.rebuild(a.ctx.project, snap)
    drain(worker)
    with worker._transaction(a.ctx.project) as db:
        assert db.execute("SELECT DISTINCT project_id FROM event_envelope").fetchall() == [
            (a.ctx.project,)
        ]
        assert db.execute(
            "SELECT count(*) FROM event_projection WHERE project_id=%s", (b.ctx.project,)
        ).fetchone() == (0,)
        assert db.execute("SELECT current_user").fetchone() == (worker_role(db.info.dbname),)
        for statement in (
            "SELECT payload_bytes FROM domain_event",
            "DELETE FROM event_inbox",
            "UPDATE budget_account SET spent=1",
            "UPDATE domain_event SET schema_version='2.0'",
            "INSERT INTO task DEFAULT VALUES",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), db.transaction():
                db.execute(statement)
        assert db.execute("""SELECT namespace,version FROM event_projection WHERE aggregate_type='policy'
            ORDER BY version""").fetchall() == [("projection:" + snap.hex, 1), ("domain", 2)]


def test_rebuild_survives_database_restart(
    postgres: str, phase: Literal["empty", "write", "persisted"]
) -> None:
    project = UUID("a587b506-cf8b-4ea3-95be-ba92be89133b")
    snap = UUID("3404d427-39d0-42eb-bd92-25a10a9f26c2")
    worker = EventWorker(postgres)
    destination = "projection:" + snap.hex
    with psycopg.connect(postgres, autocommit=True) as db:
        if phase == "write":
            ctx = replace(new_context(), project=project, actor=actor(postgres, governance=True))
            PostgresAuthority(postgres).create_project(ctx, manifest(), consent(ctx))
            # Hold only these two snapshot jobs across the real container restart.
            db.execute("""CREATE FUNCTION hold_test_snapshot() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN NEW.available_at:='infinity'; RETURN NEW; END $$""")
            db.execute("""CREATE TRIGGER hold_test_snapshot BEFORE INSERT ON outbox
                FOR EACH ROW WHEN (NEW.destination='projection:3404d42739d042ebbd9225a10a9f26c2')
                EXECUTE FUNCTION hold_test_snapshot()""")
            try:
                worker.rebuild(project, snap)
            finally:
                db.execute("DROP TRIGGER hold_test_snapshot ON outbox")
                db.execute("DROP FUNCTION hold_test_snapshot()")
        count = db.execute(
            "SELECT count(*) FROM projection_rebuild WHERE project_id=%s", (project,)
        ).fetchone()
        assert count == ((0,) if phase == "empty" else (1,))
        if phase == "persisted":
            worker.rebuild(project, snap)
            released = db.execute(
                """UPDATE outbox SET available_at=clock_timestamp()
                WHERE project_id=%s AND destination=%s AND available_at='infinity'
                AND delivered_at IS NULL AND attempts=0""",
                (project, destination),
            ).rowcount
            assert released == 2
            # Only the independently restarted service owns these deliveries.
            deadline = monotonic() + 10
            while db.execute(
                """SELECT count(*) FROM outbox WHERE project_id=%s
                    AND delivered_at IS NULL""",
                (project,),
            ).fetchone() != (0,):
                if monotonic() >= deadline:
                    pytest.fail("worker did not acknowledge the persisted jobs")
                sleep(0.05)
            assert len(projection(db, project, "domain")) == 2
            assert projection(db, project, "domain") == projection(
                db, project, "projection:" + snap.hex
            )
            assert db.execute(
                "SELECT count(*) FROM event_followup WHERE project_id=%s", (project,)
            ).fetchone() == (2,)


def test_pending_events_upgrade_and_bounded_catchup(database: str) -> None:
    cfg = Config("alembic.ini")
    command.downgrade(cfg, "m003_budget")
    project = create(database)
    for version in range(1, BATCH + 1):
        last = project.authority.update_policy(next_command(project.ctx, version), manifest())
    with psycopg.connect(database, autocommit=True) as db:
        journal = db.execute(
            "SELECT id,payload_bytes,payload_sha256 FROM domain_event ORDER BY id"
        ).fetchall()
        command.upgrade(cfg, "head")
        worker = EventWorker(database)
        db.execute("UPDATE outbox SET available_at='epoch' WHERE event_id=%s", (last,))
        job = claim_one(worker)
        assert job.event_id == last
        worker.deliver(job, worker.envelope(job))
        assert db.execute(
            "SELECT delivered_at,lease_token FROM outbox WHERE event_id=%s", (last,)
        ).fetchone() == (None, None)
        assert db.execute(
            "SELECT version FROM event_projection WHERE aggregate_type='policy'"
        ).fetchone() == (BATCH,)
        job = claim_one(worker)
        assert job.event_id == last
        worker.deliver(job, worker.envelope(job))
        assert db.execute(
            "SELECT version,event_id FROM event_projection WHERE aggregate_type='policy'"
        ).fetchone() == (BATCH + 1, last)
        assert db.execute("SELECT count(*) FROM event_followup").fetchone() == (BATCH + 1,)
        assert (
            db.execute(
                "SELECT id,payload_bytes,payload_sha256 FROM domain_event ORDER BY id"
            ).fetchall()
            == journal
        )
