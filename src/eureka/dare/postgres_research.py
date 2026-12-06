"""Private research commands. Only the kernel journals facts; compilation never issues work."""

import json
from dataclasses import asdict, dataclass, replace
from itertools import combinations
from typing import Any, cast
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.rows import class_row
from psycopg.types.json import Jsonb

from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.domain.research import Goal, Proposal, ProposalReceipt, Step, TaskOrigin
from eureka.dare.domain.workflow import Revision
from eureka.dare.postgres import (
    PostgresAuthority,
    _audit,
    _authorize,
    _bytes,
    _clock,
    _digest,
    _event,
    _one,
    _replay,
    _request,
    _retry_contention,
)
from eureka.dare.postgres_materials import _allow_input, current_manifest, live_attempt
from eureka.dare.postgres_workflow import Head, _append_graph, _lock_head

METHOD_LAB_ONLY = "method-lab-only@1"


@dataclass(frozen=True)
class Pack:
    id: UUID
    policy_id: UUID
    protocol: str
    profile: dict[str, Any]
    baseline_type: str
    output_schema: str
    max_seconds: int
    caps: dict[str, int]
    derivation_limit: int


@dataclass(frozen=True)
class MethodBinding:
    version: UUID
    digest: str
    stage: str
    gap: UUID
    template_type: str
    dependencies: tuple[tuple[UUID, str], ...]


def _pack(db: Connection, project: UUID, pack_id: UUID, policy: UUID) -> Pack:
    with db.cursor(row_factory=class_row(Pack)) as cur:
        pack = _one(
            cur.execute(
                """SELECT id,policy_id,protocol,profile,baseline_type,output_schema,
            max_seconds,caps,derivation_limit FROM research_pack WHERE project_id=%s AND id=%s""",
                (project, pack_id),
            )
        )
    if pack.policy_id != policy:
        raise Rejected("policy_changed")
    profile_keys = {
        "version_ref",
        "subject_identity_rule_ref",
        "probe_ref",
        "comparison_policy_ref",
        "window_policy_ref",
        "budget_policy_ref",
    }
    if (
        not isinstance(pack.profile, dict)
        or pack.profile.keys() != profile_keys | {"kind", "source_refs"}
        or pack.profile.get("kind") != "observation_pack"
        or not all(
            isinstance(pack.profile.get(key), str) and 0 < len(pack.profile[key].strip()) <= 128
            for key in profile_keys
        )
        or not isinstance(pack.profile.get("source_refs"), list)
        or not pack.profile["source_refs"]
        or not all(
            isinstance(ref, str) and 0 < len(ref) <= 128 for ref in pack.profile["source_refs"]
        )
        or len(set(pack.profile["source_refs"])) != len(pack.profile["source_refs"])
        or (pack.caps != {} and not _valid_caps(pack.caps))
    ):
        raise Rejected("invalid_pack")
    return pack


def _sources(db: Connection, ctx: CommandContext, refs: tuple[UUID, ...]) -> list[dict[str, str]]:
    """Private governance uses project-public or explicitly selected versions. Never hidden."""
    rows = db.execute(
        """SELECT a.id,a.object_version,a.sha256,a.visibility,
            COALESCE(m.input_mode,'public_inputs'),g.artifact_id IS NOT NULL
        FROM artifact_version a LEFT JOIN grant_material m ON (m.project_id,m.grant_id,m.consent_version)
            = (a.project_id,%s,%s)
        LEFT JOIN grant_input g ON (g.project_id,g.grant_id,g.consent_version,g.artifact_id)
            = (a.project_id,m.grant_id,m.consent_version,a.id)
        WHERE a.project_id=%s AND a.id=ANY(%s)""",
        (ctx.grant, ctx.consent_version, ctx.project, list(refs)),
    ).fetchall()
    versions = {}
    for ref, version, digest, visibility, mode, selected in rows:
        _allow_input(mode, visibility, selected)
        versions[ref] = {
            "id": str(ref),
            "version": version,
            "sha256": digest,
            "visibility": visibility,
        }
    if set(refs) != versions.keys():
        raise Rejected("material_scope")
    return [versions[ref] for ref in refs]


