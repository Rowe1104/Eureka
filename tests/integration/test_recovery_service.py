"""A running private scanner must isolate failed project commands and resume them."""

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from os import environ
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from uuid import UUID, uuid4

import psycopg
from psycopg import Connection, sql

from eureka.dare.domain.authority import CommandContext
from eureka.dare.postgres_budget import PostgresBudget
from eureka.dare.postgres_execution import PostgresExecution
from eureka.recovery import _scan_project, scanner_role

from .authority_support import create, next_command
from .execution_support import COST, offer, plan, profile, stage_ready
from .test_budget import assert_balanced


def _expired_project(database: str, db: Connection) -> UUID:
    owner = create(database).ctx
    ctx, claim = stage_ready(database, owner)
    db.execute("UPDATE policy_version SET attempt_limit=2 WHERE project_id=%s", (ctx.project,))
    plan(db, ctx, claim)
    profile(db, ctx, "simulated")
    offer(db, ctx, claim)
    attempt = PostgresExecution(database).claim(ctx, claim).attempt
    PostgresBudget(database).hold_effect(next_command(ctx, 3), attempt.run, COST, uuid4(), 5)
    db.execute(
        """UPDATE lease SET issued_at=clock_timestamp()-interval '2 minutes',
               expires_at=clock_timestamp()-interval '1 minute' WHERE project_id=%s""",
        (ctx.project,),
    )
    db.execute(
        """INSERT INTO recovery_binding(project_id,actor_id,grant_id,consent_version,
               global_generation,project_generation) VALUES (%s,%s,%s,%s,%s,%s)""",
        (
            ctx.project,
            ctx.actor,
            ctx.grant,
            ctx.consent_version,
            ctx.global_generation,
            ctx.project_generation,
        ),
    )
    return ctx.project


def _state(db: Connection, project: UUID) -> tuple[object, ...]:
    return db.execute(
        """SELECT t.state,t.row_version,r.state,l.close_reason,a.held,a.unknown_held,
           (SELECT count(*) FROM domain_event e JOIN outbox o ON o.event_id=e.id AND o.destination='domain'
            WHERE e.project_id=t.project_id AND e.event_type='Run.Closed' AND e.aggregate_id=r.id),
           (SELECT count(*) FROM reservation WHERE project_id=t.project_id AND (NOT closed OR remaining<>unknown_held))
           FROM task t JOIN run r ON r.project_id=t.project_id AND r.task_id=t.id
           JOIN lease l ON (l.project_id,l.id)=(r.project_id,r.lease_id)
           JOIN budget_account a ON a.project_id=t.project_id AND a.id=%s WHERE t.project_id=%s""",
        (COST, project),
    ).fetchall()[0]


def test_scanner_isolates_project_write_failure(database: str, tmp_path: Path) -> None:
    env = {**environ, "EVENT_WORKER_PASSWORD": uuid4().hex, "RECOVERY_PASSWORD": uuid4().hex}
    subprocess.run([sys.executable, "tools/enable_dev_worker.py"], env=env, check=True, timeout=15)
    ready = ("READY", 5, "closed", "expired", 5, 5, 1, 0)
    with psycopg.connect(database, autocommit=True) as db:
        assert db.execute(
            "SELECT has_column_privilege(%s,'recovery_binding','progress_token','UPDATE')",
            (scanner_role(db.info.dbname),),
        ).fetchone() == (False,)
        broken, healthy = sorted([_expired_project(database, db), _expired_project(database, db)])
        db.execute("""CREATE FUNCTION abort_one_receipt() RETURNS trigger LANGUAGE plpgsql AS $$
                   BEGIN RAISE EXCEPTION 'synthetic-private-fault'; END $$""")
        db.execute(
            sql.SQL("""CREATE TRIGGER abort_one_receipt BEFORE INSERT ON receipt FOR EACH ROW
            WHEN (NEW.project_id={}) EXECUTE FUNCTION abort_one_receipt()""").format(
                sql.Literal(broken)
            )
        )
        output = tmp_path / "scanner.log"
        with (
            output.open("wb") as log,
            subprocess.Popen(
                [sys.executable, "-m", "eureka.recovery"], env=env, stderr=log
            ) as process,
        ):
            try:
                deadline = monotonic() + 30
                while True:
                    assert process.poll() is None
                    failures, reason, remaining = db.execute(
                        """SELECT failures,last_error,
                             extract(epoch FROM retry_at-clock_timestamp()) FROM recovery_binding WHERE project_id=%s""",
                        (broken,),
                    ).fetchall()[0]
                    if failures >= 2 and _state(db, healthy) == ready:
                        break
                    assert monotonic() < deadline, (
                        "healthy project or persistent fault progress stalled"
                    )
                    sleep(0.1)
                assert reason == "P0001" and 0 < remaining <= 16
                assert _state(db, broken) == ("LEASED", 3, "allocated", None, 9, 5, 0, 6)
                print(
                    f"fault active pid={process.pid} SQLSTATE={reason} failures={failures} A={_state(db, broken)} B={_state(db, healthy)}"
                )
                assert_balanced(db)
                db.execute("DROP TRIGGER abort_one_receipt ON receipt")
                deadline = monotonic() + 30
                while _state(db, broken) != ready:
                    assert process.poll() is None
                    assert monotonic() < deadline, "failed project did not resume after cooldown"
                    sleep(0.1)
                assert _state(db, healthy) == ready
                assert (
                    db.execute(
                        "SELECT failures,last_error,retry_at FROM recovery_binding ORDER BY project_id"
                    ).fetchall()
                    == [(0, None, None)] * 2
                )
                assert process.poll() is None
                print(
                    f"fault removed pid={process.pid} A={_state(db, broken)} B={_state(db, healthy)}"
                )
                assert_balanced(db)
            finally:
                process.terminate()
                process.wait(timeout=10)
        messages = output.read_text()
        assert "recovery_project_wait" in messages and "reason=P0001" in messages
        assert "synthetic-private-fault" not in messages


