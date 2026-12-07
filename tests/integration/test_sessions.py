"""DET-06 / TC-07 / TC-35 through the host port and independent database transactions."""

import hashlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command as migrations
from alembic.config import Config
from mypy_boto3_s3 import S3Client
from psycopg import sql
from sqlalchemy.exc import DBAPIError

from eureka.dare.domain.authority import (
    CommandContext,
    Consent,
    Denial,
    Rejected,
    Scope,
    VerifiedReceipt,
)
from eureka.dare.domain.execution import Attempt, Claim
from eureka.dare.domain.materials import Upload
from eureka.dare.domain.sessions import ActionReceipt, SessionGrant
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres_budget import PostgresBudget
from eureka.dare.postgres_decisions import PostgresDecisions
from eureka.dare.postgres_execution import PostgresExecution
from eureka.dare.postgres_sessions import PostgresSessions
from eureka.material_buckets import MATERIALS, QUARANTINE

from .authority_support import actor, inspect_as_kernel, next_command
from .execution_support import TIME, refresh_permit
from .test_decisions import discover, trial

KEY = b"local-offline-fixture-signing-key-014"


@dataclass
class Case:
    db: str
    host: PostgresSessions
    ctx: CommandContext
    claim: Claim
    attempt: Attempt
    grant: SessionGrant

    @property
    def sid(self) -> UUID:
        return self.grant.session_id

    def step(
        self, seq: int = 1, delta: int = 1, ctx: CommandContext | None = None
    ) -> ActionReceipt:
        return self.host.step(
            ctx or next_command(self.ctx, 4), self.sid, self.grant.token, seq, {"delta": delta}
        )

    def current(self) -> tuple[UUID, int]:
        with psycopg.connect(self.db) as db:
            cmd, attempt = db.execute(
                "SELECT id,attempt FROM experiment_action ORDER BY seq DESC LIMIT 1"
            ).fetchall()[0]
        return cmd, attempt


@pytest.fixture
def case(database: str, matched: tuple[CommandContext, Claim]) -> Case:
    owner, claim = matched
    with psycopg.connect(database) as db:
        db.execute("UPDATE budget_account SET unit_ref='world_tick' WHERE unit_ref='second'")
        db.execute("UPDATE executor_limit SET unit_ref='world_tick' WHERE unit_ref='second'")
        db.execute("UPDATE plan_bound SET unit_ref='world_tick' WHERE unit_ref='second'")
        db.execute("UPDATE executor_profile SET kind='controlled_program'")
        db.execute(
            "INSERT INTO session_plan VALUES (%s,%s,'words@1','counter@1',3,2)",
            (owner.project, claim.policy),
        )
        claim = refresh_permit(db, owner, claim)
    exec_ = PostgresExecution(database)
    assert exec_.get_task(owner, claim.task).resources.claimable
    attempt = exec_.claim(owner, claim).attempt
    host = PostgresSessions(database, KEY)
    ctx = next_command(owner, 3)
    grant = host.create_session(ctx, claim.workflow, claim.task, attempt, "counter@1")
    assert host.create_session(ctx, claim.workflow, claim.task, attempt, "counter@1") == grant
    return Case(database, host, ctx, claim, attempt, grant)


def snapshot(c: Case) -> tuple[object, ...]:
    with psycopg.connect(c.db) as db:
        return tuple(
            db.execute(
                sql.SQL("SELECT to_jsonb(t) FROM {} t ORDER BY to_jsonb(t)").format(
                    sql.Identifier(table)
                )
            ).fetchall()
            for table in (
                "experiment_session",
                "experiment_action",
                "action_dispatch",
                "world_report",
                "world_report_checked",
                "world_dispute",
                "controlled_world",
                "budget_account",
                "reservation",
                "budget_ledger",
                "meter_evidence",
                "domain_event",
                "audit",
                "outbox",
            )
        )


def counts(c: Case) -> tuple[object, ...]:
    with psycopg.connect(c.db) as db:
        return (
            db.execute(
                "SELECT state,last_seq,world_version,observation FROM experiment_session WHERE id=%s",
                (c.sid,),
            ).fetchone(),
            db.execute("SELECT state,attempt FROM experiment_action ORDER BY seq").fetchall(),
            db.execute(
                "SELECT unit_ref,spent,unknown_held FROM budget_account WHERE unit_ref IN ('action','world_tick') ORDER BY unit_ref"
            ).fetchall(),
            db.execute(
                "SELECT (SELECT count(*) FROM action_dispatch),(SELECT count(*) FROM world_report)"
            ).fetchone(),
        )


