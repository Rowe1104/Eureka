"""Project authority values carried by already authenticated, private commands."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID


class Rejected(Exception):
    """Stable reason code. Never attach private records to an authorization failure."""

    correlation_id: UUID | None = None


class Scope(StrEnum):
    READ = "project:read"
    SESSIONS_MANAGE = "sessions:manage"
    RESEARCH_READ = "research:read"
    OPERATIONS_READ = "operations:read"
    JUDGMENT_APPEND = "judgment:append"
    PUBLICATION_REVIEW = "publication:review"
    PUBLICATION_APPROVE = "publication:approve"
    POLICY = "policy:write"
    ADMIN = "project:admin"


class Denial(StrEnum):
    WITHDRAW_PUBLICATION = "withdraw_publication"
    PAUSE = "pause"
    REVOKE = "revoke"
    STOP_ALL = "stop_all"


@dataclass(frozen=True)
class CommandContext:
    project: UUID
    actor: UUID
    grant: UUID
    consent_version: int
    global_generation: int
    project_generation: int
    expected_version: int
    command_id: UUID
    correlation_id: UUID
    causation_id: UUID | None = None


@dataclass(frozen=True)
class Manifest:
    manifest_sha256: str
    schema_sha256: str
    signature_ref: UUID


@dataclass(frozen=True)
class MaterialConsent:
    policy_ref: str
    destination_ref: str
    input_mode: str
    allowed_kinds: tuple[str, ...]
    max_upload_bytes: int
    selected: tuple[UUID, ...] = ()


@dataclass(frozen=True)
class Consent:
    id: UUID
    actor: UUID
    version: int
    scopes: tuple[Scope, ...]
    expires_at: datetime
    mode: str = "timed"
    claim_limit: int = 0


@dataclass(frozen=True)
class DenyFact:
    id: UUID
    project: UUID
    kind: Denial
    target: UUID
    version: int
    recorded_at: datetime
    request_sha256: str
    sha256: str


@dataclass(frozen=True)
class VerifiedReceipt:
    fact_id: UUID
    fact_sha256: str
    receipt_ref: UUID
