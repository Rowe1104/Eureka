"""Offline ARP adapter for trusted, run-specific executor delegations."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from uuid import UUID, uuid4, uuid5

from psycopg import Connection

from eureka.dare.arp import Call
from eureka.dare.arp_access import Fields, digest, identifier
from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.domain.execution import Attempt
from eureka.dare.domain.sessions import SessionView
from eureka.dare.postgres import Grant, ProjectGate, _clock
from eureka.dare.postgres_sessions import PostgresSessions

SESSION_OPERATIONS = {"createSession", "observeSession", "stepSession", "closeSession"}


@dataclass(frozen=True)
class RunDelegation:
    """Trusted host configuration, issued for a particular controlled Run."""

    ctx: CommandContext
    workflow: UUID
    task: UUID
    attempt: Attempt
    executor_digest: bytes
    expires_at: datetime


class DelegatedSessions(PostgresSessions):
    def __init__(
        self, db: str, signing_key: bytes, delegation: RunDelegation, sid: UUID | None
    ) -> None:
        super().__init__(db, signing_key)
        self.delegation = delegation
        self.sid = sid

    @contextmanager
    def _authorized(
        self,
        ctx: CommandContext,
        scope: Scope,
        *,
        write_project: bool = False,
        allow_paused: bool = False,
    ) -> Iterator[tuple[Connection, ProjectGate, Grant]]:
        # The native step owns several short transactions. Fence each one, including dispatch.
        with super()._authorized(
            ctx, scope, write_project=write_project, allow_paused=allow_paused
        ) as (db, project, grant):
            if self.delegation.expires_at <= _clock(db):
                raise Rejected("invalid_credential")
            if Scope.SESSIONS_MANAGE not in grant.scopes or "tasks:work" not in grant.scopes:
                raise Rejected("scope_denied")
            if (
                self.sid is not None
                and not db.execute(
                    "SELECT 1 FROM experiment_session WHERE project_id=%s AND id=%s AND run_id=%s",
                    (ctx.project, self.sid, self.delegation.attempt.run),
                ).fetchone()
            ):
                raise Rejected("not_found")
            yield db, project, grant
            now = _clock(db)
            if self.delegation.expires_at <= now:
                raise Rejected("invalid_credential")
            if grant.expires_at <= now:
                raise Rejected("revoked")

    def denial(self, ctx: CommandContext, *, session_bearer: bool) -> str:
        with self._transaction(ctx.project, ctx.actor) as db:
            grant = db.execute(
                """SELECT pending OR revoked_at IS NOT NULL OR expires_at <= clock_timestamp(),
                          consent_version,scopes FROM grant_record
                   WHERE project_id=%s AND actor_id=%s AND id=%s""",
                (ctx.project, ctx.actor, ctx.grant),
            ).fetchone()
            if grant is None or grant[0] or grant[1] != ctx.consent_version:
                return "revoked"
            if not {Scope.READ, Scope.SESSIONS_MANAGE, "tasks:work"}.issubset(grant[2]):
                return "scope_denied"
        return "invalid_credential" if session_bearer else "scope_denied"


def view(observation: SessionView) -> Fields:
    return {
        "session_id": str(observation.session_id),
        "status": observation.status,
        "state_version": observation.state_version,
        "next_action_seq": observation.next_action_seq,
        "remaining_actions": observation.remaining_actions,
        "observation": {"position": observation.observation},
    }


class OfflineSessions:
    def __init__(
        self,
        conninfo: str,
        project: UUID,
        signing_key: bytes,
        delegations: tuple[RunDelegation, ...],
    ) -> None:
        self.project = project
        self._db = conninfo
        self._signing_key = signing_key
        self._executors = {d.executor_digest: d for d in delegations}
        self._runs = {d.attempt.run: d for d in delegations}
        if (
            len(signing_key) < 32
            or len(self._runs) != len(delegations)
            or len(self._executors) != len(delegations)
            or any(
                d.ctx.project != project
                or d.expires_at.utcoffset() is None
                or len(d.executor_digest) != 32
                for d in delegations
            )
        ):
            raise ValueError("Invalid offline Run delegation configuration")

    def dispatch(self, call: Call) -> Fields:
        body, op = call.body, call.op
        sid = identifier(call.rid) if call.rid else None
        token = ""
        if op in {"observeSession", "stepSession"}:
            # Routing references carry no authority. The kernel verifies the native MAC
            # bound to this session, Run, world, principal, generations and expiry.
            parts = call.bearer.split(".")
            if len(parts) != 4 or parts[0] != "s1":
                raise Rejected("invalid_credential")
            try:
                delegation = self._runs[UUID(parts[1])]
                subject = UUID(parts[2])
            except (KeyError, ValueError):
                raise Rejected("invalid_credential") from None
            if sid != subject:
                raise Rejected("not_found")
            token = parts[3]
        else:
            credential = self._executors.get(digest(call.bearer))
            if credential is None:
                raise Rejected("invalid_credential")
            delegation = credential
            attempt = delegation.attempt
            if body["binding"] != {
                "lease_id": str(attempt.lease),
                "run_id": str(attempt.run),
                "fencing_token": attempt.generation,
            }:
                raise Rejected("stale_attempt")
        ctx = replace(
            delegation.ctx,
            expected_version=0,
            command_id=uuid5(delegation.attempt.run, call.key) if call.key else uuid4(),
            correlation_id=uuid4(),
        )
        port = DelegatedSessions(self._db, self._signing_key, delegation, sid)
        try:
            if op == "createSession":
                if body["task_id"] != str(delegation.task):
                    raise Rejected("not_found")
                checkpoint = (
                    identifier(body["checkpoint_ref"]) if "checkpoint_ref" in body else None
                )
                grant = port.create_session(
                    ctx,
                    delegation.workflow,
                    delegation.task,
                    delegation.attempt,
                    body["world_ref"],
                    checkpoint,
                    current_task_version=True,
                )
                return {
                    "session_id": str(grant.session_id),
                    "run_id": str(grant.run_id),
                    "session_token": f"s1.{grant.run_id.hex}.{grant.session_id.hex}.{grant.token}",
                    "expires_at": min(delegation.expires_at, grant.expires_at).isoformat(),
                    "action_schema_ref": grant.action_schema_ref,
                    "observation_schema_ref": grant.observation_schema_ref,
                    "next_action_seq": grant.next_action_seq,
                }
            if sid is None:
                raise Rejected("not_found")
            if op == "observeSession":
                return view(port.observe(ctx, sid, token))
            if op == "closeSession":
                return view(port.close(ctx, sid, body["reason"]))
            if body["session_id"] != str(sid):
                raise Rejected("bad_request")
            receipt = port.step(ctx, sid, token, body["action_seq"], body["action"])
            return {
                "session_id": str(sid),
                "action_seq": receipt.action_seq,
                "receipt_id": str(receipt.receipt_id),
                "state_version": receipt.state_version,
                "remaining_actions": receipt.remaining_actions,
                "observation": {"position": receipt.observation},
                "done": receipt.done,
            }
        except Rejected as exc:
            reason = str(exc)
            if op == "observeSession" and reason == "gate_closed":
                raise Rejected("stale_session") from None
            if reason == "workflow_inactive":
                raise Rejected(
                    "stale_attempt" if op == "createSession" else "stale_session"
                ) from None
            if reason == "dispatch_fenced":
                raise Rejected("execution_uncertain") from None
            if (
                reason == "action_sequence"
                and sid
                and port.observe(ctx, sid, token).status in ("closed", "expired")
            ):
                raise Rejected("stale_session") from None
            if reason == "stale_attempt" and op != "createSession":
                raise Rejected("stale_session") from None
            if reason == "forbidden":
                raise Rejected(port.denial(ctx, session_bearer=bool(token))) from None
            raise
