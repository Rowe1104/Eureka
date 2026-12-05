"""DEV-007. Every case uses an isolated PostgreSQL database and the normal kernel role."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import Connection, sql
from psycopg.conninfo import make_conninfo

from eureka.dare.domain.authority import CommandContext, Denial, Rejected, VerifiedReceipt
from eureka.dare.domain.execution import Claim
from eureka.dare.domain.workflow import NewNode, Revision
from eureka.dare.postgres import GLOBAL_GATE
from eureka.dare.postgres_budget import PostgresBudget
from eureka.dare.postgres_execution import PostgresExecution
from eureka.dare.postgres_workflow import PostgresWorkflow

from .authority_support import (
    actor,
    consent,
    inspect_as_kernel,
    manifest,
    new_context,
    next_command,
    wait_for_block,
)
from .execution_support import (
    ACTIONS,
    ACTOR_SLOT,
    COST,
    DOMAIN_SLOT,
    PROJECT_SLOT,
    TIME,
    issue,
    refresh_permit,
    stage_ready,
    state,
)


def evidence(
    db: Connection,
    project: UUID,
    run: UUID,
    account: UUID,
    effect: UUID,
    actual: int,
    outcome: str = "executed",
) -> UUID:
    ref = uuid4()
    db.execute(
        "INSERT INTO meter_evidence VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
        (project, ref, run, account, effect, outcome, actual, "b" * 64),
    )
    return ref


def assert_balanced(db: Connection) -> None:
    assert not db.execute("""
        SELECT FROM budget_account a LEFT JOIN LATERAL (
          SELECT sum(held_delta) h,sum(spent_delta) s,sum(unknown_delta) u FROM budget_ledger
          WHERE (project_id,account_id)=(a.project_id,a.id)
        ) journal ON true LEFT JOIN LATERAL (
          SELECT sum(remaining) h,sum(unknown_held) u FROM reservation
          WHERE (project_id,account_id)=(a.project_id,a.id)
        ) reserved ON true
        WHERE (a.held,a.spent,a.unknown_held,a.held,a.unknown_held)<>
        (coalesce(journal.h,0),coalesce(journal.s,0),coalesce(journal.u,0),
         coalesce(reserved.h,0),coalesce(reserved.u,0))""").fetchall()


def test_unknown_across_database_restart(
    postgres: str, phase: Literal["empty", "write", "persisted"], synthetic_admission: None
) -> None:
    project = UUID("6e5ec503-b289-4fc8-86c0-016b7d777009")
    effect = UUID("004dbb4e-2ae4-4b04-bf8a-942fb5ed7317")
    service = PostgresBudget(postgres)
    if phase == "write":
        ctx = replace(new_context(), project=project, actor=actor(postgres, governance=True))
        service.create_project(ctx, manifest(), consent(ctx))
        worker, claim = stage_ready(postgres, ctx)
        run = PostgresExecution(postgres).claim(worker, claim).attempt.run
        service.hold_effect(next_command(worker, 3), run, COST, effect, 8)
    with psycopg.connect(postgres, autocommit=True) as db:
        row = db.execute(
            """SELECT a.spent,a.held,a.unknown_held,r.id,l.actor_id,l.grant_id
             FROM budget_account a JOIN reservation b ON (b.project_id,b.account_id)=(a.project_id,a.id)
             JOIN run r ON (r.project_id,r.id)=(b.project_id,b.run_id)
             JOIN lease l ON (l.project_id,l.id)=(r.project_id,r.lease_id)
             WHERE a.project_id=%s AND a.id=%s""",
            (project, COST),
        ).fetchone()
        if phase == "empty":
            assert row is None
            return
        assert row is not None and row[:3] == (0, 9, 8)
        if phase == "persisted":
            run, owner, grant = row[3:]
            ctx = replace(new_context(), project=project, actor=owner, grant=grant)
            ref = evidence(db, project, run, COST, effect, 2)
            service.reconcile(ctx, ref)
            assert db.execute(
                "SELECT spent,held,unknown_held FROM budget_account WHERE project_id=%s AND id=%s",
                (project, COST),
            ).fetchone() == (2, 7, 0)
        assert_balanced(db)


@pytest.mark.parametrize(
    ("table", "action"),
    [
        ("lease", "INSERT"),
        ("run", "INSERT"),
        ("reservation", "INSERT"),
        ("budget_ledger", "INSERT"),
        ("research_permit", "UPDATE"),
        ("task", "UPDATE"),
        ("receipt", "INSERT"),
        ("domain_event", "INSERT"),
        ("outbox", "INSERT"),
        ("audit", "INSERT"),
    ],
)
def test_claim_failure_rolls_back_every_fact(
    database: str,
    ready: tuple[CommandContext, Claim],
    synthetic_admission: None,
    table: str,
    action: str,
) -> None:
    ctx, claim = ready
    with psycopg.connect(database, autocommit=True) as db:
        before = state(db)
        db.execute(
            "CREATE FUNCTION abort_write() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'injected write failure'; END $$"
        )
        db.execute(
            sql.SQL(
                "CREATE TRIGGER abort_write AFTER {} ON {} FOR EACH ROW EXECUTE FUNCTION abort_write()"
            ).format(sql.SQL(action), sql.Identifier(table))
        )
        with pytest.raises(psycopg.errors.RaiseException, match="injected write failure"):
            PostgresExecution(database).claim(ctx, claim)
        assert state(db) == before
        assert_balanced(db)


def test_required_bounds_and_scope(
    database: str, ready: tuple[CommandContext, Claim], synthetic_admission: None
) -> None:
    ctx, claim = ready
    service = PostgresExecution(database)
    with psycopg.connect(database, autocommit=True) as db:
        with pytest.raises(psycopg.errors.RaiseException, match="sealed cost cap"):
            db.execute("INSERT INTO cost_bound SELECT * FROM cost_bound LIMIT 1")
        for mutate, restore, error in (
            (
                "UPDATE cost_cap SET policy_id=policy_id,domain_ref=gen_random_uuid()",
                "UPDATE cost_cap SET domain_ref=(SELECT scope_ref FROM budget_account WHERE kind='domain_slot')",
                "budget_bounds_unknown",
            ),
            (
                "UPDATE budget_account SET ends_at=clock_timestamp() WHERE unit_ref='second'",
                "UPDATE budget_account SET ends_at='infinity' WHERE unit_ref='second'",
                "budget_window_closed",
            ),
            (
                "UPDATE budget_account SET limit_units=0 WHERE unit_ref='USD.cent'",
                "UPDATE budget_account SET limit_units=100 WHERE unit_ref='USD.cent'",
                "budget_exhausted",
            ),
        ):
            db.execute(mutate)
            before = state(db)
            with pytest.raises(Rejected, match=error):
                service.claim(ctx, claim)
            assert state(db) == before
            db.execute(restore)
        db.execute("DELETE FROM cost_bound")
        with pytest.raises(Rejected, match="budget_bounds_unknown"):
            service.claim(ctx, claim)
        assert_balanced(db)


@pytest.mark.parametrize(
    ("account", "limit", "error"),
    [
        (TIME, 17, "budget_exhausted"),
        (PROJECT_SLOT, 1, "concurrency_limit"),
        (ACTOR_SLOT, 1, "concurrency_limit"),
        (DOMAIN_SLOT, 1, "concurrency_limit"),
    ],
)
def test_two_claims_for_last_units(
    database: str,
    ready: tuple[CommandContext, Claim],
    synthetic_admission: None,
    account: UUID,
    limit: int,
    error: str,
) -> None:
    ctx, claim = ready
    node = NewNode(uuid4(), uuid4(), "e" * 64)
    workflow = PostgresWorkflow(database)
    workflow.revise(
        next_command(ctx, 2), claim.workflow, Revision("competitor", (node,), (claim.task,))
    )
    workflow.evaluate_task(next_command(ctx, 1), claim.workflow, node.task)
    other = replace(claim, task=node.task, permit=uuid4())

    def next_permit() -> None:
        with psycopg.connect(database, application_name="issuer") as issuer:
            issuer.execute("SELECT FROM project WHERE id=%s FOR UPDATE", (ctx.project,))
            issue(issuer, ctx, other, 2)

    with psycopg.connect(database, autocommit=True) as db, ThreadPoolExecutor(3) as pool:
        claim = refresh_permit(db, ctx, claim)
        db.execute("UPDATE budget_account SET limit_units=%s WHERE id=%s", (limit, account))
        db.execute("""CREATE FUNCTION hold_first() RETURNS trigger LANGUAGE plpgsql AS $$
              BEGIN PERFORM pg_advisory_xact_lock(7007); RETURN NEW; END $$;
              CREATE TRIGGER hold_first BEFORE INSERT ON receipt FOR EACH ROW EXECUTE FUNCTION hold_first()""")
        db.execute("SELECT pg_advisory_lock(7007)")
        try:
            first = pool.submit(
                PostgresExecution(make_conninfo(database, application_name="first")).claim,
                ctx,
                claim,
            )
            first_pid = wait_for_block(db, "first", db.info.backend_pid)
            issuer = pool.submit(next_permit)
            issuer_pid = wait_for_block(db, "issuer", first_pid)
            second = pool.submit(
                PostgresExecution(make_conninfo(database, application_name="second")).claim,
                next_command(ctx, 2),
                other,
            )
            wait_for_block(db, "second", issuer_pid)
        finally:
            db.execute("SELECT pg_advisory_unlock(7007)")
        receipt = first.result(timeout=5)
        issuer.result(timeout=5)
        with pytest.raises(Rejected, match=error):
            second.result(timeout=5)
        assert PostgresExecution(database).claim(ctx, claim) == receipt
        assert db.execute(
            "SELECT state FROM research_permit WHERE id=%s", (other.permit,)
        ).fetchone() == ("ISSUED",)
        assert db.execute("SELECT state FROM task WHERE id=%s", (node.task,)).fetchone() == (
            "READY",
        )
        assert db.execute("SELECT count(*),count(DISTINCT run_id) FROM reservation").fetchone() == (
            6,
            1,
        )
        assert db.execute(
            "SELECT held,spent FROM budget_account WHERE id=%s", (account,)
        ).fetchone() == (limit, 0)
        assert db.execute(
            "SELECT count(*) FROM domain_event WHERE event_type='Budget.Exhausted'"
        ).fetchone() == (1,)
        assert_balanced(db)


def test_unknown_survives_close_and_reconciles_once(
    database: str, ready: tuple[CommandContext, Claim], synthetic_admission: None
) -> None:
    ctx, claim = ready
    run = PostgresExecution(database).claim(ctx, claim).attempt.run
    budget = PostgresBudget(database)
    exposure = next_command(ctx, 3)
    effect = uuid4()
    held = budget.hold_effect(exposure, run, COST, effect, 7)
    assert budget.hold_effect(next_command(ctx, 3), run, COST, effect, 7) == held
    for a, e, x, reason in (
        (COST, effect, 6, "effect_conflict"),
        (COST, uuid4(), 3, "exposure_exceeds"),
        (ACTOR_SLOT, uuid4(), 1, "resource_reservation_required"),
    ):
        with pytest.raises(Rejected, match=reason):
            budget.hold_effect(next_command(ctx, 3), run, a, e, x)
    with pytest.raises(Rejected, match="run_not_closed"):
        budget.release_closed_run(next_command(ctx, 0), run)
    with psycopg.connect(database, autocommit=True) as db:
        assert db.execute(
            "SELECT spent,held,unknown_held FROM budget_account WHERE id=%s", (COST,)
        ).fetchone() == (0, 9, 7)
        db.execute("UPDATE run SET state='closed'")
        db.execute("UPDATE lease SET closed_at=clock_timestamp(),close_reason='expired'")
        close = budget.release_closed_run(next_command(ctx, 0), run)
        assert PostgresBudget(database).release_closed_run(next_command(ctx, 0), run) == close
        assert (
            db.execute("SELECT spent,held,unknown_held FROM budget_account ORDER BY id").fetchall()
            == [(0, 7, 7)] + [(0, 0, 0)] * 5
        )
        assert_balanced(db)
        with pytest.raises(Rejected, match="stale_attempt"):
            budget.hold_effect(next_command(ctx, 3), run, COST, uuid4(), 1)
        with pytest.raises(Rejected, match="forbidden"):
            budget.reconcile(next_command(ctx, 0), uuid4())
        ref = evidence(db, ctx.project, run, COST, effect, 3)
        settle = next_command(ctx, 0)
        db.execute("""CREATE FUNCTION abort_settle() RETURNS trigger LANGUAGE plpgsql AS $$
              BEGIN RAISE EXCEPTION 'settlement fault'; END $$;
              CREATE TRIGGER abort_settle BEFORE INSERT ON audit FOR EACH ROW EXECUTE FUNCTION abort_settle()""")
        before = state(db)
        with pytest.raises(psycopg.errors.RaiseException, match="settlement fault"):
            budget.reconcile(settle, ref)
        assert state(db) == before
        db.execute("DROP TRIGGER abort_settle ON audit")
        settled = PostgresBudget(database).reconcile(settle, ref)
        assert budget.reconcile(settle, ref) == settled
        assert (
            budget.reconcile(next_command(ctx, 0), evidence(db, ctx.project, run, COST, effect, 3))
            == settled
        )
        with pytest.raises(Rejected, match="conflicting_evidence"):
            budget.reconcile(
                next_command(ctx, 0),
                evidence(db, ctx.project, run, COST, effect, 3, "not_executed"),
            )
        assert db.execute(
            "SELECT spent,held,unknown_held FROM budget_account WHERE id=%s", (COST,)
        ).fetchone() == (3, 0, 0)
        assert db.execute("SELECT count(*) FROM budget_ledger WHERE kind='settle'").fetchone() == (
            1,
        )
        assert_balanced(db)


def test_open_settlement_and_trust(
    database: str, ready: tuple[CommandContext, Claim], synthetic_admission: None
) -> None:
    ctx, claim = ready
    run = PostgresExecution(database).claim(ctx, claim).attempt.run
    effect = uuid4()
    budget = PostgresBudget(database)
    budget.hold_effect(next_command(ctx, 3), run, ACTIONS, effect, 4)
    with psycopg.connect(database, autocommit=True) as db:
        # Even a verified non-execution can have an independently metered attempt fee.
        ref = evidence(db, ctx.project, run, ACTIONS, effect, 1, "not_executed")
        budget.reconcile(next_command(ctx, 0), ref)
        assert db.execute(
            "SELECT remaining,unknown_held FROM reservation WHERE account_id=%s", (ACTIONS,)
        ).fetchone() == (3, 0)
        assert db.execute(
            "SELECT spent,held FROM budget_account WHERE id=%s", (ACTIONS,)
        ).fetchone() == (1, 3)
        with pytest.raises(Rejected, match="unverified_exposure"):
            budget.reconcile(next_command(ctx, 0), evidence(db, ctx.project, run, TIME, uuid4(), 1))
        other = uuid4()
        budget.hold_effect(next_command(ctx, 3), run, TIME, other, 9)
        with pytest.raises(Rejected, match="unverified_exposure"):
            budget.reconcile(next_command(ctx, 0), evidence(db, ctx.project, run, TIME, other, 10))
        with pytest.raises(Rejected, match="conflicting_evidence"):
            budget.reconcile(next_command(ctx, 0), evidence(db, ctx.project, run, TIME, other, 4))
        assert_balanced(db)
        with pytest.raises(psycopg.errors.CheckViolation):
            db.execute("UPDATE budget_account SET limit_units=0 WHERE id=%s", (ACTIONS,))
    for statement in (
        "UPDATE budget_ledger SET amount=0",
        "INSERT INTO meter_evidence SELECT * FROM meter_evidence",
        "UPDATE budget_account SET limit_units=999",
    ):
        with (
            pytest.raises(psycopg.errors.InsufficientPrivilege),
            inspect_as_kernel(database, ctx.project) as db,
        ):
            db.execute(statement)
    with inspect_as_kernel(database, uuid4()) as db:
        for table in (
            "budget_account",
            "reservation",
            "cost_cap",
            "cost_bound",
            "meter_evidence",
            "budget_ledger",
        ):
            assert db.execute(
                sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
            ).fetchone() == (0,)


def test_revoked_worker_only_governance_reconciles(
    database: str, ready: tuple[CommandContext, Claim], synthetic_admission: None
) -> None:
    ctx, claim = ready
    run = PostgresExecution(database).claim(ctx, claim).attempt.run
    budget = PostgresBudget(database)
    effect = uuid4()
    budget.hold_effect(next_command(ctx, 3), run, COST, effect, 5)
    governor = replace(
        next_command(ctx, 0), actor=actor(database, governance=True, ops=True), grant=uuid4()
    )
    budget.issue_grant(
        next_command(ctx, 0),
        replace(consent(governor), expires_at=datetime.now(UTC) + timedelta(hours=1)),
    )
    fact = budget.begin_denial(next_command(governor, 1), Denial.REVOKE, ctx.grant)
    budget.confirm_denial(fact, VerifiedReceipt(fact.id, fact.sha256, uuid4()))
    with psycopg.connect(database, autocommit=True) as db:
        ref = evidence(db, ctx.project, run, COST, effect, 2)
        with pytest.raises(Rejected, match="forbidden"):
            budget.reconcile(next_command(ctx, 0), ref)
        with pytest.raises(Rejected, match="forbidden"):
            budget.hold_effect(next_command(ctx, 3), run, COST, uuid4(), 1)
        stop = budget.begin_denial(next_command(governor, 0), Denial.STOP_ALL, GLOBAL_GATE)
        with pytest.raises(Rejected, match="gate_closed"):
            budget.reconcile(governor, ref)
        budget.confirm_denial(stop, VerifiedReceipt(stop.id, stop.sha256, uuid4()))
        with pytest.raises(Rejected, match="stale_generation"):
            budget.reconcile(governor, ref)
        refreshed = replace(governor, global_generation=1)
        budget.reconcile(refreshed, ref)
        with pytest.raises(Rejected, match="gate_closed"):
            PostgresExecution(database).claim(next_command(refreshed, 2), claim)
        assert db.execute(
            "SELECT spent,held,unknown_held FROM budget_account WHERE id=%s", (COST,)
        ).fetchone() == (2, 7, 0)
        assert_balanced(db)
