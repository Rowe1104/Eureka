"""PostgreSQL authority adapter for trusted kernel callers."""

import hashlib
import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from functools import wraps
from typing import Literal
from uuid import UUID, uuid4

import psycopg
from psycopg import Connection, Cursor
from psycopg.rows import class_row

from eureka.dare.domain.authority import (
    CommandContext,
    Consent,
    Denial,
    DenyFact,
    Manifest,
    MaterialConsent,
    Rejected,
    Scope,
    VerifiedReceipt,
)

# GlobalGate is a system aggregate. Its events carry the acting operator's project.
GLOBAL_GATE = UUID("00000000-0000-0000-0000-000000000001")


def _bytes(value: object) -> bytes:
    return json.dumps(
        value, default=str, ensure_ascii=True, sort_keys=True, separators=(",", ":")
    ).encode()


def _digest(value: object) -> str:
    return hashlib.sha256(_bytes(value)).hexdigest()


def _retry_contention[**P, T](operation: Callable[P, T]) -> Callable[P, T]:
    """Retry only errors for which PostgreSQL has aborted the entire transaction."""

    @wraps(operation)
    def retry(*args: P.args, **kwargs: P.kwargs) -> T:
        for attempt in range(2):
            try:
                return operation(*args, **kwargs)
            except (
                psycopg.errors.LockNotAvailable,
                psycopg.errors.DeadlockDetected,
                psycopg.errors.SerializationFailure,
            ) as error:
                if attempt == 1:
                    raise Rejected("transaction_busy") from error
            except psycopg.DatabaseError as error:
                if error.sqlstate == "ER027":
                    raise Rejected("recovered_denial") from error
                raise
        raise AssertionError("unreachable")

    return retry


def _request(ctx: CommandContext, operation: str, data: object) -> str:
    fields = asdict(ctx)
    # These belong to the authenticated attempt. The original resource, command
    # identity, grant and expected state version still bind the requested effect.
    for key in ("correlation_id", "global_generation", "project_generation"):
        del fields[key]
    return _digest([fields, operation, data])


def _one[T](cursor: Cursor[T]) -> T:
    row = cursor.fetchone()
    if row is None:
        raise Rejected("forbidden")
    return row


@dataclass(frozen=True)
class Gate:
    state: str
    generation: int


@dataclass(frozen=True)
class ProjectGate(Gate):
    policy_id: UUID


@dataclass(frozen=True)
class Grant:
    id: UUID
    actor_id: UUID
    consent_version: int
    scopes: list[str]
    pending: bool
    revoked_at: datetime | None
    expires_at: datetime
    row_version: int


@dataclass(frozen=True)
class StoredDenial:
    id: UUID
    project_id: UUID
    kind: str
    target_grant: UUID | None
    actor_id: UUID
    grant_id: UUID
    consent_version: int
    correlation_id: UUID
    causation_id: UUID | None
    request_sha256: str
    fact_sha256: str
    target_version: int
    recorded_at: datetime

    def fact(self) -> DenyFact:
        target = self.target_grant or (
            GLOBAL_GATE if self.kind == Denial.STOP_ALL else self.project_id
        )
        return DenyFact(
            self.id,
            self.project_id,
            Denial(self.kind),
            target,
            self.target_version,
            self.recorded_at,
            self.request_sha256,
            self.fact_sha256,
        )


def _stored(db: Connection, project: UUID, denial_id: UUID) -> StoredDenial | None:
    with db.cursor(row_factory=class_row(StoredDenial)) as cur:
        return cur.execute(
            "SELECT * FROM deny_pending WHERE project_id=%s AND id=%s", (project, denial_id)
        ).fetchone()


def _clock(db: Connection) -> datetime:
    (now,) = _one(db.execute("SELECT clock_timestamp()"))
    if not isinstance(now, datetime):
        raise TypeError("Invalid database clock")
    return now


def _global(db: Connection, exclusive: bool = False) -> Gate:
    with db.cursor(row_factory=class_row(Gate)) as cur:
        query = "SELECT state,generation FROM global_gate WHERE singleton"
        return _one(cur.execute(query + (" FOR UPDATE" if exclusive else " FOR SHARE")))


