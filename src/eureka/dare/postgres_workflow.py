"""Private workflow commands sharing DEV-004's lock prefix, journal and runtime role."""

from dataclasses import asdict, dataclass
from uuid import UUID

from psycopg import Connection
from psycopg.rows import class_row

from eureka.dare.confirmation_store import task_batch
from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.domain.workflow import (
    TERMINAL,
    Condition,
    Revision,
    TaskState,
    WorkflowState,
    check_control,
    task_transition,
)
from eureka.dare.postgres import (
    PostgresAuthority,
    _audit,
    _authorize,
    _event,
    _one,
    _replay,
    _request,
    _retry_contention,
)


@dataclass(frozen=True)
class Head:
    head_revision: int
    row_version: int
    state: str


def _lock_head(db: Connection, project: UUID, workflow: UUID) -> Head | None:
    with db.cursor(row_factory=class_row(Head)) as cur:
        return cur.execute(
            "SELECT head_revision,row_version,state FROM workflow WHERE project_id=%s AND id=%s FOR UPDATE",
            (project, workflow),
        ).fetchone()


def _dependency_reason(
    db: Connection, project: UUID, workflow: UUID, revision: int, task: UUID
) -> str:
    dependencies = db.execute(
        """SELECT d.condition,t.state FROM dependency d
        JOIN task t ON (t.project_id,t.workflow_id,t.id)=(d.project_id,d.workflow_id,d.predecessor)
        WHERE d.project_id=%s AND d.workflow_id=%s AND d.revision=%s AND d.successor=%s""",
        (project, workflow, revision, task),
    ).fetchall()
    reason = "dependencies_satisfied"
    for condition, predecessor in dependencies:
        if Condition(condition).accepts(TaskState(predecessor)):
            continue
        if predecessor in TERMINAL:
            return "dependency_unsatisfiable"
        reason = "dependencies_pending"
    return reason


def _append_graph(
    db: Connection,
    ctx: CommandContext,
    policy: UUID,
    workflow: UUID,
    revision: int,
    graph: Revision,
) -> None:
    prefix = (ctx.project, workflow, revision)
    if graph.references:
        rows = db.execute(
            "SELECT id FROM task WHERE project_id=%s AND workflow_id=%s AND id=ANY(%s)",
            (ctx.project, workflow, list(graph.references)),
        ).fetchall()
        if len(rows) != len(graph.references):
            raise Rejected("unknown_task_reference")
    db.execute(
        "INSERT INTO workflow_revision(project_id,workflow_id,revision,parent,reason) VALUES (%s,%s,%s,%s,%s)",
        (*prefix, revision - 1 or None, graph.reason),
    )
    with db.cursor() as cur:
        cur.executemany(
            "INSERT INTO node_spec VALUES (%s,%s,%s,%s)",
            [(*prefix, node.task) for node in graph.new]
            + [(*prefix, key) for key in graph.references],
        )
        cur.executemany(
            "INSERT INTO dependency VALUES (%s,%s,%s,%s,%s,%s)",
            [(*prefix, edge.predecessor, edge.successor, edge.condition) for edge in graph.edges],
        )
    for node in sorted(graph.new, key=lambda n: n.task):
        created = db.execute(
            """INSERT INTO task(project_id,workflow_id,revision,id,package_ref,package_sha256,formal,
               policy_id,row_version,state) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,1,'CREATED')
               ON CONFLICT(project_id,id) DO NOTHING RETURNING id""",
            (*prefix, node.task, node.package_ref, node.package_sha256, node.formal, policy),
        ).fetchone()
        if created is None:
            raise Rejected("existing_task_binding")
        _event(
            db,
            ctx,
            event_type="Task.Created",
            aggregate="task",
            entity=node.task,
            version=1,
            policy=policy,
            payload={
                "workflow": workflow,
                "revision": revision,
                "package_ref": node.package_ref,
                "package_sha256": node.package_sha256,
            },
        )


