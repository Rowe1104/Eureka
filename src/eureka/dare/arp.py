"""Offline ARP composition over the DARE transaction boundary."""

import hmac
import json
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from uuid import UUID, uuid4, uuid5

from psycopg import Connection

from eureka.dare.application import DenyLedger
from eureka.dare.arp_access import (
    BoundExecution,
    Enrollment,
    Fields,
    Identity,
    authenticate,
    bootstrap,
    digest,
    identifier,
    original,
    record,
    registration,
)
from eureka.dare.arp_tasks import claim_task, page, project_task, prove, use_lease
from eureka.dare.domain.authority import Denial, DenyFact, Rejected
from eureka.dare.domain.materials import MaterialObject
from eureka.dare.materials import MaterialStore, verify
from eureka.dare.postgres import PostgresAuthority, _clock, _global, _one, _project


@dataclass(frozen=True)
class Call:
    op: str
    rid: str
    key: str
    bearer: str
    proof: str
    body: Fields
    query: Fields


class PreparedObjects(MaterialStore):
    """Only bytes/versions verified outside the database lock are available at commit."""

    def __init__(self) -> None:
        self.versions: dict[tuple[UUID, UUID, str, int, str], str] = {}
        self.inputs: dict[tuple[UUID, MaterialObject], str] = {}

    def promote(
        self, project: UUID, ticket: UUID, sha256: str, length: int, fields: dict[str, object]
    ) -> str:
        try:
            return self.versions[
                project, ticket, sha256, length, json.dumps(fields, sort_keys=True)
            ]
        except KeyError:
            raise Rejected("material_scope") from None

    def read(self, project: UUID, obj: MaterialObject) -> str:
        try:
            return self.inputs[project, obj]
        except KeyError:
            raise Rejected("material_scope") from None


