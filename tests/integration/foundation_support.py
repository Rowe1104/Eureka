"""Focused WP-01 guard exercise using an isolated, explicitly synthetic paired EVP result."""

from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

from eureka import paired_counter
from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.domain.claims import (
    AnalysisMode,
    Assessment,
    JudgmentDisposition,
    JudgmentSpec,
    KnowledgeSpec,
)
from eureka.dare.foundation_refs import discovery_knowledge
from eureka.dare.postgres import _digest
from eureka.dare.postgres_claims import PostgresClaims
from eureka.dare.postgres_publications import PostgresPublications
from eureka.dare.postgres_research import PostgresResearch
from eureka.dare.postgres_research_foundation import PostgresResearchFoundation
from eureka.dare.research_foundation import (
    Arm,
    CodeSnapshot,
    EvidenceProfile,
    ExperimentPlan,
    Link,
    ResearchDraft,
    ResearchFinding,
    ResearchManifest,
)

from .authority_support import actor, next_command
from .test_confirmation import archive
from .test_disaster_recovery import publish, review_publication
from .test_research import Case, probe
from .test_strategy_versioning import grant


def exercise_formal_support(
    database: str,
    case: Case,
    kernel: PostgresResearchFoundation,
    claim: UUID,
    unit: Link,
    hypothesis: Link,
    code: CodeSnapshot,
    selected: CommandContext,
) -> None:
    ctx, goal = case.ctx, case.goal.id
    claims = PostgresClaims(database)
    claim_version = claims.claim_history(ctx, claim).revisions[-1].version_ref
    units = [uuid4() for _ in range(32)]
    frozen = archive(b"synthetic-test-key", list(units))
    plan, bindings, objects = frozen["plan"], frozen["bindings"], frozen["objects"]
    objects[plan["claim_ref"]] = {"claim_version_ref": str(claim_version), "scope": "synthetic"}
    basis_service = PostgresResearch(database)
    basis_service.record_proposal(next_command(ctx, 1), goal, probe(case))
    protocol, snapshot, batch, analysis = uuid4(), uuid4(), uuid4(), uuid4()
    with psycopg.connect(database) as db:
        basis, event = db.execute(
            """SELECT i.id,g.created_event FROM research_intent i JOIN research_goal g
            ON (g.project_id,g.id)=(i.project_id,i.goal_id) WHERE i.project_id=%s LIMIT 1""",
            (ctx.project,),
        ).fetchall()[0]
        db.execute(
            "INSERT INTO confirmation_protocol VALUES (%s,%s,%s,%s,%s)",
            (ctx.project, protocol, case.policy, Jsonb(frozen), _digest(frozen)),
        )
        db.execute(
            """INSERT INTO frozen_snapshot(project_id,id,protocol_id,basis_id,package,archive,digest,signer,event_id)
            VALUES (%s,%s,%s,%s,'{}',%s,%s,%s,%s)""",
            (
                ctx.project,
                snapshot,
                protocol,
                basis,
                Jsonb(frozen),
                _digest(frozen),
                ctx.actor,
                event,
            ),
        )

    def draft(
        payload: ExperimentPlan | EvidenceProfile | ResearchManifest | ResearchFinding, *links: Link
    ) -> ResearchDraft:
        return ResearchDraft(
            goal_ref=goal,
            record_id=uuid4(),
            source_refs=(case.source, code.artifact_ref),
            links=links,
            payload=payload,
        )

    def add(payload: ExperimentPlan | EvidenceProfile, *links: Link) -> Link:
        return Link(
            role=payload.kind,
            version_ref=kernel.record_research_version(
                next_command(ctx, 0), draft(payload, *links)
            ),
        )

    comparator = plan["comparator_ref"]
    effect = plan["effect_rule_ref"]
    stop = plan["stopping_rule_ref"]
    scoring = bindings["scorer"]
    exp = ExperimentPlan(
        mode="confirmation",
        arms=tuple(
            Arm(name=n, allocation=plan["holdout_allocation_rule_ref"], intervention=comparator)
            for n in objects[comparator]
        ),
        predictions=(plan["claim_ref"],),
        held_conditions=(bindings["conditions"],),
        controls=(comparator,),
        independent_unit=plan["unit_rule_ref"],
        sample=plan["sampling_plan_ref"],
        denominator=plan["sampling_plan_ref"],
        blinding=plan["exposure_ledger_ref"],
        metrics=(scoring,),
        scoring=scoring,
        effect=effect,
        analysis=plan["analysis_code_ref"],
        criteria=effect,
        missing=stop,
        multiplicity=plan["error_control_ref"],
        stopping=stop,
        resources=("synthetic",),
        method_version=objects[bindings["plugin"]],
    )
    exp_link = add(exp, hypothesis)
    profile = EvidenceProfile(
        claim_ref=claim,
        claim_class="prediction",
        scope="synthetic",
        required=("E3",),
        independence=plan["unit_rule_ref"],
        held_conditions=exp.held_conditions,
        comparisons=(comparator, plan["comparison_family_ref"]),
        supports=effect,
        challenges=effect,
        inconclusive=effect,
        statistics=plan["error_control_ref"],
        minimum_units=len(units),
    )
    manifest = ResearchManifest(
        code=code,
        environment="test",
        dependencies="test",
        model_version="unknown",
        prompt_version="unknown",
        data_versions=(case.source,),
        seeds=("1",),
        method_version=exp.method_version,
        protocol_version=frozen["protocol"],
        scoring_version=scoring,
        resources=exp.resources,
        snapshot_ref=snapshot,
    )
    strict = add(profile.model_copy(update={"supports": "minimum effect 0.9"}), exp_link)
    with pytest.raises(Rejected, match="frozen_criteria_mismatch"):
        kernel.freeze_research_manifest(next_command(ctx, 0), draft(manifest, exp_link, strict))
    with pytest.raises(Rejected, match="claim_version_mismatch"):
        add(profile.model_copy(update={"claim_version_ref": uuid4()}), exp_link)
    profile_author = grant(database, ctx, Scope.ADMIN)
    profile_link = Link(
        role=profile.kind,
        version_ref=kernel.record_research_version(
            next_command(profile_author, 0), draft(profile, exp_link)
        ),
    )
    manifest_ref = kernel.freeze_research_manifest(
        next_command(ctx, 0), draft(manifest, exp_link, profile_link)
    )
    # Inject synthetic scored data only at the existing EVP persistence boundary. The report
    # itself is computed by the actual deterministic paired method. No scientific run is claimed.
    inputs = [
        dict(unit=str(u), arm=arm, reason=None, action="synthetic", hit=arm == "candidate")
        for u in units
        for arm in ("control", "candidate")
    ]
    report = paired_counter.analyze(inputs, frozen)
    assert report["verdict"] == "support"
    report["new_units"] = len(units)
    scorer, analyst = actor(database, governance=True), actor(database, governance=True)
    reviewer = grant(database, ctx, Scope.JUDGMENT_APPEND, Scope.RESEARCH_READ)
    with psycopg.connect(database) as db:
        db.execute(
            "INSERT INTO confirmation_role VALUES (%s,%s,%s,1,'approve','synthetic approval','host')",
            (ctx.project, reviewer.actor, reviewer.grant),
        )
        db.execute(
            "INSERT INTO confirmation_batch(project_id,id,snapshot_id) VALUES (%s,%s,%s)",
            (ctx.project, batch, snapshot),
        )
        db.execute(
            "INSERT INTO confirmation_scores(project_id,batch_id,scorer,inputs) VALUES (%s,%s,%s,%s)",
            (ctx.project, batch, scorer, Jsonb(inputs)),
        )
        db.execute(
            """INSERT INTO confirmation_analysis(project_id,id,batch_id,snapshot_id,mode,inputs,report,analyst)
            VALUES (%s,%s,%s,%s,'formal',%s,%s,%s)""",
            (ctx.project, analysis, batch, snapshot, Jsonb(inputs), Jsonb(report), analyst),
        )
        with db.cursor() as cur:
            cur.executemany(
                "INSERT INTO confirmed_unit VALUES (%s,%s,%s,%s)",
                [(ctx.project, u, analysis, uuid4()) for u in units],
            )

    def judge(previous: UUID | None) -> UUID:
        spec = JudgmentSpec(
            claim,
            analysis,
            snapshot,
            str(profile_link.version_ref),
            (case.source,),
            int(previous is not None),
            Assessment.SUPPORTS,
            JudgmentDisposition.CONTINUE,
            AnalysisMode.PREREGISTERED,
            "synthetic",
            "alternative",
            "next",
            "synthetic",
            len(units),
            plan["unit_rule_ref"],
            0,
            (),
            previous_judgment_ref=previous,
        )
        return claims.append_judgment(next_command(reviewer, 0), spec).judgment_ref

    judgment = judge(None)
    knowledge = claims.record_knowledge(
        next_command(ctx, 0),
        KnowledgeSpec(claim, "public synthesis", "synthetic", (case.source,), judgment_id=judgment),
    )
    with kernel._authorized(ctx, Scope.RESEARCH_READ) as (db, _, _):
        _, closure = discovery_knowledge(db, ctx, goal, (knowledge.revision_ref,))
        assert code.artifact_ref in closure
    with (
        pytest.raises(Rejected, match="material_scope"),
        kernel._authorized(selected, Scope.RESEARCH_READ) as (db, _, _),
    ):
        discovery_knowledge(db, selected, goal, (knowledge.revision_ref,))
    with pytest.raises(Rejected, match="claim_version_mismatch"):
        judge(judgment)
    with psycopg.connect(database) as db:
        assert db.execute(
            "SELECT manifest_ref FROM research_support WHERE judgment_ref=%s", (judgment,)
        ).fetchone() == (manifest_ref,)
        assert not db.execute("SELECT FROM publication_blocked WHERE id=%s", (judgment,)).fetchall()
    release_reviewer = grant(database, ctx, Scope.PUBLICATION_REVIEW)
    release_owner = grant(database, ctx, Scope.PUBLICATION_APPROVE, Scope.RESEARCH_READ)
    contributor_peer = grant(database, ctx, Scope.PUBLICATION_REVIEW, Scope.PUBLICATION_APPROVE)
    with psycopg.connect(database) as db:
        db.execute(
            "UPDATE actor SET team_id=(SELECT team_id FROM actor WHERE id=%s) WHERE id=%s",
            (profile_author.actor, contributor_peer.actor),
        )
        for member in (release_reviewer, release_owner, contributor_peer):
            db.execute(
                "INSERT INTO publication_human VALUES (%s,%s,%s)",
                (ctx.project, member.actor, member.grant),
            )
    with pytest.raises(Rejected, match="independence_unmet"):
        review_publication(database, contributor_peer, judgment)
    release, call = review_publication(database, release_reviewer, judgment)
    with pytest.raises(Rejected, match="independence_unmet"):
        publish(database, contributor_peer, release, call)
    publish(database, release_owner, release, call)
    finding = ResearchFinding(
        finding_type="synthesis",
        outcome="derived",
        summary="synthetic release summary",
        claim_version_ref=None,
        knowledge_version_ref=None,
        analysis_ref=None,
        publication_ref=release,
        novelty_search="unknown",
        value="synthetic release reference",
        limits=("synthetic",),
        reuse=("reviewed release",),
        contributions=("fixture author",),
    )
    finding_ref = kernel.record_research_version(next_command(ctx, 0), draft(finding, unit))
    kernel.retract_research_version(
        next_command(ctx, 0), profile_link.version_ref, "synthetic withdrawal"
    )
    with psycopg.connect(database) as db:
        assert db.execute("SELECT FROM publication_blocked WHERE id=%s", (judgment,)).fetchall()
    with pytest.raises(Rejected, match="withdrawn_reference"):
        kernel.record_research_version(
            next_command(ctx, 0),
            draft(
                finding.model_copy(update={"publication_ref": None}),
                unit,
                Link(role="research_finding", version_ref=finding_ref),
            ),
        )
    with pytest.raises(Rejected, match="not_found"):
        PostgresPublications(database).released_projection(release_owner, release)
    with pytest.raises(Rejected, match="not_found"):
        PostgresPublications(database).preview(release_reviewer, judgment)
