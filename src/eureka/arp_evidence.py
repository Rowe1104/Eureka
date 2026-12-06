"""Offline ARP 1.0 adapter for DEV-016 evidence endpoints (judgments, knowledge, records)."""

import json
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4, uuid5

from psycopg import Connection

from eureka.arp_sessions import OfflineSessions, RunDelegation
from eureka.dare.arp import Call
from eureka.dare.arp_access import (
    Enrollment,
    Fields,
    authenticate,
    digest,
    identifier,
    original,
)
from eureka.dare.arp_tasks import page
from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.domain.claims import (
    AnalysisMode,
    Assessment,
    JudgmentDisposition,
    JudgmentSpec,
)
from eureka.dare.postgres import (
    PostgresAuthority,
    _authorize,
    _clock,
    _fence,
    _global,
    _grants,
    _project,
    _retry_contention,
)
from eureka.dare.postgres_claims import PostgresClaims

EVIDENCE_OPERATIONS = {
    "appendJudgment",
    "listJudgments",
    "queryKnowledge",
    "getAuthorizedRecord",
}


@dataclass(frozen=True)
class StaffCredential:
    """Trusted deployment credential for a staff/evidence-service principal in one project."""

    ctx: CommandContext
    token_digest: bytes
    scopes: frozenset[str]
    expires_at: datetime
    budget_scope_refs: frozenset[UUID] | None = None


