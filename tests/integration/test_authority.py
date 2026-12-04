"""DEV-004 runs against newly created databases in the isolated Compose acceptance cluster."""

import hashlib
import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from os import environ
from pathlib import Path
from time import monotonic
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import Connection, sql
from psycopg.conninfo import make_conninfo
from sqlalchemy.exc import DBAPIError

from eureka.dare.application import deny
from eureka.dare.domain.authority import (
    CommandContext,
    Consent,
    Denial,
    DenyFact,
    Manifest,
    Rejected,
    Scope,
    VerifiedReceipt,
)
from eureka.dare.postgres import GLOBAL_GATE, PostgresAuthority


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    # Never exercise downgrade or fault injection on the caller's database.
    server = make_conninfo(
        host=environ["POSTGRES_HOST"],
        user=environ["POSTGRES_USER"],
        password=environ["POSTGRES_PASSWORD"],
        dbname=environ["POSTGRES_DB"],
        connect_timeout=5,
    )
    name = "dev004_test_" + uuid4().hex
    with psycopg.connect(server, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        (role,) = admin.execute(
            "SELECT 'eureka_kernel_' || oid FROM pg_database WHERE datname=%s", (name,)
        ).fetchall()[0]
        preexisting_role = admin.execute(
            "SELECT FROM pg_roles WHERE rolname=%s", (role,)
        ).fetchone()
        try:
            assert preexisting_role is None
            monkeypatch.setenv("POSTGRES_DB", name)
            command.upgrade(Config("alembic.ini"), "head")
            yield make_conninfo(server, dbname=name)
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
            if preexisting_role is None:
                admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


def manifest() -> Manifest:
    return Manifest("a" * 64, "b" * 64, uuid4())


def actor(database: str, *, governance: bool = False, ops: bool = False) -> UUID:
    identity = uuid4()
    with psycopg.connect(database) as db:
        db.execute(
            "INSERT INTO actor VALUES (%s,%s,%s,%s,%s)",
            (identity, uuid4(), "governance" if governance else "participant", governance, ops),
        )
    return identity


def new_context() -> CommandContext:
    # Base credentials for a new private project; replacements below remain explicitly typed.
    return CommandContext(uuid4(), uuid4(), uuid4(), 1, 0, 0, 0, uuid4(), uuid4())


def next_command(ctx: CommandContext, expected: int) -> CommandContext:
    return replace(ctx, command_id=uuid4(), correlation_id=uuid4(), expected_version=expected)


def consent(ctx: CommandContext) -> Consent:
    return Consent(
        ctx.grant,
        ctx.actor,
        ctx.consent_version,
        tuple(Scope),
        datetime.now(UTC) + timedelta(days=2),
    )


@dataclass
class Project:
    authority: PostgresAuthority
    ctx: CommandContext


def create(database: str, *, ops: bool = False) -> Project:
    ctx = replace(new_context(), actor=actor(database, governance=True, ops=ops))
    authority = PostgresAuthority(database)
    authority.create_project(ctx, manifest(), consent(ctx))
    return Project(authority, ctx)


def counts(db: Connection, project: UUID) -> list[int]:
    tables = ["policy_version", "domain_event", "outbox", "audit"]
    return [
        db.execute(
            sql.SQL("SELECT count(*) FROM {} WHERE project_id=%s").format(sql.Identifier(table)),
            (project,),
        ).fetchall()[0][0]
        for table in tables
    ]


def test_migration_round_trip_and_populated_guard(database: str) -> None:
    cfg = Config("alembic.ini")
    command.downgrade(cfg, "base")
    with psycopg.connect(database) as db:
        assert db.execute("SELECT to_regclass('project')").fetchone() == (None,)
    command.upgrade(cfg, "head")
    command.current(cfg, check_heads=True)
    project = create(database)
    with pytest.raises(DBAPIError, match="retain it and forward-fix"):
        command.downgrade(cfg, "base")
    command.current(cfg, check_heads=True)
    assert project.authority.current_policy(project.ctx)


def test_permissions_scope_clock_versions_and_replay(database: str) -> None:
    a = PostgresAuthority(database)
    ctx = replace(new_context(), actor=actor(database))
    with pytest.raises(Rejected, match="forbidden"):
        a.create_project(ctx, manifest(), consent(ctx))
    owner = create(database)
    cmd = next_command(owner.ctx, 1)
    content = manifest()
    event = a.update_policy(cmd, content)
    assert a.update_policy(replace(cmd, correlation_id=uuid4()), content) == event
    with pytest.raises(Rejected, match="command_conflict"):
        a.update_policy(cmd, manifest())
    with pytest.raises(Rejected, match="version_conflict"):
        a.update_policy(next_command(cmd, 1), content)
    reader = Consent(uuid4(), ctx.actor, 2, (Scope.READ,), datetime.now(UTC) + timedelta(hours=1))
    with pytest.raises(Rejected, match="invalid_consent"):
        a.issue_grant(next_command(owner.ctx, 0), replace(reader, scopes=(Scope.POLICY,)))
    a.issue_grant(next_command(owner.ctx, 0), reader)
    read = replace(owner.ctx, actor=reader.actor, grant=reader.id, consent_version=2)
    assert a.current_policy(read) == a.current_policy(cmd)
    for invalid in (
        replace(read, actor=owner.ctx.actor),
        replace(read, consent_version=1),
        replace(read, project=create(database).ctx.project),
    ):
        with pytest.raises(Rejected, match="forbidden"):
            a.current_policy(invalid)
    with pytest.raises(Rejected, match="forbidden"):
        a.update_policy(next_command(read, 2), content)
    with psycopg.connect(database) as fixture_db:
        fixture_db.execute(
            "UPDATE grant_record SET expires_at=clock_timestamp() WHERE id=%s", (cmd.grant,)
        )
    with pytest.raises(Rejected, match="forbidden"):
        a.update_policy(cmd, content)


def test_event_envelope_and_database_isolation(database: str) -> None:
    left, right = create(database), create(database)
    ref = left.authority.update_policy(next_command(left.ctx, 1), manifest())
    root = Path("docs/开发基线/contracts")
    schema = json.loads((root / "event-envelope.schema.json").read_text(encoding="utf8"))
    with left.authority.authorized_transaction(left.ctx, Scope.READ) as db:
        env, payload = db.execute(
            """SELECT v.envelope,e.payload_bytes FROM event_envelope v
            JOIN domain_event e USING(project_id,id) WHERE v.id=%s""",
            (ref,),
        ).fetchall()[0]
        assert set(schema["required"]) == set(env)
        assert env["event_type"] == "Policy.Updated"
        assert env["schema_version"] == schema["properties"]["schema_version"]["const"]
        assert env["policy_version"] == str(left.authority.current_policy(left.ctx))
        assert env["payload_sha256"] == hashlib.sha256(payload).hexdigest()
        assert datetime.fromisoformat(env["occurred_at"]).utcoffset() == timedelta(0)
        assert env["aggregate_version"] == 2
        assert db.execute("SELECT count(*) FROM outbox WHERE event_id=%s", (ref,)).fetchone() == (
            1,
        )
        assert db.execute(
            "SELECT count(*) FROM event_envelope WHERE project_id=%s", (right.ctx.project,)
        ).fetchone() == (0,)
    for table in ("audit", "domain_event", "policy_version", "deny_pending"):
        with (
            pytest.raises(psycopg.errors.InsufficientPrivilege),
            left.authority.authorized_transaction(left.ctx, Scope.ADMIN) as db,
        ):
            db.execute(sql.SQL("DELETE FROM {}").format(sql.Identifier(table)))
    for statement, args in [
        (
            "INSERT INTO outbox(project_id,event_id,destination) VALUES (%s,%s,'other')",
            (right.ctx.project, ref),
        ),
        (
            "UPDATE project SET policy_id=%s WHERE id=%s",
            (right.authority.current_policy(right.ctx), left.ctx.project),
        ),
    ]:
        with pytest.raises(psycopg.errors.ForeignKeyViolation), psycopg.connect(database) as db:
            db.execute(sql.SQL(statement), args)
    with pytest.raises(psycopg.errors.UniqueViolation), psycopg.connect(database) as db:
        db.execute(
            """INSERT INTO domain_event SELECT (jsonb_populate_record(NULL::domain_event,
            to_jsonb(e) || jsonb_build_object('id',gen_random_uuid(),'payload_ref',gen_random_uuid()))).*
            FROM domain_event e WHERE id=%s""",
            (ref,),
        )


def test_outbox_failure_rolls_back_complete_command(database: str) -> None:
    project = create(database)
    original = project.authority.current_policy(project.ctx)
    with psycopg.connect(database) as db:
        before = counts(db, project.ctx.project)
        db.execute("""CREATE FUNCTION fail_enqueue() RETURNS trigger LANGUAGE plpgsql AS $$
                      BEGIN RAISE EXCEPTION 'injected enqueue failure'; END $$;
                      CREATE TRIGGER fail_enqueue BEFORE INSERT ON outbox FOR EACH ROW EXECUTE FUNCTION fail_enqueue()""")
    cmd = next_command(project.ctx, 1)
    with pytest.raises(psycopg.errors.RaiseException, match="injected enqueue failure"):
        project.authority.update_policy(cmd, manifest())
    with psycopg.connect(database) as db:
        assert counts(db, project.ctx.project) == before
    assert project.authority.current_policy(cmd) == original


class Unavailable:
    def append_and_verify(self, fact: DenyFact) -> VerifiedReceipt:
        raise ConnectionError("test ledger unavailable")


def test_durable_revocation_and_same_id_reconciliation(database: str) -> None:
    p = create(database)
    reader = Consent(
        uuid4(), actor(database), 1, (Scope.READ,), datetime.now(UTC) + timedelta(hours=1)
    )
    p.authority.issue_grant(next_command(p.ctx, 0), reader)
    cmd = next_command(p.ctx, 1)
    subject = replace(cmd, actor=reader.actor, grant=reader.id)
    assert p.authority.current_policy(subject)
    with pytest.raises(ConnectionError, match="ledger unavailable"):
        deny(p.authority, Unavailable(), cmd, Denial.REVOKE, reader.id)
    fresh = PostgresAuthority(database)
    fact = fresh.pending_fact(cmd.project, cmd.command_id)
    assert fresh.begin_denial(cmd, Denial.REVOKE, reader.id) == fact
    with pytest.raises(Rejected, match="forbidden"):
        fresh.current_policy(subject)
    assert fresh.current_policy(cmd)
    receipt = VerifiedReceipt(fact.id, fact.sha256, uuid4())
    with pytest.raises(Rejected, match="deny_receipt_mismatch"):
        fresh.confirm_denial(fact, replace(receipt, fact_sha256="0" * 64))
    with psycopg.connect(database) as db:
        assert db.execute(
            "SELECT pending,revoked_at FROM grant_record WHERE id=%s", (reader.id,)
        ).fetchone() == (True, None)
        assert db.execute("SELECT count(*) FROM deny_confirmation").fetchone() == (0,)
    event = fresh.confirm_denial(fact, receipt)
    assert PostgresAuthority(database).confirm_denial(fact, receipt) == event
    with pytest.raises(Rejected, match="forbidden"):
        fresh.current_policy(subject)
    with psycopg.connect(database) as db:
        assert db.execute(
            "SELECT pending,revoked_at IS NOT NULL,row_version FROM grant_record WHERE id=%s",
            (reader.id,),
        ).fetchone() == (False, True, 2)
        assert db.execute(
            "SELECT event_type,aggregate_version FROM domain_event WHERE id=%s", (event,)
        ).fetchone() == ("Authorization.Revoked", 2)


def test_global_stop_has_system_scope_and_separate_authority(database: str) -> None:
    ops, ordinary = create(database, ops=True), create(database)
    with pytest.raises(Rejected, match="forbidden"):
        ordinary.authority.begin_denial(next_command(ordinary.ctx, 0), Denial.STOP_ALL, GLOBAL_GATE)
    fact = ops.authority.begin_denial(next_command(ops.ctx, 0), Denial.STOP_ALL, GLOBAL_GATE)
    with pytest.raises(Rejected, match="gate_closed"):
        ordinary.authority.update_policy(next_command(ordinary.ctx, 1), manifest())
    ops.authority.confirm_denial(fact, VerifiedReceipt(fact.id, fact.sha256, uuid4()))
    with pytest.raises(Rejected, match="stale_generation"):
        ordinary.authority.current_policy(ordinary.ctx)
    with pytest.raises(Rejected, match="gate_closed"):
        ordinary.authority.current_policy(replace(ordinary.ctx, global_generation=1))


def wait_for_block(db: Connection, application: str, blocker: int) -> int:
    deadline = monotonic() + 4
    while monotonic() < deadline:
        row = db.execute(
            """SELECT pid FROM pg_stat_activity WHERE application_name=%s
                            AND %s=ANY(pg_blocking_pids(pid))""",
            (application, blocker),
        ).fetchone()
        if row:
            return int(row[0])
    raise AssertionError(f"No blocked transaction observed for {application}")


def test_business_then_pause_and_pause_then_business(database: str) -> None:
    p = create(database)
    cmd = next_command(p.ctx, 1)
    business = PostgresAuthority(make_conninfo(database, application_name="dev004_business"))
    barrier = PostgresAuthority(make_conninfo(database, application_name="dev004_barrier"))
    with (
        psycopg.connect(database, autocommit=True) as observer,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        observer.execute("""CREATE FUNCTION hold_policy_commit() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN IF NEW.operation='update_policy' THEN PERFORM pg_advisory_xact_lock(4004); END IF;
            RETURN NEW; END $$;
            CREATE TRIGGER hold_policy_commit BEFORE INSERT ON audit FOR EACH ROW EXECUTE FUNCTION hold_policy_commit()""")
        before = counts(observer, p.ctx.project)
        observer.execute("SELECT pg_advisory_lock(4004)")
        try:
            first = pool.submit(business.update_policy, cmd, manifest())
            pid = wait_for_block(observer, "dev004_business", observer.info.backend_pid)
            second = pool.submit(
                barrier.begin_denial, next_command(cmd, 0), Denial.PAUSE, p.ctx.project
            )
            wait_for_block(observer, "dev004_barrier", pid)
            assert counts(observer, p.ctx.project) == before
        finally:
            observer.execute("SELECT pg_advisory_unlock(4004)")
        assert first.result(timeout=5)
        fact = second.result(timeout=5)
    with pytest.raises(Rejected, match="gate_closed"):
        business.update_policy(next_command(cmd, 2), manifest())
    with pytest.raises(Rejected, match="gate_closed"):
        business.resume_project(next_command(cmd, 0))
    barrier.confirm_denial(fact, VerifiedReceipt(fact.id, fact.sha256, uuid4()))
    business.resume_project(replace(next_command(cmd, 1), project_generation=1))
    with pytest.raises(Rejected, match="stale_generation"):
        business.update_policy(cmd, manifest())
    assert business.current_policy(replace(cmd, project_generation=2))
