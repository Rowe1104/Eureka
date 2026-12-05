"""Private, single-transaction claim and submission guard. No transport is wired."""

from dataclasses import asdict, replace
from typing import Any
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.types.json import Jsonb

from eureka.dare.confirmation_store import blind_executor, task_batch
from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.domain.execution import Attempt, Claim, ClaimReceipt, ExecutorAssignment, TaskOffer
from eureka.dare.domain.materials import MEDIA_TYPE
from eureka.dare.domain.workflow import TaskState, WorkflowState, task_transition
from eureka.dare.method_store import meter_attempt, result_digest, task_package, version_for_run
from eureka.dare.postgres import (
    _audit,
    _authorize,
    _clock,
    _event,
    _one,
    _replay,
    _request,
    _retry_contention,
)
from eureka.dare.postgres_budget import reserve_claim
from eureka.dare.postgres_decisions import claim_cursor
from eureka.dare.postgres_matching import admit_attempt as _admit_attempt
from eureka.dare.postgres_matching import task_match
from eureka.dare.postgres_materials import (
    current_manifest,
    issue_context,
    live_attempt,
    material_policy,
)
from eureka.dare.postgres_recovery import PostgresLeaseRecovery, close_run
from eureka.dare.postgres_workflow import _dependency_reason, _lock_head
from eureka.research_sdk.private_method import evaluate


def _receipt(db: Connection, ctx: CommandContext, event: UUID, request: str) -> ClaimReceipt:
    lease, run, generation, expires = _one(
        db.execute(
            """SELECT r.lease_id,r.id,r.attempt_no,c.expires_at FROM receipt c JOIN run r
                ON (r.project_id,r.id)=(c.project_id,c.run_id)
                WHERE c.project_id=%s AND c.actor_id=%s AND c.command_id=%s
                  AND c.event_id=%s AND c.request_sha256=%s""",
            (ctx.project, ctx.actor, ctx.command_id, event, request),
        )
    )
    return ClaimReceipt(event, Attempt(lease, run, generation), expires)


