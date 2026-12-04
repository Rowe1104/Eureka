from collections.abc import Iterator
from os import environ
from typing import Literal
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql
from psycopg.conninfo import make_conninfo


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
def database(monkeypatch: pytest.MonkeyPatch, postgres: str) -> Iterator[str]:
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
        try:
            assert preexisting_role is None
            monkeypatch.setenv("POSTGRES_DB", name)
            command.upgrade(Config("alembic.ini"), "head")
            yield make_conninfo(postgres, dbname=name)
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
            if preexisting_role is None:
                admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
