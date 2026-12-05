"""S1 integrated lease/retry path with real matching, reservations and PostgreSQL authority."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from time import monotonic, sleep
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from eureka.dare.domain.authority import CommandContext, Denial, Rejected, Scope, VerifiedReceipt
from eureka.dare.domain.execution import Claim
from eureka.dare.postgres_budget import PostgresBudget
from eureka.dare.postgres_events import worker_role
from eureka.dare.postgres_execution import PostgresExecution
from eureka.recovery import scanner_role

from .authority_support import actor, consent, manifest, new_context, next_command, wait_for_block
from .execution_support import COST, offer, plan, profile, stage_decision, stage_ready, state
from .test_budget import assert_balanced, evidence
from .test_events import assert_closed_run_delivery


@pytest.mark.parametrize("cause", ["released", "expired"])
def test_recover_replay_and_new_generation(
    database: str, ready: tuple[CommandContext, Claim], cause: str
) -> None:
    ctx, claim = ready
    service = PostgresExecution(database)
    budget = PostgresBudget(database)
    effect = uuid4()
    with psycopg.connect(database, autocommit=True) as db:
        db.execute("UPDATE policy_version SET attempt_limit=2,retry_seconds=60")
        plan(db, ctx, claim)
        profile(db, ctx, "simulated")
        offer(db, ctx, claim)
        first = service.claim(ctx, claim)
        args = (claim.workflow, claim.task, first.attempt)
        work = next_command(ctx, 3)
        budget.hold_effect(next_command(ctx, 3), first.attempt.run, COST, effect, 5)
        assert service.recover_one(ctx) is None
        event: UUID | None
        if cause == "released":
            event = service.release(work, *args)
            snapshot = state(db)
            assert PostgresExecution(database).release(work, *args) == event
            with pytest.raises(Rejected, match="command_conflict"):
                service.release(work, claim.workflow, uuid4(), first.attempt)
            assert state(db) == snapshot
        else:
            db.execute("""UPDATE lease SET issued_at=clock_timestamp()-interval '2 minutes',
                       expires_at=clock_timestamp()-interval '1 minute'""")
            with pytest.raises(Rejected, match="stale_attempt"):
                service.release(work, *args)
            event = service.recover_one(ctx)
        assert event
        assert (
            db.execute("""SELECT t.state,t.row_version,t.retry_at>clock_timestamp(),l.close_reason,r.state
                   FROM task t JOIN lease l ON t.id=l.task_id JOIN run r ON r.lease_id=l.id""").fetchone()
            == ("RETRY", 4, True, cause, "closed")
        )
        assert db.execute(
            "SELECT count(*) FROM receipt WHERE event_id=%s", (event,)
        ).fetchone() == (1,)
        assert (
            db.execute("""SELECT count(*) FROM domain_event e JOIN outbox o ON e.id=o.event_id
            WHERE e.event_type IN ('Task.RetryScheduled','Lease.Released','Lease.Expired')""").fetchone()
            == (2,)
        )
        assert db.execute(
            "SELECT spent,held,unknown_held FROM budget_account WHERE id=%s", (COST,)
        ).fetchone() == (0, 5, 5)
        assert not db.execute(
            "SELECT FROM reservation WHERE NOT closed OR remaining<>unknown_held"
        ).fetchall()
        assert_balanced(db)
        assert service.recover_one(ctx) is None
        db.execute("UPDATE task SET retry_at=clock_timestamp()")
        assert PostgresExecution(database).recover_one(ctx)
        assert service.recover_one(ctx) is None
        assert db.execute("SELECT state,row_version,generation,retry_at FROM task").fetchone() == (
            "READY",
            5,
            1,
            None,
        )
        assert not service.get_task(ctx, claim.task).resources.claimable
        assert service.claim(ctx, claim) == first
        assert_closed_run_delivery(database, ctx.project, first.attempt.run)
        # S1 isolates retry against a fresh upstream decision for the same frozen plan.
        second = replace(claim, permit=uuid4())
        frozen_plan = db.execute("SELECT * FROM execution_plan").fetchall()
        with db.transaction():
            decision = stage_decision(db, ctx, second, frozen_plan[0][2], frozen_plan[0][3])
            db.execute(
                """INSERT INTO research_permit(project_id,id,task_id,decision_ref,intent_ref,cost_cap_ref,
               global_generation,project_generation,policy_id,task_version,version,expires_at,state)
               SELECT project_id,%s,task_id,%s,intent_ref,cost_cap_ref,global_generation,project_generation,
                      policy_id,5,1,clock_timestamp()+interval '1 hour','ISSUED' FROM research_permit WHERE id=%s""",
                (second.permit, decision, claim.permit),
            )
        second_attempt = service.claim(next_command(ctx, 5), second).attempt
        assert db.execute("SELECT * FROM execution_plan").fetchall() == frozen_plan
        assert second_attempt.generation == 2 and second_attempt.run != first.attempt.run
        with pytest.raises(Rejected, match="stale_attempt"):
            service.context(next_command(ctx, 6), *args)
        with pytest.raises(Rejected, match="stale_attempt"):
            service.submit(next_command(ctx, 6), *args, uuid4())
        service.release(next_command(ctx, 6), claim.workflow, claim.task, second_attempt)
        assert db.execute("SELECT state,row_version,retry_at FROM task").fetchone() == (
            "FAILED",
            7,
            None,
        )
        assert db.execute("SELECT reason FROM audit WHERE operation='fail_attempt'").fetchone() == (
            "attempt_limit_reached",
        )
        assert not db.execute("SELECT FROM lease WHERE closed_at IS NULL").fetchall()
        assert service.recover_one(ctx) is None
        ref = evidence(db, ctx.project, first.attempt.run, COST, effect, 2)
        result = budget.reconcile(next_command(ctx, 0), ref)
        assert budget.reconcile(next_command(ctx, 0), ref) == result
        assert db.execute(
            "SELECT spent,held,unknown_held FROM budget_account WHERE id=%s", (COST,)
        ).fetchone() == (2, 0, 0)
        assert_balanced(db)


def test_release_rollback_and_revoked_holder(
    database: str, ready: tuple[CommandContext, Claim]
) -> None:
    ctx, claim = ready
    service = PostgresExecution(make_conninfo(database, application_name="holder-release"))
    with psycopg.connect(database, autocommit=True) as db:
        plan(db, ctx, claim)
        profile(db, ctx, "simulated")
        offer(db, ctx, claim)
        args = (claim.workflow, claim.task, service.claim(ctx, claim).attempt)
        command = next_command(ctx, 3)
        before = state(db)
        db.execute("""CREATE FUNCTION stop_close() RETURNS trigger LANGUAGE plpgsql AS $$
                     BEGIN RAISE EXCEPTION 'injected close rollback'; END $$;
                     CREATE TRIGGER stop_close AFTER INSERT ON receipt FOR EACH ROW EXECUTE FUNCTION stop_close()""")
        with pytest.raises(psycopg.errors.RaiseException, match="injected close rollback"):
            service.release(command, *args)
        assert state(db) == before
        assert db.execute("SELECT count(*) FROM lease WHERE closed_at IS NULL").fetchone() == (1,)
        assert db.execute("SELECT state FROM run").fetchone() == ("allocated",)
        assert not db.execute("SELECT FROM reservation WHERE closed").fetchall()
        db.execute("DROP TRIGGER stop_close ON receipt")
        # The revoker holds the project/grant locks at the audit insert. Observe the
        # release waiting on that actual transaction before letting the denial commit.
        governor = replace(
            next_command(ctx, 0), grant=uuid4(), actor=actor(database, governance=True)
        )
        service.issue_grant(
            next_command(ctx, 0),
            replace(consent(governor), expires_at=datetime.now(UTC) + timedelta(hours=1)),
        )
        revoker = PostgresExecution(make_conninfo(database, application_name="s1-revoker"))
        db.execute("""CREATE FUNCTION pause_denial() RETURNS trigger LANGUAGE plpgsql AS $$
                   BEGIN PERFORM pg_advisory_xact_lock(11001); RETURN NEW; END $$;
                   CREATE TRIGGER pause_denial BEFORE INSERT ON deny_pending
                   FOR EACH ROW EXECUTE FUNCTION pause_denial()""")
        with ThreadPoolExecutor(2) as pool:
            db.execute("SELECT pg_advisory_lock(11001)")
            try:
                denial = pool.submit(
                    revoker.begin_denial, next_command(governor, 1), Denial.REVOKE, ctx.grant
                )
                blocker = wait_for_block(db, "s1-revoker", db.info.backend_pid)
                pending = pool.submit(service.release, command, *args)
                wait_for_block(db, "holder-release", blocker)
            finally:
                db.execute("SELECT pg_advisory_unlock(11001)")
            fact = denial.result(timeout=5)
            with pytest.raises(Rejected, match="^forbidden$"):
                pending.result(timeout=5)
        assert db.execute("SELECT state,row_version FROM task").fetchone() == ("LEASED", 3)
        assert not db.execute(
            "SELECT FROM receipt WHERE command_id=%s", (command.command_id,)
        ).fetchall()
        with pytest.raises(Rejected, match="^forbidden$"):
            service.recover_one(ctx)
        service.confirm_denial(fact, VerifiedReceipt(fact.id, fact.sha256, uuid4()))
        assert service.recover_one(governor)
        assert db.execute("SELECT close_reason FROM lease").fetchone() == ("revoked",)
        assert service.recover_one(governor) is None
        assert_balanced(db)


def test_recover_lease_after_database_restart(postgres: str, phase: str) -> None:
    project = UUID("829a1170-3b43-4782-a2af-b679af039b80")
    service = PostgresExecution(postgres)
    with psycopg.connect(postgres, autocommit=True) as db:
        if phase == "empty":
            assert not db.execute("SELECT FROM project WHERE id=%s", (project,)).fetchall()
            return
        if phase == "write":
            owner = replace(new_context(), project=project, actor=actor(postgres, governance=True))
            service.create_project(owner, manifest(), consent(owner))
            ctx, claim = stage_ready(postgres, owner)
            db.execute("UPDATE policy_version SET attempt_limit=2 WHERE project_id=%s", (project,))
            plan(db, ctx, claim)
            profile(db, ctx, "simulated")
            offer(db, ctx, claim)
            attempt = service.claim(ctx, claim).attempt
            PostgresBudget(postgres).hold_effect(
                next_command(ctx, 3), attempt.run, COST, uuid4(), 5
            )
            db.execute(
                """UPDATE lease SET issued_at=clock_timestamp()-interval '2 minutes',
                       expires_at=clock_timestamp()-interval '1 minute' WHERE project_id=%s""",
                (project,),
            )
            admin = replace(
                next_command(owner, 0), actor=actor(postgres, governance=True), grant=uuid4()
            )
            service.issue_grant(
                next_command(owner, 0),
                replace(
                    consent(admin),
                    scopes=(Scope.READ, Scope.ADMIN),
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                ),
            )
            db.execute(
                "INSERT INTO recovery_binding VALUES (%s,%s,%s,%s,%s,%s)",
                (
                    project,
                    admin.actor,
                    admin.grant,
                    admin.consent_version,
                    admin.global_generation,
                    admin.project_generation,
                ),
            )
            assert db.execute(
                "SELECT state,row_version FROM task WHERE project_id=%s", (project,)
            ).fetchone() == ("LEASED", 3)
            return
        # Observe only: both transitions must be committed by the restarted private service.
        deadline = monotonic() + 15
        while db.execute(
            "SELECT state,row_version FROM task WHERE project_id=%s", (project,)
        ).fetchone() != ("READY", 5):
            if monotonic() >= deadline:
                pytest.fail("private recovery process did not reclaim and advance the due retry")
            sleep(0.1)
        assert db.execute(
            """SELECT r.state,l.close_reason FROM run r JOIN lease l ON
             (r.project_id,r.lease_id)=(l.project_id,l.id) WHERE r.project_id=%s""",
            (project,),
        ).fetchall() == [("closed", "expired")]
        assert db.execute(
            """SELECT a.operation,a.actor_id=b.actor_id AND a.grant_id=b.grant_id AND a.actor_id<>l.actor_id
                   FROM audit a JOIN recovery_binding b ON a.project_id=b.project_id
                   JOIN lease l ON l.project_id=a.project_id WHERE a.project_id=%s
                   AND a.operation IN ('expire_retry','retry_ready') ORDER BY a.recorded_at""",
            (project,),
        ).fetchall() == [("expire_retry", True), ("retry_ready", True)]
        assert db.execute(
            """SELECT ready.occurred_at >=
                   (convert_from(retry.payload_bytes,'UTF8')::jsonb->>'retry_at')::timestamptz
               FROM domain_event retry JOIN domain_event ready ON
               (ready.project_id,ready.aggregate_id,ready.aggregate_version)=
               (retry.project_id,retry.aggregate_id,retry.aggregate_version+1)
               WHERE retry.project_id=%s AND retry.event_type='Task.RetryScheduled'
               AND ready.event_type='Task.Ready'""",
            (project,),
        ).fetchall() == [(True,)]
        assert db.execute(
            "SELECT count(*) FROM receipt WHERE project_id=%s", (project,)
        ).fetchone() == (2,)
        assert db.execute(
            """SELECT spent,held,unknown_held FROM budget_account WHERE project_id=%s AND id=%s""",
            (project, COST),
        ).fetchone() == (0, 5, 5)
        assert db.execute(
            """SELECT count(*) FROM reservation WHERE project_id=%s AND (NOT closed OR remaining<>unknown_held)""",
            (project,),
        ).fetchone() == (0,)
        assert db.execute(
            """SELECT has_table_privilege(%s,'recovery_binding','SELECT'),
            pg_has_role(%s,'eureka_kernel_' || oid,'SET'),
            has_table_privilege(%s,'recovery_binding','INSERT')
            FROM pg_database WHERE datname=current_database()""",
            (
                worker_role(db.info.dbname),
                worker_role(db.info.dbname),
                scanner_role(db.info.dbname),
            ),
        ).fetchone() == (False, False, False)
        assert_balanced(db)


@pytest.mark.parametrize("phase", ["leased", "backoff"])
def test_superseded_policy_cancels_original_task(
    database: str, matched: tuple[CommandContext, Claim], phase: str
) -> None:
    owner, claim = matched
    service = PostgresExecution(database)
    with psycopg.connect(database, autocommit=True) as db:
        db.execute("UPDATE policy_version SET attempt_limit=2,retry_seconds=60")
        attempt = service.claim(owner, claim).attempt
        PostgresBudget(database).hold_effect(next_command(owner, 3), attempt.run, COST, uuid4(), 5)
        if phase == "backoff":
            service.release(next_command(owner, 3), claim.workflow, claim.task, attempt)
        service.update_policy(next_command(owner, 1), manifest())
        assert service.recover_one(owner)
        assert service.recover_one(owner) is None
        assert db.execute("SELECT state,policy_id,retry_at FROM task").fetchone() == (
            "CANCELLED",
            claim.policy,
            None,
        )
        assert db.execute(
            "SELECT state,consumed_run,policy_id FROM research_permit"
        ).fetchone() == ("CONSUMED", attempt.run, claim.policy)
        assert db.execute("SELECT reason FROM audit WHERE operation='cancel_task'").fetchone() == (
            "policy_changed",
        )
        assert db.execute(
            "SELECT count(*) FROM domain_event WHERE event_type='Task.Cancelled' AND policy_version=%s",
            (claim.policy,),
        ).fetchone() == (1,)
        assert db.execute(
            "SELECT held,unknown_held FROM budget_account WHERE id=%s", (COST,)
        ).fetchone() == (5, 5)
        assert_balanced(db)
