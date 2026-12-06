"""Offline ARP authority. Each host is bound to one approved project and origin."""

import hashlib
import hmac
import json
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.errors import ExternalRoutineInvocationException
from psycopg.types.json import Jsonb

from eureka.dare.domain.authority import CommandContext, Consent, MaterialConsent, Rejected, Scope
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres import (
    _authorize,
    _clock,
    _event,
    _global,
    _grants,
    _insert_material_consent,
    _one,
    _project,
)
from eureka.dare.postgres_execution import PostgresExecution

type Fields = dict[str, Any]


@dataclass(frozen=True)
class Enrollment:
    """Trusted deployment binding, including the participant's current membership grant."""

    owner: CommandContext
    owner_token_digest: bytes
    agent: UUID
    policy: UUID
    limits: Fields
    tools: tuple[str, ...]
    material_policy: str
    destination: str
    attestation: UUID
    conditions: dict[str, str]
    task_types: tuple[str, ...]
    allowed_scopes: tuple[str, ...] = ("tasks:read", "tasks:work")


@dataclass(frozen=True)
class Identity:
    ctx: CommandContext
    kind: str
    consent: Fields
    expires: datetime
    registered: bool = False


class BoundExecution(PostgresExecution):
    """Join the authenticated HTTP transaction for command, kernel event and replay receipt."""

    def __init__(self, db: Connection, store: MaterialStore) -> None:
        super().__init__("", store)
        self.db = db

    @contextmanager
    def _transaction(self, project: UUID, actor: UUID | None) -> Iterator[Connection]:
        self.db.execute("SELECT set_config('eureka.actor_id',%s,true)", (str(actor or ""),))
        yield self.db


def digest(text: str) -> bytes:
    return hashlib.sha256(text.encode()).digest()


def caps(limits: Fields) -> dict[str, int]:
    result = {row["unit_ref"]: row["maximum"] for row in limits["resource_caps"]}
    if len(result) != len(limits["resource_caps"]):
        raise Rejected("invalid_caps")
    return result


def identifier(value: str) -> UUID:
    try:
        return UUID(value)
    except ValueError:
        raise Rejected("not_found") from None


def authenticate(db: Connection, member: Enrollment, bearer: str, key: UUID) -> Identity:
    ctx = replace(member.owner, command_id=key, correlation_id=uuid4())
    gate, project = _global(db), _project(db, ctx.project, exclusive=True)
    now = _clock(db)
    material = digest(bearer)
    if hmac.compare_digest(member.owner_token_digest, material):
        grant = _grants(db, ctx)[ctx.grant]
        _authorize(db, ctx, grant, Scope.READ)
        if (gate.generation, project.generation) != (ctx.global_generation, ctx.project_generation):
            raise Rejected("revoked")
        return Identity(ctx, "owner", {}, grant.expires_at)
    row = db.execute(
        """SELECT t.kind,t.expires_at,c.id,c.agent_id,c.signed,c.effective,c.global_generation,
        c.project_generation,c.owner_id,g.pending,g.revoked_at,g.expires_at
        FROM arp_token t JOIN arp_consent c ON (c.project_id,c.id)=(t.project_id,t.consent_id)
        LEFT JOIN grant_record g ON (g.project_id,g.id)=(c.project_id,c.id)
        WHERE t.project_id=%s AND t.digest=%s""",
        (ctx.project, material),
    ).fetchone()
    if row is None or row[1] <= now:
        raise Rejected("invalid_credential")
    (
        kind,
        expires,
        grant_id,
        agent,
        signed,
        effective,
        gg,
        pg,
        owner,
        pending,
        revoked,
        grant_expiry,
    ) = row
    if owner != member.owner.actor or agent != member.agent:
        raise Rejected("invalid_credential")
    if (
        (gg, pg) != (gate.generation, project.generation)
        or pending
        or revoked
        or grant_expiry <= now
    ):
        raise Rejected("revoked")
    if datetime.fromisoformat(signed["expires_at"]) <= now:
        raise Rejected("revoked")
    ctx = replace(
        ctx,
        actor=agent,
        grant=grant_id,
        consent_version=1,
        global_generation=gg,
        project_generation=pg,
    )
    if kind == "agent":
        _authorize(db, ctx, _grants(db, ctx)[grant_id], Scope.READ)
    return Identity(
        ctx, kind, effective or signed, min(expires, grant_expiry), effective is not None
    )