def _project(db: Connection, project: UUID, exclusive: bool = False) -> ProjectGate:
    with db.cursor(row_factory=class_row(ProjectGate)) as cur:
        query = "SELECT state,generation,policy_id FROM project WHERE id=%s"
        return _one(cur.execute(query + (" FOR UPDATE" if exclusive else " FOR SHARE"), (project,)))


def _grants(db: Connection, ctx: CommandContext, target: UUID | None = None) -> dict[UUID, Grant]:
    ids = [ctx.grant] if target is None else [ctx.grant, target]
    with db.cursor(row_factory=class_row(Grant)) as cur:
        query = """SELECT id,actor_id,consent_version,scopes,pending,revoked_at,expires_at,row_version
                   FROM grant_record WHERE project_id=%s AND id=ANY(%s) ORDER BY id"""
        cur.execute(query + (" FOR SHARE" if target is None else " FOR UPDATE"), (ctx.project, ids))
        grants = {grant.id: grant for grant in cur}
    if not all(key in grants for key in ids):
        raise Rejected("forbidden")
    return grants


def _authorize(
    db: Connection,
    ctx: CommandContext,
    grant: Grant,
    scope: Scope | Literal["tasks:work", "proposals:write"],
) -> None:
    if (
        grant.actor_id != ctx.actor
        or grant.consent_version != ctx.consent_version
        or scope not in grant.scopes
        or grant.pending
        or grant.revoked_at is not None
        or grant.expires_at <= _clock(db)
    ):
        raise Rejected("forbidden")


def _fence(ctx: CommandContext, global_gate: Gate, project: Gate) -> None:
    if (ctx.global_generation, ctx.project_generation) != (
        global_gate.generation,
        project.generation,
    ):
        raise Rejected("stale_generation")


def _replay(
    db: Connection, ctx: CommandContext, request: str, grant: Grant | None = None
) -> UUID | None:
    row = db.execute(
        """SELECT request_sha256,event_id FROM audit
                       WHERE project_id=%s AND actor_id=%s AND command_id=%s
                       ORDER BY (event_id IS NOT NULL) DESC LIMIT 1""",
        (ctx.project, ctx.actor, ctx.command_id),
    ).fetchone()
    if row is None:
        return None
    if grant is not None and Scope.READ not in grant.scopes:
        raise Rejected("forbidden")
    digest, event = row
    if digest != request:
        raise Rejected("command_conflict")
    if event is None:
        raise Rejected("command_pending")
    if not isinstance(event, UUID):
        raise TypeError("Invalid event ID")
    return event


def _audit(
    db: Connection,
    ctx: CommandContext,
    operation: str,
    digest: str,
    reason: str,
    event: UUID | None,
) -> None:
    db.execute(
        """INSERT INTO audit(project_id,actor_id,grant_id,consent_version,operation,reason,
                  correlation_id,command_id,request_sha256,event_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            ctx.project,
            ctx.actor,
            ctx.grant,
            ctx.consent_version,
            operation,
            reason,
            ctx.correlation_id,
            ctx.command_id,
            digest,
            event,
        ),
    )


def _event(
    db: Connection,
    ctx: CommandContext,
    *,
    event_type: str,
    aggregate: str,
    entity: UUID,
    version: int,
    policy: UUID,
    payload: object,
) -> UUID:
    if aggregate == "global_gate":
        # The fencing generation spans all projects and may advance during offline recovery.
        # Outbox consumers advance independently through each project's event stream.
        version = _one(
            db.execute(
                """SELECT coalesce(max(aggregate_version),0)+1 FROM domain_event
           WHERE project_id=%s AND aggregate_type='global_gate' AND aggregate_id=%s""",
                (ctx.project, entity),
            )
        )[0]
    event = uuid4()
    content = _bytes(payload)
    db.execute(
        """INSERT INTO domain_event(id,project_id,aggregate_type,aggregate_id,aggregate_version,
                event_type,correlation_id,causation_id,actor_ref,policy_version,payload_ref,payload_bytes,payload_sha256)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            event,
            ctx.project,
            aggregate,
            entity,
            version,
            event_type,
            ctx.correlation_id,
            ctx.causation_id,
            ctx.actor,
            policy,
            uuid4(),
            content,
            hashlib.sha256(content).hexdigest(),
        ),
    )
    db.execute(
        "INSERT INTO outbox(project_id,event_id,destination) VALUES (%s,%s,'domain')",
        (ctx.project, event),
    )
    return event


