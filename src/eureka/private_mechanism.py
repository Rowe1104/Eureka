"""Run a frozen, private synthetic counter intervention using installed templates and DARE permits."""

import argparse
import hashlib
import json
import platform
from dataclasses import replace
from os import environ
from pathlib import Path
from uuid import UUID, uuid5

from eureka.counter_experiment import METHOD, SCOPE, TASKS, analyze, delivery, expand_forecast, plan
from eureka.dare.counter_contracts import Cohort, CounterPanel, CounterResult
from eureka.dare.counter_execution import CounterExecution
from eureka.dare.domain.authority import CommandContext, Consent, MaterialConsent, Rejected, Scope
from eureka.dare.domain.claims import ClaimDraft
from eureka.dare.domain.execution import Attempt
from eureka.dare.domain.materials import MaterialObject, Upload
from eureka.dare.domain.research import Explanation, Proposal, Step
from eureka.dare.foundation_refs import checked_sources, version_ancestry
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres import _authorize, _one
from eureka.dare.postgres_claims import PostgresClaims
from eureka.dare.postgres_decisions import PostgresDecisions
from eureka.dare.postgres_research import PostgresResearch
from eureka.dare.postgres_research_foundation import PostgresResearchFoundation
from eureka.dare.research_foundation import (
    Condition,
    ContextManifest,
    EvidenceProfile,
    ExperimentPlan,
    Link,
    ManifestReceipt,
    MechanismHypothesis,
    ResearchDraft,
    ResearchManifest,
)
from eureka.discovery_host import DiscoveryHost, DiscoveryRequest, _parse
from eureka.private_config import DESTINATION, MATERIAL_POLICY, PrivateConfig
from eureka.private_runtime import Deployment, PreviewBuild
from eureka.research_sdk import intervenable_counter
from eureka.research_sdk.private_method import signed_plan


