"""Deterministic workflow and task rules. Guard facts belong to the trusted command handler."""

import re
from dataclasses import dataclass
from enum import StrEnum
from graphlib import CycleError, TopologicalSorter
from uuid import UUID

from eureka.dare.domain.authority import Rejected


class TaskState(StrEnum):
    CREATED = "CREATED"
    READY = "READY"
    LEASED = "LEASED"
    RUNNING = "RUNNING"
    SUBMITTED = "SUBMITTED"
    VALIDATING = "VALIDATING"
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    RETRY = "RETRY"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


TERMINAL = frozenset(
    {TaskState.ACCEPTED, TaskState.REJECTED, TaskState.FAILED, TaskState.CANCELLED}
)


@dataclass(frozen=True)
class TaskRule:
    sources: tuple[TaskState, ...]
    target: TaskState
    event: str
    guards: tuple[str, ...]


# The contract parity test checks every source, destination, event and guard.
TASK_RULES = {
    "activate_task": TaskRule(
        (TaskState.CREATED,),
        TaskState.READY,
        "Task.Ready",
        (
            "dependencies_satisfied",
            "frozen_if_formal",
        ),
    ),
    "claim": TaskRule(
        (TaskState.READY,),
        TaskState.LEASED,
        "Task.Claimed",
        (
            "row_version",
            "valid_permit",
            "authorized",
            "matched",
            "reserve_all",
        ),
    ),
    "start_run": TaskRule(
        (TaskState.LEASED,),
        TaskState.RUNNING,
        "Task.Started",
        (
            "live_lease",
            "fence",
        ),
    ),
    "submit": TaskRule(
        (
            TaskState.LEASED,
            TaskState.RUNNING,
        ),
        TaskState.SUBMITTED,
        "Task.Submitted",
        (
            "live_lease",
            "artifact_verified",
            "receipt_unique",
        ),
    ),
    "begin_validation": TaskRule(
        (TaskState.SUBMITTED,),
        TaskState.VALIDATING,
        "Task.ValidationStarted",
        ("validation_job_current",),
    ),
    "complete_validation": TaskRule(
        (TaskState.VALIDATING,),
        TaskState.ACCEPTED,
        "Task.Completed",
        (
            "validation_job_current",
            "protocol_passed",
        ),
    ),
    "reject_validation": TaskRule(
        (TaskState.VALIDATING,),
        TaskState.REJECTED,
        "Task.Rejected",
        (
            "validation_job_current",
            "protocol_failed",
        ),
    ),
    "release_retry": TaskRule(
        (
            TaskState.LEASED,
            TaskState.RUNNING,
        ),
        TaskState.RETRY,
        "Task.RetryScheduled",
        (
            "close_lease",
            "settle_known",
            "retain_unknown",
            "retry_allowed",
        ),
    ),
    "expire_retry": TaskRule(
        (
            TaskState.LEASED,
            TaskState.RUNNING,
        ),
        TaskState.RETRY,
        "Task.RetryScheduled",
        (
            "db_clock_expired",
            "close_lease",
            "settle_known",
            "retain_unknown",
            "retry_allowed",
        ),
    ),
    "fail_attempt": TaskRule(
        (
            TaskState.LEASED,
            TaskState.RUNNING,
        ),
        TaskState.FAILED,
        "Task.Failed",
        (
            "close_lease",
            "settle_known",
            "retain_unknown",
            "terminal_failure",
        ),
    ),
    "retry_ready": TaskRule(
        (TaskState.RETRY,),
        TaskState.READY,
        "Task.Ready",
        (
            "backoff_due",
            "authorized_project",
            "retry_allowed",
        ),
    ),
    "exhaust_retry": TaskRule(
        (TaskState.RETRY,), TaskState.FAILED, "Task.Failed", ("retry_exhausted",)
    ),
    "cancel_task": TaskRule(
        (
            TaskState.CREATED,
            TaskState.READY,
            TaskState.LEASED,
            TaskState.RUNNING,
            TaskState.SUBMITTED,
            TaskState.VALIDATING,
            TaskState.RETRY,
        ),
        TaskState.CANCELLED,
        "Task.Cancelled",
        (
            "authorized_cancel",
            "fence_any_live_lease",
            "preserve_material",
            "retain_unknown",
        ),
    ),
}


def task_transition(state: TaskState, command: str, facts: set[str]) -> TaskRule:
    rule = TASK_RULES.get(command)
    if rule is None or state not in rule.sources:
        raise Rejected("illegal_task_transition")
    for guard in rule.guards:
        if guard not in facts:
            raise Rejected(guard)
    return rule


class WorkflowState(StrEnum):
    ACTIVE = "active"
    PAUSED = "paused"
    ARCHIVED = "archived"


def check_control(current: WorkflowState, target: WorkflowState) -> None:
    if current == WorkflowState.ARCHIVED or target == current or target not in tuple(WorkflowState):
        raise Rejected("illegal_workflow_transition")


class Condition(StrEnum):
    SUCCESS = "success"
    FAILURE = "failure"
    COMPLETION = "completion"

    def accepts(self, state: TaskState) -> bool:
        match self:
            case Condition.SUCCESS:
                return state == TaskState.ACCEPTED
            case Condition.FAILURE:
                return state in (TaskState.REJECTED, TaskState.FAILED)
            case Condition.COMPLETION:
                return state in TERMINAL


@dataclass(frozen=True)
class NewNode:
    task: UUID
    package_ref: UUID
    package_sha256: str
    formal: bool = False


@dataclass(frozen=True)
class Dependency:
    predecessor: UUID
    successor: UUID
    condition: Condition


@dataclass(frozen=True)
class Revision:
    reason: str
    new: tuple[NewNode, ...] = ()
    references: tuple[UUID, ...] = ()
    edges: tuple[Dependency, ...] = ()

    def validate(self) -> None:
        if not self.reason.strip():
            raise Rejected("missing_revision_reason")
        fresh = {node.task for node in self.new}
        nodes = fresh.union(self.references)
        if len(nodes) != len(self.new) + len(self.references):
            raise Rejected("duplicate_node")
        if any(not re.fullmatch("[0-9a-f]{64}", node.package_sha256) for node in self.new):
            raise Rejected("invalid_package_digest")
        graph: TopologicalSorter[UUID] = TopologicalSorter()
        pairs = set()
        for edge in self.edges:
            pair = (edge.predecessor, edge.successor)
            if edge.predecessor not in nodes or edge.successor not in nodes:
                raise Rejected("unknown_endpoint")
            if edge.successor not in fresh:
                raise Rejected("existing_task_binding")
            if pair in pairs or edge.condition not in tuple(Condition):
                raise Rejected("invalid_dependency")
            pairs.add(pair)
            graph.add(edge.successor, edge.predecessor)
        try:
            graph.prepare()
        except CycleError as error:
            raise Rejected("cyclic_workflow") from error
