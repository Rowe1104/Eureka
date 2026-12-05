from collections.abc import Iterator
from contextlib import closing
from datetime import datetime
from os import environ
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
def empty_database(monkeypatch: pytest.MonkeyPatch, postgres: str) -> Iterator[str]:
    # Never exercise downgrade or fault injection on the caller's database.
    name = "eureka_test_" + uuid4().hex
    with psycopg.connect(postgres, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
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
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
            if existing_recovery_role is None:
                admin.execute(
                    sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(recovery_role))
                )
            if preexisting_role is None:
                admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
            if existing_event_role is None:
                admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(event_role)))


@pytest.fixture
def database(empty_database: str, request: pytest.FixtureRequest) -> str:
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


@pytest.fixture(scope="module")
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
        provision(admin)
        yield admin, proxy