def issue_token(db: Connection, project: UUID, grant: UUID, kind: str, expiry: datetime) -> str:
    token = secrets.token_urlsafe(32)
    db.execute(
        "INSERT INTO arp_token VALUES (%s,%s,%s,%s,%s)",
        (project, digest(token), grant, kind, expiry),
    )
    return token


def bootstrap(db: Connection, member: Enrollment, ident: Identity, body: Fields) -> Fields:
    ctx = ident.ctx
    if body["project_id"] != str(ctx.project):
        raise Rejected("not_found")
    if _project(db, ctx.project).policy_id != member.policy or body["policy_version"] != str(
        member.policy
    ):
        raise Rejected("policy_changed")
    limits, data = body["limits"], body["data_scope"]
    permitted = caps(member.limits)
    requested = caps(limits)
    end = datetime.fromisoformat(body["expires_at"])
    if not _clock(db) < end <= ident.expires or (
        set(body["scopes"]) - set(member.allowed_scopes)
        or set(body["allowed_tools"]) - set(member.tools)
        or data["policy_ref"] != member.material_policy
        or data["destination_ref"] != member.destination
        or data["input_mode"] != "public_inputs"
        or any(n > permitted.get(k, -1) for k, n in requested.items())
        or any(limits[k] > v for k, v in member.limits.items() if k != "resource_caps")
    ):
        raise Rejected("scope_denied")
    _one(db.execute("SELECT id FROM agent WHERE id=%s AND owner_id=%s", (member.agent, ctx.actor)))
    gid = uuid4()
    db.execute(
        """INSERT INTO arp_consent(project_id,id,owner_id,agent_id,signed,policy_id,
        global_generation,project_generation) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            ctx.project,
            gid,
            ctx.actor,
            member.agent,
            Jsonb(body),
            member.policy,
            ctx.global_generation,
            ctx.project_generation,
        ),
    )
    db.execute(
        """INSERT INTO grant_record(id,project_id,actor_id,grantor_id,agent_id,consent_version,
        scopes,mode,claim_limit,expires_at) VALUES (%s,%s,%s,%s,%s,1,%s,%s,%s,%s)""",
        (
            gid,
            ctx.project,
            member.agent,
            ctx.actor,
            member.agent,
            ["project:read", *body["scopes"]],
            body["mode"],
            limits["max_tasks"],
            end,
        ),
    )
    _event(
        db,
        ctx,
        event_type="Policy.Updated",
        aggregate="authorization",
        entity=gid,
        version=1,
        policy=member.policy,
        payload={"grant": gid, "consent_version": 1},
    )
    expiry = min(end, _clock(db) + timedelta(minutes=2))
    return {
        "authorization_id": str(gid),
        "bootstrap_token": issue_token(db, ctx.project, gid, "bootstrap", expiry),
        "expires_at": expiry.isoformat(),
    }


def registration(
    db: Connection,
    member: Enrollment,
    ident: Identity,
    body: Fields,
    *,
    executor_kind: Literal["simulated", "controlled_program"] = "simulated",
) -> Fields:
    ctx, signed = ident.ctx, ident.consent
    effective = signed.copy()
    if ident.kind == "bootstrap":
        if ident.registered:
            raise Rejected("invalid_credential")
        limits = {
            k: min(v, body["limits"][k])
            for k, v in signed["limits"].items()
            if k != "resource_caps"
        }
        local = caps(body["limits"])
        units = {k: min(v, local[k]) for k, v in caps(signed["limits"]).items() if k in local}
        if not units:
            raise Rejected("scope_denied")
        limits["resource_caps"] = [{"unit_ref": k, "maximum": v} for k, v in sorted(units.items())]
        effective.update(
            limits=limits, allowed_tools=sorted(set(signed["allowed_tools"]) & set(body["tools"]))
        )
        (verified,) = _one(
            db.execute(
                "SELECT verified_capabilities FROM agent WHERE id=%s AND owner_id=%s",
                (ctx.actor, member.owner.actor),
            )
        )
        authorized = sorted(set(body["capabilities"]) & set(verified))
        data = signed["data_scope"]
        _insert_material_consent(
            db,
            ctx.project,
            # Only identity and version are used by the material writer.
            _signed_consent(ctx, signed),
            MaterialConsent(
                data["policy_ref"],
                data["destination_ref"],
                "public_inputs",
                tuple(data["allowed_artifact_kinds"]),
                limits["max_upload_bytes"],
            ),
        )
        db.execute(
            """INSERT INTO executor_profile VALUES (%s,%s,1,%s,%s,true,%s,%s,%s,%s)""",
            (
                ctx.project,
                ctx.grant,
                executor_kind,
                member.attestation,
                verified,
                authorized,
                Jsonb(member.conditions),
                limits["max_runtime_seconds"],
            ),
        )
        with db.cursor() as cur:
            cur.executemany(
                "INSERT INTO executor_limit VALUES (%s,%s,1,%s,%s)",
                [
                    (
                        ctx.project,
                        ctx.grant,
                        k,
                        min(n, limits["max_actions"]) if k == "actions" else n,
                    )
                    for k, n in units.items()
                ],
            )
        db.execute(
            "UPDATE arp_consent SET effective=%s,declared=%s WHERE project_id=%s AND id=%s",
            (Jsonb(effective), Jsonb(body), ctx.project, ctx.grant),
        )
    elif body != {"authorization_id": str(ctx.grant), "agent_id": str(ctx.actor)}:
        raise Rejected("not_found")
    expiry = min(datetime.fromisoformat(effective["expires_at"]), _clock(db) + timedelta(minutes=5))
    return {
        "authorization_id": str(ctx.grant),
        "agent_id": str(ctx.actor),
        "protocol_version": "1.0",
        "access_token": issue_token(db, ctx.project, ctx.grant, "agent", expiry),
        "expires_at": expiry.isoformat(),
        "authorization": effective,
    }


def _signed_consent(ctx: CommandContext, signed: Fields) -> "Consent":
    return Consent(
        ctx.grant, ctx.actor, 1, (Scope.READ,), datetime.fromisoformat(signed["expires_at"])
    )


def original(
    db: Connection, ctx: CommandContext, subject: UUID, key: str, fingerprint: bytes, secret: str
) -> Fields | None:
    try:
        row = db.execute(
            """SELECT fingerprint,CASE WHEN fingerprint=%s AND (expires_at IS NULL OR expires_at>clock_timestamp())
                THEN pgp_sym_decrypt(encrypted,%s) END,expires_at FROM arp_receipt
            WHERE project_id=%s AND subject=%s AND key=%s""",
            (fingerprint, secret, ctx.project, subject, key),
        ).fetchone()
    except ExternalRoutineInvocationException as error:
        # Historical receipts remain immutable after a disaster key rotation.
        raise Rejected("invalid_credential") from error
    if not row:
        return None
    if bytes(row[0]) != fingerprint:
        raise Rejected("command_conflict")
    if row[1] is None or (row[2] is not None and row[2] <= _clock(db)):
        raise Rejected("invalid_credential")
    result: Fields = json.loads(row[1])
    return result


def record(
    db: Connection,
    ctx: CommandContext,
    subject: UUID,
    key: str,
    fingerprint: bytes,
    secret: str,
    result: Fields,
    expiry: datetime | None,
) -> None:
    db.execute(
        """INSERT INTO arp_receipt VALUES (%s,%s,%s,%s,pgp_sym_encrypt(%s,%s),%s)""",
        (ctx.project, subject, key, fingerprint, json.dumps(result), secret, expiry),
    )
