"""WP-01 synthetic research on isolated PostgreSQL and versioned S3."""

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from mypy_boto3_s3 import S3Client
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb
from sqlalchemy.exc import ProgrammingError

from eureka import private_foundation_assets as assets
from eureka import private_study_setup
from eureka.dare.arp_access import Fields
from eureka.dare.domain.authority import Consent, MaterialConsent, Rejected, Scope
from eureka.dare.domain.claims import (
    AnalysisMode,
    Assessment,
    ClaimDraft,
    JudgmentDisposition,
    JudgmentSpec,
    KnowledgeSpec,
)
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres_claims import PostgresClaims
from eureka.dare.postgres_research import PostgresResearch
from eureka.dare.postgres_research_foundation import PostgresResearchFoundation
from eureka.dare.research_foundation import (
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
from eureka.discovery_host import DiscoveryHost, DiscoveryRequest
from eureka.hypothesis_engine import Condition
from eureka.material_buckets import MATERIALS, QUARANTINE
from eureka.private_bootstrap import install_project, source_version
from eureka.private_config import PrivateConfig
from eureka.private_study_setup import StudyInput
from eureka.research_reads import ResearchReads

from .authority_support import actor, create, next_command
from .foundation_support import exercise_formal_support
from .test_claims import _seed_snapshot
from .test_research import setup_case
from .test_research_reads import credential


def test_discovery_records_and_replay(database: str, objects: tuple[S3Client, S3Client]) -> None:
    admin, proxy = objects
    raw = b'{"schema_version":"wp02.observations.v1","outcome":"total","rows":[{"features":{"n":0},"value":2},{"features":{"n":2},"value":8}]}'

    def put(project: UUID, ref: UUID) -> tuple[str, str, int]:
        version = admin.put_object(
            Bucket=MATERIALS, Key=f"{project}/{ref}", Body=raw, ContentType="application/json"
        )["VersionId"]
        return version, hashlib.sha256(raw).hexdigest(), len(raw)

    case = setup_case(database, public_object=put)
    goal = case.goal.id
    PostgresResearch(database).create_goal(next_command(case.ctx, 0), case.goal)
    host = DiscoveryHost(database, MaterialStore(proxy, QUARANTINE, MATERIALS))
    ctx = next_command(case.ctx, 0)
    spec = DiscoveryRequest(
        goal=goal,
        sources=(case.source,),
        method_ref=case.method,
        conditions=(Condition(id="q1", features={"n": 3}),),
    )
    manifest = host.run(ctx, spec)
    assert host.run(ctx, spec) == manifest
    with pytest.raises(Rejected, match="command_conflict"):
        host.run(ctx, spec.model_copy(update={"method_ref": None}))
    repeated = host.run(next_command(ctx, 0), spec)
    gap = host.run(next_command(ctx, 0), spec.model_copy(update={"method_ref": None}))
    unknown_ctx = next_command(ctx, 0)
    uncertain = spec.model_copy(update={"cost_state": "unknown"})
    unknown = host.run(unknown_ctx, uncertain)
    assert host.run(unknown_ctx, uncertain) == unknown
    token = uuid4().hex
    reads = ResearchReads(
        database, ctx.project, uuid4().hex, (credential(ctx, token, (Scope.RESEARCH_READ,)),)
    )
    rows = reads.research_foundation(token, "", goal)["records"]
    by_version = {r["version_ref"]: r for r in rows}

    def metadata(ref: UUID) -> Fields:
        return dict(by_version[str(ref)]["payload"]["discovery"])

    assert metadata(manifest)["status"] == "candidate" and metadata(manifest)["actual_cost"] == 0
    assert metadata(repeated)["barrier"]["category"] == "existing_research"
    assert metadata(gap)["status"] == "waiting" and metadata(gap)["barrier"]["restart_condition"]
    assert metadata(unknown)["status"] == "waiting" and metadata(unknown)["actual_cost"] is None
    assert metadata(unknown)["barrier"] == {
        "category": "resource_authorization",
        "reason": "Actual cost is unknown",
        "restart_condition": "Reconcile the cost receipt before starting a new discovery run",
    }
    with psycopg.connect(database) as db:
        assert db.execute(
            """SELECT (SELECT count(*) FROM run WHERE project_id=%s),
            (SELECT count(*) FROM budget_ledger WHERE project_id=%s)""",
            (ctx.project, ctx.project),
        ).fetchone() == (0, 0)
    proposals = [
        r
        for r in rows
        if r["kind"] == "mechanism_hypothesis"
        and any(link["version_ref"] == str(manifest) for link in r["links"])
    ]
    assert len(proposals) == 1 and proposals[0]["payload"]["forecast"]["predictions"] == {"q1": 11}
    assert proposals[0]["source_refs"][0]["sha256"] == hashlib.sha256(raw).hexdigest()
    audits = [
        r
        for r in rows
        if r["kind"] == "hypothesis_review"
        and r["links"][0]["version_ref"] == proposals[0]["version_ref"]
    ]
    assert {r["payload"]["reviewer"] for r in audits} == {
        "wp02-structure@1",
        "independent-contrast-audit@1",
    }
    for foreign in (case.hidden, case.restricted, uuid4()):
        with pytest.raises(Rejected):
            host.run(next_command(ctx, 0), spec.model_copy(update={"sources": (foreign,)}))
    with pytest.raises(Rejected):
        host.run(next_command(ctx, 0), spec.model_copy(update={"knowledge_versions": (uuid4(),)}))
    assert len(reads.research_foundation(token, "", goal)["records"]) == len(rows)
    claims = PostgresClaims(database)
    claim, _ = claims.register_claim(
        next_command(ctx, 0),
        ClaimDraft(
            goal,
            uuid4(),
            "count update",
            "a larger count",
            "visible inputs",
            "constant count",
            "vary n",
            "synthetic",
            (case.source,),
        ),
    )
    knowledge = claims.record_knowledge(
        next_command(ctx, 0),
        KnowledgeSpec(claim, "total = 2 + 3*n", "visible inputs", (case.source,)),
    )
    enriched = spec.model_copy(update={"knowledge_versions": (knowledge.revision_ref,)})
    enriched_ctx = next_command(ctx, 0)
    k_manifest = host.run(enriched_ctx, enriched)
    with psycopg.connect(database) as db:
        krow = db.execute(
            "SELECT payload FROM research_version WHERE project_id=%s AND version_ref=%s",
            (ctx.project, k_manifest),
        ).fetchone()
        assert krow and krow[0]["discovery"]["knowledge_versions"] == [str(knowledge.revision_ref)]
    claims.retract_knowledge(next_command(ctx, 0), knowledge.revision_ref, "source superseded")
    with psycopg.connect(database) as db:
        assert db.execute(
            "SELECT 1 FROM publication_blocked WHERE (project_id,id)=(%s,%s)",
            (ctx.project, k_manifest),
        ).fetchone() == (1,)
    with pytest.raises(ProgrammingError, match="discovery knowledge dependencies exist"):
        command.downgrade(Config("alembic.ini"), "m019_research_foundation")
    with pytest.raises(Rejected):
        host.run(enriched_ctx, enriched)


def test_disjoint_discovery_sources_share_only_goal(
    database: str, objects: tuple[S3Client, S3Client]
) -> None:
    admin, proxy = objects
    raw = b'{"schema_version":"wp02.observations.v1","outcome":"total","rows":[{"features":{"n":0},"value":2},{"features":{"n":2},"value":8}]}'

    def put(project: UUID, ref: UUID, visibility: str) -> tuple[str, str, int]:
        version = admin.put_object(
            Bucket=MATERIALS, Key=f"{project}/{ref}", Body=raw, ContentType="application/json"
        )["VersionId"]
        return version, hashlib.sha256(raw).hexdigest(), len(raw)

    case = setup_case(database, material_object=put)
    host = DiscoveryHost(database, MaterialStore(proxy, QUARANTINE, MATERIALS))
    pack = uuid4()
    with psycopg.connect(database) as db:
        db.execute(
            """INSERT INTO research_pack SELECT project_id,%s,policy_id,protocol,
            jsonb_set(profile,'{source_refs}',%s),baseline_type,output_schema,max_seconds,caps,derivation_limit
            FROM research_pack WHERE (project_id,id)=(%s,%s)""",
            (
                pack,
                Jsonb([str(case.source), str(case.restricted)]),
                case.ctx.project,
                case.goal.pack,
            ),
        )
    goal = replace(
        case.goal,
        pack=pack,
        coverage=(case.goal.coverage[0], replace(case.goal.coverage[1], source=case.restricted)),
    )
    staff = replace(
        next_command(case.ctx, 0), actor=actor(database, governance=True), grant=uuid4()
    )
    host.issue_grant(
        next_command(case.ctx, 0),
        Consent(
            staff.grant,
            staff.actor,
            1,
            (Scope.READ, Scope.ADMIN, Scope.RESEARCH_READ),
            datetime.now(UTC) + timedelta(hours=1),
        ),
        materials=MaterialConsent(
            "synthetic", "local", "selected_inputs", (), 0, (case.source, case.restricted)
        ),
    )
    event = PostgresResearch(database).create_goal(next_command(staff, 0), goal)
    for root in (
        Program(scope="private text", category="primary", account_refs=(), goal_event_ref=event),
        Program(scope=goal.question, category="primary", account_refs=(), goal_event_ref=uuid4()),
    ):
        with pytest.raises(Rejected, match="invalid_program_root"):
            host.record_research_version(
                next_command(staff, 0),
                ResearchDraft(goal_ref=goal.id, record_id=goal.id, source_refs=(), payload=root),
            )
    spec = DiscoveryRequest(
        goal=goal.id,
        sources=(case.restricted,),
        method_ref=case.method,
        conditions=(Condition(id="q1", features={"n": 3}),),
    )
    private = host.run(next_command(staff, 0), spec)
    public = host.run(
        next_command(case.ctx, 0), spec.model_copy(update={"sources": (case.source,)})
    )
    token = uuid4().hex
    reads = ResearchReads(
        database,
        case.ctx.project,
        uuid4().hex,
        (credential(case.ctx, token, (Scope.RESEARCH_READ,)),),
    )
    rows = reads.research_foundation(token, "", goal.id)["records"]
    assert {r["version_ref"] for r in rows if r["kind"] == "context_manifest"} == {str(public)}
    assert str(private) not in json.dumps(rows) and str(case.restricted) not in json.dumps(rows)
    (program,) = [r for r in rows if r["kind"] == "program"]
    assert program["source_refs"] == [] and program["payload"]["goal_event_ref"] == str(event)
    assert (
        next(r for r in rows if r["version_ref"] == str(public))["payload"]["discovery"]["status"]
        == "candidate"
    )


def test_research_chain_and_protective_rollback(
    database: str, objects: tuple[S3Client, S3Client]
) -> None:
    cfg = Config("alembic.ini")
    command.downgrade(cfg, "m018_executor_controls")
    command.upgrade(cfg, "head")
    admin, proxy = objects
    code_bytes = b'{"source":"def synthetic_counter(inputs): return len(inputs)"}'
    sha = hashlib.sha256(code_bytes).hexdigest()
    code_id = uuid4()
    observation = b'{"count":2}'
    versions: dict[UUID, str] = {}

    def put(project: UUID, ref: UUID) -> tuple[str, str, int]:
        version = admin.put_object(
            Bucket=MATERIALS,
            Key=f"{project}/{ref}",
            Body=code_bytes if ref == code_id else observation,
            ContentType="application/json",
        )["VersionId"]
        versions[ref] = version
        data = code_bytes if ref == code_id else observation
        return version, hashlib.sha256(data).hexdigest(), len(data)

    case = setup_case(database, public_object=put)
    ctx, goal = case.ctx, case.goal.id
    event = PostgresResearch(database).create_goal(next_command(ctx, 0), case.goal)
    version, digest, size = put(ctx.project, code_id)
    schema = uuid4()
    with psycopg.connect(database) as db:
        db.execute(
            "INSERT INTO material_schema VALUES (%s,%s,'task_artifact','{}')", (ctx.project, schema)
        )
        db.execute(
            """INSERT INTO artifact_version(project_id,id,object_version,sha256,byte_length,media_type,
            visibility,schema_id) VALUES (%s,%s,%s,%s,%s,'application/json','public',%s)""",
            (ctx.project, code_id, version, digest, size, schema),
        )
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
            source_refs=(case.source, code_id)
            if isinstance(payload, ResearchManifest)
            else (case.source,),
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
        artifact_ref=code_id,
        sha256=sha,
        object_version=versions[code_id],
        form="full_source",
    )
    assert kernel.code_snapshot(ctx, code_id) == code
    with pytest.raises(Rejected):
        kernel.code_snapshot(ctx, case.source)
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
    selected = replace(next_command(ctx, 0), actor=actor(database, governance=True), grant=uuid4())
    kernel.issue_grant(
        next_command(ctx, 0),
        Consent(
            selected.grant,
            selected.actor,
            1,
            (Scope.READ, Scope.RESEARCH_READ),
            datetime.now(UTC) + timedelta(hours=1),
        ),
        materials=MaterialConsent("synthetic", "local", "selected_inputs", (), 0, (case.source,)),
    )
    selected_token = uuid4().hex
    selected_reads = ResearchReads(
        database,
        ctx.project,
        uuid4().hex,
        (credential(selected, selected_token, (Scope.RESEARCH_READ,)),),
    )
    selected_page = selected_reads.research_foundation(selected_token, "", goal)
    assert selected_page["records"] and selected_page["receipts"] == []
    projection = json.dumps(selected_page)
    for excluded in (code_id, manifest_ref, finding.version_ref, receipt_ref):
        assert str(excluded) not in projection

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
            Bucket=MATERIALS, Key=f"{ctx.project}/{code_id}", VersionId=versions[code_id]
        )["Body"].read()
        == code_bytes
    )

    exercise_formal_support(database, case, kernel, claim, unit, hypothesis, code, selected)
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


