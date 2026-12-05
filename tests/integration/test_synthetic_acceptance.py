"""End-to-end E-SIM acceptance through private DARE commands, PostgreSQL and versioned S3."""

import hashlib
import json
import secrets
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from botocore.exceptions import ClientError
from mypy_boto3_s3 import S3Client
from psycopg import Connection
from psycopg.types.json import Jsonb

from eureka import paired_counter
from eureka.dare.domain.authority import CommandContext, Consent, Rejected, Scope
from eureka.dare.domain.claims import (
    AnalysisMode,
    Assessment,
    ClaimRevisionSpec,
    ConflictSpec,
    JudgmentDisposition,
    JudgmentSpec,
    LeadDisposition,
    Visibility,
)
from eureka.dare.domain.execution import Attempt, Claim
from eureka.dare.domain.materials import MaterialObject, Upload
from eureka.dare.domain.research import Explanation, Proposal, ProposalReceipt, Step
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres import _digest
from eureka.dare.postgres_budget import PostgresBudget
from eureka.dare.postgres_claims import PostgresClaims
from eureka.dare.postgres_confirmation import PostgresConfirmation
from eureka.dare.postgres_decisions import PostgresDecisions
from eureka.dare.postgres_execution import PostgresExecution
from eureka.dare.postgres_research import PostgresResearch
from eureka.dare.postgres_sessions import PostgresSessions
from eureka.material_buckets import HIDDEN, MATERIALS, QUARANTINE

from .authority_support import actor, next_command
from .execution_support import profile
from .synthetic_proposer import Observation, findings, next_probe
from .synthetic_world import SealedWorld
from .test_budget import assert_balanced
from .test_confirmation import archive
from .test_decisions import discover, register_policy
from .test_migration_heads import snapshot
from .test_research import Case, setup_case, template

EXPLANATIONS = (
    Explanation("Response changed", "Held input keeps the difference under a fresh scorer"),
    Explanation("Shared scoring changed", "Fresh scoring removes part or all of the difference"),
)
CAPS = {"action": 2, "world_tick": 2}


def configure(db: Connection, case: Case, arc: dict[str, Any], *, cap: int = 2) -> UUID:
    caps = dict.fromkeys(CAPS, cap)
    ctx = case.ctx
    policy = register_policy(db, case, 1)
    db.execute("UPDATE decision_policy SET primary_unit='action' WHERE id=%s", (policy,))
    db.execute("UPDATE research_pack SET caps=%s", (Jsonb(caps),))
    for name in (
        "observe",
        "rescore",
        "confirm",
        "replicate",
        "audit_grader",
        "recover_configuration",
    ):
        formal = name == "confirm"
        tpl = (
            case.template
            if name == "observe"
            else template(
                db,
                ctx,
                case.policy,
                name,
                "formal" if formal else "pilot",
                method=name != "recover_configuration",
            )[0]
        )
        db.execute("UPDATE research_template SET caps=%s WHERE id=%s", (Jsonb(caps), tpl))
        db.execute(
            """INSERT INTO decision_template VALUES (%s,%s,false,%s,%s,%s,%s,
            'material@1','store@1',%s,NULL)""",
            (
                ctx.project,
                tpl,
                Jsonb({"retained": "confirm", "gone": "defer"}),
                Jsonb({"input": "fixed", "grader": "old"}),
                ["observe", "isolated_validation"] if formal else ["observe"],
                formal,
                case.policy,
            ),
        )
        if formal:
            db.execute(
                "INSERT INTO session_plan VALUES (%s,%s,%s,'counter@1',1,2)",
                (ctx.project, case.policy, str(tpl)),
            )
    for kind, scope, unit, limit in (
        ("resource", ctx.project, "action", 12),
        ("resource", ctx.project, "world_tick", 12),
        ("project_slot", ctx.project, "slot", 1),
        ("actor_slot", ctx.actor, "slot", 1),
    ):
        db.execute(
            """INSERT INTO budget_account(project_id,id,kind,scope_ref,unit_ref,precision_digits,
            window_ref,starts_at,ends_at,limit_units) VALUES (%s,%s,%s,%s,%s,0,%s,'-infinity','infinity',%s)""",
            (ctx.project, uuid4(), kind, scope, unit, uuid4(), limit),
        )
    db.execute(
        "UPDATE grant_record SET claim_limit=8,scopes=array_append(scopes,'tasks:work') WHERE id=%s",
        (ctx.grant,),
    )
    db.execute(
        """INSERT INTO grant_material VALUES (%s,%s,1,'material@1','store@1','public_inputs',
                 ARRAY['structured_observation'],8192)""",
        (ctx.project, ctx.grant),
    )
    profile(db, ctx, "controlled_program")
    conditions = dict(arc["objects"][arc["bindings"]["conditions"]])
    del conditions["independent"]
    conditions.update(input="fixed", grader="fresh")
    db.execute(
        """UPDATE executor_profile SET verified=array_append(verified,'isolated_validation'),
        authorized=array_append(authorized,'isolated_validation'),conditions=%s""",
        (Jsonb(conditions),),
    )
    protocol = uuid4()
    db.execute(
        "INSERT INTO confirmation_protocol VALUES (%s,%s,%s,%s,%s)",
        (ctx.project, protocol, case.policy, Jsonb(arc), _digest(arc)),
    )
    return protocol


