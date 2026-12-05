"""Material facts are authorized under the same project, grant and task locks as execution."""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from uuid import UUID, uuid4

from psycopg import Connection

from eureka.dare.confirmation_store import task_batch
from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.domain.execution import Attempt, Claim
from eureka.dare.domain.materials import (
    MAX_OBJECT_BYTES,
    MEDIA_TYPE,
    ContextItem,
    IssuedContext,
    MaterialObject,
    Upload,
)
from eureka.dare.domain.workflow import TaskState, WorkflowState
from eureka.dare.materials import MaterialStore, verify
from eureka.dare.method_store import permitted as method_permitted
from eureka.dare.method_store import task_package
from eureka.dare.postgres import (
    Grant,
    PostgresAuthority,
    _authorize,
    _clock,
    _digest,
    _one,
    _request,
)
from eureka.dare.postgres_workflow import _lock_head
from eureka.executor_limits import InputLimits


@dataclass(frozen=True)
class MaterialPolicy:
    mode: str
    destination: str
    schema: UUID
    kind: str
    fields: dict[str, object]
    limit: int


def _allow_input(mode: str, visibility: str, selected: bool) -> None:
    if visibility == "hidden" or (mode == "selected_inputs" and not selected):
        raise Rejected("material_scope")
    if visibility != "public" and (mode == "public_inputs" or not selected):
        raise Rejected("material_scope")


def material_policy(db: Connection, ctx: CommandContext, task: UUID) -> MaterialPolicy:
    row = db.execute(
        """SELECT t.input_mode,t.destination_ref,t.schema_id,s.kind,s.fields,g.max_upload_bytes
        FROM task_material t JOIN material_schema s ON (s.project_id,s.id)=(t.project_id,t.schema_id)
        JOIN grant_material g ON g.project_id=t.project_id AND g.grant_id=%s AND g.consent_version=%s
        WHERE t.project_id=%s AND t.task_id=%s AND g.policy_ref=t.policy_ref
          AND g.destination_ref=t.destination_ref AND g.input_mode=t.input_mode
          AND s.kind=ANY(g.allowed_kinds)""",
        (ctx.grant, ctx.consent_version, ctx.project, task),
    ).fetchone()
    if row is None:
        raise Rejected("material_scope")
    return MaterialPolicy(*row)


def authorized_manifest(
    db: Connection, ctx: CommandContext, task: UUID, limits: InputLimits | None
) -> list[tuple[int, UUID, str, UUID]]:
    policy = material_policy(db, ctx, task)
    rows = db.execute(
        """SELECT i.position,a.id,a.sha256,a.schema_id,a.byte_length,a.visibility,
             EXISTS(SELECT FROM grant_input g WHERE (g.project_id,g.artifact_id)=(a.project_id,a.id)
               AND g.grant_id=%s AND g.consent_version=%s)
           FROM task_input i JOIN artifact_version a ON (a.project_id,a.id)=(i.project_id,i.artifact_id)
           WHERE i.project_id=%s AND i.task_id=%s ORDER BY i.position""",
        (ctx.grant, ctx.consent_version, ctx.project, task),
    ).fetchall()
    manifest = []
    total_bytes = 0
    for position, artifact, sha256, schema, length, visibility, selected in rows:
        _allow_input(policy.mode, visibility, selected)
        if length > 4096:
            raise Rejected("context_too_large")
        total_bytes += length
        manifest.append((position, artifact, sha256, schema))
    if limits and (len(manifest) > limits.items or total_bytes > limits.utf8_bytes):
        raise Rejected("context_too_large")
    return manifest


def issue_context(
    db: Connection, ctx: CommandContext, claim: Claim, attempt: Attempt, limits: InputLimits | None
) -> None:
    manifest = authorized_manifest(db, ctx, claim.task, limits)
    db.execute(
        "INSERT INTO issued_context VALUES (%s,%s,%s,%s,%s)",
        (ctx.project, attempt.run, _digest(manifest), ctx.expected_version, claim.policy),
    )
    with db.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO context_item VALUES (%s,%s,%s,%s)",
            [(ctx.project, attempt.run, row[0], row[1]) for row in manifest],
        )


@dataclass(frozen=True)
class LiveAttempt:
    state: TaskState
    version: int
    policy: UUID
    expires: datetime


