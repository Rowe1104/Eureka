"""DEV-023 exercises the host entry, private profile, material proxy and budget ledger."""

import logging

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from mypy_boto3_s3 import S3Client
from psycopg import sql
from sqlalchemy.exc import DBAPIError

from eureka.dare.domain.authority import CommandContext, Rejected
from eureka.dare.domain.execution import Claim
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres_execution import PostgresExecution
from eureka.executors import stage_result
from eureka.material_buckets import MATERIALS, QUARANTINE
from eureka.offline_model import MockModelAPI

from .authority_support import next_command
from .execution_support import COST, offer, plan, profile, state
from .test_materials import add_input


@pytest.fixture
def model_task(database: str, ready: tuple[CommandContext, Claim]) -> tuple[CommandContext, Claim]:
    ctx, claim = ready
    with psycopg.connect(database) as db:
        db.execute("UPDATE cost_bound SET maximum=0 WHERE account_id=%s", (COST,))
        db.execute("UPDATE budget_account SET limit_units=0 WHERE id=%s", (COST,))
        plan(db, ctx, claim)
        profile(db, ctx, "project_model_offline")
        db.execute("""UPDATE executor_profile SET
                   verified=array_append(verified,kind),authorized=array_append(authorized,kind)""")
        db.execute(
            "UPDATE execution_plan SET permitted=array_append(permitted,'project_model_offline')"
        )
        offer(db, ctx, claim)
    return ctx, claim


def test_stage_and_submit_offline_model(
    database: str,
    model_task: tuple[CommandContext, Claim],
    objects: tuple[S3Client, S3Client],
    caplog: pytest.LogCaptureFixture,
) -> None:
    ctx, claim = model_task
    admin, proxy = objects
    source = add_input(database, admin, ctx, claim, "public", b"private-input")
    service = PostgresExecution(database, MaterialStore(proxy, QUARANTINE, MATERIALS))
    assert service.get_task(ctx, claim.task).resources.claimable
    receipt = service.claim(ctx, claim)
    args = (claim.workflow, claim.task, receipt.attempt)
    work = next_command(ctx, 3)
    with psycopg.connect(database) as db:
        # Dispatch must use the immutable Run assignment even if a later profile changes.
        db.execute("UPDATE executor_profile SET kind='simulated'")
    caplog.set_level(logging.INFO, logger="eureka.offline_model")
    ticket = stage_result(service, work, *args)
    assert stage_result(service, work, *args) == ticket
    submit = next_command(ctx, 3)
    event = service.submit(submit, *args, ticket)
    assert service.submit(submit, *args, ticket) == event
    stored = admin.get_object(Bucket=MATERIALS, Key=f"{ctx.project}/{ticket}")["Body"]
    try:
        assert stored.read() == b'{"count": 13}'
    finally:
        stored.close()
    assert f"correlation_id={work.correlation_id}" in caplog.text
    assert "outcome=ok mock_calls=1 input_bytes=13" in caplog.text
    assert "private-input" not in caplog.text
    with pytest.raises(Rejected, match="stale_attempt"):
        stage_result(service, work, *args)
    with psycopg.connect(database) as db:
        assert db.execute("SELECT state FROM task").fetchall() == [("SUBMITTED",)]
        assert db.execute("SELECT kind FROM run_executor").fetchall() == [
            ("project_model_offline",)
        ]
        assert db.execute("SELECT output_id,input_id FROM source_edge").fetchall() == [
            (ticket, source)
        ]
        assert db.execute("SELECT count(*) FROM upload_ticket").fetchone() == (1,)
        assert db.execute(
            "SELECT spent,held,unknown_held FROM budget_account WHERE id=%s", (COST,)
        ).fetchone() == (0, 0, 0)
    # Pinned historical runs survive even after the profile has changed.
    with pytest.raises(DBAPIError, match="retain it and forward-fix"):
        command.downgrade(Config("alembic.ini"), "m004_scan_token")
    command.current(Config("alembic.ini"), check_heads=True)