@dataclass
class Run:
    ctx: CommandContext
    claim: Claim
    attempt: Attempt


class Cycle:
    def __init__(self, database: str, db: Connection, case: Case, store: MaterialStore) -> None:
        self.database = database
        self.db = db
        self.case = case
        self.ctx = case.ctx
        self.store = store
        self.execution = PostgresExecution(database, store)
        self.research = PostgresResearch(database)
        self.decisions = PostgresDecisions(database)
        self.claims = PostgresClaims(database)

    def propose(
        self, name: str, cause: UUID, *, snapshot: UUID | None = None, competing: bool = True
    ) -> tuple[ProposalReceipt, UUID]:
        step = Step(
            name,
            name,
            "obs@1",
            60,
            CAPS,
            phase="formal" if name == "confirm" else "pilot",
            snapshot=snapshot,
        )
        body = Proposal(
            "Which change explains the observed pair?",
            (self.case.source,),
            EXPLANATIONS if competing else (),
            "Hold input fixed and change scorer",
            (step,) if name != "watch" else (),
            name,
        )
        revision = self.db.execute("SELECT head_revision FROM workflow").fetchall()[0][0]
        cmd = replace(next_command(self.ctx, revision), causation_id=cause)
        event = self.research.record_proposal(cmd, self.case.goal.id, body)
        assert self.research.record_proposal(cmd, self.case.goal.id, body) == event
        assert self.db.execute(
            """SELECT e.causation_id FROM research_proposal p JOIN domain_event e ON e.id=p.received WHERE p.decided=%s""",
            (event,),
        ).fetchone() == (cause,)
        return self.research.proposal_receipt(self.ctx, event), event

    def start(self, expected_intent: UUID) -> Run:
        self.decisions.decide(next_command(self.ctx, 0))
        ctx, claim = discover(self.execution, self.ctx)
        assert self.db.execute(
            "SELECT intent_ref FROM research_permit WHERE id=%s", (claim.permit,)
        ).fetchone() == (expected_intent,)
        result = self.execution.claim(ctx, claim)
        assert self.execution.claim(ctx, claim) == result
        return Run(ctx, claim, result.attempt)

    def observation(self, run: Run) -> Observation:
        budget = PostgresBudget(self.database)
        effect = uuid4()
        account = self.db.execute(
            "SELECT id FROM budget_account WHERE kind='resource' AND unit_ref='action'"
        ).fetchall()[0][0]
        budget.hold_effect(
            next_command(run.ctx, run.ctx.expected_version + 1), run.attempt.run, account, effect, 1
        )
        issued = self.execution.context(
            next_command(run.ctx, run.ctx.expected_version + 1),
            run.claim.workflow,
            run.claim.task,
            run.attempt,
        )
        assert [v.ref for v in issued.items] == [self.case.source]
        # The fixture's trusted meter witnesses one successful read of this exact issued manifest.
        receipt = uuid4()
        self.db.execute(
            "INSERT INTO meter_evidence VALUES (%s,%s,%s,%s,%s,'executed',1,%s)",
            (self.ctx.project, receipt, run.attempt.run, account, effect, issued.manifest_digest),
        )
        reconcile = next_command(self.ctx, 0)
        settled = budget.reconcile(reconcile, receipt)
        assert budget.reconcile(reconcile, receipt) == settled
        return Observation(**json.loads(issued.items[0].content))

    def commit(self, run: Run, count: int | None) -> tuple[UUID, UUID, int | None]:
        # A missing measurement submits no numeric result and is never encoded as zero.
        ctx, claim, attempt = run.ctx, run.claim, run.attempt
        live = next_command(ctx, ctx.expected_version + 1)
        artifacts: tuple[UUID, ...] = ()
        if count is not None:
            data = json.dumps({"count": count}).encode()
            upload = Upload(
                "structured_observation",
                "store@1",
                self.case.policy,
                hashlib.sha256(data).hexdigest(),
                len(data),
            )
            ticket = self.execution.init_upload(live, claim.workflow, claim.task, attempt, upload)
            self.execution.upload(
                next_command(ctx, live.expected_version),
                claim.workflow,
                claim.task,
                attempt,
                ticket,
                data,
            )
            artifacts = (ticket,)
        submit = next_command(ctx, live.expected_version)
        provenance: dict[str, object] = {"source": str(self.case.source)}
        args = (
            submit,
            claim.workflow,
            claim.task,
            attempt,
            artifacts,
            "observed" if artifacts else "inconclusive",
            "measurement",
            provenance,
        )
        event = self.execution.submit_report(*args)
        assert self.execution.submit_report(*args) == event
        self.claims.begin_validation(
            next_command(ctx, live.expected_version + 1), claim.workflow, claim.task
        )
        validated = self.claims.complete_validation(
            next_command(ctx, live.expected_version + 2),
            claim.workflow,
            claim.task,
            run_id=attempt.run,
            passed=True,
            reason="schema and issued source verified",
            artifacts=artifacts,
        )
        [payload] = self.db.execute(
            "SELECT payload_bytes FROM domain_event WHERE project_id=%s AND id=%s AND event_type='Task.Submitted'",
            (ctx.project, event),
        ).fetchall()[0]
        submitted = json.loads(bytes(payload))
        if not submitted["artifacts"]:
            assert submitted["outcome"] == "inconclusive"
            return validated, self.case.source, None
        assert submitted["outcome"] == "observed" and submitted["artifacts"] == [str(artifacts[0])]
        ticket = artifacts[0]
        authorized = self.claims.get_record(ctx, ticket)
        row = self.db.execute(
            """SELECT object_version,sha256,byte_length,media_type,schema_id FROM artifact_version
            WHERE id=%s AND producer_run=%s""",
            (ticket, attempt.run),
        ).fetchall()[0]
        assert self.db.execute(
            "SELECT input_id FROM source_edge WHERE output_id=%s", (ticket,)
        ).fetchall() == [(self.case.source,)]
        assert authorized.ref == ticket and authorized.sha256 == row[1]
        observed: int = json.loads(self.store.read(ctx.project, MaterialObject(ticket, *row)))[
            "count"
        ]
        return validated, ticket, observed


