"""Project-scoped ARP projections for ordinary pilot work."""

import hmac
import json
import secrets
from dataclasses import asdict, replace
from uuid import UUID

from psycopg import Connection

from eureka.dare.arp_access import BoundExecution, Enrollment, Fields, Identity, digest, identifier
from eureka.dare.domain.authority import Rejected
from eureka.dare.domain.execution import Attempt, TaskOffer
from eureka.dare.domain.materials import Upload
from eureka.dare.domain.workflow import TaskState, task_transition
from eureka.dare.postgres import _event, _grants, _one
from eureka.dare.postgres_materials import live_attempt, material_policy


def project_task(db: Connection, member: Enrollment, who: Identity, offer: TaskOffer) -> Fields:
    ctx, task = who.ctx, offer.task_id
    state, revision, pkg, schema, kind, required = _one(
        db.execute(
            """SELECT t.state,t.revision,i.package,
        m.schema_id,s.kind,p.required FROM task t JOIN execution_plan p ON (p.project_id,p.task_id)=(t.project_id,t.id)
        JOIN research_intent i ON (i.project_id,i.id)=(p.project_id,p.intent_ref)
        JOIN task_material m ON (m.project_id,m.task_id)=(t.project_id,t.id)
        JOIN material_schema s ON (s.project_id,s.id)=(m.project_id,m.schema_id)
        WHERE t.project_id=%s AND t.id=%s AND NOT t.formal""",
            (ctx.project, task),
        )
    )
    if pkg["task_type"] not in member.task_types:
        raise Rejected("not_found")
    resource = {**asdict(offer.resources), "as_of": offer.resources.as_of.isoformat()}
    latest = db.execute(
        """SELECT c.event_id FROM receipt c JOIN run r ON
        (r.project_id,r.id)=(c.project_id,c.run_id) JOIN lease l ON (l.project_id,l.id)=(r.project_id,r.lease_id)
        JOIN domain_event e ON (e.project_id,e.id)=(c.project_id,c.event_id)
        WHERE c.project_id=%s AND l.task_id=%s AND l.grant_id=%s
        AND e.event_type<>'Task.Claimed' ORDER BY e.occurred_at DESC LIMIT 1""",
        (ctx.project, task, ctx.grant),
    ).fetchone()
    deps = db.execute(
        """SELECT d.predecessor FROM dependency d JOIN executor_offer o
        ON (o.project_id,o.task_id)=(d.project_id,d.predecessor) WHERE d.project_id=%s AND d.successor=%s
        AND d.revision=%s AND o.grant_id=%s AND o.consent_version=%s ORDER BY d.predecessor""",
        (ctx.project, task, revision, ctx.grant, ctx.consent_version),
    )
    return dict(
        task_id=str(task),
        project_id=str(ctx.project),
        workflow_revision=str(revision),
        policy_version=str(offer.policy_version),
        row_version=offer.row_version,
        state=state,
        phase="pilot",
        question=pkg["question"],
        task_type=pkg["task_type"],
        output_schema_ref=str(schema),
        required_capabilities=required,
        allowed_tools=sorted(set(who.consent["allowed_tools"]) & set(pkg["allowed_tools"])),
        required_data_scope={**who.consent["data_scope"], "allowed_artifact_kinds": [kind]},
        dependency_refs=[str(r[0]) for r in deps],
        prior_failure_refs=[],
        keep_conditions=pkg["keep_conditions"],
        independent_conditions=pkg["independent_conditions"],
        delivery=pkg["delivery"],
        validation=pkg["verification"],
        lease_required_for_context=True,
        resources=resource,
        **({"last_receipt_id": str(latest[0])} if latest else {}),
    )


def page(items: list[Fields], query: Fields, partition: str, secret: str) -> Fields:
    # Reconstruct the same snapshot or explicitly invalidate the caller's cursor.
    stable = [
        {**i, "resources": {k: v for k, v in i["resources"].items() if k != "as_of"}}
        if "resources" in i
        else i
        for i in items
    ]
    snapshot = digest(json.dumps([partition, query.get("capability"), stable], sort_keys=True))

    def cursor(offset: int) -> str:
        mac = hmac.digest(secret.encode(), snapshot + str(offset).encode(), "sha256").hex()
        return f"{offset}.{mac}"

    start = 0
    if token := query.get("cursor"):
        try:
            start = int(token.split(".", 1)[0])
        except ValueError:
            raise Rejected("version_conflict") from None
        if not 0 <= start < len(items) or not hmac.compare_digest(
            token.encode(), cursor(start).encode()
        ):
            raise Rejected("version_conflict")
    end = start + query.get("limit", 20)
    return {"items": items[start:end], **({"next_cursor": cursor(end)} if end < len(items) else {})}