def test_one_time_private_preview_code(
    postgres: str,
    objects: tuple[S3Client, S3Client],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # This is a real Preview-named, freshly migrated isolated DB. Never reuse the caller's project.
    name = "preview_" + uuid4().hex[:12]
    dsn = make_conninfo(postgres, dbname=name)
    with psycopg.connect(postgres, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        (oid,) = admin.execute("SELECT oid FROM pg_database WHERE datname=%s", (name,)).fetchall()[
            0
        ]
        try:
            monkeypatch.setenv("POSTGRES_DB", name)
            command.upgrade(Config("alembic.ini"), "head")
            monkeypatch.setattr(private_study_setup, "STUDY_STATE", tmp_path)
            now = datetime.now(UTC)
            with psycopg.connect(dsn) as db:
                (lineage,) = db.execute("SELECT lineage FROM recovery_control").fetchall()[0]
                config = PrivateConfig.model_validate(
                    dict(
                        version=1,
                        lineage=lineage,
                        created=now,
                        expires=now + timedelta(hours=1),
                        **{
                            k: uuid4().hex
                            for k in (
                                "api_password",
                                "vault_password",
                                "vault_key",
                                "arp_key",
                                "evidence_key",
                                "owner_token",
                                "staff_token",
                                "browser_code",
                            )
                        },
                    )
                )
                study = StudyInput(
                    previous=1,
                    current=2,
                    previous_score=1,
                    current_score=2,
                    previous_config="fixed",
                    current_config="fixed",
                )
                install_project(db, config, source_version(config), study, 2, False, False)
                build_file = tmp_path / "build.json"
                facts = dict(
                    pr=73,
                    work_package="WP-01",
                    data_type="synthetic",
                    source_head_sha="a" * 40,
                    base_sha="b" * 40,
                    tested_candidate_sha="c" * 40,
                    runtime_image="sha256:" + "a" * 64,
                    web_image="sha256:" + "b" * 64,
                    freshness="current",
                    updated_at=now.isoformat(),
                )
                build_file.write_text(json.dumps(facts), encoding="utf-8")
                monkeypatch.setattr(assets, "BUILD_FILE", build_file)
                monkeypatch.delenv("EUREKA_PRIVATE_PREVIEW", raising=False)
                with pytest.raises(Rejected, match="synthetic_preview_required"):
                    assets.install_preview_code(db, config)
                monkeypatch.setenv("EUREKA_PRIVATE_PREVIEW", "1")
                with pytest.raises(Rejected, match="fresh_authorized_preview_required"):
                    assets.install_preview_code(db, config.model_copy(update={"lineage": uuid4()}))
                code = assets.install_preview_code(db, config)
            with (
                psycopg.connect(dsn) as db,
                pytest.raises(Rejected, match="fresh_authorized_preview_required"),
            ):
                assets.install_preview_code(db, config)
            ctx = config.context("manager")
            kernel = PostgresResearchFoundation(
                dsn, MaterialStore(objects[1], QUARANTINE, MATERIALS)
            )
            assert kernel.code_snapshot(ctx, config.ref(assets.CODE_NAME)) == code
            assert code.artifact_ref not in (config.ref("source"), config.ref("study/source"))
            stored = objects[1].get_object(
                Bucket=MATERIALS,
                Key=f"{ctx.project}/{code.artifact_ref}",
                VersionId=code.object_version,
            )
            with stored["Body"] as body:
                assert body.read() == assets.CODE_BYTES
            claim_draft = ClaimDraft(
                config.ref("goal"),
                uuid4(),
                "length",
                "count invariant",
                "synthetic",
                "first element",
                "reverse",
                "synthetic",
                (code.artifact_ref,),
            )
            claims = PostgresClaims(dsn)
            with pytest.raises(Rejected, match="forbidden"):
                claims.register_claim(config.context("staff", "wp01 claim"), claim_draft)
            claim, _ = claims.register_claim(config.context("manager", "wp01 claim"), claim_draft)
            history = claims.claim_history(ctx, claim)
            assert history.goal_id == config.ref("goal") and history.revisions[0].version_ref
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
            from eureka.dare.postgres_events import worker_role
            from eureka.recovery import scanner_role

            for role in (worker_role(name), scanner_role(name), "eureka_kernel_" + str(oid)):
                admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