class PostgresExecution(PostgresLeaseRecovery):
    @staticmethod
    def _offer(db: Connection, ctx: CommandContext, task: UUID, policy: UUID) -> TaskOffer | None:
        match = task_match(db, ctx, task, policy)
        if match is None:
            return None
        offer = match.offer
        if offer.claim:
            try:
                claim_cursor(db, ctx, policy, task, offer.claim.permit)
            except Rejected as exc:
                if str(exc) != "stale_decision":
                    raise
                return replace(
                    offer,
                    claim=None,
                    resources=replace(offer.resources, claimable=False, reason_code="no_permit"),
                )
        return offer

    def list_tasks(self, ctx: CommandContext) -> tuple[TaskOffer, ...]:
        with self._authorized(ctx, Scope.READ) as (db, project, grant):
            _authorize(db, ctx, grant, "tasks:work")
            ids = db.execute(
                """SELECT task_id FROM executor_offer WHERE project_id=%s AND grant_id=%s
                   AND consent_version=%s ORDER BY task_id""",
                (ctx.project, ctx.grant, ctx.consent_version),
            )
            return tuple(
                offer for (task,) in ids if (offer := self._offer(db, ctx, task, project.policy_id))
            )

    def get_task(self, ctx: CommandContext, task: UUID) -> TaskOffer:
        with self._authorized(ctx, Scope.READ) as (db, project, grant):
            _authorize(db, ctx, grant, "tasks:work")
            offer = self._offer(db, ctx, task, project.policy_id)
            if offer is None:
                raise Rejected("forbidden")
            return offer

    @_retry_contention
    def claim(self, ctx: CommandContext, claim: Claim) -> ClaimReceipt:
        request = _request(ctx, "claim", asdict(claim))
        # Common project parent serializes permit replacement, grant limits and retries.
        with self._authorized(ctx, Scope.READ, write_project=True) as (db, project, grant):
            if original := _replay(db, ctx, request, grant):
                return _receipt(db, ctx, original, request)
            _authorize(db, ctx, grant, "tasks:work")
            key = (ctx.project, claim.task)
            db.execute(
                "SELECT version FROM research_decision_head WHERE project_id=%s FOR UPDATE",
                (ctx.project,),
            )
            permit_current, permit_expires, cost_cap = _one(
                db.execute(
                    """SELECT state='ISSUED' AND version=%s AND task_version=%s AND policy_id=%s
                              AND global_generation=%s AND project_generation=%s, expires_at,cost_cap_ref
                       FROM research_permit WHERE project_id=%s AND task_id=%s AND id=%s FOR UPDATE""",
                    (
                        claim.permit_version,
                        ctx.expected_version,
                        claim.policy,
                        ctx.global_generation,
                        ctx.project_generation,
                        *key,
                        claim.permit,
                    ),
                )
            )
            head = _lock_head(db, ctx.project, claim.workflow)
            if head is None or head.state != WorkflowState.ACTIVE:
                raise Rejected("workflow_inactive")
            state, version, generation, revision, formal, policy = _one(
                db.execute(
                    """SELECT state,row_version,generation,revision,formal,policy_id FROM task
                   WHERE project_id=%s AND id=%s AND workflow_id=%s FOR UPDATE""",
                    (*key, claim.workflow),
                )
            )
            if version != ctx.expected_version:
                raise Rejected("version_conflict")
            if claim.policy != project.policy_id or policy != claim.policy:
                raise Rejected("policy_changed")
            if not permit_current or permit_expires <= _clock(db):
                raise Rejected("invalid_permit")
            if state != TaskState.READY:
                raise Rejected("illegal_task_transition")
            reason = _dependency_reason(db, ctx.project, claim.workflow, revision, claim.task)
            if reason != "dependencies_satisfied":
                raise Rejected(reason)
            if formal:
                task_batch(db, ctx.project, claim.task, project.policy_id)
                if not blind_executor(db, ctx.project, ctx.actor):
                    raise Rejected("blind_assignment_required")
            limit, used = _one(
                db.execute(
                    """SELECT claim_limit,(SELECT count(*) FROM lease WHERE project_id=g.project_id AND grant_id=g.id)
                   FROM grant_record g WHERE project_id=%s AND id=%s""",
                    (ctx.project, ctx.grant),
                )
            )
            if used >= limit:
                raise Rejected("grant_limit")
            next_cursor = claim_cursor(db, ctx, project.policy_id, claim.task, claim.permit)
            attempt = Attempt(uuid4(), uuid4(), generation + 1)
            deadline, limits = _admit_attempt(db, ctx, claim, attempt)
            _authorize(db, ctx, grant, "tasks:work")
            now = _clock(db)
            expires = min(deadline, grant.expires_at)
            if permit_expires <= now or expires <= now:
                raise Rejected("deadline_elapsed")
            db.execute(
                """INSERT INTO lease(project_id,task_id,id,generation,grant_id,actor_id,consent_version,
                   global_generation,project_generation,issued_at,expires_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    *key,
                    attempt.lease,
                    attempt.generation,
                    ctx.grant,
                    ctx.actor,
                    ctx.consent_version,
                    ctx.global_generation,
                    ctx.project_generation,
                    now,
                    expires,
                ),
            )
            db.execute(
                """INSERT INTO run(project_id,task_id,id,attempt_no,lease_id,permit_id,state)
                   VALUES (%s,%s,%s,%s,%s,%s,'allocated')""",
                (*key, attempt.run, attempt.generation, attempt.lease, claim.permit),
            )
            issue_context(db, ctx, claim, attempt, limits)
            reserve_claim(db, ctx, claim, cost_cap, attempt.run)
            _authorize(db, ctx, grant, "tasks:work")
            if min(permit_expires, expires) <= _clock(db):
                raise Rejected("deadline_elapsed")
            rule = task_transition(
                TaskState(state),
                "claim",
                {"row_version", "authorized", "valid_permit", "matched", "reserve_all"},
            )
            db.execute(
                """UPDATE research_permit SET state='CONSUMED',version=version+1,consumed_run=%s
                   WHERE project_id=%s AND id=%s""",
                (attempt.run, ctx.project, claim.permit),
            )
            db.execute(
                "UPDATE research_decision_head SET cursor_position=%s WHERE project_id=%s",
                (next_cursor, ctx.project),
            )
            db.execute(
                """UPDATE task SET state=%s,row_version=row_version+1,generation=%s
                   WHERE project_id=%s AND id=%s""",
                (rule.target, attempt.generation, *key),
            )
            payload = {
                "task": claim.task,
                "permit": claim.permit,
                "permit_version": claim.permit_version,
                **asdict(attempt),
            }
            _event(
                db,
                ctx,
                event_type="ResearchPermit.Closed",
                aggregate="research_permit",
                entity=claim.permit,
                version=claim.permit_version + 1,
                policy=policy,
                payload={**payload, "state": "CONSUMED"},
            )
            event = _event(
                db,
                ctx,
                event_type=rule.event,
                aggregate="task",
                entity=claim.task,
                version=version + 1,
                policy=policy,
                payload=payload,
            )
            db.execute(
                """INSERT INTO receipt(project_id,actor_id,command_id,request_sha256,run_id,event_id,expires_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                (ctx.project, ctx.actor, ctx.command_id, request, attempt.run, event, expires),
            )
            _audit(db, ctx, "claim", request, "permit_consumed", event)
            return ClaimReceipt(event, attempt, expires)

    def executor_assignment(
        self, ctx: CommandContext, workflow: UUID, task: UUID, attempt: Attempt
    ) -> ExecutorAssignment:
        with self._live(ctx, workflow, task, attempt) as (db, _):
            kind: str = _one(
                db.execute(
                    "SELECT kind FROM run_executor WHERE project_id=%s AND run_id=%s",
                    (ctx.project, attempt.run),
                )
            )[0]
            policy = material_policy(db, ctx, task)
            private = "method_stage" in task_package(db, ctx.project, task)
            return ExecutorAssignment(kind, policy.kind, policy.destination, policy.schema, private)

    def execute_private_method(
        self, ctx: CommandContext, workflow: UUID, task: UUID, attempt: Attempt
    ) -> int:
        context = self.context(ctx, workflow, task, attempt)
        if context.truncated or len(context.items) != 1:
            raise Rejected("invalid_synthetic_pair")
        with self._live(ctx, workflow, task, attempt) as (db, live):
            version, stage, bundle = version_for_run(db, ctx.project, task)
            row = db.execute(
                "SELECT output FROM method_result WHERE project_id=%s AND run_id=%s",
                (ctx.project, attempt.run),
            ).fetchone()
            if row:
                return self._private_count(row[0])
            # Commit the one-shot admission before invoking the isolated analyzer. A lost
            # child response remains unknown and requires a fresh authorized attempt.
            started = db.execute(
                """INSERT INTO method_invocation VALUES (%s,%s,%s)
                ON CONFLICT DO NOTHING RETURNING run_id""",
                (ctx.project, attempt.run, version),
            ).fetchone()
            if not started:
                raise Rejected("method_invocation_pending")
            meter_attempt(db, ctx, attempt.run, live.policy)
        try:
            output = evaluate(
                ctx.project, attempt.run, bundle, context.items[0].content, trial=stage == "trial"
            )
        except Rejected as exc:
            output = {"error": str(exc)}
        with self._live(ctx, workflow, task, attempt) as (db, _):
            version_for_run(db, ctx.project, task)
            db.execute(
                "INSERT INTO method_result VALUES (%s,%s,%s)",
                (ctx.project, attempt.run, Jsonb(output)),
            )
        return self._private_count(output)

    @staticmethod
    def _private_count(output: dict[str, Any]) -> int:
        if "error" in output:
            raise Rejected(output["error"])
        return int(output["count"])

    @_retry_contention
    def submit(
        self,
        ctx: CommandContext,
        workflow: UUID,
        task: UUID,
        attempt: Attempt,
        artifact_version: UUID,
    ) -> UUID:
        return self._submit(ctx, workflow, task, attempt, (artifact_version,), None)

    def submit_report(
        self,
        ctx: CommandContext,
        workflow: UUID,
        task: UUID,
        attempt: Attempt,
        artifacts: tuple[UUID, ...],
        outcome: str,
        reason: str,
        provenance: dict[str, object],
    ) -> UUID:
        if outcome not in {
            "observed",
            "negative",
            "inconclusive",
            "execution_failed",
            "incomplete",
        } or (outcome in {"observed", "negative"} and not artifacts):
            raise Rejected("invalid_upload")
        return self._submit(
            ctx,
            workflow,
            task,
            attempt,
            artifacts,
            {"outcome": outcome, "reason": reason, "provenance": provenance},
        )

    def _submit(
        self,
        ctx: CommandContext,
        workflow: UUID,
        task: UUID,
        attempt: Attempt,
        artifacts: tuple[UUID, ...],
        report: dict[str, object] | None,
    ) -> UUID:
        request = _request(
            ctx,
            "submit",
            [
                workflow,
                task,
                asdict(attempt),
                artifacts[0] if report is None else [artifacts, report],
            ],
        )
        with self._authorized(ctx, Scope.READ) as (db, project, grant):
            if original := _replay(db, ctx, request, grant):
                return original
            live_attempt(db, ctx, project.policy_id, grant, workflow, task, attempt)
            store = self._storage()
            tickets = [(ref, self._ticket(db, ctx, task, attempt, ref)) for ref in artifacts]
        versions = {
            ref: store.promote(ctx.project, ref, sha, size, material.fields)
            for ref, (sha, size, material, _expiry) in tickets
        }
        with self._authorized(ctx, Scope.READ, write_project=True) as (db, project, grant):
            if original := _replay(db, ctx, request, grant):
                return original
            live = live_attempt(db, ctx, project.policy_id, grant, workflow, task, attempt)
            current_manifest(db, ctx, task, attempt)
            if tickets and "method_stage" in task_package(db, ctx.project, task):
                result = db.execute(
                    "SELECT output FROM method_result WHERE project_id=%s AND run_id=%s",
                    (ctx.project, attempt.run),
                ).fetchone()
                if not result or len(tickets) != 1 or result_digest(result[0]) != tickets[0][1][0]:
                    raise Rejected("method_result_required")
            rule = task_transition(
                live.state, "submit", {"live_lease", "artifact_verified", "receipt_unique"}
            )
            for ref, expected in tickets:
                if expected != self._ticket(db, ctx, task, attempt, ref):
                    raise Rejected("material_scope")
                sha, size, material, _expiry = expected
                db.execute(
                    """INSERT INTO artifact_version VALUES (%s,%s,%s,%s,%s,%s,'restricted',%s,%s)""",
                    (
                        ctx.project,
                        ref,
                        versions[ref],
                        sha,
                        size,
                        MEDIA_TYPE,
                        material.schema,
                        attempt.run,
                    ),
                )
                artifact_payload = {
                    "task": task,
                    "run": attempt.run,
                    "artifact": ref,
                    "sha256": sha,
                }
                source = _event(
                    db,
                    ctx,
                    event_type="Artifact.Submitted",
                    aggregate="artifact",
                    entity=ref,
                    version=1,
                    policy=live.policy,
                    payload=artifact_payload,
                )
                db.execute(
                    """INSERT INTO source_edge SELECT project_id,%s,artifact_id,%s FROM context_item
                           WHERE project_id=%s AND run_id=%s""",
                    (ref, source, ctx.project, attempt.run),
                )
            close_run(db, ctx, task, attempt, live.policy, "completed")
            db.execute(
                "UPDATE task SET state=%s,row_version=row_version+1 WHERE project_id=%s AND id=%s",
                (rule.target, ctx.project, task),
            )
            payload = (
                {"task": task, "run": attempt.run, "artifacts": artifacts, **report}
                if report is not None
                else {
                    "task": task,
                    "run": attempt.run,
                    "artifact": artifacts[0],
                    "sha256": tickets[0][1][0],
                }
            )
            event = _event(
                db,
                ctx,
                event_type=rule.event,
                aggregate="task",
                entity=task,
                version=live.version + 1,
                policy=live.policy,
                payload=payload,
            )
            db.execute(
                "INSERT INTO receipt VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (ctx.project, ctx.actor, ctx.command_id, request, attempt.run, event, live.expires),
            )
            _audit(db, ctx, "submit", request, "artifact_submitted", event)
            if min([live.expires, *(ticket[3] for _, ticket in tickets)]) <= _clock(db):
                raise Rejected("deadline_elapsed")
            return event