def confirmation(
    cycle: Cycle,
    world: SealedWorld,
    admin: S3Client,
    protocol: UUID,
    arc: dict[str, Any],
    cause: UUID,
) -> tuple[UUID, UUID, dict[str, Any]]:
    ctx = cycle.ctx
    host = PostgresConfirmation(cycle.database, paired_counter)
    roles = {}
    for duty in ("approve", "generate", "score", "analyze"):
        subject = actor(cycle.database, governance=True)
        grant = Consent(
            uuid4(), subject, 1, (Scope.READ, Scope.POLICY), datetime.now(UTC) + timedelta(hours=1)
        )
        host.issue_grant(next_command(ctx, 0), grant)
        roles[duty] = replace(next_command(ctx, 0), actor=subject, grant=grant.id)
        cycle.db.execute(
            "INSERT INTO confirmation_role VALUES (%s,%s,%s,1,%s,%s,%s)",
            (ctx.project, subject, grant.id, duty, duty + "-team", duty + "-implementation"),
        )
    receipt, _ = cycle.propose("confirm", cause)
    _, basis, status = receipt.steps[0]
    assert status == "freeze_required"
    with pytest.raises(Rejected, match="forbidden"):
        host.freeze(ctx, basis, protocol, _digest(arc))
    sid = host.freeze(roles["approve"], basis, protocol, _digest(arc))
    batch = host.allocate(roles["generate"], sid)
    assert host.allocate(roles["generate"], sid) == batch
    offered, _ = cycle.propose("confirm", cause, snapshot=sid)
    assert offered.steps[0][2] == "compiled"
    run = cycle.start(offered.steps[0][1])
    sessions = PostgresSessions(cycle.database, secrets.token_bytes(32))
    key, unit = world.confirmation_inputs(admin)
    with pytest.raises(Rejected, match="fixed_sample_pending"):
        host.score(roles["score"], batch, truth_key=key)
    controller = world.blind_subject(admin)
    for index in range(2):
        opened = sessions.create_session(
            next_command(ctx, run.ctx.expected_version + 1 + index),
            run.claim.workflow,
            run.claim.task,
            run.attempt,
            "counter@1",
        )
        arm = sessions.assigned_arm(ctx, opened.session_id, opened.token)
        assert arm == ("control", "candidate")[index]
        cmd = next_command(ctx, 0)
        action: dict[str, object] = {"delta": controller.action(arm)}
        first = sessions.step(cmd, opened.session_id, opened.token, 1, action)
        assert sessions.step(cmd, opened.session_id, opened.token, 1, action) == first
        sessions.close(next_command(ctx, 0), opened.session_id, "complete")
    host.score(roles["score"], batch, truth_key=key)
    original = host.analyze(roles["analyze"], batch)
    with pytest.raises(Rejected, match="forbidden"):
        host.analysis_record(ctx, original)
    record = host.analysis_record(roles["analyze"], original)
    report = record["report"]
    assert {r["unit"] for r in record["inputs"]} == {str(unit)}
    assert report["received"] == report["planned"] == 2
    assert report["new_units"] == report["effective_units"] == 1
    assert report["verdict"] == "insufficient" and abs(report["effect"]) == 1
    assert report["cost"] == {unit_name: {"settled": 2, "unknown": 0} for unit_name in CAPS}
    # Follow each scored action to its dispatch effect and both actual debit entries.
    rows = cycle.db.execute(
        """SELECT d.action_id,b.unit_ref,l.spent_delta,l.unknown_delta
        FROM action_dispatch d JOIN budget_ledger l USING(project_id,effect_id)
        JOIN budget_account b ON (b.project_id,b.id)=(l.project_id,l.account_id)
        WHERE l.project_id=%s AND l.run_id=%s AND l.kind='settle'""",
        (ctx.project, run.attempt.run),
    ).fetchall()
    assert sorted(rows) == sorted(
        (UUID(r["action"]), u, 1, -1) for r in record["inputs"] for u in CAPS
    )
    replica = host.analyze(next_command(roles["analyze"], 0), batch, prior=original)
    assert host.analysis_record(roles["analyze"], replica)["report"]["new_units"] == 0
    assert cycle.db.execute("""SELECT frozen_at<allocated_at AND allocated_at<scored_at
                  FROM frozen_snapshot f JOIN confirmation_batch b ON b.snapshot_id=f.id
                  JOIN confirmation_scores s ON s.batch_id=b.id""").fetchone() == (True,)
    # Session creation moved the task from CLAIMED to RUNNING.
    run.ctx = replace(run.ctx, expected_version=run.ctx.expected_version + 1)
    validated, _, _ = cycle.commit(run, 2)
    return original, validated, {**report, "snapshot": sid}


