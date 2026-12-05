"""DEV-013 recovery through the production service identities and PostgreSQL clock."""

from dataclasses import replace
from datetime import datetime
from uuid import UUID

import psycopg
from psycopg import sql

from eureka.dare.postgres_decisions import PostgresDecisions
from eureka.dare.postgres_execution import PostgresExecution
from eureka.recovery import scanner_role

from .authority_support import manifest, next_command
from .test_decisions import (
    await_row,
    bind_scanner,
    discover,
    holdings,
    running,
    service_environment,
    trial,
)


def test_failed_lease_does_not_block_bound_decision(database: str) -> None:
    env = service_environment()
    t = trial(database, (1, 1))
    decisions, execution = PostgresDecisions(database), PostgresExecution(database)
    decisions.decide(next_command(t.ctx, 0))
    first_ctx, first_claim = discover(execution, t.ctx)
    first = execution.claim(first_ctx, first_claim)
    with psycopg.connect(database, autocommit=True) as db:
        db.execute(
            """UPDATE lease SET issued_at=clock_timestamp()-interval '2 minutes',
                      expires_at=clock_timestamp()-interval '1 minute' WHERE id=%s""",
            (first.attempt.lease,),
        )
        db.execute("""CREATE SEQUENCE lease_close_attempt; GRANT USAGE ON SEQUENCE lease_close_attempt TO PUBLIC;
                   CREATE FUNCTION fault_one_close() RETURNS trigger LANGUAGE plpgsql AS $$
                   BEGIN PERFORM nextval('lease_close_attempt'); RAISE EXCEPTION 'old_run_close'; END $$""")
        db.execute(
            sql.SQL("""CREATE TRIGGER fault_one_close BEFORE UPDATE ON run FOR EACH ROW
                   WHEN (OLD.id={} AND NEW.state='closed') EXECUTE FUNCTION fault_one_close()""").format(
                sql.Literal(first.attempt.run)
            )
        )
        bind_scanner(db, replace(t.ctx, consent_version=2))
        with running("eureka.worker", env) as worker, running("eureka.recovery", env) as host:
            await_row(db, "SELECT event_id FROM event_followup WHERE consumer='Decision'", worker)
            await_row(
                db,
                "SELECT 1 FROM decision_scan_progress WHERE failures>=1 AND last_error='forbidden'",
                host,
            )
            assert holdings(db, t) == (1, 4, 1, 1, 1, 0)
            db.execute("UPDATE recovery_binding SET consent_version=1")
            await_row(
                db, "SELECT 1 FROM recovery_binding WHERE failures>=2 AND last_error='P0001'", host
            )
            await_row(
                db, "SELECT 1 FROM lease_close_attempt WHERE is_called AND last_value>=2", host
            )
            await_row(db, "SELECT id FROM research_permit WHERE state='ISSUED'", host)
            healthy_ctx, healthy = discover(execution, t.ctx)
            assert healthy.task != first_claim.task
            assert holdings(db, t) == (1, 4, 1, 1, 1, 1)
            assert db.execute(
                "SELECT state FROM run WHERE id=%s", (first.attempt.run,)
            ).fetchone() == ("allocated",)
            assert db.execute("SELECT count(*) FROM decision_wakeup").fetchall()[0][0] >= 1
            assert db.execute(
                "SELECT failures,last_error,retry_at FROM decision_scan_progress"
            ).fetchone() == (0, None, None)
            assert db.execute(
                """SELECT count(*) FROM audit WHERE operation='commit_decision'
                       AND (actor_id<>%s OR grant_id<>%s OR consent_version<>1)""",
                (t.ctx.actor, t.ctx.grant),
            ).fetchone() == (0,)
            second = execution.claim(healthy_ctx, healthy)
            assert execution.claim(healthy_ctx, healthy) == second
            assert db.execute(
                """SELECT run_id,remaining FROM reservation WHERE account_id=%s ORDER BY run_id""",
                (t.units,),
            ).fetchall() == sorted([(first.attempt.run, 1), (second.attempt.run, 1)])
            assert holdings(db, t)[:4] == (2, 8, 2, 2)