def prove(
    db: Connection, who: Identity, binding: Fields, proof: str
) -> tuple[Attempt, UUID, UUID, int]:
    ctx = who.ctx
    row = db.execute(
        """SELECT l.task_id,t.workflow_id,t.row_version,r.id,l.generation,a.secret_hash
        FROM lease l JOIN arp_attempt a ON (a.project_id,a.lease_id)=(l.project_id,l.id)
        JOIN run r ON (r.project_id,r.lease_id)=(l.project_id,l.id)
        JOIN task t ON (t.project_id,t.id)=(l.project_id,l.task_id)
        WHERE l.project_id=%s AND l.id=%s AND l.grant_id=%s AND l.actor_id=%s""",
        (ctx.project, identifier(binding["lease_id"]), ctx.grant, ctx.actor),
    ).fetchone()
    if not row:
        raise Rejected("not_found")
    task, workflow, version, run, generation, stored = row
    if not hmac.compare_digest(bytes(stored), digest(proof)):
        raise Rejected("scope_denied")
    if binding.get("run_id", str(run)) != str(run) or generation != binding["fencing_token"]:
        raise Rejected("stale_attempt")
    return Attempt(identifier(binding["lease_id"]), run, generation), workflow, task, version


def lease_view(db: Connection, who: Identity, task: UUID, attempt: Attempt, secret: str) -> Fields:
    (expires,) = _one(
        db.execute(
            "SELECT expires_at FROM lease WHERE project_id=%s AND id=%s",
            (who.ctx.project, attempt.lease),
        )
    )
    items = db.execute(
        "SELECT artifact_id FROM context_item WHERE project_id=%s AND run_id=%s ORDER BY position",
        (who.ctx.project, attempt.run),
    )
    return dict(
        binding={
            "lease_id": str(attempt.lease),
            "run_id": str(attempt.run),
            "fencing_token": attempt.generation,
        },
        expires_at=expires.isoformat(),
        task_id=str(task),
        context_ref=str(attempt.run),
        reservation_id=str(attempt.run),
        input_refs=[str(k) for (k,) in items],
        phase="pilot",
        lease_token=secret,
    )


def claim_task(
    kernel: BoundExecution, member: Enrollment, who: Identity, task: UUID, body: Fields
) -> Fields:
    db, ctx = kernel.db, who.ctx
    offer = kernel.get_task(ctx, task)
    projection = project_task(db, member, who, offer)
    if str(offer.policy_version) != body["policy_version"]:
        raise Rejected("policy_changed")
    if offer.row_version != body["expected_version"]:
        raise Rejected("version_conflict")
    if not offer.claim:
        raise Rejected(offer.resources.reason_code)
    if not projection["resources"]["claimable"]:
        raise Rejected("policy_changed")
    limits = who.consent["limits"]
    (total, active) = _one(
        db.execute(
            "SELECT count(*),count(*) FILTER (WHERE closed_at IS NULL) FROM lease WHERE project_id=%s AND grant_id=%s",
            (ctx.project, ctx.grant),
        )
    )
    if total >= limits["max_tasks"]:
        raise Rejected("grant_limit")
    if active >= limits["max_concurrent_tasks"]:
        raise Rejected("concurrency_limit")
    result = kernel.claim(replace(ctx, expected_version=offer.row_version), offer.claim)
    secret = secrets.token_urlsafe(32)
    db.execute(
        "INSERT INTO arp_attempt VALUES (%s,%s,%s,%s)",
        (ctx.project, result.attempt.lease, digest(secret), result.expires_at),
    )
    db.execute(
        "UPDATE lease SET expires_at=least(expires_at,clock_timestamp()+interval '30 seconds') WHERE project_id=%s AND id=%s",
        (ctx.project, result.attempt.lease),
    )
    return lease_view(db, who, task, result.attempt, secret)


