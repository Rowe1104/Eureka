"""DEV-016 integration tests: TC-05, TC-22, TC-28, ARP evidence endpoints and legacy upgrades."""

import asyncio
import hashlib
import json
import secrets
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
import yaml  # type: ignore[import-untyped]
from alembic import command
from alembic.config import Config
from jsonschema import Draft202012Validator, FormatChecker  # type: ignore[import-untyped]
from mypy_boto3_s3 import S3Client
from psycopg.conninfo import make_conninfo
from sqlalchemy.exc import DBAPIError

from eureka import paired_counter
from eureka.arp_evidence import OfflineEvidence, StaffCredential
from eureka.arp_offline import create_offline_apps
from eureka.arp_sessions import OfflineSessions, RunDelegation
from eureka.dare.arp import OfflineARP
from eureka.dare.arp_access import Enrollment, Fields, digest
from eureka.dare.domain.authority import CommandContext, Consent, Denial, Rejected, Scope
from eureka.dare.domain.claims import (
    AnalysisMode,
    Assessment,
    ClaimDraft,
    ClaimRelationKind,
    ClaimRelationSpec,
    ClaimRevisionSpec,
    ConflictSpec,
    JudgmentDisposition,
    JudgmentSpec,
    KnowledgeSpec,
    LeadDisposition,
    LeadState,
    ParentRevision,
    SynthesisSpec,
    Visibility,
)
from eureka.dare.domain.materials import Upload
from eureka.dare.domain.research import Explanation, Proposal, Step
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres import _digest
from eureka.dare.postgres_claims import PostgresClaims
from eureka.dare.postgres_confirmation import PostgresConfirmation
from eureka.dare.postgres_decisions import PostgresDecisions
from eureka.dare.postgres_execution import PostgresExecution
from eureka.dare.postgres_research import PostgresResearch
from eureka.material_buckets import MATERIALS, QUARANTINE

from .authority_support import actor, inspect_as_kernel, next_command, wait_for_block
from .test_arp import OfflineLedger
from .test_confirmation import archive as confirmation_archive
from .test_decisions import trial
from .test_migration_heads import snapshot
from .test_research import Case, probe, setup_case, template

CONTRACT = next(Path("docs").rglob("openapi.yaml"))
ORIGIN, OBJECTS = "https://arp.test", "https://objects.test"
SPEC = yaml.safe_load(CONTRACT.read_text("utf-8"))


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def check_arp(response: httpx.Response, status: int, schema: str) -> Fields:
    assert response.status_code == status, response.text
    data: Fields = response.json()
    Draft202012Validator(
        {"components": SPEC["components"], "$ref": "#/components/schemas/" + schema},
        format_checker=FormatChecker(),
    ).validate(data)
    assert response.headers["cache-control"] == "no-store"
    return data


@dataclass
class EvidenceEnv:
    database: str
    case: Case
    claims: PostgresClaims
    research: PostgresResearch
    staff_ctx: CommandContext
    reader_ctx: CommandContext
    lead_residual: UUID
    lead_bias: UUID
    snapshot_ref: UUID
    source_new: UUID


def _seed_snapshot(db: psycopg.Connection, project: UUID, signer: UUID, policy: UUID) -> UUID:
    snap_id = uuid4()
    ev = uuid4()
    db.execute(
        """INSERT INTO domain_event(
            id,project_id,aggregate_type,aggregate_id,aggregate_version,event_type,
            correlation_id,actor_ref,policy_version,payload_ref,payload_bytes,payload_sha256
        ) VALUES (%s,%s,'snapshot',%s,1,'Snapshot.Frozen',%s,%s,%s,%s,'{}'::bytea,%s)""",
        (ev, project, snap_id, uuid4(), signer, policy, uuid4(), hashlib.sha256(b"{}").hexdigest()),
    )
    db.execute(
        """INSERT INTO entity_version(
            project_id,id,kind,entity_id,version,sha256,visibility,owner_actor_id,summary
        ) VALUES (%s,%s,'snapshot',%s,'1',%s,'public',%s,'frozen snapshot v1')""",
        (project, snap_id, snap_id, "b" * 64, signer),
    )
    return snap_id


def _seed_artifact(
    db: psycopg.Connection,
    project: UUID,
    schema: UUID,
    visibility: str = "public",
    body: bytes = b'{"count":2}',
) -> UUID:
    art_id = uuid4()
    db.execute(
        """INSERT INTO artifact_version(
            project_id,id,object_version,sha256,byte_length,media_type,visibility,schema_id
        ) VALUES (%s,%s,'object-v1',%s,%s,'application/json',%s,%s)""",
        (project, art_id, hashlib.sha256(body).hexdigest(), len(body), visibility, schema),
    )
    return art_id


def _build_env(database: str) -> EvidenceEnv:
    case = setup_case(database)
    claims = PostgresClaims(database)
    research = PostgresResearch(database)
    ctx = case.ctx
    research.create_goal(next_command(ctx, 0), case.goal)

    staff = actor(database, governance=True)
    staff_grant = Consent(
        uuid4(),
        staff,
        1,
        (Scope.READ, Scope.RESEARCH_READ, Scope.JUDGMENT_APPEND, Scope.ADMIN),
        datetime.now(UTC) + timedelta(hours=1),
    )
    # Owner needs JUDGMENT_APPEND and RESEARCH_READ in grant to delegate; upgrade owner scopes in test setup.
    with psycopg.connect(database) as db:
        db.execute(
            """UPDATE grant_record SET scopes=ARRAY['project:read','tasks:work','research:read','judgment:append','policy:write','project:admin']
            WHERE project_id=%s AND id=%s""",
            (ctx.project, ctx.grant),
        )
    claims.issue_grant(next_command(ctx, 0), staff_grant)
    staff_ctx = replace(ctx, actor=staff, grant=staff_grant.id)

    reader = actor(database, governance=True)
    reader_grant = Consent(
        uuid4(),
        reader,
        1,
        (Scope.READ, Scope.RESEARCH_READ),
        datetime.now(UTC) + timedelta(hours=1),
    )
    claims.issue_grant(next_command(ctx, 0), reader_grant)
    reader_ctx = replace(ctx, actor=reader, grant=reader_grant.id)

    prop = Proposal(
        "Does residual effect remain after removing shared scorer bias?",
        (case.source,),
        (
            Explanation(
                "Real residual effect", "Residual remains positive with independent scorer"
            ),
            Explanation("Shared scorer bias", "Effect disappears with independent scorer"),
        ),
        "Swap scorer on same sample, then collect frozen independent samples",
        (),
        "competing_explanations",
    )
    decided = research.record_proposal(next_command(ctx, 1), case.goal.id, prop)
    receipt = research.proposal_receipt(ctx, decided)
    with psycopg.connect(database) as db:
        rows: dict[str, UUID] = dict(
            db.execute(
                "SELECT statement,id FROM proposed_lead WHERE project_id=%s AND family_ref=%s",
                (ctx.project, receipt.proposal),
            ).fetchall()
        )
        snap = _seed_snapshot(db, ctx.project, staff, case.policy)
        new_src = _seed_artifact(db, ctx.project, case.policy, "public")
    return EvidenceEnv(
        database=database,
        case=case,
        claims=claims,
        research=research,
        staff_ctx=staff_ctx,
        reader_ctx=reader_ctx,
        lead_residual=rows["Real residual effect"],
        lead_bias=rows["Shared scorer bias"],
        snapshot_ref=snap,
        source_new=new_src,
    )


