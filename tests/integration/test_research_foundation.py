"""WP-01 synthetic research on isolated PostgreSQL and versioned S3."""

import hashlib
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from mypy_boto3_s3 import S3Client
from sqlalchemy.exc import ProgrammingError

from eureka.dare.arp_access import Fields
from eureka.dare.domain.authority import Rejected, Scope
from eureka.dare.domain.claims import (
    AnalysisMode,
    Assessment,
    ClaimDraft,
    JudgmentDisposition,
    JudgmentSpec,
)
from eureka.dare.domain.research_foundation import (
    Arm,
    CodeSnapshot,
    ContextManifest,
    EvidenceProfile,
    ExperimentPlan,
    HypothesisReview,
    Link,
    ManifestReceipt,
    MechanismHypothesis,
    Payload,
    Prediction,
    Program,
    ResearchDraft,
    ResearchFinding,
    ResearchManifest,
    ResearchUnit,
)
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres_claims import PostgresClaims
from eureka.dare.postgres_research import PostgresResearch
from eureka.dare.postgres_research_foundation import PostgresResearchFoundation
from eureka.material_buckets import MATERIALS, QUARANTINE
from eureka.research_reads import ResearchReads

from .authority_support import create, next_command
from .test_claims import _seed_snapshot
from .test_research import setup_case
from .test_research_reads import credential


