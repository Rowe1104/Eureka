import sys
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from os import environ
from pathlib import Path
from time import monotonic
from typing import Literal
from uuid import uuid4

import boto3
import psycopg
import pytest
from alembic import command
from alembic.config import Config
from mypy_boto3_s3 import S3Client
from psycopg import Connection, sql
from psycopg.conninfo import make_conninfo

from eureka.dare import postgres_execution
from eureka.dare.domain.authority import CommandContext
from eureka.dare.domain.execution import Attempt, Claim
from eureka.dare.postgres_events import worker_role
from eureka.material_buckets import provision
from eureka.recovery import scanner_role

from .authority_support import create
from .execution_support import offer, plan, profile, stage_ready

_CREATE_DATABASE_LOCK = 7_024_391_001


@contextmanager
def _time_stage(node: pytest.Item, stage: str) -> Iterator[None]:
    started = monotonic()
    try:
        yield
    finally:
        node.user_properties.append((stage, f"{monotonic() - started:.6f}"))


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Iterator[None]:
    with _time_stage(item, "test_call_s"):
        return (yield)


def _provision_locked(admin: S3Client) -> None:
    if sys.platform == "win32":
        provision(admin)
        return
    import fcntl
    import os

    lock_path = Path(tempfile.gettempdir()) / f"eureka-s3-provision-{os.getuid()}.lock"
    with lock_path.open("a+b") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            provision(admin)
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


@pytest.fixture
def phase() -> Literal["empty", "write", "persisted"]:
    value = environ.get("EUREKA_SMOKE_PHASE", "empty")
    match value:
        case "empty" | "write" | "persisted":
            return value
        case _:
            raise ValueError(f"Unknown integration test phase: {value}")


@pytest.fixture
def postgres() -> str:
    return make_conninfo(
        host=environ["POSTGRES_HOST"],
        dbname=environ["POSTGRES_DB"],
        user=environ["POSTGRES_USER"],
        password=environ["POSTGRES_PASSWORD"],
        connect_timeout=5,
    )


@pytest.fixture
def empty_database(
    monkeypatch: pytest.MonkeyPatch, postgres: str, request: pytest.FixtureRequest
) -> Iterator[str]:
    # Never exercise downgrade or fault injection on the caller's database.
    run_id = environ.get("EUREKA_TEST_RUN_ID", "").strip().lower()
    if run_id and (not run_id.isalnum() or len(run_id) > 12):
        raise ValueError(f"Invalid EUREKA_TEST_RUN_ID: {run_id!r}")
    prefix = f"eureka_test_{run_id}_" if run_id else "eureka_test_"
    lane = environ.get("EUREKA_TEST_LANE", "")
    if lane:
        if not lane.isascii() or not lane.isalnum() or len(lane) > 4:
            raise ValueError(f"Invalid EUREKA_TEST_LANE: {lane!r}")
        prefix += lane + "_"
    name = prefix + uuid4().hex
    with psycopg.connect(postgres, autocommit=True) as admin:
        with _time_stage(request.node, "create_db_lock_s"):
            admin.execute("SELECT pg_advisory_lock(%s)", (_CREATE_DATABASE_LOCK,))
        try:
            with _time_stage(request.node, "create_db_s"):
                admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        finally:
            admin.execute("SELECT pg_advisory_unlock(%s)", (_CREATE_DATABASE_LOCK,))
        (role,) = admin.execute(
            "SELECT 'eureka_kernel_' || oid FROM pg_database WHERE datname=%s", (name,)
        ).fetchall()[0]
        preexisting_role = admin.execute(
            "SELECT FROM pg_roles WHERE rolname=%s", (role,)
        ).fetchone()
        event_role = worker_role(name)
        existing_event_role = admin.execute(
            "SELECT FROM pg_roles WHERE rolname=%s", (event_role,)
        ).fetchone()
        recovery_role = scanner_role(name)
        existing_recovery_role = admin.execute(
            "SELECT FROM pg_roles WHERE rolname=%s", (recovery_role,)
        ).fetchone()
        try:
            assert preexisting_role is None
            assert existing_event_role is None
            assert existing_recovery_role is None
            monkeypatch.setenv("POSTGRES_DB", name)
            yield make_conninfo(postgres, dbname=name)
        finally:
            with _time_stage(request.node, "drop_db_roles_s"):
                admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
                if existing_recovery_role is None:
                    admin.execute(
                        sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(recovery_role))
                    )
                if preexisting_role is None:
                    admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
                if existing_event_role is None:
                    admin.execute(
                        sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(event_role))
                    )


@pytest.fixture
def database(empty_database: str, request: pytest.FixtureRequest) -> str:
    with _time_stage(request.node, "upgrade_fixture_s"):
        command.upgrade(Config("alembic.ini"), getattr(request, "param", "head"))
    return empty_database


@pytest.fixture
def ready(database: str) -> tuple[CommandContext, Claim]:
    return stage_ready(database, create(database).ctx)


@pytest.fixture
def matched(database: str, ready: tuple[CommandContext, Claim]) -> tuple[CommandContext, Claim]:
    ctx, claim = ready
    with psycopg.connect(database) as db:
        plan(db, ctx, claim)
        profile(db, ctx, "simulated")
        offer(db, ctx, claim)
    return ctx, claim


@pytest.fixture
def synthetic_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    def admit(
        db: Connection, ctx: CommandContext, claim: Claim, attempt: Attempt
    ) -> tuple[datetime, None]:
        (deadline,) = db.execute("SELECT clock_timestamp()+interval '5 minutes'").fetchall()[0]
        assert isinstance(deadline, datetime)
        return deadline, None

    monkeypatch.setattr(postgres_execution, "_admit_attempt", admit)


@pytest.fixture(scope="session")
def objects() -> Iterator[tuple[S3Client, S3Client]]:
    url = environ["S3_ENDPOINT"]
    with (
        closing(boto3.client("s3", endpoint_url=url, region_name="us-east-1")) as admin,
        closing(
            boto3.client(
                "s3",
                endpoint_url=url,
                region_name="us-east-1",
                aws_access_key_id=environ["MATERIAL_ACCESS_KEY"],
                aws_secret_access_key=environ["MATERIAL_SECRET_KEY"],
            )
        ) as proxy,
    ):
        _provision_locked(admin)
        yield admin, proxy
