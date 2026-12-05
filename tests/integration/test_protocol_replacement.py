"""TC-08/25 through the same DARE commands, restricted versioned S3 and signed EVP entry."""

import json
import secrets
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import psycopg
import pytest
from mypy_boto3_s3 import S3Client
from psycopg.types.json import Jsonb

from eureka.dare.domain.authority import CommandContext, Consent, Rejected, Scope
from eureka.dare.domain.claims import (
    AnalysisMode,
    Assessment,
    JudgmentDisposition,
    JudgmentSpec,
    Visibility,
)
from eureka.dare.domain.research import ProposalReceipt
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres import _digest
from eureka.dare.postgres_confirmation import PostgresConfirmation
from eureka.dare.postgres_sessions import PostgresSessions
from eureka.material_buckets import MATERIALS, QUARANTINE
from eureka.research_sdk import FrozenMethod, Release, Stage
from eureka.research_sdk.study import OfflineStudy

from .authority_support import actor, next_command
from .synthetic_world import SealedWorld
from .test_confirmation import archive
from .test_research import setup_case
from .test_synthetic_acceptance import Cycle, configure


def duties(cycle: Cycle, host: PostgresConfirmation) -> dict[str, CommandContext]:
    result = {}
    for duty in ("approve", "generate", "score", "analyze"):
        subject = actor(cycle.database, governance=True)
        grant = Consent(
            uuid4(), subject, 1, (Scope.READ, Scope.POLICY), datetime.now(UTC) + timedelta(hours=1)
        )
        host.issue_grant(next_command(cycle.ctx, 0), grant)
        result[duty] = replace(cycle.ctx, actor=subject, grant=grant.id)
        cycle.db.execute(
            "INSERT INTO confirmation_role VALUES (%s,%s,%s,1,%s,%s,%s)",
            (cycle.ctx.project, subject, grant.id, duty, duty + "-team", duty + "-implementation"),
        )
    return result


def propose(
    cycle: Cycle,
    protocol: OfflineStudy,
    stage: Stage,
    cause: UUID,
    snapshot: UUID | None = None,
) -> ProposalReceipt:
    revision = cycle.db.execute("SELECT head_revision FROM workflow").fetchall()[0][0]
    cmd = replace(next_command(cycle.ctx, revision), causation_id=cause)
    return protocol.propose(cmd, cycle.case.goal.id, cycle.case.source, stage, snapshot=snapshot)


