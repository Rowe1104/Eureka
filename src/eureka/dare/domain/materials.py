"""Private, versioned material command values."""

from dataclasses import dataclass
from uuid import UUID

MAX_OBJECT_BYTES = 1_048_576
MEDIA_TYPE = "application/json"


@dataclass(frozen=True)
class Upload:
    kind: str
    destination: str
    schema: UUID
    sha256: str
    length: int
    media_type: str = MEDIA_TYPE


@dataclass(frozen=True)
class MaterialObject:
    id: UUID
    version: str
    sha256: str
    length: int
    media_type: str
    schema: UUID


@dataclass(frozen=True)
class ContextItem:
    ref: UUID
    schema_ref: UUID
    sha256: str
    content: str


@dataclass(frozen=True)
class IssuedContext:
    context_ref: UUID
    task_id: UUID
    run_id: UUID
    manifest_digest: str
    items: tuple[ContextItem, ...]
    truncated: bool = False
