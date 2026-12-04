"""DEV-006: each test owns its migrated PostgreSQL database. No runtime fixture switch."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import Connection, sql
from psycopg.conninfo import make_conninfo
from sqlalchemy.exc import DBAPIError

from eureka.dare import postgres_execution
from eureka.dare.domain.authority import CommandContext, Denial, Rejected, VerifiedReceipt
from eureka.dare.domain.execution import Attempt, Claim, ClaimReceipt
from eureka.dare.domain.workflow import NewNode, Revision
from eureka.dare.postgres_execution import PostgresExecution
from eureka.dare.postgres_workflow import PostgresWorkflow

from .authority_support import create, inspect_as_kernel, next_command, wait_for_block


def issue(db: Connection, project: UUID, claim: Claim, version: int) -> None:
    db.execute(
        """INSERT INTO research_permit(project_id,id,task_id,decision_ref,intent_ref,cost_cap_ref,
            global_generation,project_generation,policy_id,task_version,version,expires_at,state)
            VALUES (%s,%s,%s,%s,%s,%s,0,0,%s,%s,1,clock_timestamp()+interval '1 hour','ISSUED')""",
        (project, claim.permit, claim.task, uuid4(), uuid4(), uuid4(), claim.policy, version),
    )


@pytest.fixture
def ready(database: str) -> tuple[CommandContext, Claim]:
    project = create(database)
    ctx = project.ctx
    service = PostgresWorkflow(database)
    workflow = uuid4()
    node = NewNode(uuid4(), uuid4(), "a" * 64)
    service.revise(next_command(ctx, 0), workflow, Revision("root"))
    service.revise(next_command(ctx, 1), workflow, Revision("fixture task", (node,)))
    service.evaluate_task(next_command(ctx, 1), workflow, node.task)
    claim = Claim(workflow, node.task, project.authority.current_policy(ctx), uuid4(), 1)
    with psycopg.connect(database) as db:
        issue(db, ctx.project, claim, 2)
        # Only the isolated migration administrator can stage these future inputs.
        db.execute(
            "UPDATE grant_record SET scopes=array_append(scopes,'tasks:work'),claim_limit=2 WHERE id=%s",
            (ctx.grant,),
        )
    return next_command(ctx, 2), claim


@pytest.fixture
def synthetic_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    def admit(db: Connection, ctx: CommandContext, claim: Claim, attempt: Attempt) -> datetime:
        (deadline,) = db.execute("SELECT clock_timestamp()+interval '5 minutes'").fetchall()[0]
        assert isinstance(deadline, datetime)
        return deadline

    monkeypatch.setattr(postgres_execution, "_admit_attempt", admit)


def state(db: Connection) -> tuple[object, ...]:
    counts = []
    for table in ("lease", "run", "receipt", "domain_event", "outbox", "audit"):
        (count,) = db.execute(
            sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
        ).fetchall()[0]
        counts.append(count)
    return (
        db.execute("SELECT state,row_version,generation FROM task").fetchall(),
        db.execute(
            "SELECT state,version,consumed_run FROM research_permit ORDER BY version"
        ).fetchall(),
        *counts,
    )


def test_closed_and_exact_guards(database: str, ready: tuple[CommandContext, Claim]) -> None:
    ctx, claim = ready
    service = PostgresExecution(database)
    with psycopg.connect(database, autocommit=True) as db:
        before = state(db)
        for command_ctx, value, error in (
            (ctx, claim, "claim_prerequisites_unavailable"),
            (replace(ctx, actor=uuid4()), claim, "forbidden"),
            (replace(ctx, project_generation=5), claim, "stale_generation"),
            (replace(ctx, expected_version=1), claim, "version_conflict"),
            (ctx, replace(claim, permit_version=2), "invalid_permit"),
            (ctx, replace(claim, policy=uuid4()), "policy_changed"),
        ):
            with pytest.raises(Rejected, match=error):
                service.claim(command_ctx, value)
            assert state(db) == before
        db.execute("UPDATE grant_record SET claim_limit=0 WHERE id=%s", (ctx.grant,))
        with pytest.raises(Rejected, match="grant_limit"):
            service.claim(ctx, claim)
        with pytest.raises(psycopg.errors.UniqueViolation, match="permit_one_open"):
            issue(db, ctx.project, replace(claim, permit=uuid4()), 2)
        assert state(db) == before
        db.execute("UPDATE research_permit SET state='EXPIRED',version=version+1")
        with pytest.raises(Rejected, match="invalid_permit"):
            service.claim(ctx, claim)
        with pytest.raises(psycopg.errors.RaiseException, match="illegal permit transition"):
            db.execute("UPDATE research_permit SET state='ISSUED',version=version+1")


def test_expired_issued_permit(
    database: str, ready: tuple[CommandContext, Claim], synthetic_admission: None
) -> None:
    ctx, claim = ready
    expired = replace(claim, permit=uuid4())
    with psycopg.connect(database) as db:
        db.execute("UPDATE research_permit SET state='SUPERSEDED',version=2")
        db.execute(
            """INSERT INTO research_permit SELECT project_id,%s,task_id,decision_ref,intent_ref,
            cost_cap_ref,global_generation,project_generation,policy_id,task_version,1,clock_timestamp(),
            'ISSUED',NULL FROM research_permit""",
            (expired.permit,),
        )
    with pytest.raises(Rejected, match="invalid_permit"):
        PostgresExecution(database).claim(ctx, expired)


@pytest.mark.parametrize("leased", [False, True], ids=["permit", "lease"])
def test_resume_cannot_revive_old_authority(
    database: str, ready: tuple[CommandContext, Claim], synthetic_admission: None, leased: bool
) -> None:
    ctx, claim = ready
    service = PostgresExecution(database)
    receipt = service.claim(ctx, claim) if leased else None
    fact = service.begin_denial(next_command(ctx, 0), Denial.PAUSE, ctx.project)
    with pytest.raises(Rejected, match="gate_closed"):
        service.claim(ctx, claim)
    service.confirm_denial(fact, VerifiedReceipt(fact.id, fact.sha256, uuid4()))
    service.resume_project(replace(next_command(ctx, 1), project_generation=1))
    refreshed = replace(ctx, project_generation=2)
    if receipt is None:
        with pytest.raises(Rejected, match="invalid_permit"):
            service.claim(refreshed, claim)
    else:
        assert service.claim(refreshed, claim) == receipt
        with pytest.raises(Rejected, match="stale_attempt"):
            service.submit(
                next_command(refreshed, 3), claim.workflow, claim.task, receipt.attempt, uuid4()
            )


def test_receipt_attempt_and_expired_fence(
    database: str, ready: tuple[CommandContext, Claim], synthetic_admission: None
) -> None:
    ctx, claim = ready
    service = PostgresExecution(database)
    first = service.claim(ctx, claim)
    assert first.attempt.generation == 1
    submit = next_command(ctx, 3)
    for attempt, error in (
        (first.attempt, "submission_prerequisites_unavailable"),
        (replace(first.attempt, run=uuid4()), "stale_attempt"),
        (replace(first.attempt, lease=uuid4()), "stale_attempt"),
        (replace(first.attempt, generation=2), "stale_attempt"),
    ):
        with pytest.raises(Rejected, match=error):
            service.submit(submit, claim.workflow, claim.task, attempt, uuid4())
    with psycopg.connect(database, autocommit=True) as db:
        assert db.execute("SELECT state,version,consumed_run FROM research_permit").fetchone() == (
            "CONSUMED",
            2,
            first.attempt.run,
        )
        assert db.execute("SELECT state,row_version,generation FROM task").fetchone() == (
            "LEASED",
            3,
            1,
        )
        assert db.execute(
            """SELECT e.event_type FROM domain_event e JOIN outbox o ON e.id=o.event_id
            WHERE e.correlation_id=%s ORDER BY e.event_type""",
            (ctx.correlation_id,),
        ).fetchall() == [("ResearchPermit.Closed",), ("Task.Claimed",)]
        # Simulate passage of DB time, then the later reclamation command and new permit.
        db.execute(
            "UPDATE lease SET issued_at=clock_timestamp()-interval '1 minute',expires_at=clock_timestamp()"
        )
        before = state(db)
        with pytest.raises(Rejected, match="stale_attempt"):
            service.submit(submit, claim.workflow, claim.task, first.attempt, uuid4())
        assert service.claim(replace(ctx, correlation_id=uuid4()), claim) == first
        with pytest.raises(Rejected, match="command_conflict"):
            service.claim(ctx, replace(claim, permit=uuid4()))
        assert state(db) == before
        db.execute("UPDATE lease SET closed_at=clock_timestamp(),close_reason='expired'")
        db.execute("UPDATE run SET state='closed'")
        db.execute("UPDATE task SET state='READY',row_version=5")
        second_claim = replace(claim, permit=uuid4())
        issue(db, ctx.project, second_claim, 5)
        second = service.claim(next_command(ctx, 5), second_claim)
        assert second.attempt.generation == 2
        assert second.attempt.run != first.attempt.run
        with pytest.raises(Rejected, match="stale_attempt"):
            service.submit(next_command(ctx, 6), claim.workflow, claim.task, first.attempt, uuid4())
        with pytest.raises(Rejected, match="submission_prerequisites_unavailable"):
            service.submit(
                next_command(ctx, 6), claim.workflow, claim.task, second.attempt, uuid4()
            )
        db.execute("UPDATE grant_record SET scopes=ARRAY['project:read'] WHERE id=%s", (ctx.grant,))
        assert service.claim(ctx, claim) == first
        with pytest.raises(Rejected, match="forbidden"):
            service.submit(
                next_command(ctx, 6), claim.workflow, claim.task, second.attempt, uuid4()
            )
    service.begin_denial(next_command(ctx, 1), Denial.REVOKE, ctx.grant)
    with pytest.raises(Rejected, match="forbidden"):
        service.claim(ctx, claim)


def test_rollback_constraints_and_history(
    database: str, ready: tuple[CommandContext, Claim], synthetic_admission: None
) -> None:
    ctx, claim = ready
    service = PostgresExecution(database)
    with psycopg.connect(database, autocommit=True) as db:
        before = state(db)
        db.execute("""CREATE FUNCTION abort_claim() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'injected final audit failure'; END $$;
            CREATE TRIGGER abort_claim BEFORE INSERT ON audit FOR EACH ROW EXECUTE FUNCTION abort_claim()""")
        with pytest.raises(psycopg.errors.RaiseException, match="injected final audit failure"):
            service.claim(ctx, claim)
        assert state(db) == before
        db.execute("DROP TRIGGER abort_claim ON audit")
        receipt = service.claim(ctx, claim)
        with pytest.raises(psycopg.errors.UniqueViolation, match="lease_active_task"):
            db.execute(
                """INSERT INTO lease SELECT project_id,%s,task_id,generation+1,grant_id,actor_id,
                consent_version,global_generation,project_generation,issued_at,expires_at,NULL,NULL FROM lease""",
                (uuid4(),),
            )
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            db.execute("UPDATE run SET task_id=%s WHERE id=%s", (uuid4(), receipt.attempt.run))
        with pytest.raises(psycopg.errors.UniqueViolation):
            db.execute("INSERT INTO receipt SELECT * FROM receipt")
    with (
        pytest.raises(psycopg.errors.InsufficientPrivilege),
        inspect_as_kernel(database, ctx.project) as db,
    ):
        db.execute("UPDATE receipt SET command_id=gen_random_uuid()")
    with inspect_as_kernel(database, uuid4()) as db:
        for table in ("research_permit", "lease", "run", "receipt"):
            assert db.execute(
                sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
            ).fetchone() == (0,)
    with pytest.raises(DBAPIError, match="retain it and forward-fix"):
        command.downgrade(Config("alembic.ini"), "m002_workflow")
    command.current(Config("alembic.ini"), check_heads=True)


@pytest.mark.parametrize("same_key", [False, True], ids=["competing_claims", "concurrent_replay"])
def test_claim_race(
    database: str, ready: tuple[CommandContext, Claim], synthetic_admission: None, same_key: bool
) -> None:
    ctx, claim = ready

    def claim_as(label: str, command_ctx: CommandContext) -> ClaimReceipt:
        return PostgresExecution(make_conninfo(database, application_name=label)).claim(
            command_ctx, claim
        )

    with psycopg.connect(database, autocommit=True) as db, ThreadPoolExecutor(2) as pool:
        db.execute("""CREATE FUNCTION hold_claim() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN PERFORM pg_advisory_xact_lock(6006); RETURN NEW; END $$;
            CREATE TRIGGER hold_claim BEFORE INSERT ON receipt FOR EACH ROW EXECUTE FUNCTION hold_claim()""")
        db.execute("SELECT pg_advisory_lock(6006)")
        try:
            first = pool.submit(claim_as, "first", ctx)
            pid = wait_for_block(db, "first", db.info.backend_pid)
            second = pool.submit(claim_as, "second", ctx if same_key else next_command(ctx, 2))
            wait_for_block(db, "second", pid)
        finally:
            db.execute("SELECT pg_advisory_unlock(6006)")
        result = first.result(timeout=5)
        if same_key:
            assert second.result(timeout=5) == result
        else:
            with pytest.raises(Rejected, match="version_conflict"):
                second.result(timeout=5)
        assert state(db)[:5] == ([("LEASED", 3, 1)], [("CONSUMED", 2, result.attempt.run)], 1, 1, 1)
