"""Resolve the finite counter plan against the same pack and templates used by compilation."""

from collections.abc import Mapping
from dataclasses import replace
from uuid import UUID

from psycopg import Connection
from pydantic import ValidationError

from eureka.agenda_host import selected_direction
from eureka.counter_experiment import METHOD, TASKS, method_digest
from eureka.dare.counter_contracts import Cohort, CounterEnvironment, CounterMethod, CounterPanel
from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.domain.research import Step
from eureka.dare.postgres import _authorize, _grants, _one
from eureka.dare.postgres_research import _binding, _pack


def check_plan_authority(db: Connection, ctx: CommandContext, manifest: UUID) -> None:
    """Fence the original selection, plan and freeze consents in the invocation transaction."""
    consents = db.execute(
        """SELECT v.kind,a.actor_id,a.grant_id,a.consent_version,s.goal_ref,s.version_ref FROM research_version m
        CROSS JOIN LATERAL jsonb_array_elements(m.links) pl
        JOIN research_version p ON (p.project_id,p.version_ref,p.kind)=
          (m.project_id,(pl->>'version_ref')::uuid,'experiment_plan')
        CROSS JOIN LATERAL jsonb_array_elements(p.links) sl
        JOIN research_version s ON (s.project_id,s.version_ref,s.kind)=
          (p.project_id,(sl->>'version_ref')::uuid,'context_manifest')
        JOIN research_version v ON v.project_id=m.project_id AND v.version_ref IN
          (m.version_ref,p.version_ref,s.version_ref)
        JOIN research_command c ON (c.project_id,c.result_ref,c.actor_id)=(v.project_id,v.version_ref,v.actor_ref)
        JOIN audit a ON (a.project_id,a.actor_id,a.command_id)=(c.project_id,c.actor_id,c.command_id)
        WHERE (m.project_id,m.version_ref)=(%s,%s) AND s.payload->'agenda'->>'status'='selected'
          AND a.operation=CASE v.kind WHEN 'context_manifest' THEN 'record_agenda'
          WHEN 'experiment_plan' THEN 'record_agenda_counter_plan' ELSE 'freeze_research_manifest' END
        ORDER BY a.grant_id""",
        (ctx.project, manifest),
    ).fetchall()
    if len(consents) != 3:
        raise Rejected("counter_freeze_mismatch")
    for kind, actor, grant, consent, goal, selection in consents:
        original = replace(ctx, actor=actor, grant=grant, consent_version=consent)
        authority = _grants(db, original)[grant]
        _authorize(db, original, authority, Scope.ADMIN)
        _authorize(db, original, authority, Scope.RESEARCH_READ)
        if kind == "context_manifest":
            selected_direction(db, original, goal, selection)


def counter_step(panel: CounterPanel, cohort: Cohort) -> Step:
    allocations = [a for a in panel.assignments if a.cohort == cohort]
    return Step(
        TASKS[cohort],
        TASKS[cohort],
        "obs@1",
        60,
        {
            "action": sum(len(a.order) for a in allocations),
            "world_tick": sum(a.length * len(a.order) for a in allocations),
        },
        depends_on=(TASKS["primary"],) if cohort == "replication" else (),
    )


def parse_counter_environment(requirements: Mapping[str, object]) -> CounterEnvironment | None:
    raw = requirements.get("outcome_rules")
    if raw is None or raw == "branch@1":
        return None
    if not isinstance(raw, str):
        raise Rejected("counter_freeze_mismatch")
    try:
        environment = CounterEnvironment.from_ref(raw)
    except (ValueError, ValidationError) as error:
        raise Rejected("counter_freeze_mismatch") from error
    if environment.is_default:
        raise Rejected("counter_freeze_mismatch")
    return environment


def approved_counter_methods(
    db: Connection, project: UUID, policy: UUID, goal: UUID, panel: CounterPanel
) -> dict[Cohort, CounterMethod]:
    (pack_ref,) = _one(
        db.execute(
            "SELECT pack_id FROM research_goal WHERE (project_id,id)=(%s,%s)", (project, goal)
        )
    )
    pack = _pack(db, project, pack_ref, policy)
    methods: dict[Cohort, CounterMethod] = {}
    environments: dict[Cohort, CounterEnvironment | None] = {}
    for cohort in TASKS:
        step = counter_step(panel, cohort)
        status, binding = _binding(db, project, pack, step)
        if status != "compiled":
            raise Rejected(status)
        if binding["resource_caps"] != step.resource_caps:
            raise Rejected("missing_budget")
        (requirements,) = _one(
            db.execute(
                "SELECT requirements FROM research_template WHERE (project_id,id)=(%s,%s)",
                (project, binding["template"]),
            )
        )
        environments[cohort] = parse_counter_environment(requirements)
        if binding["verification"] != METHOD or binding["method_sha256"] != method_digest(
            step.task_type, requirements
        ):
            raise Rejected("counter_method_version_mismatch")
        methods[cohort] = CounterMethod(
            method_ref=binding["method"],
            method_sha256=binding["method_sha256"],
            template_ref=binding["template"],
            template_sha256=binding["template_sha256"],
        )
    if environments["primary"] != environments["replication"]:
        raise Rejected("counter_freeze_mismatch")
    return methods
