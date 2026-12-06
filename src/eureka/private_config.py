"""Configuration for one loopback, synthetic private deployment."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime
from os import environ
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID, uuid5

import boto3
from botocore.config import Config as S3Config
from psycopg.conninfo import make_conninfo
from pydantic import BaseModel, ConfigDict, SecretStr

from eureka.dare.domain.authority import CommandContext, Scope

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

STATE = Path("/run/eureka-private")
STUDY_STATE = Path("/run/eureka-study")
CA = Path("/run/eureka-trust/ca.pem")
CONTRACT = Path("/app/arp-openapi.yaml")
API_ROLE = "eureka_private_api"
VAULT_ROLE = "eureka_private_ledger"
SOURCE = b'{"observation":1}'
SOURCE_SHA = hashlib.sha256(SOURCE).hexdigest()
SUBJECT = "synthetic-counter@1"
WINDOW = "initial"
MATERIAL_POLICY = "material@1"
DESTINATION = "store@1"
CAPS = {"actions": 1, "seconds": 50}
STAFF_SCOPES = (Scope.READ, Scope.RESEARCH_READ, Scope.OPERATIONS_READ, Scope.PUBLICATION_REVIEW)


class ResourceAdmin(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    token: SecretStr
    browser_code: SecretStr


class PrivateConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    version: int
    lineage: UUID
    created: datetime
    expires: datetime
    api_password: SecretStr
    vault_password: SecretStr
    vault_key: SecretStr
    arp_key: SecretStr
    evidence_key: SecretStr
    owner_token: SecretStr
    staff_token: SecretStr
    browser_code: SecretStr
    resource_admin: ResourceAdmin | None = None

    @classmethod
    def load(cls, directory: Path = STATE) -> PrivateConfig:
        result = cls.model_validate_json((directory / "private.json").read_bytes())
        values = [
            getattr(result, name).get_secret_value()
            for name, field_info in cls.model_fields.items()
            if field_info.annotation is SecretStr
        ]
        if result.resource_admin:
            values.extend(
                (
                    result.resource_admin.token.get_secret_value(),
                    result.resource_admin.browser_code.get_secret_value(),
                )
            )
        if (
            result.version != 1
            or result.created.utcoffset() is None
            or result.expires.utcoffset() is None
            or result.expires <= result.created
            or len(set(values)) != len(values)
            or any(len(value) < 32 for value in values)
        ):
            raise ValueError("Invalid private deployment configuration")
        return result

    def ref(self, name: str) -> UUID:
        return uuid5(self.lineage, f"eureka-private-v1/{name}")

    def context(self, identity: str, command: str = "binding", expected: int = 0) -> CommandContext:
        key = self.ref(f"{identity}/{command}")
        # Initial grants are bound to generation zero. Restart never refreshes that authority.
        return CommandContext(
            self.ref("project"),
            self.ref(identity),
            self.ref(f"{identity}/grant"),
            1,
            0,
            0,
            expected,
            key,
            key,
        )


def database(user: str, password: str, *, vault: bool = False) -> str:
    return make_conninfo(
        host=environ["VAULT_HOST"] if vault else environ["POSTGRES_HOST"],
        dbname="deny" if vault else environ["POSTGRES_DB"],
        user=user,
        password=password,
        application_name=user,
        connect_timeout=3,
        options="-c lock_timeout=5s -c statement_timeout=10s",
    )


def objects() -> S3Client:
    return boto3.client(
        "s3",
        endpoint_url=environ["S3_ENDPOINT"],
        region_name="us-east-1",
        config=S3Config(
            connect_timeout=2,
            read_timeout=3,
            retries={"total_max_attempts": 1},
            s3={"addressing_style": "path"},
        ),
    )


@dataclass(frozen=True)
class Connections:
    pg: str = field(repr=False)
    vault: str = field(repr=False)

    @classmethod
    def runtime(cls, config: PrivateConfig) -> Connections:
        return cls(
            database(API_ROLE, config.api_password.get_secret_value()),
            database(VAULT_ROLE, config.vault_password.get_secret_value(), vault=True),
        )