def test_tc05_lead_lifecycle_counter_evidence_and_task_separation(
    database: str, objects: tuple[S3Client, S3Client]
) -> None:
    """TC-05 + INV-023: Task ACCEPTED never creates scientific judgment; leads evolve with full history."""
    admin, proxy = objects

    def put_public(project: UUID, source: UUID) -> tuple[str, str, int]:
        raw = b'{"count":1}'
        res = admin.put_object(
            Bucket=MATERIALS, Key=f"{project}/{source}", Body=raw, ContentType="application/json"
        )
        return res["VersionId"], hashlib.sha256(raw).hexdigest(), len(raw)

    t = trial(database, (1,), public_object=put_public)
    ctx = t.ctx
    store = MaterialStore(proxy, QUARANTINE, MATERIALS)
    decisions = PostgresDecisions(database)
    execution = PostgresExecution(database, store)
    claims = PostgresClaims(database)

    # Execute and accept a real task through release -> re-claim -> upload -> submit -> validate -> ACCEPTED.
    with psycopg.connect(database) as db:
        db.execute("UPDATE policy_version SET attempt_limit=2 WHERE project_id=%s", (ctx.project,))
    decisions.decide(next_command(ctx, 0))
    first_offer = execution.list_tasks(ctx)[0]
    assert first_offer.claim is not None
    stale_claim = execution.claim(next_command(ctx, first_offer.row_version), first_offer.claim)
    workflow = first_offer.claim.workflow
    task = first_offer.task_id
    execution.release(
        next_command(ctx, first_offer.row_version + 1),
        workflow,
        task,
        stale_claim.attempt,
        reason="user_stop",
    )
    with psycopg.connect(database) as db:
        db.execute("UPDATE task SET retry_at=clock_timestamp() WHERE id=%s", (task,))
    assert execution.recover_one(ctx) is not None
    decisions.decide(next_command(ctx, 1))
    offer = execution.list_tasks(ctx)[0]
    assert offer.claim is not None
    claimed = execution.claim(next_command(ctx, offer.row_version), offer.claim)
    attempt = claimed.attempt
    assert attempt.run != stale_claim.attempt.run
    data = b'{"count":7}'
    sha = hashlib.sha256(data).hexdigest()
    ticket = execution.init_upload(
        next_command(ctx, offer.row_version + 1),
        workflow,
        task,
        attempt,
        Upload("structured_observation", "store@1", t.research.policy, sha, len(data)),
    )
    execution.upload(
        next_command(ctx, offer.row_version + 1), workflow, task, attempt, ticket, data
    )
    execution.submit_report(
        next_command(ctx, offer.row_version + 1),
        workflow,
        task,
        attempt,
        (ticket,),
        "observed",
        "completed",
        {"kind": "baseline", "shared_conditions": []},
    )
    claims.begin_validation(next_command(ctx, offer.row_version + 2), workflow, task)
    # Stale released Run A cannot complete validation for currently submitted Run B.
    with pytest.raises(Rejected, match="stale_attempt"):
        claims.complete_validation(
            next_command(ctx, offer.row_version + 3),
            workflow,
            task,
            run_id=stale_claim.attempt.run,
            passed=True,
            reason="attempting validation against stale released run",
            artifacts=(),
        )
    with psycopg.connect(database) as db:
        assert db.execute("SELECT state FROM task WHERE id=%s", (task,)).fetchone() == (
            "VALIDATING",
        )
        assert db.execute("SELECT count(*) FROM task_validation").fetchone() == (0,)
    claims.complete_validation(
        next_command(ctx, offer.row_version + 3),
        workflow,
        task,
        run_id=attempt.run,
        passed=True,
        reason="schema and provenance verified",
        artifacts=(ticket,),
    )

    with psycopg.connect(database) as db:
        assert db.execute("SELECT state FROM task WHERE id=%s", (task,)).fetchone() == ("ACCEPTED",)
        # INV-023: Delivery acceptance creates zero judgments and zero knowledge items.
        assert db.execute("SELECT count(*) FROM evidence_judgment").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM knowledge_revision").fetchone() == (0,)
        # Ensure owner has RESEARCH_READ and JUDGMENT_APPEND for claim commands.
        db.execute(
            """UPDATE grant_record SET scopes=ARRAY['project:read','tasks:work','research:read','judgment:append','policy:write','project:admin']
            WHERE project_id=%s AND id=%s""",
            (ctx.project, ctx.grant),
        )
        leads = [
            row[0]
            for row in db.execute(
                "SELECT id FROM claim_head WHERE project_id=%s ORDER BY id", (ctx.project,)
            ).fetchall()
        ]
        new_source = _seed_artifact(db, ctx.project, t.research.policy, "public")
    assert len(leads) == 2
    lead_a, lead_b = leads

    # Record counter-evidence conflict on lead_a@1.
    conflict_id, _ = claims.record_conflict(
        next_command(ctx, 0),
        ConflictSpec(
            lead_id=lead_a,
            lead_rev=1,
            source_refs=(t.research.source, ticket),
            alternative="Shared scorer produced apparent gain",
            discriminator="Re-score same sample with independent scorer",
            reason="Counter-example observed on control arm",
        ),
    )

    # Lead A: candidate -> investigating -> continued -> archived (all with reasons & preserved counter-evidence).
    rev2, _ = claims.revise_claim(
        next_command(ctx, 1),
        lead_a,
        ClaimRevisionSpec(
            disposition=LeadDisposition.INVESTIGATE,
            statement="Candidate A under active check",
            prediction="Persists on fresh scorer",
            scope="pilot-window-1",
            alternative="Shared scorer bias",
            discriminator="Swap scorer",
            reason="Start targeted counter-example check",
            source_refs=(t.research.source,),
            counter_evidence_refs=(conflict_id,),
        ),
    )
    assert rev2 == 2
    rev3, _ = claims.revise_claim(
        next_command(ctx, 2),
        lead_a,
        ClaimRevisionSpec(
            disposition=LeadDisposition.CONTINUE,
            statement="Candidate A refined after first conflict",
            prediction="Residual remains on subset",
            scope="pilot-window-1",
            alternative="Shared scorer bias",
            discriminator="Test on fresh paired worlds",
            reason="Follow up with narrower discriminator",
            source_refs=(t.research.source,),
            counter_evidence_refs=(conflict_id,),
        ),
    )
    assert rev3 == 3
    rev4, _ = claims.revise_claim(
        next_command(ctx, 3),
        lead_a,
        ClaimRevisionSpec(
            disposition=LeadDisposition.ARCHIVE,
            statement="Candidate A archived after refutation",
            prediction="Persists on fresh scorer",
            scope="pilot-window-1",
            alternative="Shared scorer bias",
            discriminator="Refuted by counter-example",
            reason="Counter-example refuted predicted effect",
            source_refs=(t.research.source,),
            counter_evidence_refs=(conflict_id,),
        ),
    )
    assert rev4 == 4

    # Lead B: candidate -> deferred (budget exhausted) -> reject premature reopen -> reopen with new source.
    claims.revise_claim(
        next_command(ctx, 1),
        lead_b,
        ClaimRevisionSpec(
            disposition=LeadDisposition.DEFER,
            statement="Candidate B shelved due to budget limit",
            prediction="Disappears on independent scorer",
            scope="pilot-window-1",
            alternative="Real residual effect",
            discriminator="Independent scorer test",
            reason="Budget exhausted in current window",
            source_refs=(t.research.source,),
            reopen_conditions=("independent_source", "budget_restored"),
        ),
    )
    with pytest.raises(Rejected, match="reopen_condition_unmet"):
        claims.revise_claim(
            next_command(ctx, 2),
            lead_b,
            ClaimRevisionSpec(
                disposition=LeadDisposition.REOPEN,
                statement="Attempted reopen without new source",
                prediction="Disappears on independent scorer",
                scope="pilot-window-1",
                alternative="Real residual effect",
                discriminator="Independent scorer test",
                reason="Retry without new evidence",
                source_refs=(t.research.source,),
                reopens_rev=2,
                satisfied_conditions=("independent_source", "budget_restored"),
            ),
        )
    rev_reopen, _ = claims.revise_claim(
        next_command(ctx, 2),
        lead_b,
        ClaimRevisionSpec(
            disposition=LeadDisposition.REOPEN,
            statement="Candidate B reopened with new independent source",
            prediction="Disappears on independent scorer",
            scope="pilot-window-2",
            alternative="Real residual effect",
            discriminator="Independent scorer test on new batch",
            reason="Independent source and budget restored",
            source_refs=(t.research.source, new_source),
            reopens_rev=2,
            satisfied_conditions=("independent_source", "budget_restored"),
        ),
    )
    assert rev_reopen == 3

    hist_a = claims.claim_history(ctx, lead_a)
    assert hist_a.current_state == LeadState.ARCHIVED
    assert [r.rev for r in hist_a.revisions] == [1, 2, 3, 4]
    assert len(hist_a.conflicts) == 1 and hist_a.conflicts[0].id == conflict_id

    hist_b = claims.claim_history(ctx, lead_b)
    assert hist_b.current_state == LeadState.INVESTIGATING
    assert [r.rev for r in hist_b.revisions] == [1, 2, 3]
    assert hist_b.revisions[1].state == LeadState.DEFERRED
    assert hist_b.revisions[2].reopens_rev == 2
    assert hist_b.first_seen_at == hist_b.revisions[0].recorded_at


