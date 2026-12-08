"""Candidate-bound admission for a single native Codex proposal. No implicit research budget."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field

from eureka.dare.agenda_contracts import Digest
from eureka.dare.bounded_contracts import Frozen, Text


class AgendaRelease(Frozen):
    owner_event: Text
    project: UUID
    goal: UUID
    grant: UUID
    candidate: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
    runtime_image: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
    request_ref: UUID
    context_sha256: Digest
    client_sha256: Digest
    client: Literal["codex-cli-0.174.0"]
    model: Literal["gpt-6.2-astra"]
    account: Text
    destination: Literal["credential_free_loopback", "existing_chatgpt_subscription"]
    max_submissions: Literal[1]
    max_requests: Annotated[int, Field(strict=True, ge=1, le=8)]
    max_tokens: Annotated[int, Field(strict=True, ge=1)]
    incremental_cost: Literal[0]
    valid_from: AwareDatetime
    deadline: AwareDatetime


class NativeMeter(Frozen):
    release_sha256: Digest
    request_ref: UUID
    prompt_sha256: Digest
    thread_ref: UUID
    turn_ref: UUID
    model: Literal["gpt-6.2-astra"]
    local_requests: Annotated[int, Field(strict=True, ge=1)]
    input_tokens: Annotated[int, Field(strict=True, ge=0)]
    output_tokens: Annotated[int, Field(strict=True, ge=0)]


class Submission(Frozen):
    request_ref: UUID
    context_version: UUID
    release_sha256: Digest
    state: Literal["reserved_unknown", "settled_loopback", "reconciled_after_deadline"]
    prompt_sha256: Digest | None = None
    response_sha256: Digest | None = None
    meter: NativeMeter | None = None
    selection_version: UUID | None = None
