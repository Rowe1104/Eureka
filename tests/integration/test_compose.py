"""Check the real PostgreSQL, S3 and HTTP services of an isolated Compose stack."""

from collections.abc import Iterator
from contextlib import closing
from os import environ
from typing import Literal
from urllib.error import HTTPError
from urllib.request import urlopen

import boto3
import psycopg
import pytest
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import ClientError
from mypy_boto3_s3 import S3Client
from psycopg.conninfo import make_conninfo

BUCKET = "eureka-s0-smoke"
KEY = "probe"
CONTENTS = b"eureka-s0-persistence-probe"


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
def connection(postgres: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(postgres) as connection:
        yield connection


@pytest.fixture
def s3() -> Iterator[S3Client]:
    client = boto3.client(
        "s3",
        endpoint_url=environ["S3_ENDPOINT"],
        region_name="us-east-1",
        config=Config(
            connect_timeout=5,
            read_timeout=5,
            retries={"total_max_attempts": 1},
            s3={"addressing_style": "path"},
        ),
    )
    with closing(client):
        yield client


def test_postgres_persistence(
    connection: psycopg.Connection, phase: Literal["empty", "write", "persisted"]
) -> None:
    version = connection.execute("SHOW server_version_num").fetchone()
    assert version is not None and int(version[0]) // 10_000 == 16
    if phase == "empty":
        assert connection.execute("SELECT to_regclass('public.s0_probe')").fetchone() == (None,)
        return
    if phase == "write":
        connection.execute("CREATE TABLE public.s0_probe (probe text NOT NULL)")
        connection.execute("INSERT INTO public.s0_probe VALUES (%s)", (CONTENTS.decode(),))
    assert connection.execute("SELECT probe FROM public.s0_probe").fetchall() == [
        (CONTENTS.decode(),)
    ]


def test_postgres_rejects_wrong_password(postgres: str) -> None:
    invalid = make_conninfo(postgres, password="invalid-smoke-credential")
    with (
        pytest.raises(psycopg.OperationalError, match="password authentication failed"),
        psycopg.connect(invalid),
    ):
        pytest.fail("PostgreSQL accepted an invalid password")


def test_object_persistence(s3: S3Client, phase: Literal["empty", "write", "persisted"]) -> None:
    if phase == "empty":
        assert BUCKET not in [bucket.get("Name") for bucket in s3.list_buckets().get("Buckets", [])]
        return
    if phase == "write":
        s3.create_bucket(Bucket=BUCKET)
        s3.put_object(Bucket=BUCKET, Key=KEY, Body=CONTENTS)
    with closing(s3.get_object(Bucket=BUCKET, Key=KEY)["Body"]) as body:
        assert body.read() == CONTENTS


def test_s3_rejects_unsigned_bucket_listing() -> None:
    anonymous = boto3.client(
        "s3",
        endpoint_url=environ["S3_ENDPOINT"],
        region_name="us-east-1",
        config=Config(signature_version=UNSIGNED, connect_timeout=5, read_timeout=5),
    )
    with closing(anonymous), pytest.raises(ClientError) as error:
        anonymous.list_buckets()
    assert error.value.response["ResponseMetadata"]["HTTPStatusCode"] == 403


def test_http_services_serve_existing_routes() -> None:
    with urlopen("http://api:8000/healthz", timeout=5) as response:
        assert response.status == 200
        assert response.read() == b'{"status":"ok"}'
    with urlopen("http://web:3000/", timeout=5) as response:
        assert response.status == 200
        assert b"<h1>Eureka</h1>" in response.read()
    with pytest.raises(HTTPError) as error:
        urlopen("http://api:8000/openapi.json", timeout=5)
    assert error.value.code == 404
    error.value.close()