def live_attempt(
    db: Connection,
    ctx: CommandContext,
    policy: UUID,
    grant: Grant,
    workflow: UUID,
    task: UUID,
    attempt: Attempt,
    *,
    releasing: bool = False,
) -> LiveAttempt:
    head = _lock_head(db, ctx.project, workflow)
    if head is None or head.state != WorkflowState.ACTIVE:
        raise Rejected("workflow_inactive")
    state, version, generation, task_policy, formal = _one(
        db.execute(
            """SELECT state,row_version,generation,policy_id,formal FROM task
           WHERE project_id=%s AND workflow_id=%s AND id=%s FOR UPDATE""",
            (ctx.project, workflow, task),
        )
    )
    _authorize(db, ctx, grant, "tasks:work")
    if formal:
        task_batch(db, ctx.project, task, policy, allow_scored=True)
    if (
        state not in (TaskState.LEASED, TaskState.RUNNING)
        or generation != attempt.generation
        or task_policy != policy
    ):
        raise Rejected("stale_attempt")
    row = db.execute(
        """SELECT l.expires_at FROM lease l JOIN run r ON (r.project_id,r.lease_id)=(l.project_id,l.id)
           WHERE l.project_id=%s AND l.task_id=%s AND l.id=%s AND r.id=%s AND l.generation=%s
             AND l.grant_id=%s AND l.actor_id=%s AND l.consent_version=%s
             AND l.global_generation=%s AND l.project_generation=%s
             AND l.closed_at IS NULL AND l.expires_at > clock_timestamp()
             AND r.state IN ('allocated','running')""",
        (
            ctx.project,
            task,
            attempt.lease,
            attempt.run,
            generation,
            ctx.grant,
            ctx.actor,
            ctx.consent_version,
            ctx.global_generation,
            ctx.project_generation,
        ),
    ).fetchone()
    if row is None:
        raise Rejected("stale_attempt")
    if version != ctx.expected_version:
        raise Rejected("version_conflict")
    if not releasing and not method_permitted(db, ctx.project, task_package(db, ctx.project, task)):
        raise Rejected("method_not_active")
    return LiveAttempt(TaskState(state), version, policy, min(row[0], grant.expires_at))


def current_manifest(
    db: Connection, ctx: CommandContext, task: UUID, attempt: Attempt
) -> tuple[str, tuple[MaterialObject, ...]]:
    policy = material_policy(db, ctx, task)
    (digest,) = _one(
        db.execute(
            "SELECT digest FROM issued_context WHERE project_id=%s AND run_id=%s",
            (ctx.project, attempt.run),
        )
    )
    rows = db.execute(
        """SELECT a.id,coalesce(ro.physical_version,a.object_version),a.sha256,a.byte_length,a.media_type,a.schema_id,
           a.visibility,EXISTS(SELECT FROM grant_input g WHERE g.project_id=a.project_id
              AND g.grant_id=%s AND g.consent_version=%s AND g.artifact_id=a.id)
        FROM context_item i JOIN artifact_version a ON (a.project_id,a.id)=(i.project_id,i.artifact_id)
        LEFT JOIN restored_object ro ON (ro.project_id,ro.id)=(a.project_id,a.id)
        WHERE i.project_id=%s AND i.run_id=%s ORDER BY i.position""",
        (ctx.grant, ctx.consent_version, ctx.project, attempt.run),
    ).fetchall()
    items = []
    for id_, version, sha256, length, media, schema, visibility, selected in rows:
        _allow_input(policy.mode, visibility, selected)
        items.append(MaterialObject(id_, version, sha256, length, media, schema))
    return digest, tuple(items)