def _policy(
    db: Connection, ctx: CommandContext, policy_id: UUID, version: int, manifest: Manifest
) -> UUID:
    db.execute(
        """INSERT INTO policy_version(id,project_id,logical_name,version,manifest_sha256,
               schema_sha256,signature_ref,approved_by) VALUES (%s,%s,'project',%s,%s,%s,%s,%s)""",
        (
            policy_id,
            ctx.project,
            version,
            manifest.manifest_sha256,
            manifest.schema_sha256,
            manifest.signature_ref,
            ctx.actor,
        ),
    )
    return _event(
        db,
        ctx,
        event_type="Policy.Updated",
        aggregate="policy",
        entity=ctx.project,
        version=version,
        policy=policy_id,
        payload={"policy_id": policy_id, "version": version},
    )


def _insert_grant(db: Connection, ctx: CommandContext, consent: Consent) -> None:
    (kind,) = _one(db.execute("SELECT kind FROM actor WHERE id=%s", (consent.actor,)))
    if (
        consent.expires_at.utcoffset() is None
        or consent.expires_at <= _clock(db)
        or not consent.scopes
        or any(scope not in set(Scope) for scope in consent.scopes)
        or (
            kind != "governance"
            and set(consent.scopes) not in ({Scope.READ}, {Scope.READ, Scope.RESEARCH_READ})
        )
    ):
        raise Rejected("invalid_consent")
    db.execute(
        """INSERT INTO grant_record(id,project_id,actor_id,grantor_id,agent_id,consent_version,
               scopes,mode,claim_limit,expires_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            consent.id,
            ctx.project,
            consent.actor,
            ctx.actor,
            consent.actor if kind == "agent" else None,
            consent.version,
            list(consent.scopes),
            consent.mode,
            consent.claim_limit,
            consent.expires_at,
        ),
    )


def _insert_material_consent(
    db: Connection, project: UUID, consent: Consent, material: MaterialConsent
) -> None:
    kinds = set(material.allowed_kinds)
    if (
        not all(
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}", ref)
            for ref in (material.policy_ref, material.destination_ref)
        )
        or material.input_mode not in ("public_inputs", "selected_inputs", "task_workspace")
        or not kinds <= {"structured_observation", "task_artifact", "diagnostic_log"}
        or len(kinds) != len(material.allowed_kinds)
        or not 0 <= material.max_upload_bytes <= 2**63 - 1
        or (
            material.input_mode == "public_inputs"
            and (kinds - {"structured_observation"} or material.selected)
        )
    ):
        raise Rejected("invalid_material_consent")
    refs = db.execute(
        "SELECT id FROM artifact_version WHERE project_id=%s AND id=ANY(%s) AND visibility<>'hidden'",
        (project, list(material.selected)),
    ).fetchall()
    if len(refs) != len(material.selected):
        raise Rejected("material_scope")
    db.execute(
        """INSERT INTO grant_material(project_id,grant_id,consent_version,policy_ref,destination_ref,
        input_mode,allowed_kinds,max_upload_bytes) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            project,
            consent.id,
            consent.version,
            material.policy_ref,
            material.destination_ref,
            material.input_mode,
            list(material.allowed_kinds),
            material.max_upload_bytes,
        ),
    )
    with db.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO grant_input VALUES (%s,%s,%s,%s)",
            [(project, consent.id, consent.version, ref) for (ref,) in refs],
        )