@pytest.mark.parametrize(
    ("mutation", "reason"),
    [
        ("UPDATE executor_profile SET authorized=ARRAY['observe']", "capability_unmet"),
        ("UPDATE executor_profile SET verified=ARRAY['observe']", "capability_unmet"),
        ("UPDATE execution_plan SET permitted=ARRAY['observe']", "capability_unmet"),
        (
            """UPDATE execution_plan SET controlled_only=true,
                   permitted=array_append(permitted,'isolated_validation');
               UPDATE executor_profile SET verified=array_append(verified,'isolated_validation'),
                   authorized=array_append(authorized,'isolated_validation')""",
            "capability_unmet",
        ),
        ("UPDATE executor_limit SET maximum=0 WHERE unit_ref='action'", "policy_blocked"),
        ("UPDATE budget_account SET limit_units=0 WHERE unit_ref='action'", "budget_unavailable"),
    ],
)
def test_refused_model_claim(
    database: str, model_task: tuple[CommandContext, Claim], mutation: str, reason: str
) -> None:
    ctx, claim = model_task
    service = PostgresExecution(database)
    with psycopg.connect(database, autocommit=True) as db:
        db.execute(sql.SQL(mutation))
        before = state(db)
        assert service.get_task(ctx, claim.task).resources.reason_code == reason
        with pytest.raises(Rejected, match=reason):
            service.claim(ctx, claim)
        assert state(db) == before
        assert db.execute("SELECT count(*) FROM run_executor").fetchone() == (0,)


@pytest.mark.parametrize(("items", "size"), [(2, 2048), (32, 1)])
def test_claim_rechecks_aggregate_input_limits(
    database: str,
    model_task: tuple[CommandContext, Claim],
    objects: tuple[S3Client, S3Client],
    items: int,
    size: int,
) -> None:
    ctx, claim = model_task
    admin, _ = objects
    service = PostgresExecution(database)
    for position in range(items):
        add_input(database, admin, ctx, claim, "public", b"x" * size, position=position)
    assert service.get_task(ctx, claim.task).resources.claimable
    add_input(database, admin, ctx, claim, "public", b"x", position=items)
    with psycopg.connect(database, autocommit=True) as db:
        before = state(db)
        assert service.get_task(ctx, claim.task).resources.reason_code == "policy_blocked"
        with pytest.raises(Rejected, match="policy_blocked"):
            service.claim(ctx, claim)
        assert state(db) == before
        assert db.execute("SELECT count(*) FROM run_executor").fetchone() == (0,)


def test_failed_model_stages_nothing(
    database: str,
    model_task: tuple[CommandContext, Claim],
    objects: tuple[S3Client, S3Client],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def timeout(self: MockModelAPI, inputs: tuple[str, ...], *, credential: bytes) -> bytes:
        raise TimeoutError("private-provider-response")

    monkeypatch.setattr(MockModelAPI, "observe", timeout)
    ctx, claim = model_task
    _, proxy = objects
    service = PostgresExecution(database, MaterialStore(proxy, QUARANTINE, MATERIALS))
    attempt = service.claim(ctx, claim).attempt
    args = (claim.workflow, claim.task, attempt)
    with psycopg.connect(database, autocommit=True) as db:
        before = state(db)
        with pytest.raises(Rejected, match="model_timeout"):
            stage_result(service, next_command(ctx, 3), *args)
        assert state(db) == before
        assert db.execute("SELECT count(*) FROM upload_ticket").fetchone() == (0,)
        service.release(next_command(ctx, 3), *args)
        assert db.execute("SELECT bool_and(closed) FROM reservation").fetchone() == (True,)
        assert db.execute(
            "SELECT spent,held,unknown_held FROM budget_account WHERE id=%s", (COST,)
        ).fetchone() == (0, 0, 0)