def test_tc22_competing_compatible_synthesis_concurrency_and_reopen(database: str) -> None:
    """TC-22: Disappearance, partial retention, incomparability, unit dedup, CAS race, replay and reopen."""
    env = _build_env(database)
    claims = env.claims
    staff = env.staff_ctx

    # 1. Same-sample scorer-swap recomputation: 0 new independent units!
    base_analysis, _ = claims.record_analysis_version(
        next_command(staff, 0),
        snapshot_ref=env.snapshot_ref,
        mode="exploratory",
        verdict="insufficient",
        source_refs=(env.case.source,),
        unit_ids=("world-1",),
        summary="initial exploratory paired check",
    )
    recompute_analysis, _ = claims.record_analysis_version(
        next_command(staff, 0),
        snapshot_ref=env.snapshot_ref,
        mode="recompute",
        verdict="challenge",
        source_refs=(env.case.source,),
        unit_ids=("world-1",),
        prior_analysis_ref=base_analysis,
        summary="same-sample scorer swap recompute",
    )
    # Recompute cannot inflate independent units or be labeled preregistered.
    with pytest.raises(Rejected, match="invalid_analysis_mode"):
        claims.append_judgment(
            next_command(staff, 0),
            JudgmentSpec(
                claim_ref=env.lead_residual,
                analysis_ref=recompute_analysis,
                snapshot_ref=env.snapshot_ref,
                criteria_ref="crit@1",
                source_refs=(env.case.source,),
                base_version=0,
                assessment=Assessment.CHALLENGES,
                disposition=JudgmentDisposition.CONTINUE,
                analysis_mode=AnalysisMode.PREREGISTERED,
                reason="invalid mode test",
                alternative="scorer bias",
                next_question="recheck",
                scope="batch-1",
                independent_units=0,
                unit_definition_ref="paired-world@1",
                cost_units=1,
                missing_conditions=(),
            ),
        )
    with pytest.raises(Rejected, match="independence_unmet"):
        claims.append_judgment(
            next_command(staff, 0),
            JudgmentSpec(
                claim_ref=env.lead_residual,
                analysis_ref=recompute_analysis,
                snapshot_ref=env.snapshot_ref,
                criteria_ref="crit@1",
                source_refs=(env.case.source,),
                base_version=0,
                assessment=Assessment.CHALLENGES,
                disposition=JudgmentDisposition.CONTINUE,
                analysis_mode=AnalysisMode.POST_HOC,
                reason="recompute unit inflation rejected",
                alternative="scorer bias",
                next_question="recheck",
                scope="batch-1",
                independent_units=1,
                unit_definition_ref="paired-world@1",
                cost_units=1,
                missing_conditions=(),
            ),
        )

    # Outcome A: complete disappearance -> targeted challenge against residual with 0 new units.
    conflict_id, _ = claims.record_conflict(
        next_command(staff, 0),
        ConflictSpec(
            lead_id=env.lead_residual,
            lead_rev=1,
            source_refs=(env.case.source,),
            analysis_id=recompute_analysis,
            alternative="Shared scorer bias explains full observed gain",
            discriminator="Collect independent frozen samples with independent scorer",
            reason="Effect vanished under swapped scorer on original sample",
        ),
    )
    j1 = claims.append_judgment(
        next_command(staff, 0),
        JudgmentSpec(
            claim_ref=env.lead_residual,
            analysis_ref=recompute_analysis,
            snapshot_ref=env.snapshot_ref,
            criteria_ref="crit@1",
            source_refs=(env.case.source,),
            base_version=0,
            assessment=Assessment.CHALLENGES,
            disposition=JudgmentDisposition.CONTINUE,
            analysis_mode=AnalysisMode.POST_HOC,
            reason="Effect vanished on same-sample scorer swap",
            alternative="Shared scorer bias",
            next_question="Does residual appear on fresh frozen independent worlds?",
            scope="batch-recompute",
            independent_units=0,
            unit_definition_ref="paired-world@1",
            cost_units=1,
            missing_conditions=(),
        ),
    )
    assert j1.version == 1

    # Outcome C: incomparable conditions -> cannot upgrade to supports, recorded as inconclusive.
    incomp_analysis, _ = claims.record_analysis_version(
        next_command(staff, 0),
        snapshot_ref=env.snapshot_ref,
        mode="formal",
        verdict="insufficient",
        source_refs=(env.source_new,),
        unit_ids=(),
        incomparable_count=2,
        summary="missing model version made batch incomparable",
    )
    with pytest.raises(Rejected, match="incomparable_conditions"):
        claims.append_judgment(
            next_command(staff, 0),
            JudgmentSpec(
                claim_ref=env.lead_residual,
                analysis_ref=incomp_analysis,
                snapshot_ref=env.snapshot_ref,
                criteria_ref="crit@1",
                source_refs=(env.source_new,),
                base_version=1,
                previous_judgment_ref=j1.judgment_ref,
                assessment=Assessment.SUPPORTS,
                disposition=JudgmentDisposition.CONTINUE,
                analysis_mode=AnalysisMode.PREREGISTERED,
                reason="attempted upgrade despite missing condition",
                alternative="scorer bias",
                next_question="re-measure",
                scope="batch-incomparable",
                independent_units=1,
                unit_definition_ref="paired-world@1",
                cost_units=2,
                missing_conditions=("model-version",),
            ),
        )
    j2 = claims.append_judgment(
        next_command(staff, 0),
        JudgmentSpec(
            claim_ref=env.lead_residual,
            analysis_ref=incomp_analysis,
            snapshot_ref=env.snapshot_ref,
            criteria_ref="crit@1",
            source_refs=(env.source_new,),
            base_version=1,
            previous_judgment_ref=j1.judgment_ref,
            assessment=Assessment.INCONCLUSIVE,
            disposition=JudgmentDisposition.CONTINUE,
            analysis_mode=AnalysisMode.PREREGISTERED,
            reason="Conditions incomparable due to missing model version",
            alternative="Uncontrolled version shift",
            next_question="Collect matched frozen independent batch",
            scope="batch-incomparable",
            independent_units=0,
            unit_definition_ref="paired-world@1",
            cost_units=2,
            missing_conditions=("model-version",),
        ),
    )
    assert j2.version == 2

    # Outcome B: partial retention on fresh frozen independent samples (2 unique paired worlds).
    formal_partial, _ = claims.record_analysis_version(
        next_command(staff, 0),
        snapshot_ref=env.snapshot_ref,
        mode="formal",
        verdict="support",
        source_refs=(env.case.source, env.source_new),
        unit_ids=("world-2", "world-3", "world-2"),  # duplicate unit deduplicated to 2!
        summary="partial residual persists after subtracting scorer bias",
    )
    # Without a new testable prediction: record compatible coexistence, do NOT dispatch synthesis.
    coexist = claims.synthesize_claims(
        next_command(staff, 0),
        SynthesisSpec(
            goal_id=env.case.goal.id,
            family_ref=env.case.goal.id,
            parents=(ParentRevision(env.lead_residual, 3), ParentRevision(env.lead_bias, 1)),
            analysis_id=formal_partial,
            source_refs=(env.case.source, env.source_new),
            counter_evidence_refs=(conflict_id,),
            scope="paired-worlds-2-3",
            reason="Partial retention allows both hypotheses to coexist",
            rule_version="coexist@1",
        ),
    )
    assert coexist.synthesized_claim_id is None
    assert not coexist.synthesis_dispatchable
    assert coexist.independent_units == 2

    # With a genuinely new testable prediction: create composite synthesis claim C.
    synth_spec = SynthesisSpec(
        goal_id=env.case.goal.id,
        family_ref=env.case.goal.id,
        parents=(ParentRevision(env.lead_residual, 3), ParentRevision(env.lead_bias, 1)),
        analysis_id=formal_partial,
        source_refs=(env.case.source, env.source_new),
        counter_evidence_refs=(conflict_id,),
        scope="paired-worlds-2-3",
        reason="Additive bias plus residual predicts non-zero debiased slope",
        statement="Combined bias and residual mechanism",
        new_prediction="Debiased slope remains >0.2 under blinded paired intervention",
        discriminator="Intervene on z while using blinded scorer",
        rule_version="synthesis@1",
    )
    synth_cmd = next_command(staff, 0)
    synth = claims.synthesize_claims(synth_cmd, synth_spec)
    assert synth.synthesized_claim_id is not None
    assert synth.synthesis_dispatchable
    assert synth.independent_units == 2

    # Replay with SAME command_id and with NEW command_id: zero second synthesis branch!
    assert claims.synthesize_claims(synth_cmd, synth_spec) == synth
    assert claims.synthesize_claims(next_command(staff, 0), synth_spec) == synth
    with psycopg.connect(database) as db:
        assert db.execute(
            "SELECT count(*) FROM claim_relation WHERE project_id=%s AND kind='synthesizes'",
            (staff.project,),
        ).fetchone() == (2,)

    # Summary recovers both parent revisions, counter-evidence, shared samples, and deduplicated unit count.
    summary = claims.claim_history(env.reader_ctx, synth.synthesized_claim_id)
    assert {
        (r.to_lead_id, r.to_rev)
        for r in summary.relations
        if r.kind == ClaimRelationKind.SYNTHESIZES
    } == {
        (env.lead_residual, 3),
        (env.lead_bias, 1),
    }
    assert conflict_id in summary.revisions[0].counter_evidence_refs
    assert set(summary.revisions[0].source_refs) == {env.case.source, env.source_new}
    assert summary.independent_units == 2

    # Concurrent parent revision vs synthesis: all-or-nothing CAS rollback under real PostgreSQL locks.
    stale_spec = replace(synth_spec, rule_version="synthesis@2")
    with ThreadPoolExecutor(max_workers=2) as pool, psycopg.connect(database) as db:
        db.execute("SELECT FROM project WHERE id=%s FOR UPDATE", (staff.project,))
        blocker = db.info.backend_pid
        p_adv = PostgresClaims(make_conninfo(database, application_name="advance_parent"))
        p_syn = PostgresClaims(make_conninfo(database, application_name="race_synthesis"))
        f_adv = pool.submit(
            p_adv.revise_claim,
            next_command(staff, 3),
            env.lead_residual,
            ClaimRevisionSpec(
                disposition=LeadDisposition.ARCHIVE,
                statement="Residual archived pending fresh batch",
                prediction="Residual remains positive",
                scope="batch-3",
                alternative="Bias dominates",
                discriminator="Fresh blinded batch",
                reason="Archive before independent batch",
                source_refs=(env.source_new,),
                reopen_conditions=("fresh_blind_batch",),
            ),
        )
        with psycopg.connect(database, autocommit=True) as mon:
            blocker = wait_for_block(mon, "advance_parent", blocker)
        f_syn = pool.submit(p_syn.synthesize_claims, next_command(staff, 0), stale_spec)
        with psycopg.connect(database, autocommit=True) as mon:
            wait_for_block(mon, "race_synthesis", blocker)
        db.commit()
        adv_rev, _ = f_adv.result()
        assert adv_rev == 4
        with pytest.raises(Rejected, match="version_conflict"):
            f_syn.result()

    # Verify zero partial synthesis rows from the rolled-back contender.
    with psycopg.connect(database) as db:
        assert db.execute(
            "SELECT count(*) FROM claim_head WHERE project_id=%s", (staff.project,)
        ).fetchone() == (3,)

    # Reopen archived residual claim after new material arrives; old judgments stay traceable.
    with psycopg.connect(database) as db:
        fresh_src = _seed_artifact(db, staff.project, env.case.policy, "public")
    reopened_rev, _ = claims.revise_claim(
        next_command(staff, 4),
        env.lead_residual,
        ClaimRevisionSpec(
            disposition=LeadDisposition.REOPEN,
            statement="Residual reopened after fresh blinded batch",
            prediction="Residual remains positive",
            scope="batch-4",
            alternative="Bias dominates",
            discriminator="Blinded batch check",
            reason="Fresh blinded material satisfies reopen condition",
            source_refs=(fresh_src,),
            reopens_rev=4,
            satisfied_conditions=("fresh_blind_batch",),
        ),
    )
    assert reopened_rev == 5
    hist_res = claims.claim_history(env.reader_ctx, env.lead_residual)
    assert hist_res.current_state == LeadState.INVESTIGATING
    assert [j.version for j in hist_res.judgments] == [1, 2]
    assert hist_res.revisions[-1].reopens_rev == 4


def test_tc28_graphs_authority_isolation_and_retraction_filtering(database: str) -> None:
    """TC-28: Independent graphs, ancestry acyclicity, cross-project/RLS/append-only, retraction filtering."""
    env = _build_env(database)
    claims = env.claims
    staff = env.staff_ctx

    # Bidirectional competes/compatible/equivalent allowed; ancestry cycles rejected; no workflow dependency added.
    claims.link_claim_relation(
        next_command(staff, 0),
        ClaimRelationSpec(
            family_ref=env.case.goal.id,
            kind=ClaimRelationKind.COMPATIBLE,
            from_lead_id=env.lead_residual,
            from_rev=1,
            to_lead_id=env.lead_bias,
            to_rev=1,
            reason="A compatible with B",
            source_refs=(env.case.source,),
        ),
    )
    claims.link_claim_relation(
        next_command(staff, 0),
        ClaimRelationSpec(
            family_ref=env.case.goal.id,
            kind=ClaimRelationKind.COMPATIBLE,
            from_lead_id=env.lead_bias,
            from_rev=1,
            to_lead_id=env.lead_residual,
            to_rev=1,
            reason="B compatible with A (bidirectional allowed)",
            source_refs=(env.case.source,),
        ),
    )
    lead_c, _ = claims.register_claim(
        next_command(staff, 0),
        ClaimDraft(
            goal_id=env.case.goal.id,
            family_ref=env.case.goal.id,
            statement="Derived mechanism C",
            prediction="C predicts z-threshold",
            scope="scope-1",
            alternative="None",
            discriminator="Test z-threshold",
            reason="Derived from residual",
            source_refs=(env.case.source,),
        ),
    )
    claims.link_claim_relation(
        next_command(staff, 0),
        ClaimRelationSpec(
            family_ref=env.case.goal.id,
            kind=ClaimRelationKind.DERIVES_FROM,
            from_lead_id=lead_c,
            from_rev=1,
            to_lead_id=env.lead_residual,
            to_rev=1,
            reason="C derives from residual",
            source_refs=(env.case.source,),
        ),
    )
    with pytest.raises(Rejected, match="cyclic_claim_ancestry"):
        claims.link_claim_relation(
            next_command(staff, 0),
            ClaimRelationSpec(
                family_ref=env.case.goal.id,
                kind=ClaimRelationKind.DERIVES_FROM,
                from_lead_id=env.lead_residual,
                from_rev=1,
                to_lead_id=lead_c,
                to_rev=1,
                reason="would form ancestry cycle",
                source_refs=(env.case.source,),
            ),
        )
    # Claim relations never touch execution dependency table.
    with psycopg.connect(database) as db:
        assert db.execute("SELECT count(*) FROM dependency").fetchone() == (0,)

    # Cross-project isolation: second project cannot reference first project's claims or sources.
    other = _build_env(database)
    with pytest.raises(Rejected, match="not_found"):
        claims.record_knowledge(
            next_command(other.staff_ctx, 0),
            KnowledgeSpec(
                claim_id=other.lead_residual,
                summary="cross-project source attempt",
                scope="other",
                source_refs=(env.case.source,),
            ),
        )
    with pytest.raises(Rejected, match="not_found"):
        claims.get_record(other.reader_ctx, env.case.source, role="staff")

    # Public knowledge cannot reference hidden sources.
    with pytest.raises(Rejected, match="material_scope"):
        claims.record_knowledge(
            next_command(staff, 0),
            KnowledgeSpec(
                claim_id=env.lead_residual,
                summary="attempt to leak hidden truth",
                scope="public",
                source_refs=(env.case.hidden,),
                visibility=Visibility.PUBLIC,
            ),
        )

    # Knowledge revisions, immutable first_observed_at, restricted filtering, and retraction filtering.
    k1 = claims.record_knowledge(
        next_command(staff, 0),
        KnowledgeSpec(
            claim_id=env.lead_residual,
            summary="Preliminary public summary v1",
            scope="scope-v1",
            source_refs=(env.case.source,),
            visibility=Visibility.PUBLIC,
        ),
    )
    k2 = claims.record_knowledge(
        next_command(staff, 0),
        KnowledgeSpec(
            claim_id=env.lead_residual,
            knowledge_id=k1.knowledge_id,
            expected_rev=1,
            summary="Corrected public summary v2",
            scope="scope-v2",
            source_refs=(env.case.source, env.source_new),
            visibility=Visibility.PUBLIC,
        ),
    )
    assert k2.first_observed_at == k1.first_observed_at
    k_restricted = claims.record_knowledge(
        next_command(staff, 0),
        KnowledgeSpec(
            claim_id=env.lead_bias,
            summary="Summary citing restricted source",
            scope="internal",
            source_refs=(env.case.restricted,),
            visibility=Visibility.PUBLIC,
        ),
    )
    # Staff sees restricted-backed knowledge; agent (include_restricted=False) does not!
    assert k_restricted.revision_ref in {
        item.revision_ref
        for item in claims.query_knowledge(env.reader_ctx, include_restricted=True)
    }
    assert k_restricted.revision_ref not in {
        item.revision_ref
        for item in claims.query_knowledge(env.reader_ctx, include_restricted=False)
    }
    assert (
        claims.query_knowledge(env.reader_ctx, source_ref=env.case.hidden, include_restricted=True)
        == ()
    )

    # Retract k1 and simulate a dirty retrieval index returning retracted + cross-project + active IDs.
    claims.retract_knowledge(next_command(staff, 0), k1.revision_ref, "superseded by v2")
    recalled = claims.query_knowledge(
        env.reader_ctx,
        candidate_ids=(k1.revision_ref, k2.revision_ref, other.case.source, env.case.hidden),
        include_restricted=False,
    )
    assert [item.revision_ref for item in recalled] == [k2.revision_ref]

    # DB-level append-only & immutability enforcement for kernel role.
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with inspect_as_kernel(database, staff.project) as kdb:
            kdb.execute(
                "UPDATE claim_revision SET reason='tampered' WHERE lead_id=%s",
                (env.lead_residual,),
            )
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with inspect_as_kernel(database, staff.project) as kdb:
            kdb.execute(
                "UPDATE claim_head SET first_seen_at=clock_timestamp() WHERE id=%s",
                (env.lead_residual,),
            )
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with inspect_as_kernel(database, staff.project) as kdb:
            kdb.execute(
                "DELETE FROM knowledge_revision WHERE revision_id=%s",
                (k1.revision_ref,),
            )