def test_research_chain_and_protective_rollback(
    database: str, objects: tuple[S3Client, S3Client]
) -> None:
    cfg = Config("alembic.ini")
    command.downgrade(cfg, "m018_executor_controls")
    command.upgrade(cfg, "head")
    admin, proxy = objects
    code_bytes = b'{"source":"def synthetic_counter(inputs): return len(inputs)"}'
    sha = hashlib.sha256(code_bytes).hexdigest()
    versions: dict[UUID, str] = {}

    def put(project: UUID, ref: UUID) -> tuple[str, str, int]:
        version = admin.put_object(
            Bucket=MATERIALS,
            Key=f"{project}/{ref}",
            Body=code_bytes,
            ContentType="application/json",
        )["VersionId"]
        versions[ref] = version
        return version, sha, len(code_bytes)

    case = setup_case(database, public_object=put)
    ctx, goal = case.ctx, case.goal.id
    event = PostgresResearch(database).create_goal(next_command(ctx, 0), case.goal)
    kernel = PostgresResearchFoundation(database, MaterialStore(proxy, QUARANTINE, MATERIALS))
    token = uuid4().hex
    reads = ResearchReads(
        database, ctx.project, uuid4().hex, (credential(ctx, token, (Scope.RESEARCH_READ,)),)
    )

    def view() -> Fields:
        return reads.research_foundation(token, "", goal)

    assert (
        view()["records"] == []
        and reads.research_foundation(token, "", None)["items"][0]["program_version_ref"] is None
    )

    def draft(
        payload: Payload, links: tuple[Link, ...] = (), record_id: UUID | None = None
    ) -> ResearchDraft:
        return ResearchDraft(
            goal_ref=goal,
            record_id=record_id or uuid4(),
            source_refs=(case.source,),
            links=links,
            payload=payload,
        )

    def add(payload: Payload, *links: Link, record_id: UUID | None = None) -> Link:
        ref = kernel.record_research_version(next_command(ctx, 0), draft(payload, links, record_id))
        return Link(role=payload.kind, version_ref=ref)

    program = add(
        Program(scope="synthetic counter", category="primary", account_refs=()), record_id=goal
    )
    unit_id = uuid4()
    unit = add(
        ResearchUnit(question="Does order alter count?", phenomenon="stable count"),
        program,
        record_id=unit_id,
    )
    add(
        ResearchUnit(question="Does duplication alter count?", phenomenon="increased count"),
        program,
    )
    update = draft(
        ResearchUnit(question="Does reversal alter count?", phenomenon="stable count"),
        (program,),
        unit_id,
    )
    cmd = next_command(ctx, 1)
    updated = kernel.record_research_version(cmd, update)
    assert kernel.record_research_version(cmd, update) == updated
    with pytest.raises(Rejected, match="command_conflict"):
        kernel.record_research_version(cmd, update.model_copy(update={"record_id": uuid4()}))
    with pytest.raises(Rejected, match="version_conflict"):
        kernel.record_research_version(next_command(ctx, 0), update)
    with pytest.raises(Rejected):
        kernel.record_research_version(next_command(create(database).ctx, 0), update)
    with pytest.raises(Rejected, match="material_scope"):
        kernel.record_research_version(
            next_command(ctx, 1), update.model_copy(update={"source_refs": (case.hidden,)})
        )

    context = add(
        ContextManifest(
            event_ref=event,
            retrieved_at=datetime.now(UTC),
            query="count",
            counterexamples=(),
            inclusion="public synthetic source",
            exclusion="hidden samples",
            visible_summary="observed count",
            exposure="source only",
            limit=10,
        ),
        unit,
    )
    hypothesis = add(
        MechanismHypothesis(
            mechanism="length operation",
            inputs=("sequence",),
            states=("integer",),
            operations=("increment",),
            outputs=("count",),
            measurable_properties=("length",),
            scope="synthetic",
            prediction="unchanged after reversal",
            alternatives=(
                Prediction(explanation="first-element rule", prediction="changes after reversal"),
            ),
            falsifier="different count for reversed input",
            interventions=("reverse",),
            held_conditions=("length",),
            independence="distinct sequences",
            prior_difference="unknown",
            resources=("local",),
            methods=("counter@1",),
        ),
        unit,
        context,
    )
    add(
        HypothesisReview(
            generator="fixture",
            reviewer="structural review",
            structure="complete",
            sources="pinned",
            discrimination="reversal",
            duplication="checked",
            feasibility="local",
            rebuttal="check same length",
            disposition="retain",
            reason="observable",
        ),
        hypothesis,
    )
    plan = add(
        ExperimentPlan(
            mode="exploratory",
            arms=(
                Arm(name="original", allocation="paired", intervention="none"),
                Arm(name="reversed", allocation="paired", intervention="reverse"),
            ),
            predictions=("unchanged count",),
            held_conditions=("length",),
            controls=("original",),
            independent_unit="sequence",
            sample="two",
            denominator="all allocated",
            blinding="unknown",
            metrics=("count",),
            scoring="equality",
            effect="difference",
            analysis="paired",
            criteria="equal",
            missing="report",
            multiplicity="one",
            stopping="two",
            resources=("local",),
            method_version="counter@1",
        ),
        hypothesis,
    )
    claims = PostgresClaims(database)
    claim, _ = claims.register_claim(
        next_command(ctx, 0),
        ClaimDraft(
            goal,
            uuid4(),
            "length rule",
            "same count",
            "synthetic",
            "first element",
            "reverse",
            "synthetic test",
            (case.source,),
        ),
    )
    profile = add(
        EvidenceProfile(
            claim_ref=claim,
            claim_class="association",
            scope="synthetic",
            required=("E1", "E2"),
            independence="distinct sequences",
            held_conditions=("length",),
            comparisons=("paired",),
            supports="equal",
            challenges="different",
            inconclusive="missing",
            statistics="full pairs",
            minimum_units=2,
        ),
        plan,
    )
    code = CodeSnapshot(
        artifact_ref=case.source,
        sha256=sha,
        object_version=versions[case.source],
        form="full_source",
    )
    manifest = ResearchManifest(
        code=code,
        environment="local",
        dependencies="stdlib",
        model_version="unknown",
        prompt_version="unknown",
        data_versions=(case.source,),
        seeds=("1",),
        method_version="counter@1",
        protocol_version="fixture@1",
        scoring_version="equal@1",
        resources=("local",),
        snapshot_ref=None,
    )
    frozen = draft(manifest, (plan, profile))
    freeze = next_command(ctx, 0)
    with pytest.raises(Rejected, match="snapshot_digest_mismatch"):
        kernel.freeze_research_manifest(
            freeze,
            draft(
                manifest.model_copy(update={"code": code.model_copy(update={"sha256": "0" * 64})}),
                (plan, profile),
            ),
        )
    manifest_ref = kernel.freeze_research_manifest(freeze, frozen)
    assert kernel.freeze_research_manifest(freeze, frozen) == manifest_ref
    receipt = ManifestReceipt(
        actual_versions=("counter@1",),
        cost_units=0,
        result="equal",
        fault=None,
        source_refs=(case.source,),
    )
    append = next_command(ctx, 0)
    receipt_ref = kernel.append_manifest_receipt(append, manifest_ref, receipt)
    assert kernel.append_manifest_receipt(append, manifest_ref, receipt) == receipt_ref
    finding = add(
        ResearchFinding(
            finding_type="counterexample",
            outcome="negative",
            summary="no reversal effect",
            claim_version_ref=None,
            knowledge_version_ref=None,
            analysis_ref=None,
            novelty_search="unknown",
            value="document null",
            limits=("synthetic only",),
            reuse=("same fixture",),
            contributions=("fixture author",),
        ),
        unit,
        Link(role="research_manifest", version_ref=manifest_ref),
    )
    visible = view()
    assert {r["kind"] for r in visible["records"]} == {
        "program",
        "research_unit",
        "context_manifest",
        "mechanism_hypothesis",
        "hypothesis_review",
        "experiment_plan",
        "evidence_profile",
        "research_manifest",
        "research_finding",
    }
    assert visible["receipts"][0]["receipt_ref"] == str(receipt_ref)
    assert {r["revision"] for r in visible["records"] if r["record_id"] == str(unit_id)} == {1, 2}

    with psycopg.connect(database) as db:
        snap = _seed_snapshot(db, ctx.project, ctx.actor, case.policy)
    analysis, _ = claims.record_analysis_version(
        next_command(ctx, 0),
        snapshot_ref=snap,
        mode="formal",
        verdict="support",
        source_refs=(case.source,),
        summary="synthetic",
        unit_ids=("a", "a"),
    )
    judgment = JudgmentSpec(
        claim,
        analysis,
        snap,
        str(profile.version_ref),
        (case.source,),
        0,
        Assessment.SUPPORTS,
        JudgmentDisposition.CONTINUE,
        AnalysisMode.PREREGISTERED,
        "synthetic",
        "first element",
        "reverse",
        "synthetic",
        1,
        "pair@1",
        0,
        (),
    )
    with pytest.raises(Rejected, match="evidence_profile_required"):
        claims.append_judgment(next_command(ctx, 0), judgment)
    with pytest.raises(Rejected, match="independence_unmet"):
        claims.append_judgment(next_command(ctx, 0), replace(judgment, independent_units=2))

    withdrawal = next_command(ctx, 1)
    withdrawn = kernel.retract_research_version(
        withdrawal, manifest_ref, "synthetic snapshot withdrawn"
    )
    assert (
        kernel.retract_research_version(withdrawal, manifest_ref, "synthetic snapshot withdrawn")
        == withdrawn
    )
    with pytest.raises(Rejected, match="withdrawn_reference"):
        kernel.append_manifest_receipt(next_command(ctx, 2), manifest_ref, receipt)
    assert next(r for r in view()["records"] if r["version_ref"] == str(finding.version_ref))[
        "withdrawn"
    ]
    before = view()
    with pytest.raises(ProgrammingError, match="research foundation history exists"):
        command.downgrade(cfg, "m018_executor_controls")
    command.upgrade(cfg, "head")
    assert view() == before
    assert (
        admin.get_object(
            Bucket=MATERIALS, Key=f"{ctx.project}/{case.source}", VersionId=versions[case.source]
        )["Body"].read()
        == code_bytes
    )

    for i in range(11):
        add(ResearchUnit(question=f"Question {i}", phenomenon="synthetic"), program)
    first = view()
    remaining = reads.research_foundation(token, first["next_cursor"], goal)
    assert remaining["records"] and remaining["receipts"] and remaining["next_cursor"] is None
    assert not {r["version_ref"] for r in first["records"]} & {
        r["version_ref"] for r in remaining["records"]
    }
    with psycopg.connect(database) as db:
        db.execute(
            "UPDATE grant_record SET expires_at=clock_timestamp() WHERE project_id=%s AND id=%s",
            (ctx.project, ctx.grant),
        )
    with pytest.raises(Rejected):
        reads.research_foundation(token, first["next_cursor"], goal)
    with pytest.raises(Rejected):
        kernel.record_research_version(cmd, update)
