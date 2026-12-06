"""Project admission controls for already registered executor consent."""

from dataclasses import asdict, dataclass
from typing import Any
from uuid import UUID

from psycopg import Connection, sql
from psycopg.types.json import Jsonb

from eureka.dare.domain.authority import CommandContext, Rejected
from eureka.dare.postgres import _request
from eureka.executor_limits import OFFLINE_MODEL_INPUT, OFFLINE_MODEL_RESPONSE_BYTES


def executor_admissions(db: Connection) -> sql.SQL:
    """Use registered limits on historical migrations before resource controls existed."""
    installed = db.execute("SELECT to_regclass('executor_control') IS NOT NULL").fetchone()
    if installed == (True,):
        return sql.SQL("executor_admission")
    return sql.SQL("""(
        SELECT e.*, e.online AS admission_enabled,e.max_seconds AS runtime_limit,
               coalesce((SELECT jsonb_object_agg(unit_ref,maximum) FROM executor_limit l
                  WHERE (l.project_id,l.grant_id,l.consent_version)=
                        (e.project_id,e.grant_id,e.consent_version)), '{}') AS unit_limits
        FROM executor_profile e
    )""")


_PROFILES = """
    FROM executor_admission e JOIN grant_record g USING(project_id)
    WHERE (g.id,g.consent_version)=(e.grant_id,e.consent_version) AND e.project_id=%s
    AND NOT g.pending AND g.revoked_at IS NULL AND g.expires_at>clock_timestamp()
    AND g.scopes @> ARRAY['project:read','tasks:work']
"""


@dataclass(frozen=True)
class ResourceChange:
    grant: UUID
    consent: int
    version: int
    disabled: bool
    max_seconds: int | None
    unit_limits: dict[str, int]


def profiles(db: Connection, project: UUID) -> list[dict[str, Any]]:
    # Explicit allowlist. Do not expose conditions, attestation or any private material.
    return [
        dict(
            ref=str(grant),
            consent_version=str(consent),
            kind=kind,
            verified=verified,
            authorized=authorized,
            online=online,
            disabled=disabled,
            admission_enabled=admission_enabled,
            version=str(version),
            configured_at=configured_at.isoformat() if configured_at else None,
            runtime_ceiling=max_seconds,
            runtime_limit=runtime,
            unit_ceilings={unit: str(maximum) for unit, maximum in ceilings.items()},
            unit_limits={unit: str(maximum) for unit, maximum in limits.items()},
            **(
                {
                    "model_limits": {
                        "input_items": OFFLINE_MODEL_INPUT.items,
                        "input_utf8_bytes": OFFLINE_MODEL_INPUT.utf8_bytes,
                        "response_bytes": OFFLINE_MODEL_RESPONSE_BYTES,
                    }
                }
                if kind == "project_model_offline"
                else {}
            ),
        )
        for (
            grant,
            consent,
            kind,
            verified,
            authorized,
            online,
            disabled,
            admission_enabled,
            version,
            configured_at,
            max_seconds,
            runtime,
            ceilings,
            limits,
        ) in db.execute(
            """SELECT e.grant_id,e.consent_version,e.kind,e.verified,e.authorized,
                e.online,e.disabled,e.admission_enabled,e.control_version,e.configured_at,
                e.max_seconds,e.runtime_limit,e.unit_ceilings,e.unit_limits"""
            + _PROFILES
            + " ORDER BY e.grant_id",
            (project,),
        )
    ]


def configure(db: Connection, ctx: CommandContext, change: ResourceChange) -> dict[str, str]:
    """Called under the authorized, exclusive project gate shared with new claims."""
    if (
        db.execute("SELECT 1 FROM actor WHERE id=%s AND kind='governance'", (ctx.actor,)).fetchone()
        is None
    ):
        raise Rejected("scope_denied")
    target = db.execute(
        "SELECT e.control_version,e.online,e.max_seconds,e.unit_ceilings,e.unit_limits"
        + _PROFILES
        + " AND (e.grant_id,e.consent_version)=(%s,%s)",
        (ctx.project, change.grant, change.consent),
    ).fetchone()
    if target is None:
        raise Rejected("not_found")
    request = _request(ctx, "configure_executor", asdict(change))
    identity = (ctx.project, ctx.actor, ctx.grant, ctx.consent_version, ctx.command_id)
    prior = db.execute(
        """SELECT version,request_sha256 FROM executor_control
        WHERE (project_id,actor_id,manager_grant,manager_consent,command_id)=(%s,%s,%s,%s,%s)""",
        identity,
    ).fetchone()
    if prior:
        if prior[1] != request:
            raise Rejected("command_conflict")
        return {"version": str(prior[0])}
    version, online, runtime_ceiling, ceilings, current_limits = target
    if version != change.version:
        raise Rejected("version_conflict")
    if (
        (not online and not change.disabled)
        or (
            change.max_seconds is not None
            and (runtime_ceiling is None or not 1 <= change.max_seconds <= runtime_ceiling)
        )
        or not change.unit_limits.keys() <= ceilings.keys()
        or any(not 0 <= maximum <= ceilings[unit] for unit, maximum in change.unit_limits.items())
    ):
        raise Rejected("invalid_caps")
    db.execute(
        """INSERT INTO executor_control(project_id,actor_id,manager_grant,manager_consent,command_id,
            grant_id,consent_version,version,disabled,max_seconds,unit_limits,request_sha256)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            *identity,
            change.grant,
            change.consent,
            version + 1,
            change.disabled,
            change.max_seconds,
            Jsonb({**current_limits, **change.unit_limits}),
            request,
        ),
    )
    return {"version": str(version + 1)}
