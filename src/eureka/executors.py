"""Offline executor port for kernel-issued, bounded input."""

import hashlib
import json
from typing import Protocol
from uuid import UUID

from eureka.dare.domain.authority import CommandContext, Rejected
from eureka.dare.domain.execution import Attempt
from eureka.dare.domain.materials import IssuedContext, Upload
from eureka.dare.postgres_execution import PostgresExecution
from eureka.offline_model import OfflineModelExecutor


class ExecutorPort(Protocol):
    def execute(self, context: IssuedContext) -> bytes: ...


class SimulatedExecutor:
    """A deterministic manifest-count fixture for replay tests."""

    def execute(self, context: IssuedContext) -> bytes:
        return json.dumps({"count": len(context.items)}).encode()


class ControlledProgram:
    """The project-owned fixed word counter. Input is data, never a command or path."""

    def execute(self, context: IssuedContext) -> bytes:
        words = sum(len(item.content.split()) for item in context.items)
        return json.dumps({"count": words}).encode()


def isolated_executor(kind: str, *, correlation_id: UUID | None = None) -> ExecutorPort:
    match kind:
        case "simulated":
            return SimulatedExecutor()
        case "controlled_program":
            return ControlledProgram()
        case "project_model_offline":
            return OfflineModelExecutor.offline(correlation_id)
        case _:
            raise ValueError("unknown isolated executor")


def stage_result(
    service: PostgresExecution, ctx: CommandContext, workflow: UUID, task: UUID, attempt: Attempt
) -> UUID:
    """Host side of the port. Only an issued context crosses into the fixed executor."""
    assignment = service.executor_assignment(ctx, workflow, task, attempt)
    if assignment.private_method:
        count = service.execute_private_method(ctx, workflow, task, attempt)
        result = json.dumps({"count": count}).encode()
    else:
        context = service.context(ctx, workflow, task, attempt)
        executor = isolated_executor(assignment.executor_kind, correlation_id=ctx.correlation_id)
        result = executor.execute(context)
    spec = Upload(
        assignment.artifact_kind,
        assignment.destination,
        assignment.schema,
        hashlib.sha256(result).hexdigest(),
        len(result),
    )
    ticket = service.init_upload(ctx, workflow, task, attempt, spec)
    try:
        service.upload(ctx, workflow, task, attempt, ticket, result)
    except Rejected as exc:
        # The replayed ticket binds the same digest and length. Submission still
        # checks its actual staged bytes, current material authority and live lease.
        if str(exc) != "already_uploaded":
            raise
    return ticket
