"""Read the same administrator-staged task, consent and attestation facts at discovery and claim."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from psycopg import Connection, sql

from eureka.dare.confirmation_store import blind_executor, task_batch
from eureka.dare.domain.authority import CommandContext, Rejected
from eureka.dare.domain.execution import Attempt, Claim, ResourceBound, TaskOffer, TaskResources
from eureka.dare.executor_resources import executor_admissions
from eureka.dare.method_store import permitted as method_permitted
from eureka.dare.method_store import task_package
from eureka.dare.postgres import _clock
from eureka.dare.postgres_budget import reservation_plan
from eureka.dare.postgres_materials import authorized_manifest
from eureka.dare.postgres_workflow import _dependency_reason
from eureka.executor_limits import InputLimits, input_limits


@dataclass(frozen=True)
class Match:
    offer: TaskOffer
    kind: str
    attestation: UUID
    permit: UUID | None


def conditions_match(
    required: dict[str, str], actual: dict[str, str], *, independent: bool
) -> bool:
    return all(
        isinstance(reference, str)
        and bool(reference)
        and isinstance(actual.get(key), str)
        and bool(actual[key])
        and (actual[key] != reference) == independent
        for key, reference in required.items()
    )


def capable(
    kind: str,
    controlled_only: bool,
    required: list[str],
    permitted: list[str],
    verified: list[str],
    authorized: list[str],
    keep: dict[str, str],
    independent: dict[str, str],
    actual: dict[str, str],
) -> bool:
    capabilities = set(required)
    if controlled_only:
        if kind != "controlled_program":
            return False
        capabilities.add("isolated_validation")
    if kind == "project_model_offline":
        capabilities.add("project_model_offline")
    return (
        capabilities <= set(verified) & set(authorized) & set(permitted)
        and conditions_match(keep, actual, independent=False)
        and conditions_match(independent, actual, independent=True)
    )


def task_match(db: Connection, ctx: CommandContext, task: UUID, policy: UUID) -> Match | None:
    row = db.execute(
        sql.SQL("""SELECT t.row_version,t.policy_id,t.state,t.formal,t.workflow_id,t.revision,w.state,
                  coalesce(r.cost_cap_ref,p.cap_id),p.template_ref,p.template_seconds,p.intent_seconds,
                  p.required,p.permitted,p.controlled_only,p.keep_conditions,p.independent_conditions,
                  e.kind,e.attestation,e.admission_enabled,e.verified,e.authorized,e.conditions,
                  e.runtime_limit,e.unit_limits,
                  r.id,g.claim_limit>(SELECT count(*) FROM lease WHERE project_id=g.project_id AND grant_id=g.id)
           FROM executor_offer o JOIN {} e USING(project_id,grant_id,consent_version)
           JOIN grant_record g ON (g.project_id,g.id)=(o.project_id,o.grant_id)
           JOIN execution_plan p ON (p.project_id,p.task_id)=(o.project_id,o.task_id)
           JOIN task t ON (t.project_id,t.id)=(p.project_id,p.task_id)
           JOIN workflow w ON (w.project_id,w.id)=(t.project_id,t.workflow_id)
           JOIN cost_cap c ON (c.project_id,c.id,c.task_id,c.policy_id)=(t.project_id,p.cap_id,t.id,t.policy_id)
           LEFT JOIN research_permit r ON (r.project_id,r.task_id,r.intent_ref)=
               (p.project_id,p.task_id,p.intent_ref) AND r.state='ISSUED'
               AND (r.cost_cap_ref=p.cap_id OR EXISTS(SELECT FROM decision_cap dc WHERE
                   (dc.project_id,dc.task_id,dc.cap_id)=(p.project_id,p.task_id,r.cost_cap_ref)))
               AND r.policy_id=t.policy_id AND r.task_version=t.row_version AND r.expires_at>clock_timestamp()
               AND r.global_generation=%s AND r.project_generation=%s
           WHERE (o.project_id,o.grant_id,o.consent_version,o.task_id)=(%s,%s,%s,%s)""").format(
            executor_admissions(db)
        ),
        (
            ctx.global_generation,
            ctx.project_generation,
            ctx.project,
            ctx.grant,
            ctx.consent_version,
            task,
        ),
    ).fetchone()
    if row is None:
        return None
    (
        version,
        task_policy,
        state,
        formal,
        workflow,
        revision,
        workflow_state,
        cap,
        template,
        template_seconds,
        intent_seconds,
        required,
        permitted,
        controlled_only,
        keep,
        independent,
        kind,
        attestation,
        online,
        verified,
        authorized,
        conditions,
        grant_seconds,
        unit_limits,
        permit,
        grant_has_capacity,
    ) = row
    # A project and family may each cap the same unit at the same Run maximum.
    # Duplicate accounts in one scope or contradictory maxima remain unknown.
    rows = db.execute(
        """WITH sealed AS (
               SELECT a.unit_ref,CASE WHEN count(*)=count(DISTINCT a.scope_ref)
                   AND min(b.maximum)=max(b.maximum) THEN 1 ELSE 0 END AS n,max(b.maximum) AS amount FROM cost_bound b
               JOIN budget_account a ON (a.project_id,a.id)=(b.project_id,b.account_id)
               WHERE b.project_id=%s AND b.cap_id=%s GROUP BY a.unit_ref
           ), template AS (SELECT * FROM plan_bound WHERE project_id=%s AND task_id=%s)
           SELECT unit_ref,n,amount,template_max,intent_max,estimate
           FROM sealed FULL JOIN template USING(unit_ref) ORDER BY unit_ref""",
        (ctx.project, cap, ctx.project, task),
    ).fetchall()
    # A package without even a named unit cannot be represented by TaskResourceView.
    if not 1 <= len(rows) <= 128:
        raise Rejected("bounds_unknown")
    runtime = (
        min(template_seconds, intent_seconds, grant_seconds)
        if None not in (template_seconds, intent_seconds, grant_seconds)
        else None
    )
    bounds = []
    reason = "eligible"
    for unit, count, amount, template_max, intent_max, estimate in rows:
        limit = unit_limits.get(unit)
        unknown = count != 1 or None in (amount, template_max, intent_max)
        bounds.append(ResourceBound(unit, None if unknown else amount, estimate, template))
        if unknown or runtime is None:
            reason = "bounds_unknown"
        elif reason == "eligible" and (
            limit is None or amount > min(template_max, intent_max, limit)
        ):
            reason = "policy_blocked"
    if reason == "eligible":
        if formal:
            try:
                task_batch(db, ctx.project, task, policy)
            except Rejected as exc:
                if str(exc) != "freeze_required":
                    raise
                reason = "policy_blocked"
        if (
            task_policy != policy
            or not method_permitted(db, ctx.project, task_package(db, ctx.project, task))
            or (
                formal
                and (kind != "controlled_program" or not blind_executor(db, ctx.project, ctx.actor))
            )
        ):
            reason = "policy_blocked"
        elif (
            state != "READY"
            or workflow_state != "active"
            or _dependency_reason(db, ctx.project, workflow, revision, task)
            != "dependencies_satisfied"
        ):
            reason = "not_ready"
        elif not online or not capable(
            kind,
            controlled_only,
            required,
            permitted,
            verified,
            authorized,
            keep,
            independent,
            conditions,
        ):
            reason = "capability_unmet"
        elif permit is None:
            reason = "no_permit"
        elif not grant_has_capacity:
            reason = "policy_blocked"
        else:
            try:
                authorized_manifest(db, ctx, task, input_limits(kind))
                reservation_plan(db, ctx, task, policy, cap, lock=False)
            except Rejected as exc:
                match str(exc):
                    case "invalid_cost_bound" | "budget_bounds_unknown":
                        reason = "bounds_unknown"
                    case "material_scope" | "context_too_large":
                        reason = "policy_blocked"
                    case "budget_window_closed" | "budget_exhausted" | "concurrency_limit":
                        reason = "budget_unavailable"
                    case _:
                        raise
    view = TaskResources(_clock(db), reason == "eligible", reason, runtime, tuple(bounds))
    claim = Claim(workflow, task, task_policy, permit, 1) if view.claimable and permit else None
    return Match(TaskOffer(task, task_policy, version, view, claim), kind, attestation, permit)


def admit_attempt(
    db: Connection, ctx: CommandContext, claim: Claim, attempt: Attempt
) -> tuple[datetime, InputLimits | None]:
    match = task_match(db, ctx, claim.task, claim.policy)
    if match is None:
        raise Rejected("claim_prerequisites_unavailable")
    resources = match.offer.resources
    if not resources.claimable or resources.max_runtime_seconds is None:
        raise Rejected(resources.reason_code)
    if match.permit != claim.permit:
        raise Rejected("invalid_permit")
    db.execute(
        "INSERT INTO run_executor VALUES (%s,%s,%s,%s)",
        (ctx.project, attempt.run, match.kind, match.attestation),
    )
    deadline = resources.as_of + timedelta(seconds=resources.max_runtime_seconds)
    return deadline, input_limits(match.kind)
