"""TC-08/09/18 exercise real proposal, selection, claim, sessions and analysis transactions."""

import hashlib
import secrets
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg.types.json import Jsonb
from sqlalchemy.exc import DBAPIError

from eureka import paired_counter
from eureka.dare.domain.authority import Consent, Rejected, Scope
from eureka.dare.domain.research import Step
from eureka.dare.postgres import _digest
from eureka.dare.postgres_confirmation import PostgresConfirmation
from eureka.dare.postgres_decisions import PostgresDecisions
from eureka.dare.postgres_execution import PostgresExecution
from eureka.dare.postgres_research import PostgresResearch
from eureka.dare.postgres_sessions import PostgresSessions
from eureka.research_sdk.study import OfflineStudy

from .authority_support import actor, inspect_as_kernel, next_command
from .test_decisions import discover, trial
from .test_research import probe, template


def archive(key: bytes, units: list[UUID | None]) -> dict[str, Any]:
    plan = {k: k + "@1" for k in paired_counter.PROFILE_REFS}
    refs = {k: k + "@1" for k in paired_counter.EXTRA_REFS}
    objects: dict[str, Any] = {v: {"version": 1} for v in [*plan.values(), *refs.values()]}
    objects.update(
        {
            plan["analysis_code_ref"]: "paired-counter-difference@1",
            plan["unit_rule_ref"]: "paired-world@1",
            plan["holdout_allocation_rule_ref"]: "roster-order-control-first@1",
            plan["comparator_ref"]: ["control", "candidate"],
            plan["stopping_rule_ref"]: "all-slots-or-terminal-task@1",
            plan["effect_rule_ref"]: {"effect_bp": 500, "tolerance_bp": 0},
            plan["error_control_ref"]: {"alpha_bp": 500, "comparisons": 1},
            plan["comparison_family_ref"]: ["candidate-control"],
            plan["sampling_plan_ref"]: [
                dict(
                    source=str(uuid4()),
                    unit=str(u) if u else None,
                    factors={"team": "explorers", "grader": "original"},
                    history="sealed",
                )
                for u in units
            ],
            plan["exposure_ledger_ref"]: {"sources": [], "units": []},
            plan["exploration_ledger_ref"]: {
                "branches": [
                    {
                        "direction": "paired sign",
                        "state": "selected",
                        "reason": "test registered comparison",
                    }
                ]
            },
            refs["scorer"]: "first-counter-action-hit@1",
            refs["generator"]: "keyed-world-bit@1",
            refs["plugin"]: "paired-counter@1",
            refs["environment"]: paired_counter.ANALYSIS_ENVIRONMENT,
            refs["conditions"]: {
                **dict.fromkeys(
                    [
                        "team",
                        "grader",
                        "environment",
                        "model",
                        "tools",
                        "prompt",
                        "memory",
                        "network",
                        "human_assistance",
                    ],
                    "registered@1",
                ),
                "independent": ["team", "grader"],
                "team": "testers",
                "grader": paired_counter.IMPLEMENTATION_SHA256,
            },
        }
    )
    return dict(
        plan=dict(**plan, analysis_mode="fixed_sample", kind="confirmation_plan"),
        bindings=refs,
        objects=objects,
        protocol="protocol@1",
        key_sha256=hashlib.sha256(key).hexdigest(),
        miss_credit_bp=0,
        implementation=paired_counter.IMPLEMENTATION,
        implementation_sha256=paired_counter.IMPLEMENTATION_SHA256,
    )