@pytest.mark.anyio
async def test_arp_evidence_endpoints_auth_idempotency_pagination_and_boundaries(
    database: str, objects: tuple[S3Client, S3Client], tmp_path: Path
) -> None:
    """Exercise all 4 DEV-016 ARP 1.0 evidence endpoints over real ASGI, PG and S3."""
    admin, proxy = objects

    def put_public(project: UUID, source: UUID) -> tuple[str, str, int]:
        raw = b'{"observation":1}'
        res = admin.put_object(
            Bucket=MATERIALS, Key=f"{project}/{source}", Body=raw, ContentType="application/json"
        )
        return res["VersionId"], hashlib.sha256(raw).hexdigest(), len(raw)

    t = trial(database, (1,), public_object=put_public)
    ctx = t.ctx
    agent = uuid4()
    staff_actor = actor(database, governance=True)
    reader_actor = actor(database, governance=True)
    claims = PostgresClaims(database)

    with psycopg.connect(database) as db:
        db.execute("INSERT INTO actor VALUES (%s,%s,'agent',false,false)", (agent, uuid4()))
        db.execute(
            "INSERT INTO agent VALUES (%s,%s,'offline','1','{}',ARRAY['observe'],'offline')",
            (agent, ctx.actor),
        )
        db.execute(
            """INSERT INTO budget_account(project_id,id,kind,scope_ref,unit_ref,precision_digits,window_ref,
            starts_at,ends_at,limit_units) VALUES (%s,%s,'actor_slot',%s,'slot',0,%s,'-infinity','infinity',1)""",
            (ctx.project, uuid4(), agent, uuid4()),
        )
        db.execute("UPDATE executor_profile SET online=false WHERE grant_id=%s", (ctx.grant,))
        db.execute(
            """UPDATE grant_record SET scopes=ARRAY['project:read','tasks:work','research:read','judgment:append','policy:write','project:admin']
            WHERE project_id=%s AND id=%s""",
            (ctx.project, ctx.grant),
        )
        snap_id = _seed_snapshot(db, ctx.project, staff_actor, t.research.policy)
        lead_id = db.execute(
            "SELECT id FROM claim_head WHERE project_id=%s ORDER BY id LIMIT 1", (ctx.project,)
        ).fetchall()[0][0]

    staff_grant = Consent(
        uuid4(),
        staff_actor,
        1,
        (Scope.READ, Scope.RESEARCH_READ, Scope.JUDGMENT_APPEND),
        datetime.now(UTC) + timedelta(hours=1),
    )
    reader_grant = Consent(
        uuid4(),
        reader_actor,
        1,
        (Scope.READ, Scope.RESEARCH_READ),
        datetime.now(UTC) + timedelta(hours=1),
    )
    claims.issue_grant(next_command(ctx, 0), staff_grant)
    claims.issue_grant(next_command(ctx, 0), reader_grant)
    staff_ctx = replace(ctx, actor=staff_actor, grant=staff_grant.id)
    reader_ctx = replace(ctx, actor=reader_actor, grant=reader_grant.id)

    analysis_id, _ = claims.record_analysis_version(
        next_command(staff_ctx, 0),
        snapshot_ref=snap_id,
        mode="formal",
        verdict="support",
        source_refs=(t.research.source,),
        unit_ids=("paired-unit-1",),
        summary="formal paired analysis",
    )
    post_hoc_id, _ = claims.record_analysis_version(
        next_command(staff_ctx, 0),
        snapshot_ref=snap_id,
        mode="post_hoc",
        verdict="challenge",
        source_refs=(t.research.source,),
        prior_analysis_ref=analysis_id,
        unit_ids=("paired-unit-1",),
        summary="post-hoc re-evaluation under stricter threshold",
    )
    k_pub = claims.record_knowledge(
        next_command(staff_ctx, 0),
        KnowledgeSpec(
            claim_id=lead_id,
            summary="Public knowledge item 1",
            scope="paired-unit-1",
            source_refs=(t.research.source,),
            visibility=Visibility.PUBLIC,
        ),
    )
    k_pub2 = claims.record_knowledge(
        next_command(staff_ctx, 0),
        KnowledgeSpec(
            claim_id=lead_id,
            knowledge_id=k_pub.knowledge_id,
            expected_rev=1,
            summary="Public knowledge item 2",
            scope="paired-unit-1",
            source_refs=(t.research.source,),
            visibility=Visibility.PUBLIC,
        ),
    )
    k_rest = claims.record_knowledge(
        next_command(staff_ctx, 0),
        KnowledgeSpec(
            claim_id=lead_id,
            summary="Restricted knowledge item",
            scope="internal-only",
            source_refs=(t.research.restricted,),
            visibility=Visibility.RESTRICTED,
        ),
    )

    limits = {
        "max_tasks": 1,
        "max_concurrent_tasks": 1,
        "max_runtime_seconds": 60,
        "max_actions": 6,
        "max_upload_bytes": 1024,
        "resource_caps": [
            {"unit_ref": "actions", "maximum": 6},
            {"unit_ref": "seconds", "maximum": 50},
        ],
    }
    owner_tok = secrets.token_urlsafe(32)
    staff_tok = secrets.token_urlsafe(32)
    reader_tok = secrets.token_urlsafe(32)
    exec_tok = secrets.token_urlsafe(32)

    member = Enrollment(
        ctx,
        digest(owner_tok),
        agent,
        t.research.policy,
        {**limits, "max_tasks": 3},
        ("counter",),
        "material@1",
        "store@1",
        uuid4(),
        {"input": "fixed", "grader": "fresh"},
        ("p1", "p2"),
        allowed_scopes=("tasks:read", "tasks:work", "research:read"),
    )
    ledger = OfflineLedger(tmp_path)
    receipt_key = secrets.token_urlsafe(40)
    host = OfflineARP(
        database,
        member,
        MaterialStore(proxy, QUARANTINE, MATERIALS),
        ledger,
        receipt_key,
        frozenset({"fixture"}),
    )

    # Claim a real task with a live lease/run so ExecutorBearer is verified against real lease fencing!
    with psycopg.connect(database) as db:
        db.execute("UPDATE executor_profile SET online=true WHERE grant_id=%s", (ctx.grant,))
        db.execute(
            """UPDATE grant_record SET scopes=array_append(scopes,'sessions:manage')
            WHERE project_id=%s AND id=%s""",
            (ctx.project, ctx.grant),
        )
    PostgresDecisions(database).decide(next_command(ctx, 0))
    exec_port = PostgresExecution(database, MaterialStore(proxy, QUARANTINE, MATERIALS))
    exec_offer = exec_port.list_tasks(ctx)[0]
    assert exec_offer.claim is not None
    exec_claimed = exec_port.claim(next_command(ctx, exec_offer.row_version), exec_offer.claim)
    delegation = RunDelegation(
        ctx=ctx,
        workflow=exec_offer.claim.workflow,
        task=exec_offer.task_id,
        attempt=exec_claimed.attempt,
        executor_digest=digest(exec_tok),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    sessions = OfflineSessions(database, ctx.project, secrets.token_bytes(32), (delegation,))
    evidence = OfflineEvidence(
        database,
        ctx.project,
        receipt_key,
        staff=(
            StaffCredential(
                staff_ctx,
                digest(staff_tok),
                frozenset({Scope.RESEARCH_READ, Scope.JUDGMENT_APPEND}),
                datetime.now(UTC) + timedelta(hours=1),
            ),
            StaffCredential(
                reader_ctx,
                digest(reader_tok),
                frozenset({Scope.RESEARCH_READ}),
                datetime.now(UTC) + timedelta(hours=1),
            ),
        ),
        member=member,
        sessions=sessions,
    )
    api, _storage = create_offline_apps(
        host, CONTRACT, ORIGIN, OBJECTS, sessions=sessions, evidence=evidence
    )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url=ORIGIN) as client:
        # Enroll two agents: one WITH research:read, one WITHOUT research:read.
        async def enroll(scopes: list[str]) -> str:
            boot = check_arp(
                await client.post(
                    "/v1/authorizations/bootstrap",
                    headers={
                        "Authorization": "Bearer " + owner_tok,
                        "Idempotency-Key": uuid4().hex,
                    },
                    json=dict(
                        project_id=str(ctx.project),
                        policy_version=str(member.policy),
                        mode="once",
                        expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                        scopes=scopes,
                        limits=limits,
                        allowed_tools=["counter"],
                        data_scope=dict(
                            policy_ref="material@1",
                            destination_ref="store@1",
                            input_mode="public_inputs",
                            allowed_artifact_kinds=["structured_observation"],
                        ),
                    ),
                ),
                201,
                "Bootstrap",
            )
            reg = check_arp(
                await client.post(
                    "/v1/agents/register",
                    headers={
                        "Authorization": "Bearer " + boot["bootstrap_token"],
                        "Idempotency-Key": uuid4().hex,
                    },
                    json=dict(
                        protocol_version="1.0",
                        client_name="offline",
                        client_version="1",
                        capabilities=["observe"],
                        tools=["counter"],
                        limits=limits,
                    ),
                ),
                201,
                "Registration",
            )
            return str(reg["access_token"])

        agent_read_tok = await enroll(["tasks:read", "tasks:work", "research:read"])
        agent_noread_tok = await enroll(["tasks:read", "tasks:work"])

        # Governance & operations routes remain unmounted (DEV-024 / DEV-026 ownership preserved).
        assert (
            await client.post("/v1/reviews", headers={"Authorization": "Bearer " + staff_tok})
        ).status_code == 404
        assert (
            await client.post("/v1/publications", headers={"Authorization": "Bearer " + staff_tok})
        ).status_code == 404
        assert (
            await client.get(
                f"/v1/projects/{ctx.project}/operations",
                headers={"Authorization": "Bearer " + staff_tok},
            )
        ).status_code == 404

        j_body = {
            "claim_ref": str(lead_id),
            "analysis_ref": str(analysis_id),
            "snapshot_ref": str(snap_id),
            "criteria_ref": "crit@1",
            "source_refs": [str(t.research.source)],
            "base_version": 0,
            "assessment": "supports",
            "disposition": "continue",
            "analysis_mode": "preregistered",
            "reason": "Confirmed on paired formal unit",
            "alternative": "Shared scorer bias",
            "next_question": "Replicate on second batch",
            "scope": "paired-unit-1",
            "independent_units": 1,
            "unit_definition_ref": "paired-world@1",
            "cost_units": 2,
            "missing_conditions": [],
        }

        # Unauthorized callers cannot append judgments (Agent, read-only staff, Executor -> 403).
        for bad_tok in (agent_read_tok, reader_tok, exec_tok):
            err = check_arp(
                await client.post(
                    "/v1/judgments",
                    headers={"Authorization": "Bearer " + bad_tok, "Idempotency-Key": uuid4().hex},
                    json=j_body,
                ),
                403,
                "Error",
            )
            assert err["code"] == "SCOPE_DENIED"

        # Concurrent POST /v1/judgments with same Idempotency-Key -> identical 201 Judgment, 1 DB row.
        idem_key = uuid4().hex

        async def post_j() -> Fields:
            return check_arp(
                await client.post(
                    "/v1/judgments",
                    headers={"Authorization": "Bearer " + staff_tok, "Idempotency-Key": idem_key},
                    json=j_body,
                ),
                201,
                "Judgment",
            )

        ja, jb = await asyncio.gather(post_j(), post_j())
        assert ja == jb and ja["version"] == 1

        # Same Idempotency-Key with modified payload -> 409 IDEMPOTENCY_MISMATCH.
        err = check_arp(
            await client.post(
                "/v1/judgments",
                headers={"Authorization": "Bearer " + staff_tok, "Idempotency-Key": idem_key},
                json={**j_body, "reason": "tampered"},
            ),
            409,
            "Error",
        )
        assert err["code"] == "IDEMPOTENCY_MISMATCH"

        # Stale base_version -> 409 VERSION_CONFLICT.
        err = check_arp(
            await client.post(
                "/v1/judgments",
                headers={"Authorization": "Bearer " + staff_tok, "Idempotency-Key": uuid4().hex},
                json=j_body,
            ),
            409,
            "Error",
        )
        assert err["code"] == "VERSION_CONFLICT"

        # Post-hoc re-evaluation appends version 2 referencing version 1; old version stays intact.
        j2_body = {
            **j_body,
            "analysis_ref": str(post_hoc_id),
            "base_version": 1,
            "previous_judgment_ref": ja["judgment_ref"],
            "assessment": "challenges",
            "disposition": "archive",
            "analysis_mode": "post_hoc",
            "reason": "Stricter post-hoc threshold challenges original support",
            "independent_units": 0,
        }
        j2 = check_arp(
            await client.post(
                "/v1/judgments",
                headers={"Authorization": "Bearer " + staff_tok, "Idempotency-Key": uuid4().hex},
                json=j2_body,
            ),
            201,
            "Judgment",
        )
        assert j2["version"] == 2 and j2["record"]["previous_judgment_ref"] == ja["judgment_ref"]

        # GET /v1/judgments pagination + filter + cursor binding.
        p1 = check_arp(
            await client.get(
                f"/v1/judgments?claim_ref={lead_id}&limit=1",
                headers={"Authorization": "Bearer " + agent_read_tok},
            ),
            200,
            "JudgmentPage",
        )
        assert len(p1["items"]) == 1 and p1["items"][0]["version"] == 1 and "next_cursor" in p1
        p2 = check_arp(
            await client.get(
                f"/v1/judgments?claim_ref={lead_id}&limit=1&cursor={p1['next_cursor']}",
                headers={"Authorization": "Bearer " + agent_read_tok},
            ),
            200,
            "JudgmentPage",
        )
        assert len(p2["items"]) == 1 and p2["items"][0]["version"] == 2 and "next_cursor" not in p2
        # Cursor reused with different filter or actor -> 409 VERSION_CONFLICT.
        assert (
            check_arp(
                await client.get(
                    f"/v1/judgments?claim_ref={lead_id}&disposition=archive&cursor={p1['next_cursor']}",
                    headers={"Authorization": "Bearer " + agent_read_tok},
                ),
                409,
                "Error",
            )["code"]
            == "VERSION_CONFLICT"
        )
        # Agent without research:read -> 403 SCOPE_DENIED.
        assert (
            check_arp(
                await client.get(
                    "/v1/judgments", headers={"Authorization": "Bearer " + agent_noread_tok}
                ),
                403,
                "Error",
            )["code"]
            == "SCOPE_DENIED"
        )

        # GET /v1/knowledge: agent sees only public items, staff sees restricted too; cursor works.
        k_agent = check_arp(
            await client.get(
                f"/v1/knowledge?claim_ref={lead_id}&limit=1",
                headers={"Authorization": "Bearer " + agent_read_tok},
            ),
            200,
            "KnowledgePage",
        )
        assert len(k_agent["items"]) == 1 and "next_cursor" in k_agent
        k_agent_all = check_arp(
            await client.get(
                f"/v1/knowledge?claim_ref={lead_id}",
                headers={"Authorization": "Bearer " + agent_read_tok},
            ),
            200,
            "KnowledgePage",
        )
        assert {i["revision_ref"] for i in k_agent_all["items"]} == {
            str(k_pub.revision_ref),
            str(k_pub2.revision_ref),
        }
        k_staff_all = check_arp(
            await client.get(
                f"/v1/knowledge?claim_ref={lead_id}",
                headers={"Authorization": "Bearer " + reader_tok},
            ),
            200,
            "KnowledgePage",
        )
        assert str(k_rest.revision_ref) in {i["revision_ref"] for i in k_staff_all["items"]}

        # GET /v1/records/{id}: public vs restricted vs hidden vs ExecutorBearer vs non-research:read agent.
        rec_pub = check_arp(
            await client.get(
                f"/v1/records/{t.research.source}",
                headers={"Authorization": "Bearer " + agent_read_tok},
            ),
            200,
            "RecordView",
        )
        assert rec_pub["kind"] == "artifact" and rec_pub["ref"] == str(t.research.source)
        # Hidden & restricted artifacts return 404 to agent.
        for forbidden_ref in (t.research.hidden, t.research.restricted, analysis_id):
            assert (
                check_arp(
                    await client.get(
                        f"/v1/records/{forbidden_ref}",
                        headers={"Authorization": "Bearer " + agent_read_tok},
                    ),
                    404,
                    "Error",
                )["code"]
                == "NOT_FOUND"
            )
        # Staff reads restricted analysis (with snapshot & source refs), still gets 404 on hidden artifact.
        rec_analysis = check_arp(
            await client.get(
                f"/v1/records/{analysis_id}",
                headers={"Authorization": "Bearer " + reader_tok},
            ),
            200,
            "RecordView",
        )
        assert rec_analysis["kind"] == "analysis" and str(snap_id) in rec_analysis["source_refs"]
        assert (
            check_arp(
                await client.get(
                    f"/v1/records/{t.research.hidden}",
                    headers={"Authorization": "Bearer " + reader_tok},
                ),
                404,
                "Error",
            )["code"]
            == "NOT_FOUND"
        )
        # Agent without research:read gets 403 on public research record, but 200 on its own receipt.
        own_receipt_id = uuid4()
        with psycopg.connect(database) as db:
            db.execute(
                """INSERT INTO entity_version(
                    project_id,id,kind,entity_id,version,sha256,visibility,owner_actor_id,summary
                ) VALUES (%s,%s,'receipt',%s,'1',%s,'restricted',%s,'own task receipt')""",
                (ctx.project, own_receipt_id, own_receipt_id, "d" * 64, agent),
            )
        rec_own = check_arp(
            await client.get(
                f"/v1/records/{own_receipt_id}",
                headers={"Authorization": "Bearer " + agent_noread_tok},
            ),
            200,
            "RecordView",
        )
        assert rec_own["kind"] == "receipt" and rec_own["ref"] == str(own_receipt_id)
        assert (
            check_arp(
                await client.get(
                    f"/v1/records/{t.research.source}",
                    headers={"Authorization": "Bearer " + agent_noread_tok},
                ),
                403,
                "Error",
            )["code"]
            == "SCOPE_DENIED"
        )
        # ExecutorBearer can read context inputs of its live Run, gets 404 on unrelated records,
        # and gets 410 STALE_LEASE once the lease is released!
        rec_exec = check_arp(
            await client.get(
                f"/v1/records/{t.research.source}",
                headers={"Authorization": "Bearer " + exec_tok},
            ),
            200,
            "RecordView",
        )
        assert rec_exec["kind"] == "artifact" and rec_exec["ref"] == str(t.research.source)
        assert (
            check_arp(
                await client.get(
                    f"/v1/records/{t.research.restricted}",
                    headers={"Authorization": "Bearer " + exec_tok},
                ),
                404,
                "Error",
            )["code"]
            == "NOT_FOUND"
        )
        exec_port.release(
            next_command(ctx, exec_offer.row_version + 1),
            delegation.workflow,
            delegation.task,
            delegation.attempt,
            reason="user_stop",
        )
        assert (
            check_arp(
                await client.get(
                    f"/v1/records/{t.research.source}",
                    headers={"Authorization": "Bearer " + exec_tok},
                ),
                410,
                "Error",
            )["code"]
            == "STALE_LEASE"
        )

        # Revoking staff grant blocks even replay of prior Idempotency-Key!
        fact = claims.begin_denial(next_command(ctx, 1), Denial.REVOKE, staff_grant.id)
        claims.confirm_denial(fact, ledger.append_and_verify(fact))
        assert (
            check_arp(
                await client.post(
                    "/v1/judgments",
                    headers={"Authorization": "Bearer " + staff_tok, "Idempotency-Key": idem_key},
                    json=j_body,
                ),
                403,
                "Error",
            )["code"]
            == "REVOKED"
        )