def _goal(db: Connection, ctx: CommandContext, goal: UUID) -> tuple[UUID, str, UUID, UUID, Head]:
    workflow, question, pack_id, created = _one(
        db.execute(
            "SELECT workflow_id,question,pack_id,created_event FROM research_goal WHERE project_id=%s AND id=%s",
            (ctx.project, goal),
        )
    )
    head = _lock_head(db, ctx.project, workflow)
    if head is None:
        raise Rejected("forbidden")
    return workflow, question, pack_id, created, head


def _check_base(head: Head, ctx: CommandContext) -> None:
    if head.state != "active":
        raise Rejected("workflow_inactive")
    if ctx.expected_version != head.head_revision:
        raise Rejected("version_conflict")


def _valid_caps(caps: object) -> bool:
    return (
        isinstance(caps, dict)
        and bool(caps)
        and all(
            isinstance(k, str) and 0 < len(k.strip()) <= 128 and type(n) is int and n >= 0
            for k, n in caps.items()
        )
    )


def _binding(
    db: Connection, project: UUID, pack: Pack, step: Step, *, private: bool = False
) -> tuple[str, dict[str, Any]]:
    row = db.execute(
        """SELECT t.id,t.output_schema,t.requirements,t.max_seconds,t.caps,
        m.id,m.spec_sha256 FROM research_template t LEFT JOIN approved_method m
        ON (m.project_id,m.id,m.protocol,m.policy_id,m.phase,m.output_schema)=
           (t.project_id,t.method_id,t.protocol,t.policy_id,t.phase,t.output_schema)
        WHERE (t.project_id,t.policy_id,t.protocol,t.task_type,t.phase)=(%s,%s,%s,%s,%s)""",
        (project, pack.policy_id, pack.protocol, step.task_type, step.phase),
    ).fetchone()
    if row is None:
        return "missing_template", {}
    template, schema, requirements, seconds, caps, method, digest = row
    if schema != step.output_schema:
        raise Rejected("schema_conflict")
    lists = {"required_capabilities", "allowed_tools", "keep_conditions", "independent_conditions"}
    refs = {
        "required_data_scope",
        "delivery",
        "verification",
        "outcome_rules",
        "stop_rule",
        "cost_basis",
    }
    if (
        not isinstance(requirements, dict)
        or requirements.keys() != lists | refs
        or not all(
            isinstance(requirements.get(k), list)
            and all(isinstance(v, str) and v.strip() for v in requirements[k])
            for k in lists
        )
        or not all(isinstance(requirements.get(k), str) and requirements[k].strip() for k in refs)
    ):
        raise Rejected("invalid_template")
    # A regular proposal can surface the missing method but cannot use the lab binding.
    if not private and method is not None and requirements["verification"] == METHOD_LAB_ONLY:
        return "missing_template", {}
    keep = sorted(set(step.keep_conditions) | set(requirements["keep_conditions"]))
    independent = sorted(
        set(step.independent_conditions) | set(requirements["independent_conditions"])
    )
    if set(keep) & set(independent):
        raise Rejected("condition_conflict")
    binding = {
        "template": str(template),
        "template_sha256": _digest(
            [
                template,
                pack.policy_id,
                pack.protocol,
                step.task_type,
                step.phase,
                schema,
                requirements,
                seconds,
                caps,
                method,
            ]
        ),
        "method": method,
        "method_sha256": digest,
        **requirements,
        "keep_conditions": keep,
        "independent_conditions": independent,
    }
    if method is None:
        return "missing_method", binding
    if (
        not _valid_caps(caps)
        or not _valid_caps(pack.caps)
        or caps.keys() != step.resource_caps.keys()
        or caps.keys() - pack.caps.keys()
    ):
        return "missing_budget", binding
    return "compiled", {
        **binding,
        "max_runtime_seconds": min(seconds, step.max_runtime_seconds, pack.max_seconds),
        "resource_caps": {k: min(n, caps[k], pack.caps[k]) for k, n in step.resource_caps.items()},
    }