class PostgresWorkflow(PostgresAuthority):
    @_retry_contention
    def revise(self, ctx: CommandContext, workflow: UUID, graph: Revision) -> UUID:
        """A zero base creates an empty root. Each subsequent revision names existing results explicitly."""
        operation = "revise_workflow"
        request = _request(ctx, operation, [workflow, asdict(graph)])
        with self._authorized(ctx, Scope.ADMIN, write_project=ctx.expected_version == 0) as (
            db,
            project,
            grant,
        ):
            head = _lock_head(db, ctx.project, workflow)
            _authorize(db, ctx, grant, Scope.ADMIN)
            if event := _replay(db, ctx, request, grant):
                return event
            if ctx.expected_version != (head.head_revision if head else 0):
                raise Rejected("version_conflict")
            if head and head.state != WorkflowState.ACTIVE:
                raise Rejected("workflow_inactive")
            graph.validate()
            revision = ctx.expected_version + 1
            version = head.row_version + 1 if head else 1
            if head is None:
                if graph.new or graph.references:
                    raise Rejected("empty_root_required")
                db.execute(
                    "INSERT INTO workflow VALUES (%s,%s,1,1,'active')", (ctx.project, workflow)
                )
            else:
                db.execute(
                    "UPDATE workflow SET head_revision=%s,row_version=%s WHERE project_id=%s AND id=%s",
                    (revision, version, ctx.project, workflow),
                )
            _append_graph(db, ctx, project.policy_id, workflow, revision, graph)
            event = _event(
                db,
                ctx,
                event_type="Workflow.Revised",
                aggregate="workflow",
                entity=workflow,
                version=version,
                policy=project.policy_id,
                payload={"revision": revision, "reason": graph.reason, "state": "active"},
            )
            _audit(db, ctx, operation, request, "revision_committed", event)
            return event

    @_retry_contention
    def control(self, ctx: CommandContext, workflow: UUID, target: WorkflowState) -> UUID:
        operation = "control_workflow"
        request = _request(ctx, operation, [workflow, target])
        with self._authorized(ctx, Scope.ADMIN) as (db, project, grant):
            head = _lock_head(db, ctx.project, workflow)
            _authorize(db, ctx, grant, Scope.ADMIN)
            if head is None:
                raise Rejected("forbidden")
            if event := _replay(db, ctx, request, grant):
                return event
            if head.row_version != ctx.expected_version:
                raise Rejected("version_conflict")
            check_control(WorkflowState(head.state), target)
            version = head.row_version + 1
            db.execute(
                "UPDATE workflow SET state=%s,row_version=%s WHERE project_id=%s AND id=%s",
                (target, version, ctx.project, workflow),
            )
            event = _event(
                db,
                ctx,
                event_type="Workflow.Revised",
                aggregate="workflow",
                entity=workflow,
                version=version,
                policy=project.policy_id,
                payload={"revision": head.head_revision, "state": target},
            )
            _audit(db, ctx, operation, request, "control_changed", event)
            return event

    @_retry_contention
    def evaluate_task(self, ctx: CommandContext, workflow: UUID, task: UUID) -> UUID:
        """Evaluate CREATED dependencies using the task's sealed origin. No caller-supplied guard flags."""
        return self._change_task(ctx, workflow, task, cancel=False)

    @_retry_contention
    def cancel_task(self, ctx: CommandContext, workflow: UUID, task: UUID) -> UUID:
        return self._change_task(ctx, workflow, task, cancel=True)

    def _change_task(
        self, ctx: CommandContext, workflow: UUID, task: UUID, *, cancel: bool
    ) -> UUID:
        operation = "cancel_task" if cancel else "evaluate_task"
        request = _request(ctx, operation, [workflow, task])
        with self._authorized(ctx, Scope.ADMIN) as (db, project, grant):
            head = _lock_head(db, ctx.project, workflow)
            if head is None:
                raise Rejected("forbidden")
            row = _one(
                db.execute(
                    """SELECT state,row_version,revision,formal FROM task
                WHERE project_id=%s AND workflow_id=%s AND id=%s FOR UPDATE""",
                    (ctx.project, workflow, task),
                )
            )
            state, version, revision, formal = row
            _authorize(db, ctx, grant, Scope.ADMIN)
            if event := _replay(db, ctx, request, grant):
                return event
            if head.state != WorkflowState.ACTIVE:
                raise Rejected("workflow_inactive")
            if version != ctx.expected_version:
                raise Rejected("version_conflict")
            if state not in (TaskState.CREATED, TaskState.READY) or (
                not cancel and state != TaskState.CREATED
            ):
                raise Rejected("illegal_task_transition")
            reason = "authorized_cancel"
            if not cancel:
                reason = _dependency_reason(db, ctx.project, workflow, revision, task)
                cancel = reason == "dependency_unsatisfiable"
                if reason == "dependencies_pending":
                    raise Rejected(reason)
                if not cancel and formal:
                    task_batch(db, ctx.project, task, project.policy_id)
            if cancel:
                # CREATED and READY have no live attempt in this slice. No material or hold is modified.
                rule = task_transition(
                    TaskState(state),
                    "cancel_task",
                    {
                        "authorized_cancel",
                        "fence_any_live_lease",
                        "preserve_material",
                        "retain_unknown",
                    },
                )
            else:
                rule = task_transition(
                    TaskState(state),
                    "activate_task",
                    {"dependencies_satisfied", "frozen_if_formal"},
                )
            db.execute(
                "UPDATE task SET state=%s,row_version=%s WHERE project_id=%s AND id=%s",
                (rule.target, version + 1, ctx.project, task),
            )
            event = _event(
                db,
                ctx,
                event_type=rule.event,
                aggregate="task",
                entity=task,
                version=version + 1,
                policy=project.policy_id,
                payload={"workflow": workflow, "revision": revision, "reason": reason},
            )
            _audit(db, ctx, operation, request, reason, event)
            return event
