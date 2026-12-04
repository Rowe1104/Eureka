from os import environ
from typing import Literal

import pytest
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