def _compile(
    db: Connection,
    ctx: CommandContext,
    goal: UUID,
    pack: Pack,
    proposal: Proposal,
    proposal_id: UUID,
    sources: list[dict[str, str]],
    trigger: UUID | None,
    steps: tuple[Step, ...],
    private: MethodBinding | None = None,
) -> None:
    compiled: dict[str, tuple[UUID, str]] = {}
    for step in steps:
        deps = sorted({compiled[key] for key in step.depends_on})
        lookup = replace(step, task_type=private.template_type) if private else step
        status, binding = _binding(db, ctx.project, pack, lookup, private=private is not None)
        if private:
            if status != "compiled":
                raise Rejected("method_lab_unavailable")
            if binding["resource_caps"].get("method_attempt", 0) < 1:
                raise Rejected("method_budget_required")
            deps = list(private.dependencies)
            binding.update(
                method=private.version,
                method_sha256=private.digest,
                method_stage=private.stage,
                method_gap=str(private.gap),
            )
        if binding:
            mode = binding["required_data_scope"]
            if mode not in ("public_inputs", "task_workspace", "selected_inputs"):
                raise Rejected("invalid_template")
            if mode == "selected_inputs":
                selected = {
                    row[0]
                    for row in db.execute(
                        """SELECT artifact_id FROM grant_input
                    WHERE project_id=%s AND grant_id=%s AND consent_version=%s AND artifact_id=ANY(%s)""",
                        (ctx.project, ctx.grant, ctx.consent_version, list(proposal.sources)),
                    )
                }
                if selected != set(proposal.sources):
                    raise Rejected("material_scope")
            if mode == "public_inputs" and any(s["visibility"] != "public" for s in sources):
                raise Rejected("material_scope")
        package = {
            "goal": goal,
            "revision": ctx.expected_version,
            "policy": pack.policy_id,
            "protocol": pack.protocol,
            "pack": pack.id,
            "pack_sha256": _digest(pack.profile),
            "source_versions": sources,
            "window_event": trigger,
            "task_type": step.task_type,
            "phase": step.phase,
            "output_schema": step.output_schema,
            "snapshot": step.snapshot,
            "depends_on": [d for d, _ in deps],
            "question": proposal.question,
            "explanations": [
                asdict(e)
                for e in sorted(proposal.explanations, key=lambda e: (e.statement, e.prediction))
            ],
            "discriminator": proposal.discriminator,
            "reason": proposal.reason,
            "requested_caps": step.resource_caps,
            "requested_seconds": step.max_runtime_seconds,
            "requested_keep": sorted(step.keep_conditions),
            "requested_independent": sorted(step.independent_conditions),
            **binding,
        }
        if step.phase == "formal":
            freeze = db.execute(
                """SELECT batch_ref,sampling_plan_ref FROM intent_freeze
                WHERE project_id=%s AND id=%s AND goal_id=%s AND binding_sha256=%s""",
                (ctx.project, step.snapshot, goal, _digest(package)),
            ).fetchone()
            if not freeze and status == "compiled":
                status = "freeze_required"
            elif freeze:
                package.update(batch=freeze[0], sampling_plan=freeze[1])
        elif step.snapshot is not None:
            raise Rejected("unexpected_snapshot")
        if (
            status == "compiled"
            and trigger is None
            and (
                len({e.prediction.strip() for e in proposal.explanations}) < 2
                or not proposal.discriminator.strip()
            )
        ):
            status = "needs_discriminator"
        if status == "compiled" and any(state != "compiled" for _, state in deps):
            status = "dependency_blocked"
        # Prose, local labels and delivery IDs cannot buy another derivation slot.
        semantic = {
            k: v
            for k, v in package.items()
            if k
            not in (
                "question",
                "reason",
                "requested_keep",
                "requested_independent",
                "requested_caps",
                "requested_seconds",
            )
        }
        # Pending candidates must retain distinct unresolved requirements.
        if status != "compiled":
            semantic.update({k: v for k, v in package.items() if k.startswith("requested_")})
        signature = _digest([semantic, status])
        existing = db.execute(
            "SELECT id,status FROM research_intent WHERE project_id=%s AND goal_id=%s AND signature=%s",
            (ctx.project, goal, signature),
        ).fetchone()
        if existing:
            intent, status = existing
        else:
            if status == "compiled":
                (used,) = _one(
                    db.execute(
                        "SELECT count(*) FROM research_intent WHERE project_id=%s AND goal_id=%s AND status='compiled'",
                        (ctx.project, goal),
                    )
                )
                if used >= pack.derivation_limit:
                    status = "derivation_limit"
            intent = uuid4()
            db.execute(
                "INSERT INTO research_intent VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (
                    ctx.project,
                    intent,
                    goal,
                    proposal_id,
                    signature,
                    status,
                    Jsonb(json.loads(_bytes(package))),
                ),
            )
        db.execute(
            "INSERT INTO proposal_step VALUES (%s,%s,%s,%s,%s)",
            (ctx.project, proposal_id, step.local_id, intent, goal),
        )
        compiled[step.local_id] = intent, status