class PostgresAuthority:
    def __init__(self, conninfo: str, *, runtime_key: tuple[str, bytes] | None = None) -> None:
        self._conninfo = conninfo
        self._runtime_fingerprint = (
            (runtime_key[0], hashlib.sha256(runtime_key[1]).hexdigest()) if runtime_key else None
        )

    @contextmanager
    def _transaction(self, project: UUID, actor: UUID | None) -> Iterator[Connection]:
        with self._database_transaction(project, actor) as db:
            yield db

    @contextmanager
    def _database_transaction(
        self,
        project: UUID,
        actor: UUID | None,
        *,
        consistent_snapshot: bool = False,
        read_only: bool = False,
    ) -> Iterator[Connection]:
        with psycopg.connect(self._conninfo, connect_timeout=5) as db:
            if consistent_snapshot:
                db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            else:
                db.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            if read_only:
                db.execute("SET TRANSACTION READ ONLY")
            db.execute("SET LOCAL search_path TO pg_catalog, public")
            db.execute("SET LOCAL TIME ZONE 'UTC'")
            db.execute("SET LOCAL lock_timeout TO '5s'")
            db.execute("SET LOCAL statement_timeout TO '10s'")
            db.execute("""SELECT set_config('role','eureka_kernel_' || oid,true)
                          FROM pg_database WHERE datname=current_database()""")
            db.execute(
                "SELECT set_config('eureka.project_id',%s,true),set_config('eureka.actor_id',%s,true)",
                (str(project), str(actor) if actor is not None else ""),
            )
            if self._runtime_fingerprint:
                purpose, digest = self._runtime_fingerprint
                (expected,) = _one(
                    db.execute("SELECT current_setting(%s,true)", ("eureka.key_" + purpose,))
                )
                if expected is not None and expected != digest:
                    raise Rejected("invalid_credential")
            yield db

    @contextmanager
    def _maintenance(
        self, ctx: CommandContext
    ) -> Iterator[tuple[Connection, Gate, ProjectGate, Grant]]:
        """Drain committed work after a confirmed stop, with current governance authority."""
        with self._transaction(ctx.project, ctx.actor) as db:
            gate = _global(db)
            project = _project(db, ctx.project, exclusive=True)
            grant = _grants(db, ctx)[ctx.grant]
            _authorize(db, ctx, grant, Scope.ADMIN)
            _fence(ctx, gate, project)
            if gate.state == "stopped" and _one(db.execute("SELECT phase FROM recovery_control"))[
                0
            ] in ("retired", "loading"):
                raise Rejected("recovery_locked")
            if gate.state not in ("open", "stopped") or project.state not in ("open", "paused"):
                raise Rejected("gate_closed")
            yield db, gate, project, grant

    @contextmanager
    def _authorized(
        self,
        ctx: CommandContext,
        scope: Scope,
        *,
        write_project: bool = False,
        allow_paused: bool = False,
    ) -> Iterator[tuple[Connection, ProjectGate, Grant]]:
        """Hold the common lock prefix through the caller's trusted DB-only work."""
        with self._transaction(ctx.project, ctx.actor) as db:
            gate = _global(db)
            project = _project(db, ctx.project, write_project)
            grant = _grants(db, ctx)[ctx.grant]
            _authorize(db, ctx, grant, scope)
            _fence(ctx, gate, project)
            allowed_states = ("open", "paused") if allow_paused else ("open",)
            if gate.state != "open" or project.state not in allowed_states:
                raise Rejected("gate_closed")
            yield db, project, grant

    @_retry_contention
    def current_policy(self, ctx: CommandContext) -> UUID:
        with self._authorized(ctx, Scope.READ) as (_, project, _grant):
            return project.policy_id

    @_retry_contention
    def create_project(self, ctx: CommandContext, manifest: Manifest, owner: Consent) -> UUID:
        request = _request(ctx, "create_project", [asdict(manifest), asdict(owner)])
        with self._transaction(ctx.project, ctx.actor) as db:
            gate = _global(db)
            if (
                not _one(
                    db.execute("SELECT may_create_project FROM actor WHERE id=%s", (ctx.actor,))
                )[0]
                or (owner.actor, owner.id, owner.version)
                != (ctx.actor, ctx.grant, ctx.consent_version)
                or Scope.ADMIN not in owner.scopes
                or owner.claim_limit != 0
                or ctx.expected_version != 0
            ):
                raise Rejected("forbidden")
            if gate.state != "open" or gate.generation != ctx.global_generation:
                raise Rejected("gate_closed")
            policy = uuid4()
            created = db.execute(
                """INSERT INTO project(id,state,generation,policy_id) VALUES (%s,'open',0,%s)
                                  ON CONFLICT(id) DO NOTHING RETURNING id""",
                (ctx.project, policy),
            ).fetchone()
            if created is None:
                project = _project(db, ctx.project)
                grant = _grants(db, ctx)[ctx.grant]
                _authorize(db, ctx, grant, Scope.ADMIN)
                _fence(ctx, gate, project)
                if project.state == "open" and (event := _replay(db, ctx, request, grant)):
                    return event
                raise Rejected("project_exists")
            if ctx.project_generation != 0:
                raise Rejected("stale_generation")
            _insert_grant(db, ctx, owner)
            event = _policy(db, ctx, policy, 1, manifest)
            _event(
                db,
                ctx,
                event_type="Policy.Updated",
                aggregate="authorization",
                entity=owner.id,
                version=1,
                policy=policy,
                payload={"grant": owner.id, "consent_version": owner.version},
            )
            _audit(db, ctx, "create_project", request, "project_initialized", event)
            return event

    @_retry_contention
    def issue_grant(
        self, ctx: CommandContext, consent: Consent, *, materials: MaterialConsent | None = None
    ) -> UUID:
        data = asdict(consent)
        if materials is not None:
            data["materials"] = asdict(materials)
        request = _request(ctx, "issue_grant", data)
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, project, grant):
            if event := _replay(db, ctx, request, grant):
                return event
            if (
                ctx.expected_version != 0
                or consent.expires_at.utcoffset() is None
                or consent.expires_at > grant.expires_at
                or not set(consent.scopes) <= set(grant.scopes)
                or consent.claim_limit > 0
            ):
                raise Rejected("grant_scope_exceeded")
            _insert_grant(db, ctx, consent)
            if materials is not None:
                _insert_material_consent(db, ctx.project, consent, materials)
            event = _event(
                db,
                ctx,
                event_type="Policy.Updated",
                aggregate="authorization",
                entity=consent.id,
                version=1,
                policy=project.policy_id,
                payload={"grant": consent.id, "consent_version": consent.version},
            )
            _audit(db, ctx, "issue_grant", request, "consent_registered", event)
            return event

    @_retry_contention
    def update_policy(self, ctx: CommandContext, manifest: Manifest) -> UUID:
        request = _request(ctx, "update_policy", asdict(manifest))
        with self._authorized(ctx, Scope.POLICY, write_project=True) as (db, project, grant):
            if event := _replay(db, ctx, request, grant):
                return event
            (version,) = _one(
                db.execute(
                    "SELECT version FROM policy_version WHERE project_id=%s AND id=%s",
                    (ctx.project, project.policy_id),
                )
            )
            if version != ctx.expected_version:
                raise Rejected("version_conflict")
            policy = uuid4()
            event = _policy(db, ctx, policy, version + 1, manifest)
            db.execute("UPDATE project SET policy_id=%s WHERE id=%s", (policy, ctx.project))
            _audit(db, ctx, "update_policy", request, "policy_version_approved", event)
            return event

    @_retry_contention
    def resume_project(self, ctx: CommandContext) -> UUID:
        request = _request(ctx, "resume_project", None)
        with self._authorized(ctx, Scope.ADMIN, write_project=True, allow_paused=True) as (
            db,
            project,
            grant,
        ):
            if event := _replay(db, ctx, request, grant):
                if project.state == "open":
                    return event
                raise Rejected("gate_closed")
            if project.state != "paused":
                raise Rejected("gate_closed")
            if ctx.expected_version != project.generation:
                raise Rejected("version_conflict")
            version = project.generation + 1
            db.execute(
                "UPDATE project SET state='open',generation=%s WHERE id=%s", (version, ctx.project)
            )
            event = _event(
                db,
                ctx,
                event_type="Project.Resumed",
                aggregate="project",
                entity=ctx.project,
                version=version,
                policy=project.policy_id,
                payload={"generation": version},
            )
            _audit(db, ctx, "resume_project", request, "project_resumed", event)
            return event

    @_retry_contention
    def begin_denial(self, ctx: CommandContext, kind: Denial, target: UUID) -> DenyFact:
        """Serialize the barrier against the same gates held by business transactions."""
        kind = Denial(kind)
        if kind == Denial.WITHDRAW_PUBLICATION:
            raise Rejected("publication_command_required")
        request = _request(ctx, kind, target)
        with self._transaction(ctx.project, ctx.actor) as db:
            gate = _global(db, exclusive=kind == Denial.STOP_ALL)
            project = _project(db, ctx.project, exclusive=kind == Denial.PAUSE)
            if _one(db.execute("SELECT phase FROM recovery_control WHERE singleton"))[0] not in (
                "live",
                "verified",
            ):
                raise Rejected("recovery_locked")
            grants = _grants(db, ctx, target if kind == Denial.REVOKE else None)
            caller = grants[ctx.grant]
            self_revocation = kind == Denial.REVOKE and target == ctx.grant
            owned_agent = (
                kind == Denial.REVOKE
                and db.execute(
                    """SELECT FROM grant_record g JOIN agent a ON a.id=g.agent_id
                   WHERE g.project_id=%s AND g.id=%s AND g.grantor_id=%s AND a.owner_id=%s""",
                    (ctx.project, target, ctx.actor, ctx.actor),
                ).fetchone()
                is not None
            )
            _authorize(
                db, ctx, caller, Scope.READ if self_revocation or owned_agent else Scope.ADMIN
            )
            if kind == Denial.STOP_ALL and (
                target != GLOBAL_GATE
                or not _one(db.execute("SELECT may_stop_all FROM actor WHERE id=%s", (ctx.actor,)))[
                    0
                ]
            ):
                raise Rejected("forbidden")
            if kind == Denial.PAUSE and target != ctx.project:
                raise Rejected("forbidden")
            _fence(ctx, gate, project)
            existing = _stored(db, ctx.project, ctx.command_id)
            if existing is not None:
                if Scope.READ not in caller.scopes:
                    raise Rejected("forbidden")
                if existing.request_sha256 != request:
                    raise Rejected("command_conflict")
                return existing.fact()
            if _replay(db, ctx, request, caller) is not None:
                raise Rejected("command_conflict")
            if kind == Denial.REVOKE:
                subject = grants[target]
                version = subject.row_version
                if subject.pending or subject.revoked_at is not None:
                    raise Rejected("gate_closed")
                db.execute(
                    "UPDATE grant_record SET pending=true WHERE project_id=%s AND id=%s",
                    (ctx.project, target),
                )
            elif kind == Denial.PAUSE:
                version = project.generation
                if project.state != "open":
                    raise Rejected("gate_closed")
                db.execute("UPDATE project SET state='pending' WHERE id=%s", (ctx.project,))
            else:
                version = gate.generation
                if gate.state != "open":
                    raise Rejected("gate_closed")
                db.execute("UPDATE global_gate SET state='pending' WHERE singleton")
            if ctx.expected_version != version:
                raise Rejected("version_conflict")
            now = _clock(db)
            fact_sha = _digest(
                [ctx.command_id, ctx.project, kind, target, version + 1, now, request]
            )
            db.execute(
                """INSERT INTO deny_pending(id,project_id,kind,target_grant,actor_id,grant_id,
                consent_version,correlation_id,causation_id,request_sha256,fact_sha256,target_version,recorded_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    ctx.command_id,
                    ctx.project,
                    kind,
                    target if kind == Denial.REVOKE else None,
                    ctx.actor,
                    ctx.grant,
                    ctx.consent_version,
                    ctx.correlation_id,
                    ctx.causation_id,
                    request,
                    fact_sha,
                    version + 1,
                    now,
                ),
            )
            _audit(db, ctx, "deny_pending", request, kind, None)
            return DenyFact(
                ctx.command_id, ctx.project, kind, target, version + 1, now, request, fact_sha
            )

    def pending_fact(self, project: UUID, denial_id: UUID) -> DenyFact:
        """Private reconciler lookup after process loss; issues no execution or read grant."""
        with self._transaction(project, None) as db:
            record = _stored(db, project, denial_id)
            if record is None:
                raise Rejected("unknown_denial")
            return record.fact()

    @_retry_contention
    def confirm_denial(self, fact: DenyFact, receipt: VerifiedReceipt) -> UUID:
        """Trusted reconciler only. Complete exactly the recorded restriction, even after expiry."""
        with self._transaction(fact.project, None) as db:
            record = _stored(db, fact.project, fact.id)
            if (
                record is None
                or record.fact() != fact
                or receipt.fact_id != fact.id
                or receipt.fact_sha256 != fact.sha256
            ):
                raise Rejected("deny_receipt_mismatch")
            gate = _global(db, exclusive=fact.kind == Denial.STOP_ALL)
            project = _project(db, fact.project, exclusive=fact.kind == Denial.PAUSE)
            ctx = CommandContext(
                fact.project,
                record.actor_id,
                record.grant_id,
                record.consent_version,
                gate.generation,
                project.generation,
                fact.version - 1,
                fact.id,
                record.correlation_id,
                record.causation_id,
            )
            grants = _grants(db, ctx, fact.target if fact.kind == Denial.REVOKE else None)
            confirmed = db.execute(
                "SELECT receipt_ref FROM deny_confirmation WHERE project_id=%s AND deny_id=%s",
                (fact.project, fact.id),
            ).fetchone()
            if confirmed:
                if confirmed != (receipt.receipt_ref,):
                    raise Rejected("deny_receipt_mismatch")
                event = _replay(db, ctx, record.request_sha256)
                if event is None:
                    raise Rejected("inconsistent_confirmation")
                return event
            if fact.kind == Denial.PAUSE:
                if project.state != "pending" or project.generation + 1 != fact.version:
                    raise Rejected("inconsistent_barrier")
                db.execute(
                    "UPDATE project SET state='paused',generation=%s WHERE id=%s",
                    (fact.version, fact.project),
                )
                event_type, aggregate = "Project.Paused", "project"
            elif fact.kind == Denial.STOP_ALL:
                if gate.state != "pending" or gate.generation + 1 != fact.version:
                    raise Rejected("inconsistent_barrier")
                db.execute(
                    "UPDATE global_gate SET state='stopped',generation=%s WHERE singleton",
                    (fact.version,),
                )
                event_type, aggregate = "GlobalGate.Changed", "global_gate"
            else:
                subject = grants[fact.target]
                if not subject.pending or subject.row_version + 1 != fact.version:
                    raise Rejected("inconsistent_barrier")
                db.execute(
                    """UPDATE grant_record SET pending=false,revoked_at=clock_timestamp(),row_version=%s
                              WHERE project_id=%s AND id=%s""",
                    (fact.version, fact.project, fact.target),
                )
                event_type, aggregate = "Authorization.Revoked", "authorization"
            db.execute(
                "INSERT INTO deny_confirmation(project_id,deny_id,receipt_ref) VALUES (%s,%s,%s)",
                (fact.project, fact.id, receipt.receipt_ref),
            )
            event = _event(
                db,
                ctx,
                event_type=event_type,
                aggregate=aggregate,
                entity=fact.target,
                version=fact.version,
                policy=project.policy_id,
                payload={"deny_id": fact.id, "target": fact.target, "version": fact.version},
            )
            _audit(db, ctx, "deny_confirmed", record.request_sha256, fact.kind, event)
            return event
