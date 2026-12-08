"""Bind the selected research direction to the private host's approved experimental method."""

from uuid import UUID, uuid5

from eureka.agenda_counter import PLANNER, selected_counter_plan
from eureka.agenda_host import SelectedDirection, selected_direction
from eureka.dare.counter_planning import approved_counter_methods, counter_step
from eureka.dare.domain.authority import Rejected, Scope
from eureka.dare.postgres import _authorize, _one
from eureka.dare.research_foundation import (
    ExperimentPlan,
    HypothesisReview,
    Link,
    MechanismHypothesis,
    ResearchDraft,
)
from eureka.discovery_host import _VersionCommands
from eureka.private_mechanism import CounterStudy

RESTART = {
    "missing_method": "Install or approve the matching primary and independent repeat methods.",
    "missing_template": "Install the approved method templates for this project policy.",
    "counter_experiment_unavailable": "Select a proposal within the installed experimental design.",
    "counter_forecast_unavailable": "Select a proposal with forecasts defined over the installed roster.",
    "missing_budget": "Re-evaluate the proposal with the full frozen resource estimate.",
    "counter_source_unavailable": "Select the public observation version of this installed counter.",
    "counter_method_version_mismatch": "Restore the exact approved implementation or select a new plan.",
    "counter_freeze_mismatch": "Reconcile the frozen version and its approved method bindings.",
    "counter_waiting_for_permit": "Resume when the Decision Service issues the applicable permit.",
    "counter_invocation_pending": "Reconcile the original invocation before resuming.",
    "counter_unresolved_prior_run": "Reconcile the earlier run for this frozen cohort before resuming.",
    "counter_budget_required": "Resume when the live reservation covers the complete cohort.",
    "object_not_ready": "Restore the authorized physical version of the missing material.",
}


class AgendaCounterStudy(CounterStudy):
    def _admit(
        self, selection: UUID
    ) -> tuple[SelectedDirection, MechanismHypothesis, ExperimentPlan, UUID]:
        identity = uuid5(selection, PLANNER)
        ctx = self.ctx("researcher", str(identity) + "/plan")
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, project, grant):
            _authorize(db, ctx, grant, Scope.RESEARCH_READ)
            chosen = selected_direction(db, ctx, self.goal, selection)
            if tuple(s.id for s in chosen.source_versions) != (self.source,):
                raise Rejected("counter_source_unavailable")
            exp = selected_counter_plan(
                chosen.proposal, chosen.hypothesis_version, chosen.review_version
            )
            panel = exp.counter_panel
            assert panel is not None
            methods = approved_counter_methods(db, ctx.project, project.policy_id, self.goal, panel)
            if chosen.proposal.required_method != methods["primary"].method_ref:
                raise Rejected("missing_method")
            costs = [counter_step(panel, cohort).resource_caps for cohort in methods]
            estimate = chosen.proposal.resource_estimate
            if not estimate or any(
                sum(c[unit] for c in costs) > estimate.get(unit, 0) for unit in costs[0]
            ):
                raise Rejected("missing_budget")
            exp = exp.model_copy(
                update={"counter_panel": panel.model_copy(update={"methods": methods})}
            )
            draft = ResearchDraft(
                goal_ref=self.goal,
                record_id=uuid5(identity, "plan"),
                source_refs=(self.source,),
                links=(
                    Link(role="context_manifest", version_ref=chosen.selection_version),
                    Link(role="research_unit", version_ref=chosen.unit_version),
                    Link(role="mechanism_hypothesis", version_ref=chosen.hypothesis_version),
                    Link(role="hypothesis_review", version_ref=chosen.review_version),
                ),
                payload=exp,
            )
            previous = db.execute(
                "SELECT payload FROM research_version WHERE (project_id,goal_ref,kind,record_id,revision)=(%s,%s,'experiment_plan',%s,1)",
                (ctx.project, self.goal, draft.record_id),
            ).fetchone()
            if previous and ExperimentPlan.model_validate(previous[0]) != exp:
                raise Rejected("counter_freeze_mismatch")
            plan_ref = _VersionCommands(db)._record(ctx, draft, "record_agenda_counter_plan")
            (raw,) = _one(
                db.execute(
                    "SELECT payload FROM research_version WHERE (project_id,version_ref)=(%s,%s)",
                    (ctx.project, chosen.hypothesis_version),
                )
            )
            _authorize(db, ctx, grant, Scope.RESEARCH_READ)
            return chosen, MechanismHypothesis.model_validate(raw), exp, plan_ref

    def _wait(self, selection: UUID, reason: str) -> dict[str, object]:
        result: dict[str, object] = dict(
            status="waiting", selection_version_ref=str(selection), reason=reason
        )
        if reason in {
            "forbidden",
            "stale_generation",
            "withdrawn_reference",
            "material_scope",
            "gate_closed",
            "agenda_selection_unavailable",
        }:
            result["restart_condition"] = (
                "Recheck current authority, source access and an eligible selection."
            )
            return result
        restart = RESTART.get(reason)
        if restart is None and reason.startswith("counter_plan_waiting:"):
            restart = "Re-evaluate the compiled steps when the indicated requirement changes."
        if restart is None:
            raise Rejected(reason)
        result["restart_condition"] = restart
        identity = uuid5(selection, PLANNER + "/wait/" + reason)
        ctx = self.ctx("researcher", str(identity))
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, _, grant):
            _authorize(db, ctx, grant, Scope.RESEARCH_READ)
            chosen = selected_direction(db, ctx, self.goal, selection)
            ref = _VersionCommands(db).record_research_version(
                ctx,
                ResearchDraft(
                    goal_ref=self.goal,
                    record_id=identity,
                    source_refs=tuple(s.id for s in chosen.source_versions),
                    links=(
                        Link(role="context_manifest", version_ref=selection),
                        Link(role="mechanism_hypothesis", version_ref=chosen.hypothesis_version),
                    ),
                    payload=HypothesisReview(
                        generator="agenda-replay@1",
                        reviewer=PLANNER,
                        structure="Selected plan preconditions",
                        sources="Exact selected versions",
                        discrimination="Requires a matching finite experiment",
                        duplication="Original selection and planner revision",
                        feasibility=reason,
                        rebuttal=restart,
                        disposition="wait",
                        reason=reason,
                    ),
                ),
            )
            result["wait_version_ref"] = str(ref)
        return result

    def run_selected(self, selection: UUID) -> dict[str, object]:
        try:
            chosen, h, exp, plan_ref = self._admit(selection)
            frozen = self._freeze_plan(
                chosen.context_version,
                chosen.hypothesis_version,
                chosen.review_version,
                h,
                exp,
                selection=chosen,
                plan_ref=plan_ref,
            )
            result = self._run_frozen(frozen, chosen)
        except Rejected as error:
            return self._wait(selection, str(error))
        return dict(
            selection_version_ref=str(selection),
            unit_version_ref=str(chosen.unit_version),
            review_version_ref=str(chosen.review_version),
            planner_version=PLANNER,
            **result,
        )