def _record(
    db: Connection,
    ctx: CommandContext,
    goal: UUID,
    workflow: UUID,
    pack: Pack,
    proposal: Proposal,
    sources: list[dict[str, str]],
    *,
    trigger: UUID | None = None,
    run: UUID | None = None,
    private: MethodBinding | None = None,
) -> UUID:
    steps = proposal.ordered_steps(baseline=trigger is not None)
    body = asdict(proposal)
    signature = _digest([ctx.expected_version, body, sources, trigger, run])
    if private:
        signature = _digest([signature, asdict(private)])
    snapshots = [s.snapshot for s in steps if s.phase == "formal" and s.snapshot]
    if snapshots:
        batches = db.execute(
            """SELECT snapshot_id,id FROM confirmation_batch
            WHERE project_id=%s AND snapshot_id=ANY(%s) ORDER BY snapshot_id""",
            (ctx.project, snapshots),
        ).fetchall()
        if batches:
            # Allocation is a new compilation input. Old proposals and command replays keep their receipt.
            signature = _digest([signature, batches])
    previous = db.execute(
        """SELECT decided FROM research_proposal WHERE
        (project_id,goal_id,actor_id,grant_id,consent_version,signature)=(%s,%s,%s,%s,%s,%s)""",
        (ctx.project, goal, ctx.actor, ctx.grant, ctx.consent_version, signature),
    ).fetchone()
    if previous:
        return cast(UUID, previous[0])
    proposal_id = uuid4()
    received = _event(
        db,
        ctx,
        event_type="Proposal.Received",
        aggregate="proposal",
        entity=proposal_id,
        version=1,
        policy=pack.policy_id,
        payload={"goal": goal, "source_count": len(sources)},
    )
    caused = replace(ctx, causation_id=received)
    decided = _event(
        db,
        caused,
        event_type="Proposal.Decided",
        aggregate="proposal",
        entity=proposal_id,
        version=2,
        policy=pack.policy_id,
        payload={
            "steps": len(steps),
            "reason": "compiled_or_retained" if steps else "observation_only",
        },
    )
    db.execute(
        """INSERT INTO research_proposal VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            ctx.project,
            proposal_id,
            goal,
            workflow,
            ctx.expected_version,
            ctx.actor,
            ctx.grant,
            ctx.consent_version,
            run,
            signature,
            Jsonb(sources),
            Jsonb(json.loads(_bytes(body))),
            received,
            decided,
        ),
    )
    leads = []
    for explanation in proposal.explanations:
        lead = uuid4()
        leads.append(lead)
        _event(
            db,
            caused,
            event_type="Hypothesis.Proposed",
            aggregate="lead",
            entity=lead,
            version=1,
            policy=pack.policy_id,
            payload={"family": proposal_id, "revision": 1},
        )
        db.execute(
            "INSERT INTO proposed_lead VALUES (%s,%s,%s,1,%s,%s)",
            (ctx.project, lead, proposal_id, explanation.statement, explanation.prediction),
        )
    with db.cursor() as cur:
        cur.executemany(
            "INSERT INTO lead_competition VALUES (%s,%s,%s,1,%s,1)",
            [
                (ctx.project, proposal_id, left, right)
                for left, right in combinations(sorted(leads), 2)
            ],
        )
    _compile(db, ctx, goal, pack, proposal, proposal_id, sources, trigger, steps, private)
    return decided


class PostgresResearch(PostgresAuthority):
    def due_windows(
        self, ctx: CommandContext, goal: UUID, source_event: UUID
    ) -> tuple[tuple[str, str], ...]:
        """Discover pending cells from the sealed goal plan using the authoritative clock."""
        with self._authorized(ctx, Scope.ADMIN) as (db, project, _grant):
            _, _, pack_id, created, head = _goal(db, ctx, goal)
            _check_base(head, ctx)
            _pack(db, ctx.project, pack_id, project.policy_id)
            if created != source_event:
                raise Rejected("source_conflict")
            rows = db.execute(
                """SELECT p.subject_config,p.window_key FROM planned_window p
                LEFT JOIN due_window d USING(project_id,goal_id,subject_config,window_key)
                WHERE p.project_id=%s AND p.goal_id=%s AND d.event_id IS NULL
                AND p.due_at<=clock_timestamp() ORDER BY p.due_at,p.subject_config,p.window_key""",
                (ctx.project, goal),
            ).fetchall()
            return tuple((subject, window) for subject, window in rows)

    @_retry_contention
    def create_goal(self, ctx: CommandContext, goal: Goal) -> UUID:
        request = _request(ctx, "create_goal", asdict(goal))
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, project, grant):
            pack = _pack(db, ctx.project, goal.pack, project.policy_id)
            if (
                not 0 < len(goal.question.strip()) <= 4096
                or not 1 <= len(goal.coverage) <= 100
                or len({(c.subject_config, c.window) for c in goal.coverage}) != len(goal.coverage)
            ):
                raise Rejected("invalid_goal")
            refs = tuple(dict.fromkeys(c.source for c in goal.coverage))
            if any(str(ref) not in pack.profile["source_refs"] for ref in refs):
                raise Rejected("material_scope")
            _sources(db, ctx, refs)
            if event := _replay(db, ctx, request, grant):
                return event
            if (
                ctx.expected_version != 0
                or db.execute(
                    "SELECT FROM research_goal WHERE project_id=%s AND id=%s",
                    (ctx.project, goal.id),
                ).fetchone()
            ):
                raise Rejected("version_conflict")
            workflow = uuid4()
            db.execute(
                """INSERT INTO research_decision_head(project_id) VALUES (%s)
                ON CONFLICT(project_id) DO NOTHING""",
                (ctx.project,),
            )
            db.execute("INSERT INTO workflow VALUES (%s,%s,1,1,'active')", (ctx.project, workflow))
            _append_graph(db, ctx, project.policy_id, workflow, 1, Revision("goal_created"))
            event = _event(
                db,
                ctx,
                event_type="Goal.Created",
                aggregate="goal",
                entity=goal.id,
                version=1,
                policy=project.policy_id,
                payload={
                    "workflow": workflow,
                    "pack": pack.id,
                    "pack_sha256": _digest(pack.profile),
                },
            )
            _event(
                db,
                replace(ctx, causation_id=event),
                event_type="Workflow.Revised",
                aggregate="workflow",
                entity=workflow,
                version=1,
                policy=project.policy_id,
                payload={"revision": 1, "reason": "goal_created", "state": "active"},
            )
            db.execute(
                """INSERT INTO research_goal(project_id,id,workflow_id,pack_id,question,created_event)
                VALUES (%s,%s,%s,%s,%s,%s)""",
                (ctx.project, goal.id, workflow, pack.id, goal.question, event),
            )
            for cell in goal.coverage:
                if (
                    not all(0 < len(s.strip()) <= 128 for s in (cell.subject_config, cell.window))
                    or cell.due_at.utcoffset() is None
                    or (
                        cell.subject_version is not None
                        and not 0 < len(cell.subject_version.strip()) <= 128
                    )
                ):
                    raise Rejected("invalid_window")
                db.execute(
                    "INSERT INTO planned_window VALUES (%s,%s,%s,%s,%s,%s,%s)",
                    (
                        ctx.project,
                        goal.id,
                        cell.subject_config,
                        cell.window,
                        cell.due_at,
                        cell.source,
                        cell.subject_version,
                    ),
                )
            _audit(db, ctx, "create_goal", request, "goal_created", event)
            _authorize(db, ctx, grant, Scope.ADMIN)
            return event

    @_retry_contention
    def mark_window_due(
        self, ctx: CommandContext, goal: UUID, subject_config: str, window: str, source_event: UUID
    ) -> UUID:
        request = _request(ctx, "mark_window_due", [goal, subject_config, window, source_event])
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, project, grant):
            workflow, question, pack_id, created, head = _goal(db, ctx, goal)
            key = (ctx.project, goal, subject_config, window)
            source, subject_version, due = _one(
                db.execute(
                    """SELECT source_id,subject_version,due_at<=clock_timestamp() FROM planned_window
                WHERE (project_id,goal_id,subject_config,window_key)=(%s,%s,%s,%s)""",
                    key,
                )
            )
            sources = _sources(db, ctx, (source,))
            prior = db.execute(
                """SELECT event_id FROM due_window WHERE
                (project_id,goal_id,subject_config,window_key)=(%s,%s,%s,%s)""",
                key,
            ).fetchone()
            if source_event != created and (not prior or prior[0] != source_event):
                raise Rejected("source_conflict")
            if event := _replay(db, ctx, request, grant):
                return event
            _check_base(head, ctx)
            pack = _pack(db, ctx.project, pack_id, project.policy_id)
            if not due:
                raise Rejected("window_not_due")
            if prior:
                event = prior[0]
            else:
                event = _event(
                    db,
                    replace(ctx, causation_id=created),
                    event_type="ObservationWindow.Due",
                    aggregate="observation_window",
                    entity=uuid4(),
                    version=1,
                    policy=project.policy_id,
                    payload={
                        "goal": goal,
                        "pack": pack.id,
                        "subject_config": subject_config,
                        "window": window,
                        "subject_version": subject_version,
                    },
                )
                db.execute("INSERT INTO due_window VALUES (%s,%s,%s,%s,%s)", (*key, event))
                step = Step(
                    "baseline", pack.baseline_type, pack.output_schema, pack.max_seconds, pack.caps
                )
                _record(
                    db,
                    replace(ctx, causation_id=event),
                    goal,
                    workflow,
                    pack,
                    Proposal(
                        question,
                        (source,),
                        (),
                        "",
                        (step,),
                        "uncovered_window" if subject_version else "version_unknown_remeasure",
                    ),
                    sources,
                    trigger=event,
                )
            _audit(db, ctx, "mark_window_due", request, "coverage_due", event)
            _authorize(db, ctx, grant, Scope.ADMIN)
            return cast(UUID, event)

    @_retry_contention
    def record_proposal(
        self, ctx: CommandContext, goal: UUID, proposal: Proposal, origin: TaskOrigin | None = None
    ) -> UUID:
        request = _request(
            ctx, "record_proposal", [goal, asdict(proposal), asdict(origin) if origin else None]
        )
        scope = Scope.READ if origin else Scope.ADMIN
        with self._authorized(ctx, scope, write_project=True) as (db, project, grant):
            workflow, _, pack_id, _, head = _goal(db, ctx, goal)
            proposal.ordered_steps()
            if origin:
                _authorize(db, ctx, grant, "proposals:write")
            sources = _sources(db, ctx, proposal.sources)
            if event := _replay(db, ctx, request, grant):
                return event
            _check_base(head, ctx)
            pack = _pack(db, ctx.project, pack_id, project.policy_id)
            live = None
            if origin:
                task_ctx = replace(ctx, expected_version=origin.version)
                live = live_attempt(
                    db, task_ctx, project.policy_id, grant, workflow, origin.task, origin.attempt
                )
                _, manifest = current_manifest(db, ctx, origin.task, origin.attempt)
                if set(proposal.sources) - {item.id for item in manifest}:
                    raise Rejected("material_scope")
            event = _record(
                db,
                ctx,
                goal,
                workflow,
                pack,
                proposal,
                sources,
                run=origin.attempt.run if origin else None,
            )
            _audit(db, ctx, "record_proposal", request, "proposal_recorded", event)
            if live is not None and live.expires <= _clock(db):
                raise Rejected("stale_attempt")
            _authorize(db, ctx, grant, scope)
            return event

    def proposal_receipt(self, ctx: CommandContext, event: UUID) -> ProposalReceipt:
        """The author can recover the compact receipt after returning a lease."""
        with self._authorized(ctx, Scope.READ) as (db, _, grant):
            proposal, run = _one(
                db.execute(
                    """SELECT id,run_id FROM research_proposal
                WHERE (project_id,decided,actor_id,grant_id,consent_version)=(%s,%s,%s,%s,%s)""",
                    (ctx.project, event, ctx.actor, ctx.grant, ctx.consent_version),
                )
            )
            _authorize(db, ctx, grant, "proposals:write" if run else Scope.ADMIN)
            leads = db.execute(
                "SELECT id FROM proposed_lead WHERE project_id=%s AND family_ref=%s ORDER BY id",
                (ctx.project, proposal),
            ).fetchall()
            steps = db.execute(
                """SELECT s.local_id,i.id,i.status FROM proposal_step s JOIN research_intent i
                ON (i.project_id,i.id)=(s.project_id,s.intent_id)
                WHERE s.project_id=%s AND s.proposal_id=%s ORDER BY s.local_id""",
                (ctx.project, proposal),
            ).fetchall()
            return ProposalReceipt(
                event,
                proposal,
                tuple(row[0] for row in leads),
                tuple((node, intent, status) for node, intent, status in steps),
            )