def assert_replay(cycle: Cycle) -> list[tuple[Any, ...]]:
    db = cycle.db

    def accounts() -> list[tuple[Any, ...]]:
        return db.execute(
            "SELECT kind,unit_ref,limit_units,spent,held,unknown_held FROM budget_account ORDER BY kind,unit_ref"
        ).fetchall()

    tables = (
        "task",
        "research_permit",
        "run",
        "claim_revision",
        "source_edge",
        "confirmed_unit",
        "budget_ledger",
        "domain_event",
        "outbox",
    )
    before_state = snapshot(db, tables)
    assert_balanced(db)
    before = accounts()
    assert all(
        0 <= unknown <= held and 0 <= spent <= spent + held <= limit
        for _, _, limit, spent, held, unknown in before
    )
    assert db.execute(
        "SELECT count(*) FROM domain_event e LEFT JOIN outbox o ON e.id=o.event_id WHERE o.event_id IS NULL"
    ).fetchone() == (0,)
    for ref, result in db.execute(
        "SELECT id,result FROM decision_round ORDER BY version"
    ).fetchall():
        assert PostgresDecisions(cycle.database).replay(cycle.ctx, ref) == result
    assert snapshot(db, tables) == before_state
    assert accounts() == before
    return before


@pytest.mark.parametrize("family", list("ABCD"))
@pytest.mark.parametrize("outage", [False, True], ids=["normal", "reconnect"])
def test_blind_cycle(
    database: str,
    objects: tuple[S3Client, S3Client],
    family: str,
    outage: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    admin, proxy = objects
    world = SealedWorld.register(admin, family, outage)
    with pytest.raises(ClientError) as denied:
        proxy.get_object(Bucket=HIDDEN, Key=world.ref, VersionId=world.version)
    assert denied.value.response["ResponseMetadata"]["HTTPStatusCode"] == 403
    case = setup_case(
        database,
        limit=6,
        public_fields={
            "previous": "integer",
            "current": "integer",
            "previous_score": "integer",
            "current_score": "integer",
            "previous_config": ["input@1", "unknown"],
            "current_config": ["input@1", "unknown"],
        },
        public_object=lambda project, ref: world.publish(admin, project, ref),
    )
    key, unit = world.confirmation_inputs(admin)
    arc = archive(key, [unit])
    with psycopg.connect(database, autocommit=True) as db:
        protocol = configure(db, case, arc)
        cycle = Cycle(database, db, case, MaterialStore(proxy, QUARANTINE, MATERIALS))
        ctx = case.ctx
        assert db.execute(
            "SELECT (SELECT count(*) FROM task),(SELECT count(*) FROM claim_head),(SELECT count(*) FROM research_intent)"
        ).fetchone() == (0, 0, 0)
        created = cycle.research.create_goal(next_command(ctx, 0), case.goal)
        cells = cycle.research.due_windows(next_command(ctx, 1), case.goal.id, created)
        assert len(cells) == 1
        due = cycle.research.mark_window_due(next_command(ctx, 1), case.goal.id, *cells[0], created)
        assert (
            cycle.research.mark_window_due(next_command(ctx, 1), case.goal.id, *cells[0], due)
            == due
        )
        [(baseline,)] = db.execute("SELECT id FROM research_intent").fetchall()
        if outage:
            db.execute("UPDATE executor_profile SET online=false")
            cycle.decisions.decide(next_command(ctx, 0))
            assert not any(o.resources.claimable for o in cycle.execution.list_tasks(ctx))
            assert db.execute(
                "SELECT count(*) FROM research_permit WHERE state='ISSUED'"
            ).fetchone() == (0,)
            assert db.execute(
                "SELECT (SELECT count(*) FROM run),(SELECT count(*) FROM reservation)"
            ).fetchone() == (0, 0)
            db.execute("UPDATE executor_profile SET online=true")
        run = cycle.start(baseline)
        measurement = cycle.observation(run)
        event, first, shared = cycle.commit(run, measurement.shared_difference())
        operation = next_probe(shared)
        rec, _ = cycle.propose(operation, event, competing=operation == "rescore")
        latency = db.execute(
            """SELECT extract(epoch FROM (p.occurred_at-t.occurred_at)) FROM research_proposal r JOIN domain_event p ON p.id=r.decided JOIN domain_event t ON t.id=%s WHERE r.id=%s""",
            (event, rec.proposal),
        ).fetchall()[0][0]
        assert latency >= 0
        residual = bias = False
        report: dict[str, Any] = {}
        if operation == "rescore":
            assert shared is not None and len(rec.leads) == 2
            run = cycle.start(rec.steps[0][1])
            checked = cycle.observation(run)
            event, second, corrected = cycle.commit(run, checked.independent_difference())
            assert corrected is not None
            assert db.execute("SELECT count(*) FROM confirmed_unit").fetchone() == (0,)
            residual, bias = findings(shared, corrected)
            analysis = None
            if residual:
                analysis, event, report = confirmation(cycle, world, admin, protocol, arc, event)
            for lead in rec.leads:
                prior = cycle.claims.claim_history(ctx, lead).revisions[0]
                is_response = prior.statement == EXPLANATIONS[0].statement
                keep = residual if is_response else bias
                conflicts: tuple[UUID, ...] = ()
                if not keep or (is_response and bias):
                    conflict, _ = cycle.claims.record_conflict(
                        next_command(ctx, 0),
                        ConflictSpec(
                            lead,
                            1,
                            (first, second),
                            "Same-input scores disagree or fail to reproduce",
                            "Inspect corrected response on an independent unit",
                            "Matched-pair countercheck",
                            visibility=Visibility.RESTRICTED,
                        ),
                    )
                    conflicts = (conflict,)
                edit = ClaimRevisionSpec(
                    LeadDisposition.CONTINUE if keep else LeadDisposition.DEFER,
                    prior.statement,
                    prior.prediction,
                    "registered pair only",
                    EXPLANATIONS[int(is_response)].statement,
                    "Check on a fresh paired world",
                    f"Shared difference {shared}, corrected difference {corrected}",
                    (case.source, first, second),
                    () if keep else ("fresh contrary evidence",),
                    conflicts,
                    analysis if is_response else None,
                    visibility=Visibility.RESTRICTED,
                )
                revision_cmd = replace(next_command(ctx, 1), causation_id=event)
                revision, revision_event = cycle.claims.revise_claim(revision_cmd, lead, edit)
                assert cycle.claims.revise_claim(revision_cmd, lead, edit) == (
                    revision,
                    revision_event,
                )
                history = cycle.claims.claim_history(ctx, lead)
                assert (
                    revision == 2
                    and history.revisions[0] == prior
                    and history.revisions[-1].source_refs == edit.source_refs
                )
                assert history.revisions[-1].counter_evidence_refs == conflicts
                event = revision_event
                if is_response and analysis is not None:
                    spec = JudgmentSpec(
                        lead,
                        analysis,
                        report["snapshot"],
                        arc["plan"]["effect_rule_ref"],
                        (case.source, first, second),
                        0,
                        Assessment.INCONCLUSIVE,
                        JudgmentDisposition.CONTINUE,
                        AnalysisMode.PREREGISTERED,
                        "Frozen interval spans the effect threshold",
                        "Shared grading effect",
                        "Measure another independent pair",
                        "paired counter only",
                        report["new_units"],
                        arc["plan"]["unit_rule_ref"],
                        report["cost"]["action"]["settled"],
                        (),
                        visibility=Visibility.RESTRICTED,
                    )
                    with pytest.raises(Rejected, match="independence_unmet"):
                        cycle.claims.append_judgment(
                            next_command(ctx, 0), replace(spec, assessment=Assessment.SUPPORTS)
                        )
                    judgment_cmd = replace(next_command(ctx, 0), causation_id=event)
                    judged = cycle.claims.append_judgment(judgment_cmd, spec)
                    assert cycle.claims.append_judgment(judgment_cmd, spec) == judged
                    event = db.execute(
                        "SELECT id FROM domain_event WHERE event_type='Judgment.Appended' AND correlation_id=%s",
                        (judgment_cmd.correlation_id,),
                    ).fetchall()[0][0]
            follow, _ = cycle.propose("replicate" if residual else "audit_grader", event)
            cycle.decisions.decide(next_command(ctx, 0))
            _, claim = discover(cycle.execution, ctx)
            assert db.execute(
                "SELECT intent_ref FROM research_permit WHERE id=%s", (claim.permit,)
            ).fetchone() == (follow.steps[0][1],)
        else:
            assert not rec.leads
            if operation == "watch":
                assert not rec.steps and shared is not None and abs(shared) <= 1
                assert db.execute(
                    "SELECT count(*) FROM planned_window WHERE due_at>clock_timestamp()"
                ).fetchone() == (1,)
            else:
                assert shared is None and rec.steps[0][2] == "missing_method"
            cycle.decisions.decide(next_command(ctx, 0))
            assert not any(o.resources.claimable for o in cycle.execution.list_tasks(ctx))
            assert db.execute(
                "SELECT count(*) FROM research_permit WHERE state='ISSUED'"
            ).fetchone() == (0,)
        actual_family, comparable = world.reveal(admin)
        assert actual_family == family
        assert comparable == (shared is not None) == (family != "D" or not outage)
        assert operation == (
            "rescore" if family != "D" else "recover_configuration" if outage else "watch"
        )
        assert (residual, bias) == (actual_family in ("A", "C"), actual_family in ("B", "C"))
        assert db.execute("SELECT count(*) FROM confirmed_unit").fetchone() == (int(residual),)
        assert db.execute(
            "SELECT count(*) FROM evidence_judgment WHERE assessment='supports'"
        ).fetchone() == (0,)
        assert db.execute(
            "SELECT count(*) FROM evidence_judgment WHERE assessment='inconclusive'"
        ).fetchone() == (int(residual),)
        ledger = assert_replay(cycle)
        assert all(held == unknown == 0 for _, _, _, _, held, unknown in ledger)
        spent = {unit: amount for kind, unit, _, amount, _, _ in ledger if kind == "resource"}
        assert spent == {
            "action": 1 + int(operation == "rescore") + 2 * int(residual),
            "world_tick": 2 * int(residual),
        }
        with capsys.disabled():
            print(
                "DEV-017 "
                + json.dumps(
                    dict(
                        family=actual_family,
                        outage=outage,
                        commitment=world.digest,
                        sealed_ref=world.ref,
                        sealed_version=world.version,
                        project=str(ctx.project),
                        proposal=str(rec.proposal),
                        snapshot=str(report["snapshot"]) if report else None,
                        operation=operation,
                        comparable=comparable,
                        residual=residual,
                        bias=bias,
                        confirmation_units=report.get("new_units", 0),
                        interval=report.get("interval"),
                        discovery_seconds=round(float(latency), 4),
                        ledger=ledger,
                        manual_interventions=0,
                    )
                ),
                flush=True,
            )