def test_scan_cooldown_is_bounded_and_fences_superseded_results(database: str) -> None:
    owner = create(database).ctx
    stale = replace(owner, project_generation=1)
    service = PostgresExecution(database)
    with psycopg.connect(database, autocommit=True) as db:
        db.execute(
            """INSERT INTO recovery_binding(project_id,actor_id,grant_id,consent_version,
                      global_generation,project_generation) VALUES (%s,%s,%s,1,0,1)""",
            (owner.project, owner.actor, owner.grant),
        )
        due = None
        for failures, seconds in [(1, 2), (2, 4), (3, 8), (4, 16), (5, 60), (5, 60)]:
            if due is not None:
                # Advance just this fixture's cooldown; the scanner always measures in DB time.
                due = db.execute(
                    "UPDATE recovery_binding SET retry_at=clock_timestamp() RETURNING retry_at"
                ).fetchall()[0][0]
            start = db.execute("SELECT clock_timestamp()").fetchall()[0][0]
            token = db.execute("SELECT progress_token FROM recovery_binding").fetchall()[0][0]
            _scan_project(db, service, stale, due, token)
            previous_due = due
            count, reason, due, within = db.execute(
                """SELECT failures,last_error,retry_at,
                           retry_at BETWEEN %s::timestamptz+make_interval(secs=>%s)
                           AND clock_timestamp()+make_interval(secs=>%s) FROM recovery_binding""",
                (start, seconds, seconds),
            ).fetchall()[0]
            assert (count, reason, within) == (failures, "stale_generation", True)
            # Another scanner reporting the old observation cannot extend this deadline.
            _scan_project(db, service, stale, previous_due, token)
            assert db.execute("SELECT failures,retry_at FROM recovery_binding").fetchone() == (
                count,
                due,
            )
        db.execute("UPDATE recovery_binding SET project_generation=0")
        token = db.execute("SELECT progress_token FROM recovery_binding").fetchall()[0][0]
        _scan_project(db, service, owner, due, token)
        assert db.execute(
            "SELECT failures,last_error,retry_at FROM recovery_binding"
        ).fetchone() == (0, None, None)


def test_late_failure_after_success_cannot_restore_cooldown(database: str) -> None:
    rolled_back, report_now = Event(), Event()

    class DelayedReporter(PostgresExecution):
        def recover_one(self, ctx: CommandContext) -> UUID | None:
            try:
                return super().recover_one(ctx)
            except psycopg.errors.RaiseException:
                # The real project transaction is already rolled back. Hold its client-side
                # report before the separate progress connection can write anything.
                rolled_back.set()
                assert report_now.wait(15)
                raise

    service = PostgresExecution(database)
    with (
        psycopg.connect(database, autocommit=True) as db,
        psycopg.connect(database, autocommit=True) as delayed_db,
        ThreadPoolExecutor(1) as pool,
    ):
        project = _expired_project(database, db)
        actor, grant, original_token = db.execute(
            "SELECT actor_id,grant_id,progress_token FROM recovery_binding"
        ).fetchall()[0]
        ctx = CommandContext(project, actor, grant, 1, 0, 0, 3, uuid4(), uuid4())
        assert delayed_db.execute(
            "SELECT progress_token,retry_at FROM recovery_binding"
        ).fetchone() == (original_token, None)
        db.execute("""CREATE FUNCTION abort_test_receipt() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'synthetic rollback'; END $$;
            CREATE TRIGGER abort_test_receipt BEFORE INSERT ON receipt FOR EACH ROW EXECUTE FUNCTION abort_test_receipt()""")
        oldest = pool.submit(
            _scan_project, delayed_db, DelayedReporter(database), ctx, None, original_token
        )
        try:
            assert rolled_back.wait(10)
            _scan_project(db, service, ctx, None, original_token)
            failures, reason, due, failed_token = db.execute(
                "SELECT failures,last_error,retry_at,progress_token FROM recovery_binding"
            ).fetchall()[0]
            assert (failures, reason) == (1, "P0001") and failed_token != original_token
            assert _state(db, project) == ("LEASED", 3, "allocated", None, 9, 5, 0, 6)
            db.execute("DROP TRIGGER abort_test_receipt ON receipt")
            deadline = monotonic() + 10
            while not db.execute("SELECT clock_timestamp()>=%s", (due,)).fetchall()[0][0]:
                assert monotonic() < deadline
                sleep(0.05)
            _scan_project(db, service, ctx, due, failed_token)
            progress = db.execute(
                "SELECT failures,last_error,retry_at,progress_token FROM recovery_binding"
            ).fetchall()[0]
            assert progress[:3] == (0, None, None) and progress[3] not in (
                original_token,
                failed_token,
            )
        finally:
            report_now.set()
        oldest.result(timeout=5)
        assert (
            db.execute(
                "SELECT failures,last_error,retry_at,progress_token FROM recovery_binding"
            ).fetchone()
            == progress
        )
        assert _state(db, project) == ("RETRY", 4, "closed", "expired", 5, 5, 1, 0)
        assert db.execute(
            "SELECT count(*) FROM receipt WHERE project_id=%s", (project,)
        ).fetchone() == (2,)
        assert_balanced(db)
        print(
            f"delayed failure discarded: progress={progress[:3]}, token retained, authority={_state(db, project)}"
        )
