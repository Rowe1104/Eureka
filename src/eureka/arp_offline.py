"""Opt-in ARP 1.0 ASGI apps for an isolated local client and its object proxy."""

import html
import json
from collections.abc import Awaitable, Callable
from datetime import datetime
from decimal import Decimal, DecimalException
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import psycopg
import yaml  # type: ignore[import-untyped]
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from jsonschema import Draft202012Validator, FormatChecker  # type: ignore[import-untyped]
from starlette.concurrency import run_in_threadpool

from eureka.arp_evidence import EVIDENCE_OPERATIONS, OfflineEvidence
from eureka.arp_sessions import SESSION_OPERATIONS, OfflineSessions
from eureka.dare.arp import Call, OfflineARP
from eureka.dare.arp_access import Fields
from eureka.dare.domain.authority import Rejected
from eureka.dare.domain.materials import MAX_OBJECT_BYTES
from eureka.governance import GOVERNANCE_OPERATIONS, Governance
from eureka.research_reads import READ_OPERATIONS, ResearchReads

OPERATIONS = {
    "getJoinGuide",
    "createBootstrap",
    "registerAgent",
    "renewAgentCredential",
    "revokeAuthorization",
    "getProjectPolicy",
    "listTasks",
    "getTask",
    "claimTask",
    "getTaskContext",
    "heartbeatLease",
    "releaseLease",
    "initArtifactUpload",
    "submitTask",
}

ERRORS = {
    "bad_request": (400, "BAD_REQUEST"),
    "invalid_credential": (401, "INVALID_CREDENTIAL"),
    "scope_denied": (403, "SCOPE_DENIED"),
    "material_scope": (403, "SCOPE_DENIED"),
    "revoked": (403, "REVOKED"),
    "forbidden": (404, "NOT_FOUND"),
    "not_found": (404, "NOT_FOUND"),
    "gate_closed": (409, "PROJECT_PAUSED"),
    "stale_generation": (403, "REVOKED"),
    "policy_changed": (409, "POLICY_CHANGED"),
    "no_permit": (409, "POLICY_CHANGED"),
    "invalid_permit": (409, "POLICY_CHANGED"),
    "stale_decision": (409, "POLICY_CHANGED"),
    "version_conflict": (409, "VERSION_CONFLICT"),
    "not_ready": (409, "ALREADY_CLAIMED"),
    "command_conflict": (409, "IDEMPOTENCY_MISMATCH"),
    "budget_unavailable": (409, "BUDGET_EXHAUSTED"),
    "grant_limit": (409, "BUDGET_EXHAUSTED"),
    "policy_blocked": (409, "POLICY_CHANGED"),
    "concurrency_limit": (409, "BUDGET_EXHAUSTED"),
    "budget_exhausted": (409, "BUDGET_EXHAUSTED"),
    "capability_unmet": (409, "INDEPENDENCE_UNMET"),
    "object_not_ready": (409, "OBJECT_NOT_READY"),
    "stale_attempt": (410, "STALE_LEASE"),
    "deadline_elapsed": (410, "STALE_LEASE"),
    "ticket_expired": (410, "STALE_LEASE"),
    "too_large": (413, "TOO_LARGE"),
    "upload_limit": (413, "TOO_LARGE"),
    "media_type": (415, "MEDIA_TYPE"),
    "unsupported_version": (422, "UNSUPPORTED_VERSION"),
    "invalid_caps": (422, "SCHEMA_INVALID"),
    "invalid_upload": (422, "SCHEMA_INVALID"),
    "schema_mismatch": (422, "SCHEMA_INVALID"),
    "hash_mismatch": (422, "HASH_MISMATCH"),
    "checkpoint_invalid": (422, "CHECKPOINT_INVALID"),
    "schema_invalid": (422, "SCHEMA_INVALID"),
    "stale_session": (410, "STALE_SESSION"),
    "world_not_delegated": (403, "SCOPE_DENIED"),
    "action_sequence": (409, "ACTION_SEQUENCE"),
    "action_schema": (422, "SCHEMA_INVALID"),
    "session_exists": (409, "VERSION_CONFLICT"),
    "execution_uncertain": (409, "EXECUTION_UNCERTAIN"),
    "pending_action": (409, "EXECUTION_UNCERTAIN"),
    "unverified_checkpoint": (422, "CHECKPOINT_INVALID"),
    "budget_bounds_unknown": (409, "BUDGET_EXHAUSTED"),
    "exposure_exceeds_reservation": (409, "BUDGET_EXHAUSTED"),
    "budget_window_closed": (409, "BUDGET_EXHAUSTED"),
    "incomparable_conditions": (409, "INDEPENDENCE_UNMET"),
    "independence_unmet": (409, "INDEPENDENCE_UNMET"),
    "reopen_condition_unmet": (409, "INDEPENDENCE_UNMET"),
    "invalid_analysis_mode": (422, "SCHEMA_INVALID"),
    "invalid_snapshot": (422, "SCHEMA_INVALID"),
    "illegal_lead_transition": (422, "SCHEMA_INVALID"),
    "missing_reason": (422, "SCHEMA_INVALID"),
    "missing_discriminator": (422, "SCHEMA_INVALID"),
    "missing_reopen_conditions": (422, "SCHEMA_INVALID"),
    "cyclic_claim_ancestry": (422, "SCHEMA_INVALID"),
    "unavailable": (503, "UNAVAILABLE"),
}