def lose(c: Case, monkeypatch: pytest.MonkeyPatch, *, executed: bool) -> None:
    send = c.host._send

    def lost(ctx: CommandContext, sid: UUID, command: UUID, attempt: int) -> None:
        if executed:
            send(ctx, sid, command, attempt)
        raise TimeoutError

    with monkeypatch.context() as m:
        m.setattr(c.host, "_send", lost)
        with pytest.raises(Rejected, match="execution_uncertain"):
            c.step()


def negative(c: Case) -> tuple[UUID, int]:
    with psycopg.connect(c.db) as db:
        db.execute("UPDATE controlled_world SET available=false")
    with pytest.raises(Rejected, match="execution_uncertain"):
        c.step()
    with psycopg.connect(c.db) as db:
        db.execute("UPDATE controlled_world SET available=true")
    assert counts(c) == (
        ("suspended", 0, 0, 0),
        [("NOT_EXECUTED", 1)],
        [("action", 0, 0), ("world_tick", 1, 0)],
        (1, 1),
    )
    return c.current()


@pytest.mark.parametrize("database", ["m008_sessions"], indirect=True)
def test_session_history_survives_arp_merge(case: Case) -> None:
    receipt = case.step()
    before = snapshot(case)
    migrations.upgrade(Config("alembic.ini"), "head")
    with psycopg.connect(case.db) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [
            ("m019_research_foundation",)
        ]
        assert db.execute("SELECT to_regclass('arp_consent') IS NOT NULL").fetchone() == (True,)
    assert snapshot(case) == before
    assert case.step() == receipt


def test_normal_entry_replay_and_checkpoint(case: Case) -> None:
    c = case
    key = next_command(c.ctx, 4)
    with ThreadPoolExecutor(2) as pool:
        pending = [pool.submit(c.step, 1, 1, key) for _ in range(2)]
        for future in pending:
            try:
                future.result()
            except Rejected as exc:
                assert str(exc) == "execution_uncertain"
    first = c.step(ctx=key)
    assert c.step() == first
    with pytest.raises(Rejected, match="action_sequence"):
        c.step(1, -1)
    with pytest.raises(Rejected, match="command_conflict"):
        c.step(2, 1, key)
    with pytest.raises(Rejected, match="action_sequence"):
        c.step(3)
    assert c.step(2).observation == 2
    assert c.step(ctx=key) == first
    command, _ = c.current()
    with psycopg.connect(c.db) as db:
        db.execute(
            "INSERT INTO session_checkpoint_grant VALUES (%s,%s,%s,%s)",
            (c.ctx.project, command, c.ctx.grant, c.ctx.consent_version),
        )
    obs = c.host.observe(c.ctx, c.sid, c.grant.token)
    assert (obs.observation, obs.next_action_seq, obs.remaining_actions) == (2, 3, 1)
    with pytest.raises(Rejected, match="forbidden"):
        c.host.observe(c.ctx, c.sid, "wrong")
    close = next_command(c.ctx, 4)
    closed = c.host.close(close, c.sid, "completed")
    assert c.host.close(close, c.sid, "completed") == closed
    with pytest.raises(Rejected, match="action_sequence"):
        c.step(3)
    new = c.host.create_session(
        next_command(c.ctx, 4), c.claim.workflow, c.claim.task, c.attempt, "counter@1", command
    )
    assert new.world_id != c.grant.world_id and new.next_action_seq == 1
    assert c.host.observe(c.ctx, new.session_id, new.token).observation == 2
    with pytest.raises(Rejected, match="forbidden"):
        c.host.step(key, new.session_id, c.grant.token, 1, {"delta": 1})
    assert (
        c.host.step(next_command(c.ctx, 4), new.session_id, new.token, 1, {"delta": -1}).observation
        == 1
    )


