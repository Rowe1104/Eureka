"""Run a frozen, private synthetic counter intervention using installed templates and DARE permits."""

import argparse
import hashlib
import json
import platform
from dataclasses import replace
from os import environ
from pathlib import Path
from uuid import UUID, uuid4, uuid5

from eureka.agenda_counter import PLANNER
from eureka.agenda_host import SelectedDirection
from eureka.counter_experiment import (
    METHOD,
    SCOPE,
    TASKS,
    analyze,
    code_archive,
    delivery,
    delivery_bytes,
    expand_forecast,
    plan,
)
from eureka.dare.counter_contracts import Cohort, CounterPanel, CounterResult
from eureka.dare.counter_execution import CounterExecution
from eureka.dare.counter_planning import counter_step
from eureka.dare.domain.authority import CommandContext, Consent, MaterialConsent, Rejected, Scope
from eureka.dare.domain.claims import ClaimDraft
from eureka.dare.domain.execution import Attempt
from eureka.dare.domain.materials import MaterialObject, Upload
from eureka.dare.domain.research import Explanation, Proposal
from eureka.dare.foundation_refs import checked_sources, version_ancestry
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres import _authorize, _grants, _one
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
    ResearchFinding,
    ResearchManifest,
)
from eureka.discovery_host import DiscoveryHost, DiscoveryRequest, _parse, _VersionCommands
from eureka.private_config import DESTINATION, MATERIAL_POLICY, PrivateConfig
from eureka.private_runtime import Deployment, PreviewBuild
from eureka.research_sdk.analyzer_v1 import digest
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
        return self._freeze_plan(context, hyp, review, h, plan(hyp, review, forecast))

    def _freeze_plan(
        self,
        context: UUID,
        hyp: UUID,
        review: UUID,
        h: MechanismHypothesis,
        exp: ExperimentPlan,
        *,
        selection: SelectedDirection | None = None,
        plan_ref: UUID | None = None,
    ) -> tuple[UUID, UUID, UUID, UUID, CounterPanel, str]:
        if exp.counter_panel is None:
            raise Rejected("counter_plan_required")
        identity = uuid5(selection.selection_version, PLANNER) if selection else review
        key = str(identity)
        scope = "Public synthetic counter, input lengths 3 through 62" if selection else SCOPE

        def draft(
            label: str,
            body: ExperimentPlan | EvidenceProfile | ResearchManifest,
            links: tuple[Link, ...],
            extra: tuple[UUID, ...] = (),
        ) -> ResearchDraft:
            return ResearchDraft(
                goal_ref=self.goal,
                record_id=uuid5(identity, label),
                source_refs=(self.source, *extra),
                links=links,
                payload=body,
            )

        plan_ref = plan_ref or self.record_research_version(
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
                scope,
                h.alternatives[0].prediction,
                h.falsifier,
                "privately test independently reviewed counter forecast",
                (self.source,),
            ),
        )
        profile = EvidenceProfile(
            claim_ref=claim,
            claim_class="constructible",
            scope=scope,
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
        code_sha = digest(code_archive())
        code = self.code_snapshot(
            self.ctx("researcher", key + "/code"), self.config.ref("wp03/code/sha256/" + code_sha)
        )
        manifest = ResearchManifest(
            code=code,
            environment=platform.python_implementation() + "@" + platform.python_version(),
            dependencies="Python standard library for the fixed counter",
            model_version="offline replay; provider model unverified" if selection else "none",
            prompt_version=f"agenda@1/context/{context}" if selection else "none",
            data_versions=(self.source,),
            seeds=("deterministic fixed finite roster",),
            method_version=METHOD,
            protocol_version=PLANNER if selection else METHOD,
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

    def propose(
        self, manifest: UUID, panel: CounterPanel, selection: SelectedDirection | None = None
    ) -> dict[str, UUID]:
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
        steps = tuple(counter_step(panel, cohort) for cohort in TASKS)
        body = Proposal(
            selection.proposal.question if selection else SCOPE,
            (self.source,),
            tuple(
                Explanation(h.mechanism, str(h.prediction)) for h in selection.proposal.hypotheses
            )
            if selection
            else (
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
        if (who, cohort) not in (
            ("staff", None),
            ("counter-reviewer", None),
            ("validator", "primary"),
            ("validator", "replication"),
        ):
            raise Rejected("counter_grant_scope")
        base = self.ctx(who, "material-selection")
        scopes = (
            (Scope.READ, Scope.RESEARCH_READ)
            if who == "staff"
            else (Scope.READ, Scope.RESEARCH_READ, Scope.ADMIN)
        )
        with self._authorized(self.ctx("manager", "select-results"), Scope.ADMIN) as (db, _, _):
            grant = _grants(db, base)[base.grant]
            withdrawn, inherited = version_ancestry(db, base, manifest)
            if withdrawn:
                raise Rejected("withdrawn_reference")
            checked_sources(db, base, inherited)
            for scope in scopes:
                _authorize(db, base, grant, scope)
            rows = db.execute(
                """
                SELECT a.id,a.sha256,m.output FROM counter_measurement m
                JOIN run measured ON (measured.project_id,measured.id)=(m.project_id,m.run_id)
                JOIN run r ON (r.project_id,r.task_id)=(measured.project_id,measured.task_id)
                JOIN artifact_version a ON (a.project_id,a.producer_run)=(r.project_id,r.id)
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
            ).fetchall()
            if any(
                sha != hashlib.sha256(delivery_bytes(data)).hexdigest() for _, sha, data in rows
            ):
                raise Rejected("counter_material_mismatch")
            sources = [ref for ref, _, _ in rows]
            if (cohort is not None and len(sources) != 1) or len(sources) > 2:
                raise Rejected("counter_material_mismatch")
        ref = (
            self.config.ref("wp03/results-reader")
            if who == "staff"
            else uuid5(manifest, who + "/" + str(cohort))
        )
        self.issue_grant(
            self.ctx("manager", "material-selection/" + str(ref)),
            Consent(ref, base.actor, 1, scopes, self.config.expires),
            materials=MaterialConsent(
                MATERIAL_POLICY,
                DESTINATION,
                "task_workspace" if who == "staff" else "selected_inputs",
                ("structured_observation",),
                0,
                tuple(sources) if who == "staff" else tuple(sorted(set(inherited + sources))),
            ),
        )
        return ref

    def decision(self, manifest: UUID, hypothesis: UUID) -> tuple[UUID, str]:
        """A separate controller classifies the two persisted receipts and never promotes a Claim."""
        role = "counter-reviewer"
        base = self.ctx(role, str(manifest) + "/decision")
        judge = replace(base, grant=self.material_grant(role, manifest, None))
        with self._authorized(judge, Scope.ADMIN, write_project=True) as (db, _, _):
            _authorize(db, base, _grants(db, base)[base.grant], Scope.ADMIN)
            rows = db.execute(
                """SELECT receipt_ref,payload->'counter_result',actor_ref FROM research_append
                WHERE (project_id,version_ref,operation)=(%s,%s,'receipt') ORDER BY sequence""",
                (judge.project, manifest),
            ).fetchall()
            if len(rows) != 2 or any(r[2] != self.config.ref("validator") for r in rows):
                raise Rejected("counter_verified_receipts_required")
            results = [CounterResult.model_validate(r[1]) for r in rows]
            if [r.cohort for r in results] != ["primary", "replication"] or any(
                r.manifest_ref != manifest for r in results
            ):
                raise Rejected("counter_allocation_mismatch")
            actors = [
                self.config.ref(who)
                for who in ("researcher", "manager", "program", "replicator", "validator", role)
            ]
            (teams,) = _one(
                db.execute("SELECT count(DISTINCT team_id) FROM actor WHERE id=ANY(%s)", (actors,))
            )
            if teams != len(actors):
                raise Rejected("independence_unmet")
            refs = tuple(r.artifact_ref for r in results if r.artifact_ref is not None)
            checked_sources(db, judge, refs)
            direction = (
                results[0].verdict if results[0].verdict == results[1].verdict else "inconclusive"
            )
            if direction != "inconclusive" and (
                len(refs) != 2
                or len({r.run_ref for r in results}) != 2
                or [r.executor_ref for r in results]
                != [self.config.ref("program"), self.config.ref("replicator")]
            ):
                raise Rejected("independence_unmet")
            unit, claim_version, scope = _one(
                db.execute(
                    """SELECT (u->>'version_ref')::uuid,(p.payload->>'claim_version_ref')::uuid,p.payload->>'scope'
                FROM research_version h CROSS JOIN LATERAL jsonb_array_elements(h.links) u
                JOIN research_version m ON (m.project_id,m.version_ref)=(h.project_id,%s)
                CROSS JOIN LATERAL jsonb_array_elements(m.links) prof JOIN research_version p
                  ON (p.project_id,p.version_ref)=(m.project_id,(prof->>'version_ref')::uuid)
                WHERE (h.project_id,h.version_ref,h.kind)=(%s,%s,'mechanism_hypothesis')
                AND u->>'role'='research_unit' AND p.kind='evidence_profile'
                AND EXISTS (SELECT FROM jsonb_array_elements(m.links) plan_link
                    JOIN research_version plan ON (plan.project_id,plan.version_ref)=
                    (m.project_id,(plan_link->>'version_ref')::uuid)
                    WHERE plan.kind='experiment_plan' AND plan.payload->'counter_panel'->>'hypothesis_ref'=h.version_ref::text)""",
                    (manifest, judge.project, hypothesis),
                )
            )
            finding = ResearchFinding(
                finding_type="mechanism",
                outcome="positive"
                if direction == "support"
                else "negative"
                if direction == "challenge"
                else "undetermined",
                summary=f"{direction}: {scope}; primary {results[0].verdict}, replication {results[1].verdict}.",
                claim_version_ref=claim_version,
                knowledge_version_ref=None,
                analysis_ref=None,
                novelty_search="No external search",
                value="Private synthetic engineering rehearsal",
                limits=(
                    "Local deterministic finite input family only; no formal scientific promotion.",
                    "Separate offline program identities and disjoint lengths; no independent human participants.",
                ),
                reuse=("Use the same frozen code, scoring and complete allocation.",),
                contributions=tuple(
                    f"{r.cohort} receipt {row[0]}, EVP analysis {r.evp_analysis_sha256}"
                    for row, r in zip(rows, results, strict=True)
                ),
            )
            draft = ResearchDraft(
                goal_ref=self.goal,
                record_id=uuid5(manifest, "finding"),
                source_refs=(self.source, *refs),
                links=(
                    Link(role="research_unit", version_ref=unit),
                    Link(role="research_manifest", version_ref=manifest),
                ),
                payload=finding,
            )
            ref = _VersionCommands(db).record_research_version(judge, draft)
            return ref, direction

    def run(self, context: UUID | None = None) -> dict[str, object]:
        return self._run_frozen(self.freeze(context))

    def _run_frozen(
        self,
        frozen: tuple[UUID, UUID, UUID, UUID, CounterPanel, str],
        selection: SelectedDirection | None = None,
    ) -> dict[str, object]:
        context, hyp, plan_ref, manifest, panel, code_sha = frozen
        intents = self.propose(manifest, panel, selection)
        results: dict[Cohort, CounterResult] = {}
        for index, (cohort, name) in enumerate(TASKS.items()):
            if cohort == "replication" and results["primary"].reason.startswith("terminal_task_"):
                # The frozen DAG cannot dispatch this cohort after a terminal predecessor.
                judge = self.ctx("validator", str(manifest) + "/replication/verification", index)
                result = analyze(judge.project, manifest, cohort, panel, None, {})
                result = result.model_copy(
                    update={"reason": "terminal_predecessor", "validator_ref": judge.actor}
                )
                self._append(
                    judge,
                    manifest,
                    ManifestReceipt(
                        actual_versions=(METHOD, code_sha, result.evp_analysis_sha256),
                        cost_units=0,
                        result=result.verdict,
                        fault=result.reason,
                        source_refs=(self.source,),
                        counter_result=result,
                    ),
                    None,
                )
            else:
                result = self.cohort(manifest, panel, code_sha, cohort, intents[name], index)
            results[cohort] = result
        if selection is None:
            self.material_grant("staff", manifest, None)
        finding, direction = self.decision(manifest, hyp)
        result_view: dict[str, object] = dict(
            project_id=str(self.config.ref("project")),
            goal_ref=str(self.goal),
            context_ref=str(context),
            hypothesis_ref=str(hyp),
            plan_ref=str(plan_ref),
            manifest_ref=str(manifest),
            finding_ref=str(finding),
            verdict=direction,
            cohorts={
                k: v.model_dump(mode="json", exclude={"observations"}) for k, v in results.items()
            },
        )
        if selection:
            base = self.ctx("counter-reviewer", str(manifest) + "/read-verification")
            viewer = replace(base, grant=uuid5(manifest, "counter-reviewer/None"))
            with self._authorized(viewer, Scope.RESEARCH_READ) as (db, _, grant):
                _authorize(db, base, _grants(db, base)[base.grant], Scope.RESEARCH_READ)
                withdrawn, sources = version_ancestry(db, viewer, finding)
                checked_sources(db, viewer, sources)
                if withdrawn:
                    raise Rejected("withdrawn_reference")
                result_view["receipt_refs"] = {
                    cohort: str(ref)
                    for cohort, ref in db.execute(
                        """SELECT payload->'counter_result'->>'cohort',receipt_ref FROM research_append
                        WHERE (project_id,version_ref,operation)=(%s,%s,'receipt') ORDER BY sequence""",
                        (viewer.project, manifest),
                    )
                }
                _authorize(db, viewer, grant, Scope.RESEARCH_READ)
            result_view["status"] = (
                "verified"
                if all(r.run_ref and r.received_slots == r.planned_slots for r in results.values())
                else "incomplete"
            )
        return result_view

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
        with self._authorized(judge, Scope.RESEARCH_READ) as (db, _, _):
            dispatch_needed = not db.execute(
                """SELECT 1 FROM decision_task d JOIN task t
                ON (t.project_id,t.id)=(d.project_id,d.task_id) WHERE (d.project_id,d.intent_id)=(%s,%s)
                AND (t.state NOT IN ('CREATED','READY') OR EXISTS(SELECT FROM research_permit p
                    WHERE (p.project_id,p.task_id)=(t.project_id,t.id) AND p.state='ISSUED'
                    AND p.expires_at>clock_timestamp()))""",
                (judge.project, intent),
            ).fetchone()
        if dispatch_needed:
            self.decisions.run_pending(
                replace(self.ctx("scanner", prefix + "/decision"), command_id=uuid4())
            )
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
            failure = None
            try:
                raw = self.execution.panel(
                    actor, workflow, task, attempt, manifest, cohort, self.source, code_sha
                )
            except Rejected as error:
                if panel.methods and str(error) == "counter_unresolved_prior_run":
                    raise Rejected("counter_invocation_pending") from error
                if str(error) not in {
                    "counter_executor_unavailable",
                    "counter_invalid_output",
                    "counter_invalid_meter",
                    "counter_executor_limit",
                    "counter_unresolved_prior_run",
                }:
                    raise
                failure = str(error)
            else:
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
                (artifact,) if artifact else (),
                "execution_failed" if failure else "observed",
                failure or "finite offline intervention panel",
                {"manifest": str(manifest), "cohort": cohort},
            )
            version += 1
            state = "SUBMITTED"
        output = {}
        measured_run = None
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
                measured_run, expected = _one(
                    db.execute(
                        """SELECT m.run_id,m.output FROM counter_measurement m JOIN run r
                    ON (r.project_id,r.id)=(m.project_id,m.run_id)
                    WHERE (m.project_id,r.task_id,m.manifest_ref,m.cohort)=(%s,%s,%s,%s)""",
                        (judge.project, task, manifest, cohort),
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
        if state == "VALIDATING":
            self.claims.complete_validation(
                self.ctx("validator", prefix + "/validate", version),
                workflow,
                task,
                run_id=run_id,
                passed=artifact is not None,
                reason="exact metered source and versioned delivery verified"
                if artifact
                else "terminal task returned no verifiable observations",
                artifacts=(artifact,) if artifact else (),
            )
            state = "ACCEPTED" if artifact else "REJECTED"
        elif state not in ("ACCEPTED", "FAILED", "REJECTED", "CANCELLED"):
            raise Rejected("counter_waiting_for_permit")
        result = analyze(judge.project, manifest, cohort, panel, measured_run, output)
        if state in ("FAILED", "CANCELLED", "REJECTED"):
            result = result.model_copy(
                update={"verdict": "inconclusive", "reason": "terminal_task_" + state.lower()}
            )
        result = result.model_copy(
            update=dict(
                delivery_run_ref=run_id,
                permit_ref=permit,
                executor_ref=owner,
                validator_ref=judge.actor,
                method_ref=panel.methods[cohort].method_ref
                if panel.methods
                else self.config.ref("study/method/" + TASKS[cohort]),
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
        with self._authorized(
            self.ctx("validator", "base-verification"), Scope.ADMIN, write_project=True
        ) as (db, _, _):
            _VersionCommands(db)._append(judge, manifest, receipt, None)
        return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=UUID)
    parser.add_argument("candidate", nargs="?")
    parser.add_argument("--selection", type=UUID, help="Exact Development agenda selection version")
    parser.add_argument(
        "--context", type=UUID, help="existing retained WP-02 discovery context version"
    )
    args = parser.parse_args()
    host = Deployment.load()
    if args.selection is not None:
        from eureka.private_agenda_counter import AgendaCounterStudy

        if (
            args.context
            or args.candidate
            or args.project != host.config.ref("project")
            or environ.get("EUREKA_PRIVATE_PREVIEW") == "1"
        ):
            raise Rejected("private_development_only")
        host.check()
        print(
            json.dumps(
                AgendaCounterStudy(host.connections.pg, host.store, host.config).run_selected(
                    args.selection
                )
            )
        )
        return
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