class OfflineARP(PostgresAuthority):
    def __init__(
        self,
        conninfo: str,
        member: Enrollment,
        store: MaterialStore,
        ledger: DenyLedger,
        receipt_key: str,
        provenance_refs: frozenset[str],
        *,
        record_activity: bool = False,
    ) -> None:
        super().__init__(conninfo, runtime_key=("arp", receipt_key.encode()))
        if len(receipt_key) < 32 or len(member.owner_token_digest) != 32:
            raise ValueError("Offline host requires independent secret keys")
        self.member = member
        self.store = store
        self.ledger = ledger
        self.key = receipt_key
        self.refs = provenance_refs
        self.record_activity = record_activity

    def _access(self, db: "Connection", call: Call) -> tuple[Identity, UUID, bytes, Fields | None]:
        member = self.member
        # Stable kernel command ID with no exposure of the client key.
        who = authenticate(
            db, member, call.bearer, uuid5(member.owner.project, call.key) if call.key else uuid4()
        )
        op = call.op
        kinds = {
            "createBootstrap": {"owner"},
            "registerAgent": {"bootstrap"},
            "revokeAuthorization": {"owner", "agent"},
            "getProjectPolicy": {"owner", "agent"},
        }
        if who.kind not in kinds.get(op, {"agent"}):
            raise Rejected("scope_denied")
        project = _project(db, member.owner.project)
        if op == "getProjectPolicy" and _global(db).state != "open":
            raise Rejected("gate_closed")
        if op not in ("revokeAuthorization", "getProjectPolicy"):
            if _global(db).state != "open" or project.state != "open":
                raise Rejected("gate_closed")
            if project.policy_id != member.policy:
                raise Rejected("policy_changed")
        if op in (
            "getTask",
            "listTasks",
            "claimTask",
            "getTaskContext",
            "heartbeatLease",
            "releaseLease",
            "initArtifactUpload",
            "submitTask",
        ):
            required = "tasks:read" if op in ("getTask", "listTasks") else "tasks:work"
            if required not in who.consent["scopes"]:
                raise Rejected("scope_denied")
        if op == "getProjectPolicy" and call.rid != str(who.ctx.project):
            raise Rejected("not_found")
        if op == "revokeAuthorization" and who.kind == "agent" and call.rid != str(who.ctx.grant):
            raise Rejected("not_found")
        subject = who.ctx.grant if who.kind == "bootstrap" else who.ctx.actor
        fingerprint = digest(
            json.dumps(
                [
                    str(who.ctx.project),
                    str(who.ctx.grant),
                    op,
                    call.rid,
                    call.body,
                    digest(call.proof).hex(),
                ],
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
        )
        prior = (
            original(db, who.ctx, subject, call.key, fingerprint, self.key) if call.key else None
        )
        if prior is not None and op == "createBootstrap":
            # A historical response may contain a credential, so recheck its grant.
            authenticate(db, member, prior["bootstrap_token"], uuid4())
        return who, subject, fingerprint, prior

    def _prepare(self, call: Call) -> PreparedObjects:
        prepared = PreparedObjects()
        with self._transaction(self.member.owner.project, None) as db:
            who, _, _, prior = self._access(db, call)
            if prior is not None:
                return prepared
            binding = call.body.get("binding", call.body)
            attempt, workflow, task, version = prove(db, who, binding, call.proof)
            if call.rid != str(task):
                raise Rejected("not_found")
            kernel = BoundExecution(db, self.store)
            ctx = replace(who.ctx, expected_version=version)
            with kernel._live(ctx, workflow, task, attempt):
                if call.op == "getTaskContext":
                    _, items = kernel._manifest(ctx, workflow, task, attempt)
                    tickets = []
                else:
                    items = ()
                    tickets = [
                        (ref, kernel._ticket(db, ctx, task, attempt, ref))
                        for ref in (identifier(k) for k in call.body["artifact_refs"])
                    ]
        for obj in items:
            prepared.inputs[ctx.project, obj] = self.store.read(ctx.project, obj)
        for ref, (sha, size, material, _expiry) in tickets:
            prepared.versions[
                ctx.project, ref, sha, size, json.dumps(material.fields, sort_keys=True)
            ] = self.store.promote(ctx.project, ref, sha, size, material.fields)
        return prepared

    def dispatch(self, call: Call, objects_origin: str) -> Fields:
        if call.op in ("releaseLease", "revokeAuthorization", "submitTask"):
            allowed = {
                "releaseLease": {"user_stop", "cannot_complete", "USER_EXIT"},
                "revokeAuthorization": {"user_stop", "withdraw", "USER_EXIT"},
                "submitTask": {
                    "completed",
                    "observed",
                    "negative",
                    "inconclusive",
                    "execution_failed",
                    "incomplete",
                },
            }
            if call.body["reason"] not in allowed[call.op]:
                raise Rejected("material_scope")
        if call.op == "submitTask":
            values = call.body["provenance"]
            if (
                any(
                    v not in self.refs
                    for k, v in values.items()
                    if k not in ("kind", "shared_conditions", "first_observed_at")
                )
                or set(values["shared_conditions"]) - self.refs
            ):
                raise Rejected("material_scope")
        store = self._prepare(call) if call.op in ("submitTask", "getTaskContext") else self.store
        with self._transaction(self.member.owner.project, None) as db:
            who, subject, fingerprint, prior = self._access(db, call)
            ctx = who.ctx
            kernel = BoundExecution(db, store)
            if prior is not None and call.op != "revokeAuthorization":
                return prior
            if call.op == "revokeAuthorization":
                target = identifier(call.rid)
                row = db.execute(
                    """SELECT g.row_version,c.owner_id,g.revoked_at FROM grant_record g JOIN arp_consent c
                    ON (c.project_id,c.id)=(g.project_id,g.id) WHERE g.project_id=%s AND g.id=%s""",
                    (ctx.project, target),
                ).fetchone()
                if not row or (who.kind == "owner" and row[1] != ctx.actor):
                    raise Rejected("not_found")
                if row[2] is not None:
                    return {"authorization_id": str(target), "revoked_at": row[2].isoformat()}
                if prior:
                    fact = kernel.pending_fact(ctx.project, identifier(prior["denial"]))
                else:
                    pending = db.execute(
                        """SELECT id FROM deny_pending WHERE project_id=%s AND target_grant=%s
                                         AND kind='revoke'""",
                        (ctx.project, target),
                    ).fetchone()
                    fact = (
                        kernel.pending_fact(ctx.project, pending[0])
                        if pending
                        else kernel.begin_denial(
                            replace(ctx, expected_version=row[0]), Denial.REVOKE, target
                        )
                    )
                    record(
                        db,
                        ctx,
                        subject,
                        call.key,
                        fingerprint,
                        self.key,
                        {"denial": str(fact.id)},
                        None,
                    )
            else:
                result = self._run(kernel, who, call, objects_origin)
                if who.expires <= _clock(db):
                    raise Rejected("invalid_credential")
                if call.key:
                    expiry = None
                    if call.op in ("registerAgent", "createBootstrap", "renewAgentCredential"):
                        expiry = min(datetime.fromisoformat(result["expires_at"]), who.expires)
                        if call.op == "registerAgent":
                            expiry = min(expiry, _clock(db) + timedelta(seconds=30))
                    record(db, ctx, subject, call.key, fingerprint, self.key, result, expiry)
                if self.record_activity and who.kind == "agent":
                    db.execute(
                        """UPDATE arp_consent SET last_activity_at=clock_timestamp()
                           WHERE (project_id,id)=(%s,%s) AND
                           (last_activity_at IS NULL OR last_activity_at <= clock_timestamp()-interval '1 second')""",
                        (ctx.project, ctx.grant),
                    )
                return result
        return self._finish_denial(fact)

    def _finish_denial(self, fact: DenyFact) -> Fields:
        receipt = self.ledger.append_and_verify(fact)
        self.confirm_denial(fact, receipt)
        with self._transaction(fact.project, None) as db:
            (revoked,) = _one(
                db.execute(
                    "SELECT revoked_at FROM grant_record WHERE project_id=%s AND id=%s",
                    (fact.project, fact.target),
                )
            )
        return {"authorization_id": str(fact.target), "revoked_at": revoked.isoformat()}

    def _run(
        self, kernel: BoundExecution, who: Identity, call: Call, objects_origin: str
    ) -> Fields:
        op, db, member, ctx = call.op, kernel.db, self.member, who.ctx
        if op == "createBootstrap":
            return bootstrap(db, member, who, call.body)
        if op in ("registerAgent", "renewAgentCredential"):
            return registration(db, member, who, call.body)
        if op == "getProjectPolicy":
            project = _project(db, ctx.project)
            (version,) = _one(
                db.execute(
                    "SELECT version FROM policy_version WHERE project_id=%s AND id=%s",
                    (ctx.project, project.policy_id),
                )
            )
            if project.policy_id != member.policy:
                raise Rejected("policy_changed")
            return dict(
                project_id=str(ctx.project),
                policy_version=str(project.policy_id),
                protocol_versions=["1.0"],
                allowed_task_types=list(member.task_types),
                permitted_tools=who.consent.get("allowed_tools", list(member.tools)),
                pause_state="active"
                if project.state == _global(db).state == "open"
                else "emergency",
                row_version=version,
                max_lease_seconds=30,
                max_session_seconds=1,
                limits=who.consent.get("limits", member.limits),
                max_children=0,
                max_spawn_depth=0,
                upload_media_types=["application/json"],
            )
        if op == "listTasks":
            tasks = []
            if "tasks:work" in who.consent["scopes"]:
                for offer in kernel.list_tasks(ctx):
                    try:
                        item = project_task(db, member, who, offer)
                    except Rejected as exc:
                        if str(exc) == "not_found":
                            continue
                        raise
                    if (
                        not call.query.get("capability")
                        or call.query["capability"] in item["required_capabilities"]
                    ):
                        tasks.append(item)
            return page(tasks, call.query, str(ctx.project) + str(ctx.grant), self.key)
        if op == "getTask":
            return project_task(db, member, who, kernel.get_task(ctx, identifier(call.rid)))
        if op == "claimTask":
            return claim_task(kernel, member, who, identifier(call.rid), call.body)
        return use_lease(
            kernel, who, op, call.rid, call.body, call.proof, call.query, self.key, objects_origin
        )

    def put(self, ref: str, mac: str, data: bytes, media_type: str) -> None:
        project = self.member.owner.project
        ticket = identifier(ref)
        expected = hmac.digest(
            self.key.encode(), f"object/{project}/{ticket}".encode(), "sha256"
        ).hex()
        if not hmac.compare_digest(expected.encode(), mac.encode()):
            raise Rejected("not_found")
        with self._transaction(project, None) as db:
            row = db.execute(
                """SELECT t.sha256,t.byte_length FROM upload_ticket t
                JOIN run r ON (r.project_id,r.id)=(t.project_id,t.run_id)
                JOIN lease l ON (l.project_id,l.id)=(r.project_id,r.lease_id)
                JOIN grant_record g ON (g.project_id,g.id)=(l.project_id,l.grant_id)
                JOIN project p ON p.id=t.project_id JOIN global_gate gg ON gg.singleton
                WHERE t.project_id=%s AND t.id=%s AND least(t.expires_at,l.expires_at,g.expires_at)>clock_timestamp()
                AND l.closed_at IS NULL AND NOT g.pending AND g.revoked_at IS NULL AND p.state='open' AND gg.state='open'
                AND gg.generation=l.global_generation AND p.generation=l.project_generation""",
                (project, ticket),
            ).fetchone()
            if not row:
                raise Rejected("stale_attempt")
            if media_type != "application/json":
                raise Rejected("media_type")
            verify(data, *row)
        self.store.stage(project, ticket, data)