def test_lost_receipt_restart_and_reordered_replay(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = case
    lose(c, monkeypatch, executed=True)
    cmd, attempt = c.current()
    c.host = PostgresSessions(c.db, KEY)
    assert counts(c) == (
        ("suspended", 0, 0, 0),
        [("UNKNOWN", 1)],
        [("action", 0, 1), ("world_tick", 0, 1)],
        (1, 1),
    )
    key = next_command(c.ctx, 4)
    for retry in (key, key, next_command(c.ctx, 4)):
        with pytest.raises(Rejected, match="execution_uncertain"):
            c.step(ctx=retry)
    with pytest.raises(Rejected, match="action_sequence"):
        c.step(2)
    assert c.host.observe(c.ctx, c.sid, c.grant.token).observation == 0
    for _ in range(2):
        assert c.host.reconcile(c.ctx, cmd, attempt) == "COMMITTED"
    assert counts(c) == (
        ("suspended", 1, 1, 1),
        [("COMMITTED", 1)],
        [("action", 1, 0), ("world_tick", 1, 0)],
        (1, 1),
    )
    resume = next_command(c.ctx, 0)
    assert c.host.resume_after_reconcile(resume, cmd).status == "open"
    assert c.host.resume_after_reconcile(resume, cmd).status == "open"
    assert c.step(ctx=key).observation == 1
    assert c.step(2).state_version == 2
    assert c.host.resume_after_reconcile(resume, cmd).state_version == 1
    assert c.host.reconcile(c.ctx, cmd, attempt) == "COMMITTED"
    with psycopg.connect(c.db) as db:
        for kind, n in (("Session.Stepped", 2), ("Session.Resumed", 1), ("Action.Reconciled", 1)):
            assert db.execute(
                "SELECT count(*) FROM domain_event WHERE event_type=%s", (kind,)
            ).fetchone() == (n,)


def test_negative_retry_charges_and_dispute(case: Case) -> None:
    c = case
    cmd, prior = negative(c)
    key = next_command(c.ctx, 0)
    result = c.host.retry_same_command(key, cmd, prior)
    assert c.host.retry_same_command(key, cmd, prior) == result
    assert c.host.reconcile(c.ctx, cmd, prior) == "COMMITTED"
    assert counts(c) == (
        ("open", 1, 1, 1),
        [("COMMITTED", 2)],
        [("action", 1, 0), ("world_tick", 2, 0)],
        (2, 2),
    )
    with psycopg.connect(c.db) as db:
        db.execute(
            "INSERT INTO world_report VALUES (%s,%s,%s,1,true,true,1,1,1)",
            (c.ctx.project, uuid4(), cmd),
        )
    assert c.host.reconcile(c.ctx, cmd, 1) == "QUARANTINED"
    with pytest.raises(Rejected, match="world_quarantined"):
        c.step(2)
    assert counts(c) == (
        ("suspended", 1, 1, 1),
        [("COMMITTED", 2)],
        [("action", 1, 0), ("world_tick", 2, 0)],
        (2, 3),
    )


@pytest.mark.parametrize(
    "guard", ["unfenced", "changed", "budget", "bound", "revoked", "stop", "expiry", "closed"]
)
def test_no_retry_when_guard_fails(case: Case, monkeypatch: pytest.MonkeyPatch, guard: str) -> None:
    c = case
    if guard == "unfenced":
        lose(c, monkeypatch, executed=False)
        cmd, n = c.current()
        with psycopg.connect(c.db) as db:
            db.execute(
                "INSERT INTO world_report VALUES (%s,%s,%s,1,false,false,0,NULL,NULL)",
                (c.ctx.project, uuid4(), cmd),
            )
        assert c.host.reconcile(c.ctx, cmd, 1, fence_missing=True) == "UNKNOWN"
    else:
        cmd, n = negative(c)
    if guard == "closed":
        with pytest.raises(Rejected, match="pending_action"):
            c.host.close(next_command(c.ctx, 4), c.sid, "completed")
        c.host.close(next_command(c.ctx, 4), c.sid, "aborted", abort=True)
    elif guard == "bound":
        with psycopg.connect(c.db) as db:
            db.execute("UPDATE controlled_world SET available=false")
        with pytest.raises(Rejected, match="execution_uncertain"):
            c.host.retry_same_command(next_command(c.ctx, 0), cmd, n)
        n += 1
    else:
        mutations = {
            "changed": "UPDATE controlled_world SET version=version+1",
            "budget": "UPDATE budget_account SET ends_at=clock_timestamp() WHERE unit_ref='world_tick'",
            "revoked": "UPDATE grant_record SET pending=true",
            "stop": "UPDATE project SET state='paused'",
            "expiry": "UPDATE experiment_session SET expires_at=clock_timestamp()",
        }
        if guard in mutations:
            with psycopg.connect(c.db) as db:
                db.execute(sql.SQL(mutations[guard]))
    before = snapshot(c)
    with pytest.raises(Rejected):
        c.host.retry_same_command(next_command(c.ctx, 0), cmd, n)
    assert snapshot(c) == before


@pytest.mark.parametrize(
    ("table", "operation"),
    [
        ("reservation", "UPDATE"),
        ("experiment_action", "UPDATE"),
        ("budget_account", "UPDATE"),
        ("outbox", "INSERT"),
        ("budget_ledger", "INSERT"),
        ("action_dispatch", "INSERT"),
        ("experiment_session", "UPDATE"),
        ("audit", "INSERT"),
    ],
)
def test_retry_rolls_back_every_part(case: Case, table: str, operation: str) -> None:
    c = case
    cmd, n = negative(c)
    with psycopg.connect(c.db) as db:
        db.execute("""CREATE FUNCTION reject_write() RETURNS trigger LANGUAGE plpgsql AS $$
                      BEGIN RAISE EXCEPTION 'injected retry failure'; END $$""")
        db.execute(
            sql.SQL(
                "CREATE TRIGGER retry_fault AFTER {} ON {} FOR EACH ROW EXECUTE FUNCTION reject_write()"
            ).format(sql.SQL(operation), sql.Identifier(table))
        )
    before = snapshot(c)
    key = next_command(c.ctx, 0)
    with pytest.raises(psycopg.errors.RaiseException, match="injected retry failure"):
        c.host.retry_same_command(key, cmd, n)
    assert snapshot(c) == before
    with psycopg.connect(c.db) as db:
        db.execute(sql.SQL("DROP TRIGGER retry_fault ON {}").format(sql.Identifier(table)))
    assert c.host.retry_same_command(key, cmd, n).observation == 1
    assert counts(c)[-1] == (2, 2)


def test_terminal_generation_reconciliation(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    c = case
    lose(c, monkeypatch, executed=True)
    cmd, n = c.current()
    PostgresExecution(c.db).release(
        next_command(c.ctx, 4), c.claim.workflow, c.claim.task, c.attempt
    )
    assert counts(c)[0] == ("closed", 0, 0, 0)
    assert c.host.reconcile(c.ctx, cmd, n) == "COMMITTED"
    assert counts(c) == (
        ("closed", 1, 1, 1),
        [("COMMITTED", 1)],
        [("action", 1, 0), ("world_tick", 1, 0)],
        (1, 1),
    )
    with pytest.raises(Rejected):
        c.host.resume_after_reconcile(next_command(c.ctx, 0), cmd)
    with pytest.raises(Rejected):
        c.step(2)


def test_unresolved_isolation_and_abandon(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    c = case
    lose(c, monkeypatch, executed=False)
    cmd, _ = c.current()
    assert c.host.reconcile(c.ctx, cmd, 1) == "UNKNOWN"
    c.host.abandon(next_command(c.ctx, 0), cmd, "approved offline abandonment")
    assert counts(c) == (
        ("closed", 0, 0, 0),
        [("ABANDONED", 1)],
        [("action", 0, 1), ("world_tick", 0, 1)],
        (1, 0),
    )
    args = (c.claim.workflow, c.claim.task, c.attempt, "counter@1")
    with pytest.raises(Rejected, match="unverified_checkpoint"):
        c.host.create_session(next_command(c.ctx, 4), *args, checkpoint=cmd)
    fresh = c.host.create_session(next_command(c.ctx, 4), *args)
    assert fresh.world_id != c.grant.world_id
    receipt = c.host.step(next_command(c.ctx, 4), fresh.session_id, fresh.token, 1, {"delta": 1})
    assert receipt.observation == 1
    with psycopg.connect(c.db) as db:
        assert db.execute("SELECT count(DISTINCT id) FROM experiment_action").fetchone() == (2,)


def test_new_generation_from_selection_and_lease_recovery(
    database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = trial(database, (2,), budget=8, units_for_step=("action", "world_tick"))
    decisions = PostgresDecisions(database)
    executor = PostgresExecution(database)
    host = PostgresSessions(database, KEY)
    with psycopg.connect(database) as db:
        db.execute("UPDATE executor_profile SET kind='controlled_program'")
        db.execute("UPDATE policy_version SET attempt_limit=2")
        db.execute("""INSERT INTO session_plan SELECT project_id,policy_id,id::text,'counter@1',2,2
                    FROM research_template WHERE task_type='p1'""")
    decisions.decide(next_command(t.ctx, 0))
    ctx, claim = discover(executor, t.ctx)
    old = executor.claim(ctx, claim).attempt
    grant = host.create_session(
        next_command(ctx, ctx.expected_version + 1), claim.workflow, claim.task, old, "counter@1"
    )
    c = Case(database, host, ctx, claim, old, grant)
    lose(c, monkeypatch, executed=True)
    cmd, n = c.current()
    with psycopg.connect(database) as db:
        db.execute("""UPDATE lease SET issued_at=clock_timestamp()-interval '2 minutes',
                    expires_at=clock_timestamp()-interval '1 minute'""")
    assert executor.recover_one(ctx)
    with psycopg.connect(database) as db:
        db.execute("UPDATE task SET retry_at=clock_timestamp() WHERE state='RETRY'")
    assert executor.recover_one(ctx)
    decisions.decide(next_command(t.ctx, 1))
    claim_ctx, next_claim = discover(executor, t.ctx)
    new = executor.claim(claim_ctx, next_claim).attempt
    assert next_claim.task == claim.task and new.generation == old.generation + 1
    fresh = host.create_session(
        next_command(claim_ctx, claim_ctx.expected_version + 1),
        claim.workflow,
        claim.task,
        new,
        "counter@1",
    )
    assert (
        fresh.world_id != grant.world_id
        and host.observe(ctx, fresh.session_id, fresh.token).state_version == 0
    )
    assert host.reconcile(ctx, cmd, n) == "COMMITTED"
    assert counts(c)[0] == ("expired", 1, 1, 1)
    with pytest.raises(Rejected):
        host.resume_after_reconcile(next_command(ctx, 0), cmd)
    with pytest.raises(Rejected):
        c.step(2)
    assert (
        host.step(next_command(ctx, 0), fresh.session_id, fresh.token, 1, {"delta": -1}).observation
        == -1
    )
    with psycopg.connect(database) as db:
        assert db.execute(
            "SELECT count(DISTINCT action_id),count(*) FROM action_dispatch"
        ).fetchone() == (2, 2)


def test_revoked_owner_only_governance_can_reconcile(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = case
    governor = Consent(
        uuid4(),
        actor(c.db, governance=True),
        1,
        (Scope.ADMIN, Scope.READ),
        datetime.now(UTC) + timedelta(minutes=5),
    )
    c.host.issue_grant(next_command(c.ctx, 0), governor)
    recovery = replace(c.ctx, actor=governor.actor, grant=governor.id)
    lose(c, monkeypatch, executed=True)
    cmd, n = c.current()
    fact = c.host.begin_denial(next_command(c.ctx, 1), Denial.REVOKE, c.ctx.grant)
    c.host.confirm_denial(fact, VerifiedReceipt(fact.id, fact.sha256, uuid4()))
    with pytest.raises(Rejected):
        c.host.reconcile(c.ctx, cmd, n)
    assert PostgresExecution(c.db).recover_one(recovery)
    assert c.host.reconcile(recovery, cmd, n) == "COMMITTED"
    with pytest.raises(Rejected):
        c.host.resume_after_reconcile(next_command(recovery, 0), cmd)
    with pytest.raises(Rejected):
        c.step()
    assert counts(c) == (
        ("closed", 1, 1, 1),
        [("COMMITTED", 1)],
        [("action", 1, 0), ("world_tick", 1, 0)],
        (1, 1),
    )


def test_scan_crashed_dispatch_and_late_meter(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    c = case

    def crash(ctx: CommandContext, sid: UUID, command: UUID, attempt: int) -> None:
        raise ConnectionResetError

    with monkeypatch.context() as m:
        m.setattr(c.host, "_send", crash)
        with pytest.raises(ConnectionResetError):
            c.step()
    cmd, n = c.current()
    with psycopg.connect(c.db) as db:
        db.execute("UPDATE action_dispatch SET registered_at=clock_timestamp()-interval '1 minute'")
    scanner = PostgresExecution(c.db)
    assert scanner.recover_one(c.ctx)
    assert counts(c)[0] == ("suspended", 0, 0, 0)
    assert scanner.recover_one(c.ctx) is None
    with psycopg.connect(c.db) as db:
        db.execute(
            "INSERT INTO world_report VALUES (%s,%s,%s,1,false,true,0,NULL,NULL)",
            (c.ctx.project, uuid4(), cmd),
        )
    assert scanner.recover_one(c.ctx)
    assert counts(c)[2] == [("action", 0, 0), ("world_tick", 0, 1)]
    assert c.host.retry_same_command(next_command(c.ctx, 0), cmd, n).observation == 1
    assert counts(c)[2] == [("action", 1, 0), ("world_tick", 1, 1)]
    with psycopg.connect(c.db) as db:
        db.execute(
            "INSERT INTO world_report VALUES (%s,%s,%s,1,false,true,0,NULL,1)",
            (c.ctx.project, uuid4(), cmd),
        )
    assert scanner.recover_one(c.ctx)
    assert counts(c)[2] == [("action", 1, 0), ("world_tick", 2, 0)]
    assert scanner.recover_one(c.ctx) is None


def test_residual_exposure_blocks_retry(case: Case) -> None:
    c = case
    cmd, n = negative(c)
    PostgresBudget(c.db).hold_effect(next_command(c.ctx, 4), c.attempt.run, TIME, uuid4(), 16)
    before = snapshot(c)
    with pytest.raises(Rejected, match="exposure_exceeds_reservation"):
        c.host.retry_same_command(next_command(c.ctx, 0), cmd, n)
    assert snapshot(c) == before


def test_session_history_and_project_boundary(case: Case) -> None:
    c = case
    c.step()
    with inspect_as_kernel(c.db, uuid4()) as db:
        for table in (
            "session_plan",
            "experiment_session",
            "experiment_action",
            "action_dispatch",
            "world_report",
        ):
            assert db.execute(
                sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
            ).fetchone() == (0,)
    with pytest.raises(DBAPIError, match="contains session history"):
        migrations.downgrade(Config("alembic.ini"), "m007_decisions")
    with psycopg.connect(c.db) as db:
        db.execute(
            "UPDATE grant_record SET scopes=array_remove(scopes,'sessions:manage') WHERE id=%s",
            (c.ctx.grant,),
        )
    with pytest.raises(Rejected, match="forbidden"):
        c.step()
    assert counts(c)[-1] == (1, 1)


def test_multistep_submission_closes_session(
    case: Case, objects: tuple[S3Client, S3Client]
) -> None:
    c = case
    assert c.step().observation == 1
    obs = c.step(2)
    assert obs.observation == 2
    _, proxy = objects
    executor = PostgresExecution(c.db, MaterialStore(proxy, QUARANTINE, MATERIALS))
    args = (c.claim.workflow, c.claim.task, c.attempt)
    result = b'{"count":2}'
    work = next_command(c.ctx, 4)
    assignment = executor.executor_assignment(work, *args)
    upload = Upload(
        assignment.artifact_kind,
        assignment.destination,
        assignment.schema,
        hashlib.sha256(result).hexdigest(),
        len(result),
    )
    ticket = executor.init_upload(work, *args, upload)
    executor.upload(work, *args, ticket, result)
    submit = next_command(c.ctx, 4)
    assert executor.submit(submit, *args, ticket) == executor.submit(submit, *args, ticket)
    with psycopg.connect(c.db) as db:
        assert db.execute(
            "SELECT t.state,r.state,s.state,s.last_seq FROM task t JOIN run r ON r.task_id=t.id JOIN experiment_session s ON s.run_id=r.id"
        ).fetchone() == ("SUBMITTED", "closed", "closed", 2)
