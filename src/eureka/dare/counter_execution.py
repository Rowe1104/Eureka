"""Execute the installed finite counter under the claimed task's lease and reserved resources."""

import json
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from eureka.counter_experiment import METHOD, TASKS, CounterProgram, delivery_bytes, method_digest
from eureka.dare.counter_contracts import Cohort, CounterRegime
from eureka.dare.counter_planning import (
    approved_counter_methods,
    check_plan_authority,
    parse_counter_environment,
)
from eureka.dare.domain.authority import CommandContext, Rejected
from eureka.dare.domain.execution import Attempt
from eureka.dare.foundation_refs import checked_sources, version_ancestry
from eureka.dare.postgres import _digest, _one
from eureka.dare.postgres_budget import Entry, _post, settle_evidence
from eureka.dare.postgres_execution import PostgresExecution
from eureka.dare.research_foundation import ExperimentPlan


class CounterExecution(PostgresExecution):
    def panel(
        self,
        ctx: CommandContext,
        workflow: UUID,
        task: UUID,
        attempt: Attempt,
        manifest: UUID,
        cohort: Cohort,
        source: UUID,
        code_sha256: str,
    ) -> bytes:
        issued = self.context(ctx, workflow, task, attempt)
        if issued.truncated or tuple(i.ref for i in issued.items) != (source,):
            raise Rejected("counter_material_mismatch")
        with self._live(ctx, workflow, task, attempt) as (db, live):
            # Bind this exact permit, installed method and prospective manifest. The program
            # receives only the stimulus and arm order, never database access or predictions.
            payload, package, package_digest, requirements = _one(
                db.execute(
                    """
                SELECT p.payload,i.package,t.package_sha256,tpl.requirements FROM task t
                JOIN research_intent i ON (i.project_id,i.id)=(t.project_id,t.package_ref)
                JOIN research_version m ON (m.project_id,m.goal_ref,m.version_ref)=(i.project_id,i.goal_id,%s)
                CROSS JOIN LATERAL jsonb_array_elements(m.links) l
                JOIN research_version p ON p.project_id=m.project_id AND p.version_ref=(l->>'version_ref')::uuid
                JOIN approved_method a ON (a.project_id,a.id,a.policy_id)=(i.project_id,(i.package->>'method')::uuid,t.policy_id)
                JOIN research_template tpl ON (tpl.project_id,tpl.id,tpl.method_id)=(a.project_id,(i.package->>'template')::uuid,a.id)
                WHERE (t.project_id,t.id)=(%s,%s) AND m.kind='research_manifest' AND p.kind='experiment_plan'
                    AND tpl.task_type=%s AND tpl.protocol=%s AND a.spec_sha256=i.package->>'method_sha256'
                    AND m.payload->'code'->>'sha256'=%s""",
                    (manifest, ctx.project, task, TASKS[cohort], METHOD, code_sha256),
                )
            )
            environment = parse_counter_environment(requirements)
            if (
                package_digest != _digest(package)
                or package.get("method_sha256") != method_digest(TASKS[cohort], requirements)
                or package.get("discriminator") != str(manifest)
                or package.get("verification") != METHOD
            ):
                raise Rejected("counter_freeze_mismatch")
            withdrawn, sources = version_ancestry(db, ctx, manifest)
            checked_sources(db, ctx, sources)
            if withdrawn:
                raise Rejected("withdrawn_reference")
            panel = ExperimentPlan.model_validate(payload).counter_panel
            if panel is None:
                raise Rejected("counter_plan_required")
            if panel.methods is not None:
                check_plan_authority(db, ctx, manifest)
                current = approved_counter_methods(
                    db, ctx.project, live.policy, UUID(package["goal"]), panel
                )
                frozen = panel.methods[cohort]
                if (
                    current != panel.methods
                    or package["method"] != str(frozen.method_ref)
                    or package["method_sha256"] != frozen.method_sha256
                    or package["template"] != str(frozen.template_ref)
                    or package["template_sha256"] != frozen.template_sha256
                ):
                    raise Rejected("counter_freeze_mismatch")
            assignments = [
                (a.unit, a.length, tuple(a.order)) for a in panel.assignments if a.cohort == cohort
            ]
            previous = db.execute(
                """SELECT r.task_id,c.output,l.actor_id FROM counter_measurement c JOIN run r
                ON (r.project_id,r.id)=(c.project_id,c.run_id) JOIN lease l ON (l.project_id,l.id)=(r.project_id,r.lease_id)
                WHERE (c.project_id,c.manifest_ref,c.cohort)=(%s,%s,%s)""",
                (ctx.project, manifest, cohort),
            ).fetchone()
            if previous:
                if (previous[0], previous[2]) != (task, ctx.actor):
                    raise Rejected("counter_already_measured")
                return delivery_bytes(previous[1])
            amounts = {
                "action": sum(len(arms) for _, _, arms in assignments),
                "world_tick": sum(n * len(arms) for _, n, arms in assignments),
            }
            accounts = db.execute(
                """SELECT a.id,a.unit_ref,r.remaining-r.unknown_held
                FROM reservation r JOIN budget_account a ON (a.project_id,a.id)=(r.project_id,r.account_id)
                WHERE (r.project_id,r.run_id)=(%s,%s) AND a.kind='resource' AND NOT r.closed
                    AND a.starts_at<=clock_timestamp() AND clock_timestamp()<a.ends_at
                ORDER BY a.id FOR UPDATE OF a,r""",
                (ctx.project, attempt.run),
            ).fetchall()
            # Resolve the invocation key before interpreting available units: a pending
            # invocation already holds its full exposure. A shortfall rolls back a new key.
            admitted = db.execute(
                """INSERT INTO counter_invocation VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING run_id""",
                (ctx.project, attempt.run, manifest, cohort),
            ).fetchone()
            if admitted is None:
                (launched,) = _one(
                    db.execute(
                        "SELECT run_id FROM counter_invocation WHERE (project_id,manifest_ref,cohort)=(%s,%s,%s)",
                        (ctx.project, manifest, cohort),
                    )
                )
                raise Rejected(
                    "counter_invocation_pending"
                    if launched == attempt.run
                    else "counter_unresolved_prior_run"
                )
            if {unit for _, unit, _ in accounts} != amounts.keys() or any(
                available < amounts[unit] for _, unit, available in accounts
            ):
                raise Rejected("counter_budget_required")
            for account, unit, _ in accounts:
                n = amounts[unit]
                db.execute(
                    """UPDATE reservation SET unknown_held=unknown_held+%s
                    WHERE (project_id,run_id,account_id)=(%s,%s,%s)""",
                    (n, ctx.project, attempt.run, account),
                )
                _post(
                    db,
                    ctx,
                    live.policy,
                    attempt.run,
                    account,
                    Entry("unknown", attempt.run, n, unknown=n),
                )
            regime: CounterRegime | None = None
            if environment is not None:
                (invocation_number,) = _one(
                    db.execute(
                        "SELECT count(*) FROM counter_invocation WHERE project_id=%s",
                        (ctx.project,),
                    )
                )
                regime = environment.regime_for_invocation(int(invocation_number))
        program = (
            CounterProgram(assignments)
            if regime is None
            else CounterProgram(assignments, regime=regime)
        )
        raw = program.execute(issued)
        try:
            output = json.loads(raw)
        except ValueError as error:
            raise Rejected("counter_invalid_output") from error
        expected_keys = {
            f"{unit}_{arm}{suffix}"
            for unit, _, arms in assignments
            for arm in arms
            for suffix in ("", "_ticks")
        }
        if (
            not isinstance(output, dict)
            or output.keys() != expected_keys
            or any(type(value) is not int for value in output.values())
        ):
            raise Rejected("counter_invalid_output")
        visits = sum(output[f"{unit}_{arm}_ticks"] for unit, _, arms in assignments for arm in arms)
        if not 0 < visits <= amounts["world_tick"] or any(
            output[f"{unit}_{arm}_ticks"] < 0 for unit, _, arms in assignments for arm in arms
        ):
            raise Rejected("counter_invalid_meter")
        with self._live(ctx, workflow, task, attempt) as (db, live):
            if panel.methods is not None:
                check_plan_authority(db, ctx, manifest)
            withdrawn, sources = version_ancestry(db, ctx, manifest)
            checked_sources(db, ctx, sources)
            if withdrawn:
                raise Rejected("withdrawn_reference")
            db.execute(
                "INSERT INTO counter_measurement VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (
                    ctx.project,
                    attempt.run,
                    manifest,
                    cohort,
                    amounts["action"],
                    visits,
                    Jsonb(output),
                ),
            )
            for account, _, _ in accounts:
                evidence = uuid4()
                db.execute(
                    "SELECT counter_meter_evidence(%s,%s,%s)", (attempt.run, account, evidence)
                )
                settle_evidence(db, ctx, live.policy, evidence)
        return delivery_bytes(output)