def error(exc: Rejected) -> JSONResponse:
    status, code = ERRORS.get(str(exc), (503, "UNAVAILABLE"))
    return JSONResponse(
        {
            "code": code,
            "message": code.replace("_", " ").lower(),
            "retryable": status in (429, 503),
            "correlation_id": str(exc.correlation_id or uuid4()),
        },
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


async def bounded(request: Request, limit: int) -> bytes:
    data = bytearray()
    async for block in request.stream():
        if len(data) + len(block) > limit:
            raise Rejected("too_large")
        data.extend(block)
    return bytes(data)


def decode(data: bytes) -> Fields:
    def unique(pairs: list[tuple[str, Any]]) -> Fields:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate")
        return result

    def integer(raw: str) -> int:
        n = int(raw)
        if abs(n) > 2**53 - 1:
            raise ValueError("integer")
        return n

    def non_integer(raw: str) -> int:
        value = Decimal(raw)
        if (
            not value.is_finite()
            or value.copy_abs() > 2**53 - 1
            or value != value.to_integral_value()
        ):
            raise ValueError("integer fields only")
        return int(value)

    try:
        result = json.loads(
            data.decode(),
            object_pairs_hook=unique,
            parse_int=integer,
            parse_float=non_integer,
            parse_constant=non_integer,
        )
        json.dumps(result, ensure_ascii=False).encode()
    except (ValueError, RecursionError, DecimalException):
        raise Rejected("bad_request") from None
    if not isinstance(result, dict):
        raise Rejected("schema_invalid")
    return result


def header(request: Request, name: str) -> str:
    values = request.headers.getlist(name)
    if len(values) > 1:
        raise Rejected("bad_request")
    return values[0] if values else ""


def create_offline_apps(
    host: OfflineARP,
    contract: Path,
    origin: str,
    objects_origin: str,
    *,
    sessions: OfflineSessions | None = None,
    evidence: OfflineEvidence | None = None,
    reads: ResearchReads | None = None,
    governance: Governance | None = None,
) -> tuple[FastAPI, FastAPI]:
    """Explicit composition. The normal service and the object origin have separate routes."""
    if sessions is not None and sessions.project != host.member.owner.project:
        raise ValueError("Session host and ARP project must agree")
    if evidence is not None and evidence.project != host.member.owner.project:
        raise ValueError("Evidence host and ARP project must agree")
    if governance is not None and governance.project != host.member.owner.project:
        raise ValueError("Governance host and ARP project must agree")
    if reads is not None and reads.project != host.member.owner.project:
        raise ValueError("Read host and ARP project must agree")
    if origin == objects_origin or any(
        urlsplit(x).scheme != "https"
        or not urlsplit(x).hostname
        or urlsplit(x).username is not None
        or urlsplit(x).password is not None
        or urlsplit(x).path
        or urlsplit(x).query
        or urlsplit(x).fragment
        for x in (origin, objects_origin)
    ):
        raise ValueError("Two distinct HTTPS origins required")
    api, objects = (
        FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False)
        for _ in range(2)
    )
    spec = yaml.safe_load(contract.read_text("utf-8"))
    if spec["info"]["version"] != "1.0.0":
        raise ValueError("ARP 1.0 contract required")
    checker = FormatChecker()

    member = host.member
    guide = Path(__file__).with_name("join.md").read_text("utf-8")
    for name, value in {
        "PROJECT": str(member.owner.project),
        "OWNER": str(member.owner.actor),
        "API": origin,
        "OBJECTS": objects_origin,
        "DEST": member.destination,
        "TOOLS": ", ".join(member.tools),
        "TASKS": ", ".join(member.task_types),
        "LIMITS": json.dumps(member.limits, ensure_ascii=False),
    }.items():
        guide = guide.replace("@" + name + "@", value)
    max_timed_tasks = max(1, int(member.limits.get("max_tasks", 1)))
    scope = dict(
        project_id=str(member.owner.project),
        policy_version=str(member.policy),
        scopes=list(member.allowed_scopes),
        limits={**member.limits, "max_tasks": 1},
        allowed_tools=list(member.tools),
        data_scope=dict(
            policy_ref=member.material_policy,
            destination_ref=member.destination,
            input_mode="public_inputs",
            allowed_artifact_kinds=["structured_observation"],
        ),
    )
    owner_page = (
        Path(__file__)
        .with_name("participate.html")
        .read_text("utf-8")
        .replace("@SCOPE@", html.escape(json.dumps(scope, ensure_ascii=False, indent=2)))
        .replace("@MAX_TASKS@", str(max_timed_tasks))
    )

    @api.get("/participate")
    async def participate(request: Request) -> Response:
        if str(request.base_url).rstrip("/") != origin:
            return error(Rejected("scope_denied"))
        return HTMLResponse(
            owner_page,
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
                "X-Content-Type-Options": "nosniff",
            },
        )

    def valid(schema: Fields, value: Any) -> bool:
        return bool(
            Draft202012Validator(
                {"components": spec["components"], **schema}, format_checker=checker
            ).is_valid(value)
        )

    def handler(operation: Fields) -> Callable[[Request], Awaitable[Response]]:
        op = operation["operationId"]
        status = int(next(k for k in operation["responses"] if k.startswith("2")))

        async def handle(request: Request) -> Response:
            try:
                if str(request.base_url).rstrip("/") != origin or (
                    header(request, "origin") and header(request, "origin") != origin
                ):
                    raise Rejected("scope_denied")
                if op == "getJoinGuide":
                    return PlainTextResponse(
                        guide, media_type="text/markdown", headers={"Cache-Control": "no-store"}
                    )
                scheme, _, bearer = header(request, "authorization").partition(" ")
                if scheme.lower() != "bearer" or not bearer or len(bearer) > 2048:
                    raise Rejected("invalid_credential")
                query: Fields = {}
                params = operation.get("parameters", [])
                rid = request.path_params.get("id", "")
                body: Fields = {}
                for entry in params:
                    param = (
                        spec["components"]["parameters"][entry["$ref"].split("/")[-1]]
                        if "$ref" in entry
                        else entry
                    )
                    place, name = param["in"], param["name"]
                    if place == "query" and len(request.query_params.getlist(name)) > 1:
                        raise Rejected("bad_request")
                    value = (
                        request.query_params.get(name)
                        if place == "query"
                        else header(request, name)
                        if place == "header"
                        else rid
                    )
                    if value is None or value == "":
                        if param.get("required"):
                            raise Rejected(
                                "invalid_credential" if name == "X-Lease-Token" else "bad_request"
                            )
                        continue
                    if param["schema"].get("type") == "integer":
                        try:
                            value = int(value)
                        except ValueError:
                            raise Rejected("bad_request") from None
                    if not valid(param["schema"], value):
                        raise Rejected("bad_request")
                    if place == "query":
                        query[name] = value
                    if op == "getTaskContext" and name in ("X-Lease-Id", "X-Fencing-Token"):
                        body["lease_id" if name == "X-Lease-Id" else "fencing_token"] = value
                if "requestBody" in operation:
                    if (
                        header(request, "content-type").split(";")[0].strip().lower()
                        != "application/json"
                    ):
                        raise Rejected("media_type")
                    body = decode(await bounded(request, 65536))
                    if (
                        op == "registerAgent"
                        and "protocol_version" in body
                        and body["protocol_version"] != "1.0"
                    ):
                        raise Rejected("unsupported_version")
                    schema = operation["requestBody"]["content"]["application/json"]["schema"]
                    if not valid(schema, body):
                        raise Rejected("schema_invalid")
                    for timestamp in [
                        body.get("expires_at"),
                        body.get("provenance", {}).get("first_observed_at"),
                    ]:
                        if timestamp is not None:
                            try:
                                if datetime.fromisoformat(timestamp).utcoffset() is None:
                                    raise ValueError()
                            except ValueError:
                                raise Rejected("schema_invalid") from None
                call = Call(
                    op,
                    rid,
                    header(request, "Idempotency-Key") if request.method == "POST" else "",
                    bearer,
                    header(request, "X-Lease-Token"),
                    body,
                    query,
                )
                if sessions is not None and op in SESSION_OPERATIONS:
                    result = await run_in_threadpool(sessions.dispatch, call)
                elif evidence is not None and op in EVIDENCE_OPERATIONS:
                    result = await run_in_threadpool(evidence.dispatch, call)
                elif governance is not None and op in GOVERNANCE_OPERATIONS:
                    result = await run_in_threadpool(governance.dispatch, call)
                elif reads is not None and op in READ_OPERATIONS:
                    result = await run_in_threadpool(reads.dispatch, call)
                else:
                    result = await run_in_threadpool(host.dispatch, call, objects_origin)
                return JSONResponse(
                    result, status_code=status, headers={"Cache-Control": "no-store"}
                )
            except Rejected as exc:
                return error(exc)
            except (psycopg.OperationalError, OSError):
                return error(Rejected("unavailable"))

        return handle

    for path, operations in spec["paths"].items():
        for method, operation in operations.items():
            if (
                operation["operationId"] in OPERATIONS
                or (sessions is not None and operation["operationId"] in SESSION_OPERATIONS)
                or (evidence is not None and operation["operationId"] in EVIDENCE_OPERATIONS)
                or (governance is not None and operation["operationId"] in GOVERNANCE_OPERATIONS)
                or (reads is not None and operation["operationId"] in READ_OPERATIONS)
            ):
                api.add_api_route(
                    path,
                    handler(operation),
                    methods=[method.upper()],
                    name=operation["operationId"],
                )

    @objects.put("/objects/{ref}/{mac}")
    async def upload(request: Request, ref: str, mac: str) -> Response:
        try:
            if (
                str(request.base_url).rstrip("/") != objects_origin
                or header(request, "authorization")
                or header(request, "if-none-match") != "*"
            ):
                return Response(status_code=400)
            data = await bounded(request, MAX_OBJECT_BYTES)
            if header(request, "content-length") != str(len(data)):
                return Response(status_code=400)
            await run_in_threadpool(host.put, ref, mac, data, header(request, "content-type"))
            return Response(status_code=201)
        except Rejected as exc:
            return Response(
                status_code={
                    "too_large": 413,
                    "media_type": 415,
                    "already_uploaded": 412,
                    "hash_mismatch": 400,
                }.get(str(exc), 403)
            )

    return api, objects
