"""TC-29. Real grant, decision, permit, ledger, independent review and activation transactions."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from jsonschema import Draft202012Validator  # type: ignore[import-untyped]
from psycopg.conninfo import make_conninfo
from sqlalchemy.exc import DBAPIError

from eureka.dare.domain.authority import CommandContext, Consent, Rejected, Scope
from eureka.dare.domain.decision import Choice
from eureka.dare.postgres_decisions import PostgresDecisions
from eureka.dare.postgres_execution import PostgresExecution
from eureka.dare.postgres_strategies import PostgresStrategies
from eureka.strategy_trial import compare

from .authority_support import actor, create, inspect_as_kernel, next_command, wait_for_block
from .test_decisions import discover, holdings, trial


@pytest.mark.parametrize("database", ["m012_read_snapshots"], indirect=True)
def test_deployed_round_and_open_permit_survive_upgrade(database: str) -> None:
    t = trial(database, (1,))
    decisions, execution = PostgresDecisions(database), PostgresExecution(database)
    decisions.decide(next_command(t.ctx, 0))
    old = UUID(decisions.trace(t.ctx, t.proposal)["decision_ref"])
    choice, issued = decisions.replay(t.ctx, old), discover(execution, t.ctx)
    command.upgrade(Config("alembic.ini"), "head")
    assert decisions.replay(t.ctx, old) == choice
    execution.claim(*issued)
    with psycopg.connect(database) as db:
        assert holdings(db, t)[2] == 1


def grant(database: str, ctx: CommandContext, *scopes: Scope) -> CommandContext:
    consent = Consent(
        uuid4(),
        actor(database, governance=True),
        1,
        (Scope.READ, *scopes),
        datetime.now(UTC) + timedelta(minutes=15),
    )
    PostgresStrategies(database).issue_grant(next_command(ctx, 0), consent)
    return replace(ctx, actor=consent.actor, grant=consent.id)


def test_activation_and_rollback(database: str) -> None:
    t = trial(database, (4, 6, 1), budget=12)
    host, decisions, exe = (
        PostgresStrategies(database),
        PostgresDecisions(database),
        PostgresExecution(database),
    )
    proposer = grant(database, t.ctx, Scope.ADMIN)
    reviewer = grant(database, t.ctx, Scope.ADMIN)
    schema = Draft202012Validator(
        json.loads(Path("docs/standards/contracts/method-strategy.schema.json").read_text("utf8"))
    )
    plan_cmd = next_command(proposer, 0)
    candidate = host.propose(plan_cmd, "cost-aware@1")
    assert candidate == host.propose(plan_cmd, "cost-aware@1")
    with pytest.raises(Rejected, match="unsupported_strategy"):
        host.propose(next_command(proposer, 0), "disable_independence")
    with pytest.raises(Rejected, match="strategy_approval_required"):
        host.activate(next_command(t.ctx, 0), candidate, "unreviewed")
    with pytest.raises(Rejected, match="invalid_strategy_review"):
        host.review(next_command(proposer, 0), candidate, "pass")
    rc = next_command(reviewer, 0)
    with pytest.raises(Rejected, match="strategy_evaluation_required"):
        host.review(rc, candidate, "pass")
    evaluate = next_command(proposer, 0)
    report = host.evaluate(evaluate, candidate)
    assert host.evaluate(evaluate, candidate) == report and host.results(reviewer, report)["passed"]
    assert host.review(rc, candidate, "pass") == host.review(rc, candidate, "pass")
    with pytest.raises(Rejected, match="forbidden"):
        host.activate(next_command(reviewer, 0), candidate, "no policy grant")
    with pytest.raises(Rejected, match="forbidden"):
        host.activate(next_command(create(database).ctx, 0), candidate, "different project")
    with inspect_as_kernel(database, uuid4()) as db:
        assert db.execute("SELECT FROM strategy_review").fetchall() == []

    rounds: list[tuple[UUID, Choice]] = []

    def decide(expected: UUID) -> None:
        decisions.decide(next_command(t.ctx, len(rounds)))
        trace = decisions.trace(t.ctx, t.proposal)
        assert trace["policy_ref"] == str(expected)
        ref = UUID(trace["decision_ref"])
        rounds.append((ref, decisions.replay(t.ctx, ref)))

    with psycopg.connect(database, autocommit=True) as db:
        frozen, trial_record, metrics = (
            db.execute("""SELECT p.plan,r.record,e.metrics FROM strategy_plan p
            JOIN strategy_review r USING(project_id,candidate_id)
            JOIN strategy_evaluation e USING(project_id,candidate_id)""").fetchall()[0]
        )
        schema.validate(trial_record)
        assert trial_record["assessment"] == "pass" and compare(frozen) == (metrics, True)
        assert {m["scenario"] for m in metrics if m["split"] == "holdout"} == {
            "blank",
            "real_change",
            "scoring_bias",
        }
        assert all(set(m["arms"]) == {"baseline", "candidate", "fifo"} for m in metrics)
        assert not db.execute("SELECT FROM decision_policy WHERE id=%s", (candidate,)).fetchone()
        decide(t.policy)
        issued = discover(exe, t.ctx)
        activation = next_command(t.ctx, 0)
        db.execute("""CREATE FUNCTION fail_activation() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'activation fault'; END $$;
            CREATE TRIGGER fail_activation BEFORE INSERT ON audit FOR EACH ROW
            WHEN (NEW.operation='activate_strategy') EXECUTE FUNCTION fail_activation()""")
        with pytest.raises(psycopg.errors.RaiseException, match="activation fault"):
            host.activate(activation, candidate, "passed paired trial")
        assert holdings(db, t)[-1] == 1
        assert db.execute("SELECT count(*) FROM strategy_activation").fetchone() == (0,)
        db.execute("DROP TRIGGER fail_activation ON audit")
        activator = PostgresStrategies(make_conninfo(database, application_name="activate_policy"))
        selector = PostgresDecisions(
            make_conninfo(database, application_name="decision_after_switch")
        )
        with (
            ThreadPoolExecutor(2) as workers,
            psycopg.connect(database, autocommit=True) as monitor,
        ):
            with db.transaction():
                db.execute("LOCK TABLE strategy_activation IN SHARE MODE")
                switching = workers.submit(
                    activator.activate, activation, candidate, "passed paired trial"
                )
                blocker = wait_for_block(monitor, "activate_policy", db.info.backend_pid)
                pending = workers.submit(selector.decide, next_command(t.ctx, 1))
                wait_for_block(monitor, "decision_after_switch", blocker)
            event = switching.result()
            pending.result()
        assert host.activate(activation, candidate, "passed paired trial") == event
        with pytest.raises(Rejected):
            exe.claim(*issued)
        decide(candidate)
        exe.claim(*discover(exe, t.ctx))
        in_flight = holdings(db, t)
        decide(candidate)
        stale = discover(exe, t.ctx)
        with pytest.raises(Rejected, match="version_conflict"):
            host.activate(next_command(t.ctx, 0), t.policy, "stale rollback")
        host.activate(next_command(t.ctx, 1), t.policy, "restore baseline")
        assert holdings(db, t)[:-1] == in_flight[:-1]
        with pytest.raises(Rejected):
            exe.claim(*stale)
        decide(t.policy)
        for ref, choice in rounds:
            assert PostgresDecisions(database).replay(t.ctx, ref) == choice
        activations = db.execute("""SELECT a.strategy_id,a.record,e.actor_ref FROM strategy_activation a
            JOIN domain_event e ON e.id=a.event_id JOIN outbox o ON o.event_id=e.id
            ORDER BY a.version""").fetchall()
        assert [r[0] for r in activations] == [candidate, t.policy]
        for _, record, signer in activations:
            schema.validate(record)
            assert signer == t.ctx.actor
        assert (
            db.execute("""SELECT count(*) FROM strategy_review r JOIN strategy_plan p
            USING(project_id,candidate_id) JOIN strategy_evaluation v USING(project_id,candidate_id)
            JOIN strategy_activation a ON a.strategy_id=p.candidate_id
            JOIN domain_event e ON e.id=a.event_id
            WHERE p.recorded_at<v.recorded_at AND v.recorded_at<r.recorded_at AND r.recorded_at<e.occurred_at""").fetchone()
            == (1,)
        )
    with pytest.raises(DBAPIError, match="Strategy history exists"):
        command.downgrade(Config("alembic.ini"), "m012_read_snapshots")


def test_failed_review_and_expired_approval(database: str) -> None:
    t = trial(database, (1,))
    host = PostgresStrategies(database)
    reviewer = grant(database, t.ctx, Scope.ADMIN, Scope.POLICY)
    candidate = host.propose(next_command(t.ctx, 0), "fifo@1")
    host.evaluate(next_command(t.ctx, 0), candidate)
    host.review(next_command(reviewer, 0), candidate, "fail")
    with pytest.raises(Rejected, match="strategy_approval_required"):
        host.activate(next_command(reviewer, 0), candidate, "negative assessment")
    with psycopg.connect(database) as db:
        db.execute(
            "UPDATE grant_record SET expires_at=clock_timestamp() WHERE id=%s", (reviewer.grant,)
        )
    with pytest.raises(Rejected, match="forbidden"):
        host.activate(next_command(reviewer, 0), candidate, "expired grant")
    with psycopg.connect(database) as db:
        assert db.execute("SELECT count(*) FROM strategy_activation").fetchone() == (0,)


def test_activated_ranker_cannot_relax_admission(database: str) -> None:
    t = trial(database, (1, 6), budget=4)
    host = PostgresStrategies(database)
    reviewer = grant(database, t.ctx, Scope.ADMIN, Scope.POLICY)
    candidate = host.propose(next_command(t.ctx, 0), "cost-aware@1")
    host.evaluate(next_command(t.ctx, 0), candidate)
    host.review(next_command(reviewer, 0), candidate, "pass")
    host.activate(next_command(reviewer, 0), candidate, "passed")
    with psycopg.connect(database) as db:
        db.execute(
            """UPDATE executor_profile SET conditions='{"input":"fixed","grader":"old"}'
            WHERE project_id=%s""",
            (t.ctx.project,),
        )
    decisions = PostgresDecisions(database)
    decisions.decide(next_command(t.ctx, 0))
    trace = decisions.trace(t.ctx, t.proposal)
    assert trace["policy_ref"] == str(candidate)
    assert {row["intent_ref"]: row["reason_code"] for row in trace["intents"]} == {
        str(t.ids["p1"]): "no_executor",
        str(t.ids["p2"]): "budget",
    }
    with psycopg.connect(database) as db:
        assert holdings(db, t) == (0, 0, 0, 0, 0, 0)