@pytest.mark.parametrize(
    ("scenario", "database"),
    [
        ("paired", "m009_confirmation"),
        ("selection", "head"),
        ("same_grader", "head"),
        ("unknown", "head"),
        ("incomplete", "head"),
        ("repeat", "head"),
        ("reclaim", "head"),
        ("withdrawn", "head"),
        ("replication", "head"),
        ("missing_environment", "head"),
        ("changed_model", "head"),
        ("quarantined_before_score", "head"),
        ("unchecked_before_analysis", "head"),
        ("unknown_plan", "head"),
    ],
    indirect=["database"],
)
def test_confirmation_transactions(
    database: str, scenario: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_confirmation(database, scenario, monkeypatch)


def run_confirmation(
    database: str,
    scenario: str,
    monkeypatch: pytest.MonkeyPatch,
    material_object: Callable[[UUID, UUID, str], tuple[str, str, int]] | None = None,
) -> None:
    t = trial(
        database,
        (1,),
        budget=8,
        units_for_step=("action", "world_tick"),
        material_object=material_object,
    )
    ctx = t.ctx
    host = PostgresConfirmation(database, paired_counter)
    research = PostgresResearch(database)
    decisions = PostgresDecisions(database)
    executor = PostgresExecution(database)
    sessions = PostgresSessions(database, secrets.token_bytes(32))
    key = secrets.token_bytes(32)
    unit = uuid4()
    arc = archive(key, [None if scenario == "unknown" else unit])
    roster = arc["objects"][arc["plan"]["sampling_plan_ref"]]
    if scenario == "unknown_plan":
        arc["objects"][arc["bindings"]["conditions"]]["environment"] = " UnKnOwN "
    if scenario == "replication":
        conditions = arc["objects"][arc["bindings"]["conditions"]]
        conditions.update(data="registered-world", independent=["data"])
        roster[0]["factors"]["data"] = "exploration-world"
    if scenario == "same_grader":
        roster[0]["factors"]["grader"] = paired_counter.IMPLEMENTATION_SHA256
    roles = {}
    for role in ("approve", "generate", "score", "analyze"):
        subject = actor(database, governance=True)
        grant = Consent(
            uuid4(), subject, 1, (Scope.READ, Scope.POLICY), datetime.now(UTC) + timedelta(hours=1)
        )
        host.issue_grant(next_command(ctx, 0), grant)
        roles[role] = replace(next_command(ctx, 0), actor=subject, grant=grant.id)
        with psycopg.connect(database) as db:
            db.execute(
                "INSERT INTO confirmation_role VALUES (%s,%s,%s,1,%s,%s,%s)",
                (ctx.project, subject, grant.id, role, role + "-team", role + "-implementation"),
            )
    protocol = uuid4()
    with psycopg.connect(database) as db:
        tpl, _ = template(db, ctx, t.research.policy, "confirm", "formal")
        if scenario == "reclaim":
            db.execute(
                "UPDATE policy_version SET attempt_limit=2 WHERE id=%s", (t.research.policy,)
            )
        db.execute(
            "UPDATE research_template SET caps=%s WHERE id=%s",
            (Jsonb({"action": 3, "world_tick": 3}), tpl),
        )
        db.execute(
            """INSERT INTO decision_template SELECT project_id,%s,challenge,outcome_actions,conditions,
            array_append(capabilities,'isolated_validation'),true,material_policy,destination,schema_id,domain_ref FROM decision_template WHERE project_id=%s""",
            (tpl, ctx.project),
        )
        measured = {
            **dict.fromkeys(
                (
                    "environment",
                    "model",
                    "tools",
                    "prompt",
                    "memory",
                    "network",
                    "human_assistance",
                ),
                "registered@1",
            ),
            "team": "testers",
            "input": "fixed",
            "grader": "fresh",
        }
        if scenario == "missing_environment":
            del measured["environment"]
        if scenario == "unknown_plan":
            measured["environment"] = " UnKnOwN "
        if scenario == "changed_model":
            measured["model"] = "different-version"
        db.execute(
            """UPDATE executor_profile SET kind='controlled_program',conditions=%s,
            verified=array_append(verified,'isolated_validation'),authorized=array_append(authorized,'isolated_validation')""",
            (Jsonb(measured),),
        )
        db.execute(
            "INSERT INTO session_plan VALUES (%s,%s,%s,'counter@1',1,2)",
            (ctx.project, t.research.policy, str(tpl)),
        )
        db.execute(
            "INSERT INTO confirmation_protocol VALUES (%s,%s,%s,%s,%s)",
            (ctx.project, protocol, t.research.policy, Jsonb(arc), _digest(arc)),
        )
    decisions.record_observation(
        next_command(ctx, 0),
        t.ids["p1"],
        t.research.source,
        (),
        "unknown",
        "unknown",
        duplicate=True,
    )
    step = Step("formal", "confirm", "obs@1", 10, {"action": 2, "world_tick": 2}, phase="formal")

    def propose(sid: UUID | None, revision: int = 1) -> tuple[str, UUID, str]:
        body = replace(probe(t.research), requested_tasks=(replace(step, snapshot=sid),))
        event = research.record_proposal(next_command(ctx, revision), t.research.goal.id, body)
        return research.proposal_receipt(ctx, event).steps[0]

    _, basis, status = propose(None)
    assert status == "freeze_required"
    if scenario == "unknown_plan":
        with pytest.raises(Rejected, match="invalid_confirmation_plan"):
            host.freeze(roles["approve"], basis, protocol, _digest(arc))
        with psycopg.connect(database) as db:
            assert db.execute("SELECT count(*) FROM frozen_snapshot").fetchone() == (0,)
        # Seed an already committed snapshot and batch through the pre-fix validator.
        # Only its old sentinel predicate is substituted, and only during history setup.
        with monkeypatch.context() as historical:
            historical.setattr(
                paired_counter,
                "known_condition",
                lambda v: isinstance(v, str) and bool(v.strip()) and v.casefold() != "unknown",
            )
            legacy_sid = host.freeze(
                next_command(roles["approve"], 0), basis, protocol, _digest(arc)
            )
            legacy_batch = host.allocate(next_command(roles["generate"], 0), legacy_sid)
        with pytest.raises(Rejected, match="invalid_confirmation_plan"):
            host.allocate(next_command(roles["generate"], 0), legacy_sid)
        assert propose(legacy_sid)[2] == "compiled"
        decisions.decide(next_command(ctx, 0))
        assert not executor.list_tasks(ctx)
        with pytest.raises(Rejected, match="invalid_confirmation_plan"):
            host.score(roles["score"], legacy_batch, truth_key=key)
        with psycopg.connect(database) as db:
            assert db.execute(
                "SELECT archive FROM frozen_snapshot WHERE id=%s", (legacy_sid,)
            ).fetchone() == (arc,)
            assert db.execute(
                "SELECT count(*) FROM confirmation_sample WHERE batch_id=%s", (legacy_batch,)
            ).fetchone() == (2,)
            assert db.execute("SELECT count(*) FROM confirmation_analysis").fetchone() == (0,)
        return
    if scenario == "repeat":
        previous = host.freeze(next_command(roles["approve"], 0), basis, protocol, _digest(arc))
        host.allocate(next_command(roles["generate"], 0), previous)
    if scenario == "selection":
        exposure = next_command(roles["generate"], 0)
        assert host.expose(
            exposure, UUID(roster[0]["source"]), unit, ctx.actor, "selection"
        ) == host.expose(exposure, UUID(roster[0]["source"]), unit, ctx.actor, "selection")
    with pytest.raises(Rejected, match="forbidden"):
        host.freeze(ctx, basis, protocol, _digest(arc))
    with pytest.raises(Rejected, match="invalid_confirmation_plan"):
        host.freeze(roles["approve"], basis, protocol, "0" * 64)
    sid = host.freeze(roles["approve"], basis, protocol, _digest(arc))
    assert sid == host.freeze(roles["approve"], basis, protocol, _digest(arc))
    assert propose(sid)[2] == "freeze_required"
    batch = host.allocate(roles["generate"], sid)
    assert batch == host.allocate(roles["generate"], sid)
    assert propose(sid)[2] == "compiled"
    if scenario in ("selection", "repeat", "unknown"):
        decisions.decide(next_command(ctx, 0))
        assert not executor.list_tasks(ctx)
        host.score(roles["score"], batch, truth_key=key)
        analysis = host.analyze(roles["analyze"], batch)
        record = host.analysis_record(roles["analyze"], analysis)
        reason = {"selection": "exposed", "repeat": "reused_unit", "unknown": "unverified_source"}[
            scenario
        ]
        assert {r["reason"] for r in record["inputs"]} == {reason}
        assert record["report"]["planned"] == record["report"]["excluded"] == 2
        assert record["report"]["new_units"] == record["report"]["received"] == 0
        return
    with pytest.raises(Rejected, match="forbidden"):
        host.score(ctx, batch, truth_key=key)
    with pytest.raises(Rejected, match="fixed_sample_pending"):
        host.score(roles["score"], batch, truth_key=key)
    decisions.decide(next_command(ctx, 0))
    with psycopg.connect(database) as db:
        candidates = db.execute("SELECT snapshot FROM decision_round").fetchall()[0][0][
            "candidates"
        ]
        assert any(not c["blocked"] for c in candidates), [
            (c["facts"]["status"], c["blocked"]) for c in candidates
        ]
    claim_ctx, claim = discover(executor, ctx)
    if scenario == "withdrawn":
        with psycopg.connect(database) as db:
            db.execute(
                "INSERT INTO confirmation_withdrawal VALUES (%s,%s,'test withdrawal')",
                (ctx.project, protocol),
            )
        with pytest.raises(Rejected):
            executor.claim(claim_ctx, claim)
        assert not executor.get_task(ctx, claim.task).resources.claimable
        with psycopg.connect(database) as db:
            assert not db.execute("SELECT id FROM run").fetchall()
        return
    attempt = executor.claim(claim_ctx, claim).attempt
    if scenario == "reclaim":
        previous_session = sessions.create_session(
            next_command(ctx, claim_ctx.expected_version + 1),
            claim.workflow,
            claim.task,
            attempt,
            "counter@1",
        )
        with psycopg.connect(database) as db:
            db.execute(
                """UPDATE lease SET issued_at=clock_timestamp()-interval '2 minutes',
                          expires_at=clock_timestamp()-interval '1 minute' WHERE id=%s""",
                (attempt.lease,),
            )
        assert executor.recover_one(ctx)
        with psycopg.connect(database) as db:
            db.execute(
                "UPDATE task SET retry_at=clock_timestamp() WHERE id=%s AND state='RETRY'",
                (claim.task,),
            )
        assert executor.recover_one(ctx)
        decisions.decide(next_command(ctx, 1))
        claim_ctx, claim = discover(executor, ctx)
        attempt = executor.claim(claim_ctx, claim).attempt
        assert attempt.generation == 2
    for index, answer in enumerate((-1, 1)):
        session = sessions.create_session(
            next_command(ctx, claim_ctx.expected_version + 1 + int(index > 0)),
            claim.workflow,
            claim.task,
            attempt,
            "counter@1",
        )
        action = next_command(ctx, 0)
        assert (
            sessions.assigned_arm(ctx, session.session_id, session.token)
            == ("control", "candidate")[index]
        )
        if scenario == "incomplete" and index == 1:
            sessions.close(action, session.session_id, "interrupted", abort=True)
            continue
        receipt = sessions.step(action, session.session_id, session.token, 1, {"delta": answer})
        assert receipt == sessions.step(
            action, session.session_id, session.token, 1, {"delta": answer}
        )
        sessions.close(next_command(ctx, 0), session.session_id, "complete")
    with pytest.raises(Rejected, match="scoring_authority"):
        host.score(roles["score"], batch, truth_key=secrets.token_bytes(32))

    def late_report() -> UUID:
        with psycopg.connect(database) as db:
            action_id = db.execute(
                """INSERT INTO world_report SELECT project_id,%s,id,attempt,false,true,
                       before_version,NULL,0 FROM experiment_action WHERE session_id=%s RETURNING action_id""",
                (uuid4(), session.session_id),
            ).fetchall()[0][0]
            assert isinstance(action_id, UUID)
            return action_id

    if scenario == "quarantined_before_score":
        assert sessions.reconcile(ctx, late_report(), 1) == "QUARANTINED"
    assert host.score(roles["score"], batch, truth_key=key) == batch
    if scenario == "unchecked_before_analysis":
        late_report()
        with psycopg.connect(database) as db:
            assert not db.execute(
                "SELECT id FROM world_report r JOIN world_report_checked c ON c.report_id=r.id WHERE NOT r.executed"
            ).fetchall()
            assert not db.execute("SELECT session_id FROM world_dispute").fetchall()
    with ThreadPoolExecutor(2) as pool:
        results = list(
            pool.map(lambda _: host.analyze(next_command(roles["analyze"], 0), batch), range(2))
        )
    original = results[0]
    assert results == [original, original]
    assert host.analysis_record(roles["analyze"], original)["snapshot"] == sid
    with pytest.raises(Rejected, match="forbidden"):
        host.analysis_record(ctx, original)
    with inspect_as_kernel(database, ctx.project) as db:
        db.execute("SELECT set_config('eureka.actor_id',%s,true)", (str(ctx.actor),))
        assert not db.execute("SELECT inputs FROM confirmation_scores").fetchall()
        assert not db.execute("SELECT report FROM confirmation_analysis").fetchall()
    replica = host.analyze(roles["analyze"], batch, prior=original)
    if scenario == "paired":
        historical_analysis = OfflineStudy(database, "mechanism").analyze(
            next_command(roles["analyze"], 0), batch, prior=original
        )
        replay = host.analysis_record(roles["analyze"], historical_analysis)
        native = host.analysis_record(roles["analyze"], replica)
        assert replay == native and replay["snapshot"] == sid and replay["report"]["new_units"] == 0
    with psycopg.connect(database) as db:
        report, inputs = db.execute(
            "SELECT report,inputs FROM confirmation_analysis WHERE id=%s", (original,)
        ).fetchall()[0]
        assert report["planned"] == 2 and report["received"] == 2 - int(scenario == "incomplete")
        valid = int(scenario in ("paired", "reclaim", "replication"))
        assert (
            len({r["unit"] for r in inputs}) == 1
            and report["effective_units"] == report["new_units"] == valid
        )
        assert len({r["session"] for r in inputs}) == 2 and report["excluded"] == 2 * (1 - valid)
        assert db.execute("SELECT count(*) FROM confirmed_unit").fetchone() == (valid,)
        if scenario == "reclaim":
            assert len(inputs[0]["attempts"]) == 2 and inputs[0]["attempts"][0] == str(
                previous_session.session_id
            )
        assert report["cost"]["action"]["settled"] == report["received"]
        if scenario in ("missing_environment", "changed_model"):
            field = "environment" if scenario == "missing_environment" else "model"
            actual = None if scenario == "missing_environment" else "different-version"
            assert all(
                r["condition_differences"]
                == {field: {"expected": "registered@1", "observed": actual}}
                for r in inputs
            )
        if not valid:
            reason = {
                "selection": "exposed",
                "same_grader": "independence_unverified",
                "unknown": "unverified_source",
                "incomplete": "incomplete",
                "repeat": "reused_unit",
                "missing_environment": "frozen_condition_unmet",
                "changed_model": "frozen_condition_unmet",
                "quarantined_before_score": "world_quarantined",
                "unchecked_before_analysis": "world_quarantined",
            }[scenario]
            assert reason in {r["reason"] for r in inputs} and report["verdict"] == "insufficient"
        repeated = db.execute(
            "SELECT report FROM confirmation_analysis WHERE id=%s", (replica,)
        ).fetchall()[0][0]
        assert (
            repeated["new_units"] == 0
            and repeated["difference"] == (0 if valid else None)
            and repeated["within_tolerance"] == (True if valid else None)
        )
        assert (
            db.execute("""SELECT frozen_at<allocated_at AND allocated_at<scored_at FROM
            frozen_snapshot f JOIN confirmation_batch b ON b.snapshot_id=f.id JOIN confirmation_scores s ON s.batch_id=b.id""").fetchone()
            == (True,)
        )
        assert db.execute(
            "SELECT purpose,count(*) FROM sample_exposure GROUP BY purpose ORDER BY purpose"
        ).fetchall() == [("blind_assignment", 2 + int(scenario == "reclaim")), ("scoring", 2)]
    if scenario == "paired":
        before = host.analysis_record(roles["analyze"], original)
        command.upgrade(Config("alembic.ini"), "head")
        assert host.analysis_record(roles["analyze"], original) == before
        with psycopg.connect(database) as db:
            assert db.execute(
                "SELECT version_num,to_regclass('arp_consent') IS NOT NULL FROM alembic_version"
            ).fetchone() == ("m019_research_foundation", True)
        arc["objects"][arc["plan"]["effect_rule_ref"]]["effect_bp"] = 9999
        arc["miss_credit_bp"] = 5000
        new = uuid4()
        with psycopg.connect(database) as db:
            db.execute(
                "INSERT INTO confirmation_protocol VALUES (%s,%s,%s,%s,%s)",
                (ctx.project, new, t.research.policy, Jsonb(arc), _digest(arc)),
            )
        new_sid = host.freeze(next_command(roles["approve"], 0), basis, new, _digest(arc))
        with pytest.raises(Rejected, match="post_hoc_requires_original"):
            host.analyze(next_command(roles["analyze"], 0), batch, rules=new_sid)
        revised = host.analyze(
            next_command(roles["analyze"], 0), batch, prior=original, rules=new_sid
        )
        with psycopg.connect(database) as db:
            assert db.execute(
                "SELECT mode,prior_id,report->>'new_units',inputs FROM confirmation_analysis WHERE id=%s",
                (revised,),
            ).fetchone() == ("post_hoc", original, "0", inputs)
    if scenario == "replication":
        executor.release(
            next_command(ctx, claim_ctx.expected_version + 2), claim.workflow, claim.task, attempt
        )
        roster[0].update(source=str(uuid4()), unit=str(uuid4()))
        second_protocol = uuid4()
        with psycopg.connect(database) as db:
            db.execute(
                "INSERT INTO confirmation_protocol VALUES (%s,%s,%s,%s,%s)",
                (ctx.project, second_protocol, t.research.policy, Jsonb(arc), _digest(arc)),
            )
        _, second_basis, status = propose(None, 2)
        assert status == "freeze_required"
        new_sid = host.freeze(
            next_command(roles["approve"], 0),
            second_basis,
            second_protocol,
            _digest(arc),
            replicates=original,
        )
        new_batch = host.allocate(next_command(roles["generate"], 0), new_sid)
        assert propose(new_sid, 2)[2] == "compiled"
        decisions.decide(next_command(ctx, 1))
        second, offer = discover(executor, ctx)
        run = executor.claim(second, offer).attempt
        for index in range(2):
            s = sessions.create_session(
                next_command(ctx, second.expected_version + index + 1),
                offer.workflow,
                offer.task,
                run,
                "counter@1",
            )
            sessions.step(next_command(ctx, 0), s.session_id, s.token, 1, {"delta": 1})
            sessions.close(next_command(ctx, 0), s.session_id, "complete")
        host.score(next_command(roles["score"], 0), new_batch, truth_key=key)
        replicated = host.analyze(next_command(roles["analyze"], 0), new_batch)
        result = host.analysis_record(roles["analyze"], replicated)
        assert (
            result["report"]["new_units"] == 1 and result["inputs"][0]["unit"] != inputs[0]["unit"]
        )
        with psycopg.connect(database) as db:
            assert db.execute("SELECT count(*) FROM confirmed_unit").fetchone() == (2,)
    with inspect_as_kernel(database, uuid4()) as db:
        assert not db.execute("SELECT FROM confirmation_scores").fetchall()
    with (
        inspect_as_kernel(database, ctx.project) as db,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        db.execute("UPDATE confirmation_analysis SET mode='formal'")
    with pytest.raises(DBAPIError, match="retain and forward-fix"):
        command.downgrade(Config("alembic.ini"), "m008_sessions")