@pytest.mark.parametrize("start", ["m009_confirmation", "m010_confirmation_arp"])
def test_legacy_upgrade_backfills_and_protects_downgrade(empty_database: str, start: str) -> None:
    """Upgrading deployed M009/M010 history to M011 preserves old rows and backfills claim provenance."""
    cfg = Config("alembic.ini")
    command.upgrade(cfg, start)

    # Seed realistic pre-M011 DEV-012 + DEV-015 data directly on the legacy revision.
    t = trial(empty_database, (1,), budget=8, units_for_step=("action", "world_tick"))
    ctx = t.ctx
    host = PostgresConfirmation(empty_database, paired_counter)
    research = PostgresResearch(empty_database)
    key = secrets.token_bytes(32)
    arc = confirmation_archive(key, [uuid4()])
    roles: dict[str, CommandContext] = {}
    for role in ("approve", "generate"):
        subj = actor(empty_database, governance=True)
        g = Consent(
            uuid4(), subj, 1, (Scope.READ, Scope.POLICY), datetime.now(UTC) + timedelta(hours=1)
        )
        host.issue_grant(next_command(ctx, 0), g)
        roles[role] = replace(next_command(ctx, 0), actor=subj, grant=g.id)
        with psycopg.connect(empty_database) as db:
            db.execute(
                "INSERT INTO confirmation_role VALUES (%s,%s,%s,1,%s,%s,%s)",
                (ctx.project, subj, g.id, role, role + "-team", role + "-impl"),
            )
    protocol = uuid4()
    with psycopg.connect(empty_database) as db:
        tpl, _ = template(db, ctx, t.research.policy, "confirm", "formal")
        db.execute(
            "UPDATE research_template SET caps=%s WHERE id=%s",
            (psycopg.types.json.Jsonb({"action": 3, "world_tick": 3}), tpl),
        )
        db.execute(
            "INSERT INTO confirmation_protocol VALUES (%s,%s,%s,%s,%s)",
            (ctx.project, protocol, t.research.policy, psycopg.types.json.Jsonb(arc), _digest(arc)),
        )
    step = Step("formal", "confirm", "obs@1", 10, {"action": 2, "world_tick": 2}, phase="formal")
    ev = research.record_proposal(
        next_command(ctx, 1),
        t.research.goal.id,
        replace(probe(t.research), requested_tasks=(step,)),
    )
    basis = research.proposal_receipt(ctx, ev).steps[0][1]
    legacy_snap = host.freeze(roles["approve"], basis, protocol, _digest(arc))

    preserved = (
        "proposed_lead",
        "lead_competition",
        "frozen_snapshot",
        "artifact_version",
        "domain_event",
    )
    with psycopg.connect(empty_database) as db:
        before = snapshot(db, preserved)
        assert all(before.values())

    # Upgrade to head (m011_claim_provenance) and verify zero mutation + complete backfill.
    command.upgrade(cfg, "head")
    with psycopg.connect(empty_database) as db:
        assert snapshot(db, preserved) == before
        legacy_leads = [
            r[0]
            for r in db.execute(
                "SELECT id FROM claim_head WHERE project_id=%s ORDER BY id", (ctx.project,)
            ).fetchall()
        ]
        assert len(legacy_leads) == 4  # 2 from trial() + 2 from probe()
        assert db.execute(
            "SELECT count(*) FROM claim_relation WHERE project_id=%s AND kind='competes'",
            (ctx.project,),
        ).fetchone() == (2,)
        assert db.execute(
            "SELECT kind FROM entity_version WHERE project_id=%s AND id=%s",
            (ctx.project, legacy_snap),
        ).fetchone() == ("snapshot",)
        assert db.execute(
            "SELECT kind FROM entity_version WHERE project_id=%s AND id=%s",
            (ctx.project, t.research.policy),
        ).fetchone() == ("schema",)
        db.execute(
            """UPDATE grant_record SET scopes=ARRAY['project:read','tasks:work','research:read','judgment:append','policy:write','project:admin']
            WHERE project_id=%s AND id=%s""",
            (ctx.project, ctx.grant),
        )

    # New DEV-016 operations work seamlessly on the backfilled legacy claims and snapshot!
    claims = PostgresClaims(empty_database)
    legacy_analysis, _ = claims.record_analysis_version(
        next_command(ctx, 0),
        snapshot_ref=legacy_snap,
        mode="formal",
        verdict="support",
        source_refs=(t.research.source,),
        unit_ids=("legacy-unit-1",),
        summary="analysis linked to pre-upgrade frozen snapshot",
    )
    j = claims.append_judgment(
        next_command(ctx, 0),
        JudgmentSpec(
            claim_ref=legacy_leads[0],
            analysis_ref=legacy_analysis,
            snapshot_ref=legacy_snap,
            criteria_ref="crit@1",
            source_refs=(t.research.source,),
            base_version=0,
            assessment=Assessment.SUPPORTS,
            disposition=JudgmentDisposition.CONTINUE,
            analysis_mode=AnalysisMode.PREREGISTERED,
            reason="Verified on legacy backfilled claim",
            alternative="Shared scorer bias",
            next_question="Follow up on new batch",
            scope="legacy-scope",
            independent_units=1,
            unit_definition_ref="paired-world@1",
            cost_units=1,
            missing_conditions=(),
        ),
    )
    assert j.version == 1

    # Downgrade MUST fail when DEV-016 history exists.
    with pytest.raises((psycopg.Error, DBAPIError), match="M011 contains claim/provenance history"):
        command.downgrade(cfg, "m010_confirmation_arp")