class OfflineEvidence(PostgresAuthority):
    """Project-scoped ARP 1.0 evidence adapter over DARE PostgresClaims transactions."""

    def __init__(
        self,
        conninfo: str,
        project: UUID,
        receipt_key: str,
        staff: tuple[StaffCredential, ...],
        *,
        member: Enrollment | None = None,
        sessions: OfflineSessions | None = None,
    ) -> None:
        super().__init__(conninfo, runtime_key=("evidence", receipt_key.encode()))
        self.project = project
        self._db = conninfo
        self._key = receipt_key
        self._member = member
        self._sessions = sessions
        self._staff = {cred.token_digest: cred for cred in staff}
        if (
            len(receipt_key) < 32
            or len(self._staff) != len(staff)
            or any(
                cred.ctx.project != project
                or cred.expires_at.utcoffset() is None
                or len(cred.token_digest) != 32
                for cred in staff
            )
        ):
            raise ValueError("Invalid offline evidence host configuration")
        if member is not None and member.owner.project != project:
            raise ValueError("Evidence host and ARP enrollment project must agree")
        if sessions is not None and sessions.project != project:
            raise ValueError("Evidence host and session host project must agree")
        self._claims = PostgresClaims(conninfo)

    def _authenticate(
        self, db: Connection, call: Call
    ) -> tuple[
        Literal["staff", "agent", "executor"],
        CommandContext,
        frozenset[str],
        datetime,
        RunDelegation | None,
    ]:
        material = digest(call.bearer)
        cmd_id = uuid5(self.project, call.key) if call.key else uuid4()
        now = _clock(db)

        if cred := self._staff.get(material):
            gate, project = _global(db), _project(db, self.project)
            if cred.expires_at <= now:
                raise Rejected("invalid_credential")
            ctx = replace(cred.ctx, command_id=cmd_id, correlation_id=uuid4())
            grant = _grants(db, ctx)[ctx.grant]
            if grant.pending or grant.revoked_at is not None or grant.expires_at <= now:
                raise Rejected("revoked")
            try:
                _fence(ctx, gate, project)
            except Rejected:
                raise Rejected("revoked") from None
            _authorize(db, ctx, grant, Scope.READ)
            if gate.state != "open" or project.state != "open":
                raise Rejected("gate_closed")
            effective_scopes = cred.scopes & frozenset(grant.scopes)
            return "staff", ctx, effective_scopes, min(cred.expires_at, grant.expires_at), None

        if self._sessions is not None and (delegation := self._sessions._executors.get(material)):
            gate, project = _global(db), _project(db, self.project)
            if delegation.expires_at <= now:
                raise Rejected("invalid_credential")
            ctx = replace(delegation.ctx, command_id=cmd_id, correlation_id=uuid4())
            grant = _grants(db, ctx)[ctx.grant]
            if grant.pending or grant.revoked_at is not None or grant.expires_at <= now:
                raise Rejected("revoked")
            try:
                _fence(ctx, gate, project)
            except Rejected:
                raise Rejected("revoked") from None
            _authorize(db, ctx, grant, Scope.READ)
            if gate.state != "open" or project.state != "open":
                raise Rejected("gate_closed")
            if Scope.SESSIONS_MANAGE not in grant.scopes:
                raise Rejected("scope_denied")
            live_run = db.execute(
                """SELECT 1 FROM lease l
                JOIN run r ON (r.project_id,r.lease_id)=(l.project_id,l.id)
                JOIN task t ON (t.project_id,t.id)=(l.project_id,l.task_id)
                WHERE l.project_id=%s AND l.task_id=%s AND l.id=%s AND r.id=%s
                  AND l.generation=%s AND t.generation=%s
                  AND l.grant_id=%s AND l.actor_id=%s AND l.consent_version=%s
                  AND l.global_generation=%s AND l.project_generation=%s
                  AND l.closed_at IS NULL AND l.expires_at > clock_timestamp()
                  AND r.state IN ('allocated','running')""",
                (
                    ctx.project,
                    delegation.task,
                    delegation.attempt.lease,
                    delegation.attempt.run,
                    delegation.attempt.generation,
                    delegation.attempt.generation,
                    ctx.grant,
                    ctx.actor,
                    ctx.consent_version,
                    ctx.global_generation,
                    ctx.project_generation,
                ),
            ).fetchone()
            if live_run is None:
                raise Rejected("stale_attempt")
            return (
                "executor",
                ctx,
                frozenset(grant.scopes),
                min(delegation.expires_at, grant.expires_at),
                delegation,
            )

        if self._member is not None:
            # Avoid acquiring FOR SHARE before arp_access.authenticate() acquires FOR UPDATE.
            who = authenticate(db, self._member, call.bearer, cmd_id)
            if who.kind != "agent":
                raise Rejected("scope_denied")
            gate = _global(db)
            proj_row = db.execute(
                "SELECT state FROM project WHERE id=%s", (self.project,)
            ).fetchone()
            if gate.state != "open" or proj_row is None or proj_row[0] != "open":
                raise Rejected("gate_closed")
            scopes = frozenset(who.consent.get("scopes", ()))
            return "agent", who.ctx, scopes, who.expires, None

        raise Rejected("invalid_credential")

    @_retry_contention
    def _preflight(
        self, call: Call
    ) -> tuple[
        Literal["staff", "agent", "executor"],
        CommandContext,
        frozenset[str],
        datetime,
        RunDelegation | None,
        Fields | None,
        bytes | None,
    ]:
        op = call.op
        with self._transaction(self.project, None) as db:
            role, ctx, scopes, expires, delegation = self._authenticate(db, call)
            if op == "appendJudgment":
                if role != "staff" or Scope.JUDGMENT_APPEND not in scopes:
                    raise Rejected("scope_denied")
                fingerprint = digest(
                    json.dumps(
                        [str(ctx.project), str(ctx.grant), op, call.body],
                        sort_keys=True,
                        separators=(",", ":"),
                        ensure_ascii=False,
                    )
                )
                prior = original(db, ctx, ctx.actor, call.key, fingerprint, self._key)
                if prior is not None:
                    return role, ctx, scopes, expires, delegation, prior, fingerprint
                return role, ctx, scopes, expires, delegation, None, fingerprint
            if op in ("listJudgments", "queryKnowledge"):
                if role not in ("staff", "agent") or Scope.RESEARCH_READ not in scopes:
                    raise Rejected("scope_denied")
                return role, ctx, scopes, expires, delegation, None, None
            if op == "getAuthorizedRecord":
                if role == "staff" and Scope.RESEARCH_READ not in scopes:
                    raise Rejected("scope_denied")
                return role, ctx, scopes, expires, delegation, None, None
            raise Rejected("not_found")

    def dispatch(self, call: Call) -> Fields:
        op = call.op
        role, ctx, scopes, expires, delegation, prior, fingerprint = self._preflight(call)
        if prior is not None:
            return prior

        if op == "appendJudgment":
            assert fingerprint is not None
            body = call.body
            prev_raw = body.get("previous_judgment_ref")
            spec = JudgmentSpec(
                claim_ref=identifier(body["claim_ref"]),
                analysis_ref=identifier(body["analysis_ref"]),
                snapshot_ref=identifier(body["snapshot_ref"]),
                criteria_ref=body["criteria_ref"],
                source_refs=tuple(identifier(ref) for ref in body["source_refs"]),
                base_version=int(body["base_version"]),
                previous_judgment_ref=identifier(prev_raw) if prev_raw is not None else None,
                assessment=Assessment(body["assessment"]),
                disposition=JudgmentDisposition(body["disposition"]),
                analysis_mode=AnalysisMode(body["analysis_mode"]),
                reason=body["reason"],
                alternative=body["alternative"],
                next_question=body["next_question"],
                scope=body["scope"],
                independent_units=int(body["independent_units"]),
                unit_definition_ref=body["unit_definition_ref"],
                cost_units=int(body["cost_units"]),
                missing_conditions=tuple(body["missing_conditions"]),
            )
            judgment = self._claims.append_judgment(ctx, spec)
            result = judgment.to_arp()
            with self._transaction(self.project, ctx.actor) as db:
                if expires <= _clock(db):
                    raise Rejected("invalid_credential")
                db.execute(
                    """INSERT INTO arp_receipt VALUES (%s,%s,%s,%s,pgp_sym_encrypt(%s,%s),NULL)
                    ON CONFLICT(project_id,subject,key) DO NOTHING""",
                    (
                        ctx.project,
                        ctx.actor,
                        call.key,
                        fingerprint,
                        json.dumps(result),
                        self._key,
                    ),
                )
                saved = original(db, ctx, ctx.actor, call.key, fingerprint, self._key)
                if saved is not None:
                    return saved
            return result

        if op == "listJudgments":
            disp_filter = (
                JudgmentDisposition(call.query["disposition"])
                if "disposition" in call.query
                else None
            )
            claim_raw = call.query.get("claim_ref")
            claim_filter: UUID | None = None
            invalid_filter = False
            if claim_raw is not None:
                try:
                    claim_filter = UUID(claim_raw)
                except ValueError:
                    invalid_filter = True
            items = (
                []
                if invalid_filter
                else [
                    j.to_arp()
                    for j in self._claims.list_judgments(
                        ctx,
                        claim_id=claim_filter,
                        disposition=disp_filter,
                        include_restricted=(role == "staff"),
                    )
                ]
            )
            partition = "|".join(
                (
                    str(ctx.project),
                    str(ctx.actor),
                    str(ctx.grant),
                    role,
                    str(claim_raw or ""),
                    str(disp_filter or ""),
                )
            )
            return page(items, call.query, partition, self._key)

        if op == "queryKnowledge":
            return self._query_knowledge(ctx, role, call.query)

        rid = identifier(call.rid)
        rec = self._claims.get_record(
            ctx,
            rid,
            role=role,
            delegated_run=delegation.attempt.run if delegation is not None else None,
            has_research_read=Scope.RESEARCH_READ in scopes,
        )
        return rec.to_arp()

    def browser_knowledge(self, bearer: str, query: Fields) -> Fields:
        role, ctx, *_ = self._preflight(Call("queryKnowledge", "", "", bearer, "", {}, query))
        if role != "staff":
            raise Rejected("scope_denied")
        return self._query_knowledge(ctx, role, query)

    def _query_knowledge(self, ctx: CommandContext, role: str, query: Fields) -> Fields:
        claim_raw = query.get("claim_ref")
        source_raw = query.get("source_ref")
        claim_filter = None
        source_filter: UUID | None = None
        invalid_filter = False
        for raw, is_claim in ((claim_raw, True), (source_raw, False)):
            if raw is not None:
                try:
                    parsed = UUID(raw)
                except ValueError:
                    invalid_filter = True
                else:
                    if is_claim:
                        claim_filter = parsed
                    else:
                        source_filter = parsed
        items = (
            []
            if invalid_filter
            else [
                k.to_arp()
                for k in self._claims.query_knowledge(
                    ctx,
                    claim_id=claim_filter,
                    source_ref=source_filter,
                    include_restricted=(role == "staff"),
                )
            ]
        )
        partition = "|".join(
            (
                str(ctx.project),
                str(ctx.actor),
                str(ctx.grant),
                role,
                str(claim_raw or ""),
                str(source_raw or ""),
            )
        )
        return page(items, query, partition, self._key)