class CounterStudy(PostgresResearchFoundation):
    def __init__(self, pg: str, store: MaterialStore, config: PrivateConfig) -> None:
        super().__init__(pg, store)
        self.config = config
        self.goal = self.config.ref("goal")
        self.source = self.config.ref("study/source")
        self.execution = CounterExecution(pg, store)
        self.decisions = PostgresDecisions(pg)
        self.claims = PostgresClaims(pg)
        self.research = PostgresResearch(pg)

    def ctx(self, who: str, operation: str, expected: int = 0) -> CommandContext:
        return self.config.context(who, "wp03/" + operation, expected)

    def freeze(
        self, context: UUID | None = None
    ) -> tuple[UUID, UUID, UUID, UUID, CounterPanel, str]:
        ctx = self.ctx("researcher", "candidate")
        discovery = DiscoveryHost(self._conninfo, self.store)
        request = DiscoveryRequest(
            goal=self.goal,
            sources=(self.source,),
            conditions=(Condition(id="q1", features={"input": 3}),),
            method_ref=self.config.ref("study/method/observe"),
        )
        if context is None:
            context = discovery.run(ctx, request)
        with self._authorized(ctx, Scope.RESEARCH_READ) as (db, _, grant):
            hyp, payload, review = _one(
                db.execute(
                    """
                SELECT h.version_ref,h.payload,r.version_ref FROM research_version h
                JOIN research_version r ON (r.project_id,r.goal_ref,r.kind)=(h.project_id,h.goal_ref,'hypothesis_review')
                  AND r.links @> jsonb_build_array(jsonb_build_object('role','mechanism_hypothesis','version_ref',h.version_ref))
                WHERE (h.project_id,h.goal_ref,h.kind)=(%s,%s,'mechanism_hypothesis')
                    AND h.links @> jsonb_build_array(jsonb_build_object('role','context_manifest','version_ref',%s::uuid))
                    AND r.payload->>'reviewer'='independent-contrast-audit@1' AND r.payload->>'disposition'='retain'
                ORDER BY h.revision DESC LIMIT 1""",
                    (ctx.project, self.goal, context),
                )
            )
            (manifest_payload,) = _one(
                db.execute(
                    "SELECT payload FROM research_version WHERE (project_id,goal_ref,kind,version_ref)=(%s,%s,'context_manifest',%s)",
                    (ctx.project, self.goal, context),
                )
            )
            observed = ContextManifest.model_validate(manifest_payload).discovery
            if (
                observed is None
                or observed.status != "candidate"
                or observed.method_ref != request.method_ref
            ):
                raise Rejected("counter_candidate_required")
            withdrawn, refs = version_ancestry(db, ctx, review)
            checked_sources(db, ctx, refs)
            if set(refs) != {self.source}:
                raise Rejected("counter_source_or_exposure_mismatch")
            if withdrawn:
                raise Rejected("withdrawn_reference")
            _authorize(db, ctx, grant, Scope.RESEARCH_READ)
        h = MechanismHypothesis.model_validate(payload)
        if h.forecast is None:
            raise Rejected("counter_predictions_incomplete")
        _, objects = discovery._objects(ctx, request)
        forecast = expand_forecast(
            h, _parse(self.store.read(ctx.project, objects[0])), observed.conditions
        )
        exp = plan(hyp, review, forecast)
        if exp.counter_panel is None:
            raise Rejected("counter_plan_required")
        key = str(review)

        def draft(
            label: str,
            body: ExperimentPlan | EvidenceProfile | ResearchManifest,
            links: tuple[Link, ...],
            extra: tuple[UUID, ...] = (),
        ) -> ResearchDraft:
            return ResearchDraft(
                goal_ref=self.goal,
                record_id=uuid5(review, label),
                source_refs=(self.source, *extra),
                links=links,
                payload=body,
            )

        plan_ref = self.record_research_version(
            self.ctx("researcher", key + "/plan"),
            draft(
                "plan",
                exp,
                (
                    Link(role="mechanism_hypothesis", version_ref=hyp),
                    Link(role="hypothesis_review", version_ref=review),
                ),
            ),
        )
        pl = Link(role="experiment_plan", version_ref=plan_ref)
        claim, _ = self.claims.register_claim(
            self.ctx("researcher", key + "/claim"),
            ClaimDraft(
                self.goal,
                hyp,
                h.mechanism,
                h.prediction,
                SCOPE,
                h.alternatives[0].prediction,
                h.falsifier,
                "privately test independently reviewed counter forecast",
                (self.source,),
            ),
        )
        profile = EvidenceProfile(
            claim_ref=claim,
            claim_class="constructible",
            scope=SCOPE,
            required=("E4", "E5"),
            independence=exp.independent_unit,
            held_conditions=exp.held_conditions,
            comparisons=exp.controls,
            supports=exp.criteria,
            challenges=exp.criteria,
            inconclusive=exp.missing,
            statistics=exp.analysis,
            minimum_units=30,
        )
        profile_ref = self.record_research_version(
            self.ctx("researcher", key + "/profile"), draft("profile", profile, (pl,))
        )
        code_archive = {
            "language": "python",
            "path": "intervenable_counter.py",
            "source": Path(intervenable_counter.__file__).read_text("utf8"),
        }
        code_sha = hashlib.sha256(
            json.dumps(code_archive, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        code = self.code_snapshot(ctx, self.config.ref("wp03/code/sha256/" + code_sha))
        manifest = ResearchManifest(
            code=code,
            environment=platform.python_implementation() + "@" + platform.python_version(),
            dependencies="Python standard library for the fixed counter",
            model_version="none",
            prompt_version="none",
            data_versions=(self.source,),
            seeds=("deterministic fixed finite roster",),
            method_version=METHOD,
            protocol_version=METHOD,
            scoring_version=signed_plan("behavior")["manifest"]["image_sha256"],
            resources=exp.resources,
            snapshot_ref=None,
        )
        manifest_ref = self.freeze_research_manifest(
            self.ctx("manager", key + "/freeze"),
            draft(
                "manifest",
                manifest,
                (pl, Link(role="evidence_profile", version_ref=profile_ref)),
                (code.artifact_ref,),
            ),
        )
        return context, hyp, plan_ref, manifest_ref, exp.counter_panel, code_sha

    def propose(self, manifest: UUID, panel: CounterPanel) -> dict[str, UUID]:
        ctx = self.ctx("researcher", str(manifest) + "/propose")
        with self._authorized(ctx, Scope.ADMIN) as (db, _, _):
            prior = db.execute(
                """SELECT p.revision FROM research_proposal p JOIN audit a
                ON (a.project_id,a.event_id)=(p.project_id,p.decided)
                WHERE (a.project_id,a.actor_id,a.command_id)=(%s,%s,%s)""",
                (ctx.project, ctx.actor, ctx.command_id),
            ).fetchone()
            version = (
                prior[0]
                if prior
                else _one(
                    db.execute(
                        """SELECT w.head_revision FROM workflow w JOIN research_goal g
                ON (g.project_id,g.workflow_id)=(w.project_id,w.id) WHERE (g.project_id,g.id)=(%s,%s)""",
                        (ctx.project, self.goal),
                    )
                )[0]
            )
        first = panel.assignments[0]
        steps = tuple(
            Step(
                name,
                name,
                "obs@1",
                60,
                {
                    "action": 150,
                    "world_tick": sum(
                        a.length * len(a.order) for a in panel.assignments if a.cohort == cohort
                    ),
                },
                depends_on=(TASKS["primary"],) if cohort == "replication" else (),
            )
            for cohort, name in TASKS.items()
        )
        body = Proposal(
            SCOPE,
            (self.source,),
            (
                Explanation("retained candidate", str(first.primary_prediction)),
                Explanation("competing prediction", str(first.competing_predictions[-1])),
            ),
            str(manifest),
            steps,
        )
        receipt = self.research.proposal_receipt(
            ctx,
            self.research.record_proposal(replace(ctx, expected_version=version), self.goal, body),
        )
        if any(s != "compiled" for _, _, s in receipt.steps):
            raise Rejected("counter_plan_waiting:" + ",".join(s for _, _, s in receipt.steps))
        return {name: intent for name, intent, _ in receipt.steps}

    def material_grant(self, who: str, manifest: UUID, cohort: Cohort | None) -> UUID:
        """Issue immutable selections from the admitted panel, through the existing DARE grant command."""
        base = self.ctx(who, "material-selection")
        scopes = (
            (Scope.READ, Scope.RESEARCH_READ)
            if who == "staff"
            else (Scope.READ, Scope.RESEARCH_READ, Scope.ADMIN)
        )
        with self._authorized(base, Scope.RESEARCH_READ) as (db, _, grant):
            for scope in scopes:
                _authorize(db, base, grant, scope)
            sources = [
                row[0]
                for row in db.execute(
                    """
                SELECT a.id FROM counter_measurement m JOIN artifact_version a
                    ON (a.project_id,a.producer_run)=(m.project_id,m.run_id)
                JOIN run r ON (r.project_id,r.id)=(m.project_id,m.run_id)
                JOIN task t ON (t.project_id,t.id)=(r.project_id,r.task_id)
                JOIN research_intent i ON (i.project_id,i.id)=(t.project_id,t.package_ref)
                WHERE (m.project_id,m.manifest_ref)=(%s,%s) AND (%s::text IS NULL OR m.cohort=%s)
                  AND i.package->>'discriminator'=%s AND a.visibility='restricted'
                  AND a.schema_id=CASE WHEN m.cohort='primary' THEN %s::uuid ELSE %s::uuid END
                ORDER BY m.cohort,a.id""",
                    (
                        base.project,
                        manifest,
                        cohort,
                        cohort,
                        str(manifest),
                        self.config.ref("wp03/schema/counter_panel"),
                        self.config.ref("wp03/schema/counter_replication"),
                    ),
                )
            ]
            if len(sources) != (2 if cohort is None else 1):
                raise Rejected("counter_material_mismatch")
        ref = (
            self.config.ref("wp03/results-reader")
            if who == "staff"
            else uuid5(manifest, "validator/" + str(cohort))
        )
        self.issue_grant(
            self.ctx("manager", "material-selection/" + str(ref)),
            Consent(ref, base.actor, 1, scopes, self.config.expires),
            materials=MaterialConsent(
                MATERIAL_POLICY,
                DESTINATION,
                "task_workspace",
                ("structured_observation",),
                0,
                tuple(sources),
            ),
        )
        return ref

    def run(self, context: UUID | None = None) -> dict[str, object]:
        context, hyp, plan_ref, manifest, panel, code_sha = self.freeze(context)
        intents = self.propose(manifest, panel)
        results = {}
        for index, (cohort, name) in enumerate(TASKS.items()):
            result = self.cohort(manifest, panel, code_sha, cohort, intents[name], index)
            results[cohort] = result
        self.material_grant("staff", manifest, None)
        verdicts = [r.verdict for r in results.values()]
        direction = verdicts[0] if len(set(verdicts)) == 1 else "inconclusive"
        return dict(
            project_id=str(self.config.ref("project")),
            goal_ref=str(self.goal),
            context_ref=str(context),
            hypothesis_ref=str(hyp),
            plan_ref=str(plan_ref),
            manifest_ref=str(manifest),
            verdict=direction,
            cohorts={
                k: v.model_dump(mode="json", exclude={"observations"}) for k, v in results.items()
            },
        )

    def cohort(
        self,
        manifest: UUID,
        panel: CounterPanel,
        code_sha: str,
        cohort: Cohort,
        intent: UUID,
        index: int,
    ) -> CounterResult:
        who = "program" if cohort == "primary" else "replicator"
        prefix = f"{manifest}/{cohort}"
        judge = self.ctx("validator", prefix + "/verification", index)
        self.decisions.decide(self.ctx("scanner", prefix + "/decision"))
        with self._authorized(judge, Scope.RESEARCH_READ) as (db, _, _):
            (g,) = _one(
                db.execute(
                    "SELECT id FROM grant_record WHERE project_id=%s AND actor_id=%s AND agent_id=actor_id",
                    (judge.project, self.config.ref(who)),
                )
            )
            row = db.execute(
                """SELECT t.workflow_id,t.id,t.state,t.row_version,r.id,r.lease_id,r.attempt_no,
                    l.actor_id,a.id,p.id,p.state
                FROM decision_task d JOIN task t ON (t.project_id,t.id)=(d.project_id,d.task_id)
                LEFT JOIN research_permit p ON (p.project_id,p.task_id)=(d.project_id,t.id)
                LEFT JOIN run r ON (r.project_id,r.id)=(p.project_id,p.consumed_run)
                LEFT JOIN lease l ON (l.project_id,l.id)=(r.project_id,r.lease_id)
                LEFT JOIN artifact_version a ON (a.project_id,a.producer_run)=(r.project_id,r.id)
                WHERE (d.project_id,d.intent_id)=(%s,%s)
                ORDER BY p.task_version DESC NULLS LAST LIMIT 1""",
                (judge.project, intent),
            ).fetchone()
        if row is None:
            raise Rejected("counter_waiting_for_permit")
        (
            workflow,
            task,
            state,
            version,
            run_id,
            lease,
            generation,
            owner,
            artifact,
            permit,
            pstate,
        ) = row

        def executor(label: str, v: int) -> CommandContext:
            return replace(self.ctx(who, prefix + "/" + str(permit) + "/" + label, v), grant=g)

        if state == "READY" and pstate == "ISSUED":
            actor = executor("claim", version)
            offer = self.execution.get_task(actor, task)
            if not offer.claim or offer.claim.permit != permit:
                raise Rejected("counter_waiting_for_permit")
            attempt = self.execution.claim(actor, offer.claim).attempt
            run_id, lease, generation, owner = (
                attempt.run,
                attempt.lease,
                attempt.generation,
                actor.actor,
            )
            version += 1
            state = "LEASED"
        if run_id and owner != self.config.ref(who):
            raise Rejected("counter_executor_mismatch")
        if state in ("LEASED", "RUNNING"):
            attempt = Attempt(lease, run_id, generation)
            actor = executor("output", version)
            raw = self.execution.panel(
                actor, workflow, task, attempt, manifest, cohort, self.source, code_sha
            )
            assignment = self.execution.executor_assignment(actor, workflow, task, attempt)
            artifact = self.execution.init_upload(
                actor,
                workflow,
                task,
                attempt,
                Upload(
                    assignment.artifact_kind,
                    assignment.destination,
                    assignment.schema,
                    hashlib.sha256(raw).hexdigest(),
                    len(raw),
                ),
            )
            try:
                self.execution.upload(actor, workflow, task, attempt, artifact, raw)
            except Rejected as err:
                if str(err) != "already_uploaded":
                    raise
            self.execution.submit_report(
                executor("submit", version),
                workflow,
                task,
                attempt,
                (artifact,),
                "observed",
                "finite offline intervention panel",
                {"manifest": str(manifest), "cohort": cohort},
            )
            version += 1
            state = "SUBMITTED"
        output = {}
        if artifact and run_id:
            judge = replace(judge, grant=self.material_grant("validator", manifest, cohort))
            with self._authorized(judge, Scope.RESEARCH_READ) as (db, _, grant):
                checked_sources(db, judge, [artifact])
                obj = MaterialObject(
                    *_one(
                        db.execute(
                            """SELECT a.id,coalesce(ro.physical_version,a.object_version),
                    a.sha256,a.byte_length,a.media_type,a.schema_id FROM artifact_version a LEFT JOIN restored_object ro
                    ON (ro.project_id,ro.id)=(a.project_id,a.id) WHERE (a.project_id,a.id,a.producer_run)=(%s,%s,%s)""",
                            (judge.project, artifact, run_id),
                        )
                    )
                )
                (expected,) = _one(
                    db.execute(
                        """SELECT output FROM counter_measurement WHERE
                    (project_id,run_id,manifest_ref,cohort)=(%s,%s,%s,%s)""",
                        (judge.project, run_id, manifest, cohort),
                    )
                )
                _authorize(db, judge, grant, Scope.RESEARCH_READ)
            output = expected
            if json.loads(self.store.read(judge.project, obj)) != delivery(output):
                raise Rejected("counter_material_mismatch")
        if state == "SUBMITTED":
            self.claims.begin_validation(
                self.ctx("validator", prefix + "/begin", version), workflow, task
            )
            state, version = "VALIDATING", version + 1
        if state == "VALIDATING" and artifact:
            self.claims.complete_validation(
                self.ctx("validator", prefix + "/validate", version),
                workflow,
                task,
                run_id=run_id,
                passed=True,
                reason="exact metered source and versioned delivery verified",
                artifacts=(artifact,),
            )
        elif state not in ("ACCEPTED", "FAILED", "REJECTED", "CANCELLED"):
            raise Rejected("counter_waiting_for_permit")
        result = analyze(judge.project, manifest, cohort, panel, run_id, output)
        result = result.model_copy(
            update=dict(
                permit_ref=permit,
                executor_ref=owner,
                validator_ref=judge.actor,
                method_ref=self.config.ref("study/method/" + TASKS[cohort]),
                artifact_ref=artifact,
            )
        )
        receipt = ManifestReceipt(
            actual_versions=(METHOD, code_sha, result.evp_analysis_sha256),
            cost_units=0,
            result=result.verdict,
            fault=None if artifact else state,
            source_refs=(artifact,) if artifact else (self.source,),
            counter_result=result,
        )
        self._append(judge, manifest, receipt, None)
        return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=UUID)
    parser.add_argument("candidate")
    parser.add_argument(
        "--context", type=UUID, help="existing retained WP-02 discovery context version"
    )
    args = parser.parse_args()
    host = Deployment.load()
    if args.project != host.config.ref("project") or environ.get("EUREKA_PRIVATE_PREVIEW") != "1":
        raise Rejected("synthetic_preview_required")
    stamp = PreviewBuild.model_validate_json(Path("/run/eureka-preview/build.json").read_bytes())
    if (
        stamp.work_package != "WP-03"
        or stamp.freshness != "current"
        or stamp.tested_candidate_sha != args.candidate
    ):
        raise Rejected("synthetic_preview_required")
    host.check()
    print(
        json.dumps(
            dict(
                tested_candidate_sha=args.candidate,
                **CounterStudy(host.connections.pg, host.store, host.config).run(args.context),
            )
        )
    )


if __name__ == "__main__":
    main()