def test_empty_database_m011_roundtrip(empty_database: str) -> None:
    """Empty database upgrades to M011, downgrades to M010, and upgrades back cleanly."""
    cfg = Config("alembic.ini")
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "m010_confirmation_arp")
    command.upgrade(cfg, "head")
    with psycopg.connect(empty_database) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [
            ("m011_claim_provenance",)
        ]


@pytest.mark.anyio
async def test_codex_review_regression_guards(
    database: str, objects: tuple[S3Client, S3Client], tmp_path: Path
) -> None:
    """Regression coverage for P1/P2 findings: exploratory gating, visibility inheritance,
    reopen condition verification, distinct synthesis predictions, concurrent AgentBearer
    locking, and material_schema record reads."""
    admin, proxy = objects

    def put_public(project: UUID, source: UUID) -> tuple[str, str, int]:
        raw = b'{"observation":1}'
        res = admin.put_object(
            Bucket=MATERIALS, Key=f"{project}/{source}", Body=raw, ContentType="application/json"
        )
        return res["VersionId"], hashlib.sha256(raw).hexdigest(), len(raw)

    t = trial(database, (1,), public_object=put_public)
    ctx = t.ctx
    claims = PostgresClaims(database)
    decisions = PostgresDecisions(database)
    staff_actor = actor(database, governance=True)
    agent = uuid4()
    with psycopg.connect(database) as db:
        db.execute("INSERT INTO actor VALUES (%s,%s,'agent',false,false)", (agent, uuid4()))
        db.execute(
            "INSERT INTO agent VALUES (%s,%s,'offline','1','{}',ARRAY['observe'],'offline')",
            (agent, ctx.actor),
        )
        db.execute(
            """INSERT INTO budget_account(project_id,id,kind,scope_ref,unit_ref,precision_digits,window_ref,
            starts_at,ends_at,limit_units) VALUES (%s,%s,'actor_slot',%s,'slot',0,%s,'-infinity','infinity',1)""",
            (ctx.project, uuid4(), agent, uuid4()),
        )
        db.execute("UPDATE executor_profile SET online=false WHERE grant_id=%s", (ctx.grant,))
        db.execute(
            """UPDATE grant_record SET scopes=ARRAY['project:read','tasks:work','research:read','judgment:append','policy:write','project:admin']
            WHERE project_id=%s AND id=%s""",
            (ctx.project, ctx.grant),
        )
        snap_id = _seed_snapshot(db, ctx.project, staff_actor, t.research.policy)
        new_source = _seed_artifact(db, ctx.project, t.research.policy, "public")
        unoffered_schema = uuid4()
        db.execute(
            "INSERT INTO material_schema VALUES (%s,%s,'structured_observation',%s)",
            (ctx.project, unoffered_schema, psycopg.types.json.Jsonb({"secret": "int"})),
        )

    staff_grant = Consent(
        uuid4(),
        staff_actor,
        1,
        (Scope.READ, Scope.RESEARCH_READ, Scope.JUDGMENT_APPEND),
        datetime.now(UTC) + timedelta(hours=1),
    )
    claims.issue_grant(next_command(ctx, 0), staff_grant)
    staff_ctx = replace(ctx, actor=staff_actor, grant=staff_grant.id)

    # 1. Exploratory analysis MUST NOT be accepted as preregistered supports (P1).
    exploratory_id, _ = claims.record_analysis_version(
        next_command(staff_ctx, 0),
        snapshot_ref=snap_id,
        mode="exploratory",
        verdict="support",
        source_refs=(t.research.source,),
        unit_ids=("exp-unit-1",),
        summary="exploratory analysis only",
    )
    formal_id, _ = claims.record_analysis_version(
        next_command(staff_ctx, 0),
        snapshot_ref=snap_id,
        mode="formal",
        verdict="support",
        source_refs=(t.research.source,),
        unit_ids=("formal-unit-1",),
        summary="formal preregistered analysis",
    )
    pub_claim, _ = claims.register_claim(
        next_command(staff_ctx, 0),
        ClaimDraft(
            goal_id=t.research.goal.id,
            family_ref=t.research.goal.id,
            statement="Initial public hypothesis statement",
            prediction="Parent prediction A",
            scope="pilot-1",
            alternative="Null effect",
            discriminator="Independent batch",
            reason="Seed claim",
            source_refs=(t.research.source,),
            visibility=Visibility.PUBLIC,
        ),
    )
    peer_claim, _ = claims.register_claim(
        next_command(staff_ctx, 0),
        ClaimDraft(
            goal_id=t.research.goal.id,
            family_ref=t.research.goal.id,
            statement="Peer hypothesis statement",
            prediction="Parent prediction B",
            scope="pilot-1",
            alternative="Null effect",
            discriminator="Independent batch",
            reason="Peer claim",
            source_refs=(t.research.source,),
            visibility=Visibility.PUBLIC,
        ),
    )

    # 2. Visibility inheritance (P1): public claim revised to RESTRICTED MUST NOT leak on append_judgment.
    claims.revise_claim(
        next_command(staff_ctx, 1),
        pub_claim,
        ClaimRevisionSpec(
            disposition=LeadDisposition.INVESTIGATE,
            statement="PRIVATE_RESTRICTED_STATEMENT_CONTENT",
            prediction="Parent prediction A",
            scope="internal-only",
            alternative="Null effect",
            discriminator="Internal check",
            reason="Restricted revision containing private details",
            source_refs=(t.research.restricted,),
            visibility=Visibility.RESTRICTED,
        ),
    )

    # 3. Distinct synthesis predictions (P2): non-new prediction must not swallow later genuinely new predictions,
    #    and distinct new predictions must produce distinct synthesis claims rather than colliding.
    dup_parent_pred = claims.synthesize_claims(
        next_command(staff_ctx, 0),
        SynthesisSpec(
            goal_id=t.research.goal.id,
            family_ref=t.research.goal.id,
            parents=(ParentRevision(pub_claim, 2), ParentRevision(peer_claim, 1)),
            analysis_id=formal_id,
            source_refs=(t.research.source,),
            counter_evidence_refs=(),
            scope="pilot-1",
            reason="Matches parent prediction",
            statement="Not genuinely new",
            new_prediction="Parent prediction A",
            discriminator="Check A",
            rule_version="synth-guard@1",
        ),
    )
    assert dup_parent_pred.synthesized_claim_id is None
    assert not dup_parent_pred.synthesis_dispatchable

    synth_alpha_spec = SynthesisSpec(
        goal_id=t.research.goal.id,
        family_ref=t.research.goal.id,
        parents=(ParentRevision(pub_claim, 2), ParentRevision(peer_claim, 1)),
        analysis_id=formal_id,
        source_refs=(t.research.source,),
        counter_evidence_refs=(),
        scope="pilot-1",
        reason="Alpha composite prediction",
        statement="Alpha synthesis",
        new_prediction="New testable prediction Alpha",
        discriminator="Test Alpha",
        rule_version="synth-guard@1",
    )
    synth_alpha = claims.synthesize_claims(next_command(staff_ctx, 0), synth_alpha_spec)
    assert synth_alpha.synthesized_claim_id is not None
    assert synth_alpha.synthesis_dispatchable
    # Inherited restricted visibility from pub_claim rev 2!
    with psycopg.connect(database) as db:
        assert db.execute(
            "SELECT visibility FROM claim_head WHERE project_id=%s AND id=%s",
            (ctx.project, synth_alpha.synthesized_claim_id),
        ).fetchone() == ("restricted",)

    synth_beta = claims.synthesize_claims(
        next_command(staff_ctx, 0),
        replace(
            synth_alpha_spec,
            statement="Beta synthesis",
            new_prediction="New testable prediction Beta",
            discriminator="Test Beta",
        ),
    )
    assert synth_beta.synthesized_claim_id is not None
    assert synth_beta.synthesized_claim_id != synth_alpha.synthesized_claim_id
    # Replaying same normalized prediction with conflicting statement raises command_conflict.
    with pytest.raises(Rejected, match="command_conflict"):
        claims.synthesize_claims(
            next_command(staff_ctx, 0),
            replace(synth_alpha_spec, statement="Different statement for Alpha"),
        )
    # Exact semantic replay returns existing synth_alpha idempotently.
    assert claims.synthesize_claims(next_command(staff_ctx, 0), synth_alpha_spec) == synth_alpha

    # 4. Reopen conditions on append_judgment (P2): must verify each condition, never auto-fill.
    defer_claim, _ = claims.register_claim(
        next_command(staff_ctx, 0),
        ClaimDraft(
            goal_id=t.research.goal.id,
            family_ref=t.research.goal.id,
            statement="Deferred claim candidate",
            prediction="Predicts effect on independent batch",
            scope="pilot-1",
            alternative="Artifact noise",
            discriminator="Check independent batch",
            reason="Seed deferred claim",
            source_refs=(t.research.source,),
            visibility=Visibility.PUBLIC,
        ),
    )
    claims.revise_claim(
        next_command(staff_ctx, 1),
        defer_claim,
        ClaimRevisionSpec(
            disposition=LeadDisposition.DEFER,
            statement="Deferred pending independent source and budget",
            prediction="Predicts effect on independent batch",
            scope="pilot-1",
            alternative="Artifact noise",
            discriminator="Check independent batch",
            reason="Budget and source pending",
            source_refs=(t.research.source,),
            reopen_conditions=("independent_source", "budget_restored"),
        ),
    )
    base_reopen = JudgmentSpec(
        claim_ref=defer_claim,
        analysis_ref=formal_id,
        snapshot_ref=snap_id,
        criteria_ref="crit@1",
        source_refs=(t.research.source, new_source),
        base_version=0,
        assessment=Assessment.INCONCLUSIVE,
        disposition=JudgmentDisposition.REOPEN,
        analysis_mode=AnalysisMode.POST_HOC,
        reason="Attempting reopen",
        alternative="Artifact noise",
        next_question="Verify independent batch",
        scope="pilot-2",
        independent_units=1,
        unit_definition_ref="paired-world@1",
        cost_units=1,
        missing_conditions=(),
    )
    with pytest.raises(Rejected, match="reopen_condition_unmet"):
        claims.append_judgment(next_command(staff_ctx, 0), base_reopen)
    with pytest.raises(Rejected, match="reopen_condition_unmet"):
        claims.append_judgment(
            next_command(staff_ctx, 0),
            replace(base_reopen, satisfied_reopen_conditions=("independent_source",)),
        )
    reopened_j = claims.append_judgment(
        next_command(staff_ctx, 0),
        replace(
            base_reopen,
            satisfied_reopen_conditions=("independent_source", "budget_restored"),
        ),
    )
    assert reopened_j.version == 1
    assert claims.claim_history(staff_ctx, defer_claim).current_state == LeadState.INVESTIGATING

    # 5. Wire ARP apps to verify HTTP-layer exploratory rejection, restricted-revision non-leak,
    #    concurrent AgentBearer requests (no lock-upgrade deadlock), and material_schema reads.
    limits = {
        "max_tasks": 1,
        "max_concurrent_tasks": 1,
        "max_runtime_seconds": 60,
        "max_actions": 6,
        "max_upload_bytes": 1024,
        "resource_caps": [
            {"unit_ref": "actions", "maximum": 6},
            {"unit_ref": "seconds", "maximum": 50},
        ],
    }
    owner_tok = secrets.token_urlsafe(32)
    staff_tok = secrets.token_urlsafe(32)
    member = Enrollment(
        ctx,
        digest(owner_tok),
        agent,
        t.research.policy,
        {**limits, "max_tasks": 3},
        ("counter",),
        "material@1",
        "store@1",
        uuid4(),
        {"input": "fixed", "grader": "fresh"},
        ("p1", "p2"),
        allowed_scopes=("tasks:read", "tasks:work", "research:read"),
    )
    ledger = OfflineLedger(tmp_path)
    receipt_key = secrets.token_urlsafe(40)
    arp = OfflineARP(
        database,
        member,
        MaterialStore(proxy, QUARANTINE, MATERIALS),
        ledger,
        receipt_key,
        frozenset({"fixture"}),
    )
    evidence = OfflineEvidence(
        database,
        ctx.project,
        receipt_key,
        (
            StaffCredential(
                staff_ctx,
                digest(staff_tok),
                frozenset({Scope.READ, Scope.RESEARCH_READ, Scope.JUDGMENT_APPEND}),
                datetime.now(UTC) + timedelta(hours=1),
            ),
        ),
        member=member,
    )
    api, _ = create_offline_apps(arp, CONTRACT, ORIGIN, OBJECTS, evidence=evidence)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url=ORIGIN) as client:
        # Enroll two agent grants: one with research:read, one without research:read.
        async def _enroll(scopes: list[str]) -> str:
            boot = check_arp(
                await client.post(
                    "/v1/authorizations/bootstrap",
                    headers={
                        "Authorization": "Bearer " + owner_tok,
                        "Idempotency-Key": uuid4().hex,
                    },
                    json=dict(
                        project_id=str(ctx.project),
                        policy_version=str(member.policy),
                        mode="once",
                        expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                        scopes=scopes,
                        limits=limits,
                        allowed_tools=["counter"],
                        data_scope=dict(
                            policy_ref="material@1",
                            destination_ref="store@1",
                            input_mode="public_inputs",
                            allowed_artifact_kinds=["structured_observation"],
                        ),
                    ),
                ),
                201,
                "Bootstrap",
            )
            reg = check_arp(
                await client.post(
                    "/v1/agents/register",
                    headers={
                        "Authorization": "Bearer " + boot["bootstrap_token"],
                        "Idempotency-Key": uuid4().hex,
                    },
                    json=dict(
                        protocol_version="1.0",
                        client_name="offline",
                        client_version="1",
                        capabilities=["observe"],
                        tools=["counter"],
                        limits=limits,
                    ),
                ),
                201,
                "Registration",
            )
            return str(reg["access_token"])

        agent_read_tok = await _enroll(["tasks:read", "tasks:work", "research:read"])
        agent_noread_tok = await _enroll(["tasks:read", "tasks:work"])
        decisions.decide(next_command(ctx, 0))

        # HTTP P1: exploratory analysis rejected as preregistered supports.
        assert (
            check_arp(
                await client.post(
                    "/v1/judgments",
                    headers={
                        "Authorization": "Bearer " + staff_tok,
                        "Idempotency-Key": str(uuid4()),
                    },
                    json={
                        "claim_ref": str(peer_claim),
                        "analysis_ref": str(exploratory_id),
                        "snapshot_ref": str(snap_id),
                        "criteria_ref": "crit@1",
                        "source_refs": [str(t.research.source)],
                        "base_version": 0,
                        "assessment": "supports",
                        "disposition": "continue",
                        "analysis_mode": "preregistered",
                        "reason": "Attempt to promote exploratory analysis",
                        "alternative": "Null",
                        "next_question": "Next check",
                        "scope": "pilot-1",
                        "independent_units": 1,
                        "unit_definition_ref": "paired-world@1",
                        "cost_units": 1,
                        "missing_conditions": [],
                    },
                ),
                422,
                "Error",
            )["code"]
            == "SCHEMA_INVALID"
        )

        # HTTP P1: append judgment on public claim whose current rev is RESTRICTED -> inherits restricted!
        rest_j = check_arp(
            await client.post(
                "/v1/judgments",
                headers={"Authorization": "Bearer " + staff_tok, "Idempotency-Key": str(uuid4())},
                json={
                    "claim_ref": str(pub_claim),
                    "analysis_ref": str(formal_id),
                    "snapshot_ref": str(snap_id),
                    "criteria_ref": "crit@1",
                    "source_refs": [str(t.research.source)],
                    "base_version": 0,
                    "assessment": "supports",
                    "disposition": "continue",
                    "analysis_mode": "preregistered",
                    "reason": "Judgment on restricted revision",
                    "alternative": "Null",
                    "next_question": "Next check",
                    "scope": "pilot-1",
                    "independent_units": 1,
                    "unit_definition_ref": "paired-world@1",
                    "cost_units": 1,
                    "missing_conditions": [],
                },
            ),
            201,
            "Judgment",
        )
        with psycopg.connect(database) as db:
            new_rev_ver, new_rev_vis = db.execute(
                "SELECT version_ref,visibility FROM claim_revision WHERE project_id=%s AND lead_id=%s AND rev=3",
                (ctx.project, pub_claim),
            ).fetchall()[0]
            assert new_rev_vis == "restricted"
            assert db.execute(
                "SELECT visibility FROM entity_version WHERE project_id=%s AND id=%s",
                (ctx.project, new_rev_ver),
            ).fetchone() == ("restricted",)
        # Ordinary research:read Agent cannot see restricted judgment OR copied restricted revision!
        agent_j_list = check_arp(
            await client.get(
                f"/v1/judgments?claim_ref={pub_claim}",
                headers={"Authorization": "Bearer " + agent_read_tok},
            ),
            200,
            "JudgmentPage",
        )
        assert agent_j_list["items"] == []
        assert (
            check_arp(
                await client.get(
                    f"/v1/records/{new_rev_ver}",
                    headers={"Authorization": "Bearer " + agent_read_tok},
                ),
                404,
                "Error",
            )["code"]
            == "NOT_FOUND"
        )
        assert (
            check_arp(
                await client.get(
                    f"/v1/records/{rest_j['judgment_ref']}",
                    headers={"Authorization": "Bearer " + agent_read_tok},
                ),
                404,
                "Error",
            )["code"]
            == "NOT_FOUND"
        )

        # HTTP P2: GET /v1/records/{output_schema_ref} returns frozen schema definition!
        tasks_page = check_arp(
            await client.get(
                "/v1/tasks",
                headers={"Authorization": "Bearer " + agent_noread_tok},
            ),
            200,
            "TaskPage",
        )
        assert len(tasks_page["items"]) >= 1
        schema_ref = tasks_page["items"][0]["output_schema_ref"]
        for tok in (staff_tok, agent_read_tok, agent_noread_tok):
            schema_rec = check_arp(
                await client.get(
                    f"/v1/records/{schema_ref}",
                    headers={"Authorization": "Bearer " + tok},
                ),
                200,
                "RecordView",
            )
            assert schema_rec["kind"] == "schema"
            assert schema_rec["ref"] == schema_ref
            parsed_schema = json.loads(schema_rec["authorized_content"])
            assert parsed_schema["kind"] == "structured_observation"
            assert isinstance(parsed_schema["fields"], dict)
        # Oversized material_schema (>4096 serialized chars) is rejected rather than silently truncated.
        oversized_fields = {f"field_{i:03d}": "string_value_placeholder" for i in range(200)}
        with pytest.raises(
            psycopg.errors.RaiseException,
            match="material_schema definition exceeds 4096-character RecordView limit",
        ):
            with psycopg.connect(database) as db:
                db.execute(
                    "INSERT INTO material_schema VALUES (%s,%s,'structured_observation',%s)",
                    (ctx.project, uuid4(), psycopg.types.json.Jsonb(oversized_fields)),
                )
        # Unoffered schema is still denied for AgentBearer without research:read.
        assert (
            check_arp(
                await client.get(
                    f"/v1/records/{unoffered_schema}",
                    headers={"Authorization": "Bearer " + agent_noread_tok},
                ),
                403,
                "Error",
            )["code"]
            == "SCOPE_DENIED"
        )

        # HTTP P2: Reopening a deferred claim via POST /v1/judgments requires verified
        # claim-bound condition records (kind='condition') plus a genuine new source.
        arp_defer_claim, _ = claims.register_claim(
            next_command(staff_ctx, 0),
            ClaimDraft(
                goal_id=t.research.goal.id,
                family_ref=t.research.goal.id,
                statement="Deferred claim for ARP reopen path",
                prediction="Effect persists under fresh blinded batch",
                scope="pilot-1",
                alternative="Noise",
                discriminator="Independent check",
                reason="Seed ARP deferred claim",
                source_refs=(t.research.source,),
                visibility=Visibility.PUBLIC,
            ),
        )
        defer_j = check_arp(
            await client.post(
                "/v1/judgments",
                headers={"Authorization": "Bearer " + staff_tok, "Idempotency-Key": str(uuid4())},
                json={
                    "claim_ref": str(arp_defer_claim),
                    "analysis_ref": str(formal_id),
                    "snapshot_ref": str(snap_id),
                    "criteria_ref": "crit@1",
                    "source_refs": [str(t.research.source)],
                    "base_version": 0,
                    "assessment": "inconclusive",
                    "disposition": "defer",
                    "analysis_mode": "post_hoc",
                    "reason": "Defer until independent source and budget restored",
                    "alternative": "Noise",
                    "next_question": "Recheck after budget and source arrive",
                    "scope": "pilot-1",
                    "independent_units": 0,
                    "unit_definition_ref": "paired-world@1",
                    "cost_units": 1,
                    "missing_conditions": ["independent_source", "budget_restored"],
                },
            ),
            201,
            "Judgment",
        )
        cond_ind, _ = claims.record_condition_verification(
            next_command(staff_ctx, 0),
            claim_id=arp_defer_claim,
            condition="independent_source",
            source_refs=(new_source,),
            reason="Independent source verified",
        )
        wrong_claim_cond, _ = claims.record_condition_verification(
            next_command(staff_ctx, 0),
            claim_id=peer_claim,
            condition="budget_restored",
            source_refs=(new_source,),
            reason="Budget verified for a different claim",
        )
        cond_budget, _ = claims.record_condition_verification(
            next_command(staff_ctx, 0),
            claim_id=arp_defer_claim,
            condition="budget_restored",
            source_refs=(new_source,),
            reason="Budget window restored for target claim",
        )

        def _reopen_payload(refs: list[UUID]) -> dict[str, object]:
            return {
                "claim_ref": str(arp_defer_claim),
                "analysis_ref": str(formal_id),
                "snapshot_ref": str(snap_id),
                "criteria_ref": "crit@1",
                "source_refs": [str(r) for r in refs],
                "base_version": 1,
                "previous_judgment_ref": str(defer_j["judgment_ref"]),
                "assessment": "inconclusive",
                "disposition": "reopen",
                "analysis_mode": "post_hoc",
                "reason": "Reopen with verified conditions and new source",
                "alternative": "Noise",
                "next_question": "Run independent check",
                "scope": "pilot-2",
                "independent_units": 1,
                "unit_definition_ref": "paired-world@1",
                "cost_units": 1,
                "missing_conditions": [],
            }

        # Missing condition records, partial conditions, wrong-claim condition, and no new non-condition source all fail!
        for bad_refs in (
            [new_source],
            [new_source, cond_ind],
            [new_source, cond_ind, wrong_claim_cond],
            [cond_ind, cond_budget],
        ):
            assert (
                check_arp(
                    await client.post(
                        "/v1/judgments",
                        headers={
                            "Authorization": "Bearer " + staff_tok,
                            "Idempotency-Key": str(uuid4()),
                        },
                        json=_reopen_payload(bad_refs),
                    ),
                    409,
                    "Error",
                )["code"]
                == "INDEPENDENCE_UNMET"
            )
        # All claim-bound condition records + genuine new source -> 201 and claim reopens!
        reopen_j = check_arp(
            await client.post(
                "/v1/judgments",
                headers={"Authorization": "Bearer " + staff_tok, "Idempotency-Key": str(uuid4())},
                json=_reopen_payload([new_source, cond_ind, cond_budget]),
            ),
            201,
            "Judgment",
        )
        assert reopen_j["version"] == 2
        assert (
            claims.claim_history(staff_ctx, arp_defer_claim).current_state
            == LeadState.INVESTIGATING
        )
        cond_rec = check_arp(
            await client.get(
                f"/v1/records/{cond_ind}",
                headers={"Authorization": "Bearer " + agent_read_tok},
            ),
            200,
            "RecordView",
        )
        assert cond_rec["kind"] == "condition"

    # P2: Retracting an already-retracted knowledge revision with a new command_id saves its receipt,
    #     so reusing that command_id against a different revision raises command_conflict.
    k1 = claims.record_knowledge(
        next_command(staff_ctx, 0),
        KnowledgeSpec(
            claim_id=peer_claim,
            summary="Knowledge R1",
            scope="pilot-1",
            source_refs=(t.research.source,),
            visibility=Visibility.PUBLIC,
        ),
    )
    k2 = claims.record_knowledge(
        next_command(staff_ctx, 0),
        KnowledgeSpec(
            claim_id=peer_claim,
            summary="Knowledge R2",
            scope="pilot-1",
            source_refs=(t.research.source,),
            visibility=Visibility.PUBLIC,
        ),
    )
    ev1 = claims.retract_knowledge(next_command(staff_ctx, 0), k1.revision_ref, "initial retract")
    cmd_b = next_command(staff_ctx, 0)
    assert claims.retract_knowledge(cmd_b, k1.revision_ref, "duplicate retract with cmd_b") == ev1
    with pytest.raises(Rejected, match="command_conflict"):
        claims.retract_knowledge(cmd_b, k2.revision_ref, "reuse cmd_b on R2")
    assert [
        k.revision_ref
        for k in claims.query_knowledge(staff_ctx, candidate_ids=(k1.revision_ref, k2.revision_ref))
    ] == [k2.revision_ref]

    # HTTP P2: Concurrent AgentBearer evidence reads MUST NOT hit FOR SHARE -> FOR UPDATE deadlock!
    def _concurrent_agent_read(index: int) -> int:
        async def _go() -> int:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api), base_url=ORIGIN
            ) as c:
                path = (
                    "/v1/judgments"
                    if index % 3 == 0
                    else "/v1/knowledge"
                    if index % 3 == 1
                    else f"/v1/records/{schema_ref}"
                )
                r = await c.get(path, headers={"Authorization": "Bearer " + agent_read_tok})
                return r.status_code

        return asyncio.run(_go())

    with ThreadPoolExecutor(max_workers=6) as pool:
        statuses = list(pool.map(_concurrent_agent_read, range(18)))
    assert statuses == [200] * 18