@pytest.mark.parametrize(
    ("release", "family"), [("behavior", "A"), ("mechanism", "A"), ("mechanism", "D")]
)
def test_replace_protocol(
    database: str,
    objects: tuple[S3Client, S3Client],
    release: Release,
    family: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    admin, proxy = objects
    protocol = OfflineStudy(database, release)
    world = SealedWorld.register(admin, family, False)
    case = setup_case(
        database,
        limit=16,
        public_fields={
            "previous": "integer",
            "current": "integer",
            "previous_score": "integer",
            "current_score": "integer",
            "previous_config": ["input@1"],
            "current_config": ["input@1"],
        },
        public_object=lambda project, ref: world.publish(admin, project, ref),
    )
    ctx = case.ctx
    key, unit = world.confirmation_inputs(admin)
    measurement = archive(key, [unit, uuid4()])
    measurement["sealed_input"] = dict(
        bucket="eureka-hidden", object=world.ref, version=world.version, sha256=world.digest
    )
    arc = protocol.protocol.archive(ctx.project, measurement)
    unbound = PostgresConfirmation(database, FrozenMethod(ctx.project))
    with psycopg.connect(database, autocommit=True) as db:
        approved = configure(db, case, arc, cap=3)
        db.execute("UPDATE policy_version SET attempt_limit=1 WHERE id=%s", (case.policy,))
        cycle = Cycle(database, db, case, MaterialStore(proxy, QUARANTINE, MATERIALS))
        roles = duties(cycle, unbound)
        cause = protocol.create_goal(next_command(ctx, 0), case.goal)
        prepare = propose(cycle, protocol, "prepare", cause)
        assert [name for name, _, _ in prepare.steps] == (
            ["observe"] if release == "behavior" else ["observe", "rescore"]
        )
        tasks = []
        for name, intent, status in prepare.steps:
            assert status == "compiled"
            run = cycle.start(intent)
            tasks.append(run.claim.task)
            measured = cycle.observation(run)
            value = (
                measured.shared_difference()
                if name == "observe"
                else measured.independent_difference()
            )
            cause, _, actual = cycle.commit(run, value)
            assert actual == value and actual is not None
        if len(tasks) == 2:
            assert db.execute(
                "SELECT package->'depends_on' FROM research_intent WHERE id=%s",
                (prepare.steps[1][1],),
            ).fetchone() == ([str(prepare.steps[0][1])],)
        pending = propose(cycle, protocol, "confirm", cause)
        _, basis, status = pending.steps[0]
        assert status == "freeze_required"
        cycle.decisions.decide(next_command(ctx, 0))
        assert not any(t.resources.claimable for t in cycle.execution.list_tasks(ctx))
        assert db.execute("SELECT count(*) FROM confirmation_sample").fetchone() == (0,)
        sid = unbound.freeze(next_command(roles["approve"], 0), basis, approved, _digest(arc))
        host = PostgresConfirmation(database, FrozenMethod(ctx.project, sid))
        batch = host.allocate(next_command(roles["generate"], 0), sid)
        formal = propose(cycle, protocol, "confirm", cause, sid)
        run = cycle.start(formal.steps[0][1])
        sessions = PostgresSessions(database, secrets.token_bytes(32))
        controller = world.blind_subject(admin)
        with pytest.raises(Rejected, match="fixed_sample_pending"):
            host.score(next_command(roles["score"], 0), batch, truth_key=key)
        for index in range(3):
            s = sessions.create_session(
                next_command(ctx, run.ctx.expected_version + 1 + int(index > 0)),
                run.claim.workflow,
                run.claim.task,
                run.attempt,
                "counter@1",
            )
            arm = sessions.assigned_arm(ctx, s.session_id, s.token)
            if index == 2:
                sessions.close(next_command(ctx, 0), s.session_id, "instrument_failure", abort=True)
            else:
                sessions.step(
                    next_command(ctx, 0),
                    s.session_id,
                    s.token,
                    1,
                    {"delta": controller.action(arm)},
                )
                sessions.close(next_command(ctx, 0), s.session_id, "complete")
        run.ctx = replace(run.ctx, expected_version=run.ctx.expected_version + 1)
        cause, artifact, _ = cycle.commit(run, 2)
        host.score(next_command(roles["score"], 0), batch, truth_key=key)
        original = protocol.analyze(next_command(roles["analyze"], 0), batch, sid)
        frozen = host.analysis_record(roles["analyze"], original)
        report = frozen["report"]
        assert report["planned"] == 4 and report["received"] == 2
        assert report["effective_units"] == report["new_units"] == 1 and report["excluded"] == 2
        assert {r["reason"] for r in frozen["inputs"]} == {None, "incomplete", "missing"}
        assert any(r["terminal"] == "instrument_failure" for r in frozen["inputs"])
        control, candidate = [r["hit"] for r in frozen["inputs"][:2]]
        assert report["effect"] == (
            candidate - control if release == "behavior" else (1 if family == "A" else -1)
        )
        assert report["verdict"] == "insufficient" and report["interval"] == [-1, 1]
        judgment = cycle.claims.append_judgment(
            replace(next_command(ctx, 0), causation_id=cause),
            JudgmentSpec(
                formal.leads[0],
                original,
                sid,
                arc["plan"]["effect_rule_ref"],
                (case.source, artifact),
                0,
                Assessment.INCONCLUSIVE,
                JudgmentDisposition.CONTINUE,
                AnalysisMode.PREREGISTERED,
                "One complete pair and one interrupted pair",
                "Alternative binary response rule",
                "Repeat on an independent stimulus",
                "paired synthetic counter",
                1,
                arc["plan"]["unit_rule_ref"],
                report["cost"]["action"]["settled"],
                (),
                visibility=Visibility.RESTRICTED,
            ),
        )
        judged = db.execute(
            "SELECT id FROM domain_event WHERE event_type='Judgment.Appended'"
        ).fetchall()[0][0]
        follow = propose(cycle, protocol, "follow", judged)
        assert follow.steps[0][0] == ("replicate" if release == "behavior" else "audit_grader")
        next_run = cycle.start(follow.steps[0][1])
        failure = cycle.execution.release(
            next_command(ctx, next_run.ctx.expected_version + 1),
            next_run.claim.workflow,
            next_run.claim.task,
            next_run.attempt,
            reason="cannot_complete",
        )
        other = OfflineStudy(database, "mechanism" if release == "behavior" else "behavior")
        other_arc = other.protocol.archive(ctx.project, measurement)
        other_ref = uuid4()
        db.execute(
            "INSERT INTO confirmation_protocol VALUES (%s,%s,%s,%s,%s)",
            (ctx.project, other_ref, case.policy, Jsonb(other_arc), _digest(other_arc)),
        )
        other_basis = propose(cycle, other, "confirm", judged).steps[0][1]
        other_sid = unbound.freeze(
            next_command(roles["approve"], 0), other_basis, other_ref, _digest(other_arc)
        )
        if release == "behavior":
            incompatible = deepcopy(other_arc)
            incompatible["objects"][incompatible["bindings"]["conditions"]]["model"] = (
                "different-model@1"
            )
            invalid_rules = uuid4()
            db.execute(
                "INSERT INTO confirmation_protocol VALUES (%s,%s,%s,%s,%s)",
                (
                    ctx.project,
                    invalid_rules,
                    case.policy,
                    Jsonb(incompatible),
                    _digest(incompatible),
                ),
            )
            rejected_sid = unbound.freeze(
                next_command(roles["approve"], 0), other_basis, invalid_rules, _digest(incompatible)
            )
            with pytest.raises(Rejected, match="evp_incomparable_conditions"):
                other.analyze(
                    next_command(roles["analyze"], 0),
                    batch,
                    rejected_sid,
                    prior=original,
                    rules=rejected_sid,
                )
            assert db.execute("SELECT count(*) FROM confirmation_analysis").fetchone() == (1,)
        revised = other.analyze(
            next_command(roles["analyze"], 0), batch, other_sid, prior=original, rules=other_sid
        )
        later = host.analysis_record(roles["analyze"], revised)
        assert (
            later["prior"] == original
            and later["mode"] == "post_hoc"
            and later["inputs"] == frozen["inputs"]
        )
        expected_other = (
            (1 if control != candidate else -1) if release == "behavior" else candidate - control
        )
        assert (
            later["report"]["effect"] == expected_other
            and later["report"]["metric"] != report["metric"]
        )
        assert later["report"]["exclusions"] == report["exclusions"]
        updated_judgment = cycle.claims.append_judgment(
            next_command(ctx, 1),
            replace(
                judgment.record,
                base_version=1,
                previous_judgment_ref=judgment.judgment_ref,
                analysis_ref=revised,
                snapshot_ref=other_sid,
                analysis_mode=AnalysisMode.POST_HOC,
                independent_units=0,
                reason="Reweighted original paired observations with the alternate frozen metric",
            ),
        )
        for previous, expected in ((original, frozen), (revised, later)):
            replica = other.analyze(
                next_command(roles["analyze"], 0), batch, expected["snapshot"], prior=previous
            )
            replay = host.analysis_record(roles["analyze"], replica)
            assert replay["snapshot"] == expected["snapshot"] and replay["mode"] == "recompute"
            assert replay["report"]["evp_output"] == expected["report"]["evp_output"]
            assert replay["inputs"] == expected["inputs"] and replay["report"]["new_units"] == 0
        rollback = propose(cycle, OfflineStudy(database, release), "confirm", judged)
        assert rollback.steps[0][2] == "freeze_required"
        rollback_sid = unbound.freeze(
            next_command(roles["approve"], 0), rollback.steps[0][1], approved, _digest(arc)
        )
        assert db.execute(
            "SELECT archive FROM frozen_snapshot WHERE id=%s", (rollback_sid,)
        ).fetchone() == (arc,)
        assert host.analysis_record(roles["analyze"], original) == frozen
        assert cycle.claims.list_judgments(ctx, claim_id=formal.leads[0]) == (
            judgment,
            updated_judgment,
        )
        assert db.execute(
            "SELECT state FROM task WHERE id=%s", (next_run.claim.task,)
        ).fetchone() == ("FAILED",)
        assert db.execute(
            "SELECT event_type FROM domain_event WHERE id=%s", (failure,)
        ).fetchone() == ("Task.Failed",)
        assert db.execute(
            "SELECT count(*) FROM evidence_judgment WHERE id=%s", (judgment.judgment_ref,)
        ).fetchone() == (1,)
        assert db.execute(
            "SELECT f.frozen_at<b.allocated_at AND b.allocated_at<s.scored_at FROM confirmation_batch b JOIN frozen_snapshot f ON f.id=b.snapshot_id JOIN confirmation_scores s ON s.batch_id=b.id WHERE b.id=%s",
            (batch,),
        ).fetchone() == (True,)
        assert db.execute("SELECT count(*) FROM confirmed_unit").fetchone() == (1,)
        with capsys.disabled():
            print(
                "DEV-018 "
                + json.dumps(
                    dict(
                        release=release,
                        family=family,
                        input_sha256=world.digest,
                        sealed_version=world.version,
                        sealed_ref=world.ref,
                        public_input=case.source,
                        failed_task=next_run.claim.task,
                        revised_judgment=updated_judgment.judgment_ref,
                        goal=case.goal.id,
                        tasks=tasks,
                        batch=batch,
                        snapshot=sid,
                        snapshot_sha256=db.execute(
                            "SELECT digest FROM frozen_snapshot WHERE id=%s", (sid,)
                        ).fetchall()[0][0],
                        protocol_sha256=_digest(arc),
                        analysis=original,
                        judgment=judgment.judgment_ref,
                        follow=follow.steps[0][1],
                        revised=revised,
                        revised_snapshot=other_sid,
                        rollback=rollback_sid,
                        report=report,
                    ),
                    default=str,
                ),
                flush=True,
            )