class PostgresMaterials(PostgresAuthority):
    def __init__(self, conninfo: str, store: MaterialStore | None = None) -> None:
        super().__init__(conninfo)
        self._store = store

    def _storage(self) -> MaterialStore:
        if self._store is None:
            raise Rejected("submission_prerequisites_unavailable")
        return self._store

    def discard_expired_upload(self, ctx: CommandContext, ticket: UUID) -> None:
        """Only a long-expired ticket with no authoritative version can be collected."""
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, _, _grant):
            _one(
                db.execute(
                    """SELECT FROM upload_ticket t WHERE t.project_id=%s AND t.id=%s
                AND t.expires_at < clock_timestamp()-interval '2 days'
                AND NOT EXISTS(SELECT FROM artifact_version a WHERE (a.project_id,a.id)=(t.project_id,t.id))""",
                    (ctx.project, ticket),
                )
            )
        # Final submit requires an unexpired ticket under the same project lock.
        self._storage().discard_orphan(ctx.project, ticket)

    @contextmanager
    def _live(
        self, ctx: CommandContext, workflow: UUID, task: UUID, attempt: Attempt
    ) -> Iterator[tuple[Connection, LiveAttempt]]:
        with self._authorized(ctx, Scope.READ) as (db, project, grant):
            live = live_attempt(db, ctx, project.policy_id, grant, workflow, task, attempt)
            yield db, live
            if live.expires <= _clock(db):
                raise Rejected("stale_attempt")

    def _manifest(
        self, ctx: CommandContext, workflow: UUID, task: UUID, attempt: Attempt
    ) -> tuple[str, tuple[MaterialObject, ...]]:
        with self._live(ctx, workflow, task, attempt) as (db, _):
            return current_manifest(db, ctx, task, attempt)

    def sources(
        self, ctx: CommandContext, workflow: UUID, task: UUID, attempt: Attempt, output: UUID
    ) -> tuple[UUID, ...]:
        with self._live(ctx, workflow, task, attempt) as (db, _):
            _, items = current_manifest(db, ctx, task, attempt)
            visible = [item.id for item in items]
            if output not in visible:
                raise Rejected("forbidden")
            return tuple(
                ref
                for (ref,) in db.execute(
                    """SELECT input_id FROM source_edge
                WHERE project_id=%s AND output_id=%s AND input_id=ANY(%s) ORDER BY input_id""",
                    (ctx.project, output, visible),
                )
            )

    def context(
        self, ctx: CommandContext, workflow: UUID, task: UUID, attempt: Attempt
    ) -> IssuedContext:
        manifest = self._manifest(ctx, workflow, task, attempt)
        items = tuple(
            ContextItem(obj.id, obj.schema, obj.sha256, self._storage().read(ctx.project, obj))
            for obj in manifest[1]
        )
        if manifest != self._manifest(ctx, workflow, task, attempt):
            raise Rejected("material_scope")
        return IssuedContext(attempt.run, task, attempt.run, manifest[0], items)

    def init_upload(
        self, ctx: CommandContext, workflow: UUID, task: UUID, attempt: Attempt, spec: Upload
    ) -> UUID:
        self._storage()
        request = _request(ctx, "init_upload", [workflow, task, asdict(attempt), asdict(spec)])
        # Serialize the grant-wide aggregate upload allowance, including other tasks.
        with self._authorized(ctx, Scope.READ, write_project=True) as (db, project, grant):
            live = live_attempt(db, ctx, project.policy_id, grant, workflow, task, attempt)
            policy = material_policy(db, ctx, task)
            if (spec.kind, spec.destination, spec.schema) != (
                policy.kind,
                policy.destination,
                policy.schema,
            ):
                raise Rejected("material_scope")
            if (
                spec.media_type != MEDIA_TYPE
                or not re.fullmatch("[0-9a-f]{64}", spec.sha256)
                or not 0 < spec.length <= MAX_OBJECT_BYTES
            ):
                raise Rejected("invalid_upload")
            previous = db.execute(
                """SELECT id,request_sha256,expires_at FROM upload_ticket
                    WHERE project_id=%s AND run_id=%s AND command_id=%s""",
                (ctx.project, attempt.run, ctx.command_id),
            ).fetchone()
            if previous is not None:
                if previous[1] != request:
                    raise Rejected("command_conflict")
                if previous[2] <= _clock(db):
                    raise Rejected("ticket_expired")
                return UUID(str(previous[0]))
            (used,) = _one(
                db.execute(
                    """SELECT coalesce(sum(t.byte_length),0) FROM upload_ticket t
                JOIN run r ON (r.project_id,r.id)=(t.project_id,t.run_id)
                JOIN lease l ON (l.project_id,l.id)=(r.project_id,r.lease_id)
                WHERE t.project_id=%s AND l.grant_id=%s AND l.consent_version=%s""",
                    (ctx.project, ctx.grant, ctx.consent_version),
                )
            )
            if used + spec.length > policy.limit:
                raise Rejected("upload_limit")
            ticket = uuid4()
            db.execute(
                """INSERT INTO upload_ticket VALUES (%s,%s,%s,%s,%s,%s,%s,%s,
                       least(%s,clock_timestamp()+interval '5 minutes'))""",
                (
                    ctx.project,
                    ticket,
                    attempt.run,
                    ctx.command_id,
                    request,
                    spec.schema,
                    spec.sha256,
                    spec.length,
                    live.expires,
                ),
            )
            return ticket

    def _ticket(
        self, db: Connection, ctx: CommandContext, task: UUID, attempt: Attempt, ticket: UUID
    ) -> tuple[str, int, MaterialPolicy, datetime]:
        policy = material_policy(db, ctx, task)
        digest, size, expires = _one(
            db.execute(
                """SELECT sha256,byte_length,expires_at FROM upload_ticket
            WHERE project_id=%s AND id=%s AND run_id=%s AND schema_id=%s""",
                (ctx.project, ticket, attempt.run, policy.schema),
            )
        )
        if expires <= _clock(db):
            raise Rejected("ticket_expired")
        return digest, size, policy, expires

    def upload(
        self,
        ctx: CommandContext,
        workflow: UUID,
        task: UUID,
        attempt: Attempt,
        ticket: UUID,
        data: bytes,
    ) -> None:
        with self._live(ctx, workflow, task, attempt) as (db, _):
            digest, size, _, _expires = self._ticket(db, ctx, task, attempt, ticket)
            verify(data, digest, size)
        # A denial racing this PUT can leave only an unreadable staging object.
        self._storage().stage(ctx.project, ticket, data)