def use_lease(
    kernel: BoundExecution,
    who: Identity,
    op: str,
    rid: str,
    body: Fields,
    proof: str,
    query: Fields,
    signing: str,
    objects_origin: str,
) -> Fields:
    db = kernel.db
    binding = body.get("binding", body)
    attempt, workflow, task, version = prove(db, who, binding, proof)
    ctx = replace(who.ctx, expected_version=version)
    if rid and rid != str(attempt.lease if op in ("heartbeatLease", "releaseLease") else task):
        raise Rejected("not_found")
    if body.get("task_id", str(task)) != str(task):
        raise Rejected("not_found")
    policy = kernel.current_policy(ctx)
    live = live_attempt(db, ctx, policy, _grants(db, ctx)[ctx.grant], workflow, task, attempt)
    if op == "getTaskContext":
        issued = kernel.context(ctx, workflow, task, attempt)
        context: Fields = {
            "manifest_digest": issued.manifest_digest,
            "context_ref": str(issued.context_ref),
            "task_id": str(task),
            "run_id": str(attempt.run),
            "items": [
                {**asdict(i), "ref": str(i.ref), "schema_ref": str(i.schema_ref)}
                for i in issued.items
            ],
        }
        items = context.pop("items")
        result = page(items, query, str(ctx.grant) + str(attempt.run), signing)
        return {**context, **result, "truncated": "next_cursor" in result}
    if op == "heartbeatLease":
        if live.state == TaskState.LEASED:
            rule = task_transition(live.state, "start_run", {"live_lease", "fence"})
            db.execute(
                "UPDATE task SET state=%s,row_version=row_version+1 WHERE project_id=%s AND id=%s",
                (rule.target, ctx.project, task),
            )
            db.execute(
                "UPDATE run SET state='running' WHERE project_id=%s AND id=%s",
                (ctx.project, attempt.run),
            )
            _event(
                db,
                ctx,
                event_type=rule.event,
                aggregate="task",
                entity=task,
                version=version + 1,
                policy=policy,
                payload={"run": attempt.run},
            )
        changed = db.execute(
            """UPDATE lease l SET expires_at=least(a.deadline,clock_timestamp()+interval '30 seconds')
            FROM arp_attempt a WHERE (a.project_id,a.lease_id)=(l.project_id,l.id) AND l.project_id=%s AND l.id=%s
            AND l.expires_at>clock_timestamp()""",
            (ctx.project, attempt.lease),
        ).rowcount
        if not changed:
            raise Rejected("stale_attempt")
        return lease_view(db, who, task, attempt, proof)
    if op == "initArtifactUpload":
        spec = Upload(
            body["artifact_kind"],
            body["destination_ref"],
            identifier(body["schema_ref"]),
            body["sha256"],
            body["byte_length"],
            body["media_type"],
        )
        ticket = kernel.init_upload(ctx, workflow, task, attempt, spec)
        (end,) = _one(
            db.execute(
                "SELECT expires_at FROM upload_ticket WHERE project_id=%s AND id=%s",
                (ctx.project, ticket),
            )
        )
        mac = hmac.digest(
            signing.encode(), f"object/{ctx.project}/{ticket}".encode(), "sha256"
        ).hex()
        return dict(
            artifact_ref=str(ticket),
            upload_url=f"{objects_origin}/objects/{ticket}/{mac}",
            method="PUT",
            content_type=spec.media_type,
            byte_length=spec.length,
            expires_at=end.isoformat(),
        )
    if op == "releaseLease":
        if "checkpoint_ref" in body:
            raise Rejected("checkpoint_invalid")
        event = kernel.release(ctx, workflow, task, attempt, reason=body["reason"])
    else:
        material = material_policy(db, ctx, task)
        if body["output_schema_ref"] != str(material.schema):
            raise Rejected("material_scope")
        refs = tuple(identifier(ref) for ref in body["artifact_refs"])
        if len(set(refs)) != len(refs):
            raise Rejected("invalid_upload")
        event = kernel.submit_report(
            ctx, workflow, task, attempt, refs, body["outcome"], body["reason"], body["provenance"]
        )
    state, committed, rv = _one(
        db.execute(
            """SELECT t.state,e.occurred_at,e.aggregate_version FROM domain_event e
        JOIN task t ON (t.project_id,t.id)=(e.project_id,e.aggregate_id) WHERE e.project_id=%s AND e.id=%s""",
            (ctx.project, event),
        )
    )
    return dict(
        receipt_id=str(event),
        task_id=str(task),
        run_id=str(attempt.run),
        state=state,
        committed_at=committed.isoformat(),
        row_version=rv,
    )