def test_expire_historical_permit_without_new_policy_strategy(database: str) -> None:
    env = service_environment()
    t = trial(database, (1,), ttl=3)
    decisions = PostgresDecisions(database)
    with psycopg.connect(database, autocommit=True) as db, running("eureka.worker", env) as worker:
        bind_scanner(db, t.ctx)
        with running("eureka.recovery", env) as host:
            (permit,) = await_row(db, "SELECT id FROM research_permit WHERE state='ISSUED'", host)
        event = decisions.update_policy(next_command(t.ctx, 1), manifest())
        assert db.execute("""SELECT count(*) FROM decision_policy d JOIN project p ON p.id=d.project_id
                          AND p.policy_id=d.policy_id""").fetchone() == (0,)
        await_row(
            db,
            sql.SQL("SELECT 1 FROM event_followup WHERE consumer='Decision' AND event_id={}")
            .format(sql.Literal(event))
            .as_string(db),
            worker,
        )
        db.execute("SELECT pg_sleep_until(expires_at) FROM research_permit WHERE id=%s", (permit,))
        with running("eureka.recovery", env) as host:
            await_row(db, "SELECT id FROM research_permit WHERE state='EXPIRED'", host)
        assert decisions.run_pending(next_command(t.ctx, 0)) is None
        assert holdings(db, t) == (0, 0, 0, 0, 0, 0)
        assert db.execute("SELECT state,version FROM research_permit").fetchall() == [
            ("EXPIRED", 2)
        ]
        assert db.execute("SELECT count(*) FROM decision_round").fetchone() == (1,)
        assert db.execute(
            """SELECT count(*) FROM domain_event WHERE event_type='ResearchPermit.Closed'
                          AND aggregate_id=%s AND aggregate_version=2""",
            (permit,),
        ).fetchone() == (1,)


def test_decision_backoff_survives_restart_and_concurrent_hosts(database: str) -> None:
    env = service_environment()
    t = trial(database, (1,))
    with psycopg.connect(database, autocommit=True) as db, running("eureka.worker", env) as worker:
        bind_scanner(db, t.ctx)
        await_row(db, "SELECT event_id FROM event_followup WHERE consumer='Decision'", worker)
        assert db.execute(
            """SELECT has_table_privilege(%s,'decision_scan_progress','DELETE'),
            has_column_privilege(%s,'decision_scan_progress','project_id','UPDATE')""",
            (scanner_role(db.info.dbname), scanner_role(db.info.dbname)),
        ).fetchone() == (False, False)
        db.execute("""CREATE SEQUENCE round_attempt;
            GRANT USAGE ON SEQUENCE round_attempt TO PUBLIC;
            CREATE FUNCTION fault_round() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN PERFORM nextval('round_attempt'); RAISE EXCEPTION 'round_write'; END $$;
            CREATE TRIGGER fault_round BEFORE INSERT ON decision_round FOR EACH ROW EXECUTE FUNCTION fault_round()""")
        with running("eureka.recovery", env) as first:
            (due,) = await_row(
                db,
                "SELECT retry_at FROM decision_scan_progress WHERE failures=2 AND last_error='P0001'",
                first,
            )
        assert isinstance(due, datetime)
        assert holdings(db, t) == (0, 0, 0, 0, 0, 0)
        assert db.execute("SELECT last_value FROM round_attempt").fetchone() == (2,)
        with running("eureka.recovery", env) as a, running("eureka.recovery", env) as b:
            (next_due,) = await_row(
                db,
                "SELECT retry_at FROM decision_scan_progress WHERE failures=3 AND last_error='P0001'",
                a,
            )
            assert isinstance(next_due, datetime) and (next_due - due).total_seconds() >= 8
            assert b.poll() is None
            assert db.execute("SELECT last_value FROM round_attempt").fetchone() == (3,)
            assert db.execute(
                "SELECT failures,last_error,retry_at FROM recovery_binding"
            ).fetchone() == (0, None, None)
            assert holdings(db, t) == (0, 0, 0, 0, 0, 0)
            db.execute("DROP TRIGGER fault_round ON decision_round")
            (permit,) = await_row(db, "SELECT id FROM research_permit WHERE state='ISSUED'", b)
            assert isinstance(permit, UUID)
            await_row(
                db,
                "SELECT 1 FROM decision_scan_progress WHERE failures=0 AND retry_at IS NULL AND last_error IS NULL",
                b,
            )
            assert discover(PostgresExecution(database), t.ctx)[1].permit == permit
            assert holdings(db, t) == (0, 0, 0, 0, 0, 1)
            assert db.execute("SELECT count(*) FROM decision_round").fetchone() == (1,)
            assert db.execute(
                """SELECT occurred_at>=%s FROM domain_event WHERE event_type='ResearchPermit.Issued'""",
                (next_due,),
            ).fetchone() == (True,)
