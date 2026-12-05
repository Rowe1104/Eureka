"""TC-23/24 use the private application commands all the way from proposal to reservation."""

import subprocess
import sys
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from multiprocessing import get_context
from os import environ
from time import monotonic, sleep
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg import Connection
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb
from sqlalchemy.exc import DBAPIError

from eureka.dare.domain.authority import CommandContext, Consent, MaterialConsent, Rejected, Scope
from eureka.dare.domain.execution import Claim
from eureka.dare.domain.research import Step, TaskOrigin
from eureka.dare.postgres_decisions import PostgresDecisions
from eureka.dare.postgres_events import EventWorker, worker_role
from eureka.dare.postgres_execution import PostgresExecution
from eureka.dare.postgres_research import PostgresResearch

from .authority_support import actor, inspect_as_kernel, next_command, wait_for_block
from .execution_support import profile
from .test_events import drain
from .test_research import Case, probe, setup_case, template


@dataclass
class Trial:
    research: Case
    ctx: CommandContext
    proposal: UUID
    ids: dict[str, UUID]
    policy: UUID
    units: UUID
    created: UUID


def register_policy(db: Connection, c: Case, revision: int, ttl: int = 60) -> UUID:
    policy = uuid4()
    db.execute(
        """INSERT INTO decision_policy VALUES (%s,%s,%s,%s,ARRAY['followup','challenge','followup','new_direction'],
        'actions',4,5,%s,60)""",
        (c.ctx.project, policy, c.policy, revision, ttl),
    )
    return policy


def trial(
    database: str,
    costs: tuple[int, ...] = (4, 6, 5),
    *,
    budget: int = 6,
    lanes: bool = False,
    ttl: int = 60,
    multiple_windows: bool = False,
    material_object: Callable[[UUID, UUID, str], tuple[str, str, int]] | None = None,
    public_object: Callable[[UUID, UUID], tuple[str, str, int]] | None = None,
    units_for_step: tuple[str, str] = ("actions", "seconds"),
) -> Trial:
    c = setup_case(database, limit=10, public_object=public_object, material_object=material_object)
    svc = PostgresResearch(database)
    units = uuid4()
    names = [f"p{i + 1}" for i in range(len(costs))]
    primary, secondary = units_for_step
    steps = []
    with psycopg.connect(database) as db:
        # Approved immutable templates/configuration and synthetic signed capability/consent.
        db.execute("UPDATE research_pack SET caps=%s", (Jsonb({secondary: 50, primary: 6}),))
        p = register_policy(db, c, 1, ttl)
        if primary != "actions":
            db.execute("UPDATE decision_policy SET primary_unit=%s WHERE id=%s", (primary, p))
        for name, n in zip(names, costs, strict=True):
            tpl, _method = template(db, c.ctx, c.policy, name)
            db.execute(
                "UPDATE research_template SET caps=%s WHERE id=%s",
                (Jsonb({secondary: 50, primary: 6}), tpl),
            )
            db.execute(
                """INSERT INTO decision_template VALUES (%s,%s,%s,%s,%s,ARRAY['observe'],false,
                'material@1','store@1',%s,NULL)""",
                (
                    c.ctx.project,
                    tpl,
                    lanes and name == "p2",
                    Jsonb({"retained": "confirm", "gone": "defer", "weak": "defer"}),
                    Jsonb({"input": "fixed", "grader": "old"}),
                    c.policy,
                ),
            )
            steps.append(Step(name, name, "obs@1", 10, {secondary: 1, primary: n}))
        for key, kind, scope, unit, amount in (
            (units, "resource", c.ctx.project, primary, budget),
            (uuid4(), "resource", c.ctx.project, secondary, 100),
            (uuid4(), "project_slot", c.ctx.project, "slot", 10),
            (uuid4(), "actor_slot", c.ctx.actor, "slot", 10),
        ):
            db.execute(
                """INSERT INTO budget_account(project_id,id,kind,scope_ref,unit_ref,precision_digits,window_ref,
                starts_at,ends_at,limit_units) VALUES (%s,%s,%s,%s,%s,0,%s,'-infinity','infinity',%s)""",
                (c.ctx.project, key, kind, scope, unit, uuid4(), amount),
            )
        db.execute(
            """UPDATE grant_record SET claim_limit=10,scopes=array_append(scopes,'tasks:work') WHERE id=%s""",
            (c.ctx.grant,),
        )
        db.execute(
            """INSERT INTO grant_material VALUES (%s,%s,1,'material@1','store@1','public_inputs',
            ARRAY['structured_observation'],8192)""",
            (c.ctx.project, c.ctx.grant),
        )
        profile(db, c.ctx, "simulated")
        db.execute(
            "UPDATE executor_profile SET conditions=%s",
            (Jsonb({"input": "fixed", "grader": "fresh"}),),
        )
    if multiple_windows:
        cell = c.goal.coverage[0]
        c.goal = replace(
            c.goal,
            coverage=(
                cell,
                replace(cell, window="second"),
                replace(cell, window="remeasure", subject_version=None),
            ),
        )
    created = svc.create_goal(next_command(c.ctx, 0), c.goal)
    ctx = next_command(c.ctx, 1)
    submitted = svc.record_proposal(ctx, c.goal.id, replace(probe(c), requested_tasks=tuple(steps)))
    receipt = svc.proposal_receipt(ctx, submitted)
    ids = {node: intent for node, intent, status in receipt.steps if status == "compiled"}
    assert set(ids) == set(names)
    return Trial(c, ctx, receipt.proposal, ids, p, units, created)


def observations(service: PostgresDecisions, t: Trial) -> None:
    for name, predicates, gap, urgency in [
        ("p1", ("retained", "gone"), "control", "conflict"),
        ("p2", ("retained",), "independent", "conflict"),
        ("p3", ("gone", "weak"), "control", "unknown"),
    ]:
        service.record_observation(
            next_command(t.ctx, 0), t.ids[name], t.research.source, predicates, gap, urgency
        )


def counterexample(service: PostgresDecisions, t: Trial, source: UUID) -> None:
    for name, duplicate in (("p1", True), ("p2", False)):
        cmd = next_command(t.ctx, 1)
        args = (
            cmd,
            t.ids[name],
            source,
            ("retained", "gone"),
            "independent",
            "confirmation",
        )
        event = service.record_observation(*args, duplicate=duplicate)
        assert service.record_observation(*args, duplicate=duplicate) == event


def discover(service: PostgresExecution, ctx: CommandContext) -> tuple[CommandContext, Claim]:
    available = [o for o in service.list_tasks(ctx) if o.resources.claimable]
    assert len(available) == 1
    offer = service.get_task(ctx, available[0].task_id)
    assert offer.claim is not None
    return next_command(ctx, offer.row_version), offer.claim


def holdings(db: Connection, t: Trial) -> tuple[int, ...]:
    return db.execute(
        """SELECT held,(SELECT count(*) FROM reservation),(SELECT count(*) FROM run),
        (SELECT count(*) FROM lease),(SELECT cursor_position FROM research_decision_head),
        (SELECT count(*) FROM research_permit WHERE state='ISSUED') FROM budget_account WHERE id=%s""",
        (t.units,),
    ).fetchall()[0]


@pytest.mark.parametrize(
    "consumed_first", [False, True], ids=["replace_before_claim", "keep_consumed_hold"]
)
def test_counterexample_and_last_units(database: str, consumed_first: bool) -> None:
    t = trial(database)
    decisions, execution = PostgresDecisions(database), PostgresExecution(database)
    observations(decisions, t)
    assert decisions.trace(t.ctx, t.proposal)["state"] == "pending"
    cmd = next_command(t.ctx, 0)
    with psycopg.connect(database, autocommit=True) as db, ThreadPoolExecutor(2) as pool:
        with db.transaction():
            db.execute("SELECT FROM project WHERE id=%s FOR UPDATE", (t.ctx.project,))
            calls: list[Future[UUID]] = []
            blocker = db.info.backend_pid
            for name in ("selector_a", "selector_b"):
                svc = PostgresDecisions(make_conninfo(database, application_name=name))
                calls.append(pool.submit(svc.decide, cmd if not calls else next_command(t.ctx, 0)))
                with psycopg.connect(database, autocommit=True) as monitor:
                    wait_for_block(monitor, name, blocker)
        event = calls[0].result()
        assert calls[1].result() == event == decisions.decide(cmd)
        trace = decisions.trace(t.ctx, t.proposal)
        first = UUID(trace["decision_ref"])
        assert {i["intent_ref"]: i["score"] for i in trace["intents"]} == {
            str(t.ids[n]): s for n, s in zip(("p1", "p2", "p3"), (11, 7, 5), strict=True)
        }
        assert decisions.replay(t.ctx, first)["winner"] == str(t.ids["p1"])
        assert holdings(db, t) == (0, 0, 0, 0, 0, 1)
        old, claim = discover(execution, t.ctx)
        receipt = execution.claim(old, claim) if consumed_first else None
        independently_checked = uuid4()
        db.execute(
            """INSERT INTO artifact_version(project_id,id,object_version,sha256,byte_length,media_type,
            visibility,schema_id) VALUES (%s,%s,'external-check-v2',%s,12,'application/json','public',%s)""",
            (t.ctx.project, independently_checked, "d" * 64, t.research.policy),
        )
        counterexample(decisions, t, independently_checked)
        if not consumed_first:
            assert not execution.get_task(t.ctx, claim.task).resources.claimable
            with pytest.raises(Rejected, match="stale_decision"):
                execution.claim(old, claim)
        decisions.decide(next_command(t.ctx, 1))
        trace = decisions.trace(t.ctx, t.proposal)
        assert trace["previous_decision_ref"] == str(first)
        second = decisions.replay(t.ctx, UUID(trace["decision_ref"]))
        assert second["intents"][str(t.ids["p2"])]["score"] == 12
        if receipt:
            assert second["winner"] is None
            assert second["intents"][str(t.ids["p2"])]["reason_code"] == "budget"
            assert holdings(db, t) == (4, 4, 1, 1, 1, 0)
            assert execution.claim(old, claim) == receipt
            execution.release(
                next_command(t.ctx, old.expected_version + 1),
                claim.workflow,
                claim.task,
                receipt.attempt,
            )
            assert holdings(db, t)[0] == 0
            decisions.decide(next_command(t.ctx, 2))
        else:
            assert second["winner"] == str(t.ids["p2"])
            assert holdings(db, t) == (0, 0, 0, 0, 0, 1)
            with pytest.raises(Rejected, match="stale_decision|version_conflict"):
                execution.claim(old, claim)
        ctx, fresh = discover(execution, t.ctx)
        assert db.execute(
            "SELECT intent_ref FROM research_permit WHERE id=%s", (fresh.permit,)
        ).fetchone() == (t.ids["p2"],)
        # Fault after all budget, consumption, cursor, run and receipt writes.
        db.execute("""CREATE FUNCTION fail_claim() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN IF NEW.operation='claim' THEN RAISE EXCEPTION 'fault'; END IF; RETURN NEW; END $$;
            CREATE TRIGGER fail_claim BEFORE INSERT ON audit FOR EACH ROW EXECUTE FUNCTION fail_claim()""")
        before = holdings(db, t)
        with pytest.raises(psycopg.errors.RaiseException, match="fault"):
            execution.claim(ctx, fresh)
        assert holdings(db, t) == before
        db.execute("DROP TRIGGER fail_claim ON audit")
        with db.transaction():
            db.execute("SELECT FROM project WHERE id=%s FOR UPDATE", (ctx.project,))
            contender = PostgresExecution(make_conninfo(database, application_name="claim_first"))
            first_claim = pool.submit(contender.claim, ctx, fresh)
            with psycopg.connect(database, autocommit=True) as monitor:
                pid = wait_for_block(monitor, "claim_first", db.info.backend_pid)
                second_claim = pool.submit(
                    PostgresExecution(
                        make_conninfo(database, application_name="claim_second")
                    ).claim,
                    next_command(ctx, ctx.expected_version),
                    fresh,
                )
                wait_for_block(monitor, "claim_second", pid)
        saved = first_claim.result()
        with pytest.raises(Rejected, match="version_conflict"):
            second_claim.result()
        assert PostgresExecution(database).claim(ctx, fresh) == saved
        assert holdings(db, t)[0] == 6
        assert decisions.trace(t.ctx, t.proposal, first)["decision_ref"] == str(first)
        assert PostgresDecisions(database).replay(t.ctx, first)["winner"] == str(t.ids["p1"])


def test_rotation_history_and_stable_tie(database: str) -> None:
    t = trial(database, (1, 1, 1, 1), budget=4, lanes=True)
    svc = PostgresDecisions(database)
    exe = PostgresExecution(database)
    # Only p3 fills an uncovered cell. Follow-ups p1 and p4 enter simultaneously.
    svc.record_observation(
        next_command(t.ctx, 0), t.ids["p3"], t.research.source, (), "coverage", "unknown"
    )
    with psycopg.connect(database, autocommit=True) as db:
        db.execute("UPDATE research_intent SET recorded_at='2026-01-01 00:00:00+00'")
        order = sorted([t.ids["p1"], t.ids["p4"]])
        expected = (order[0], t.ids["p2"], order[1], t.ids["p3"])
        rounds = []
        for i, key in enumerate(expected):
            svc.decide(next_command(t.ctx, i))
            tr = svc.trace(t.ctx, t.proposal)
            ref = UUID(tr["decision_ref"])
            rounds.append(ref)
            assert svc.replay(t.ctx, ref)["winner"] == str(key)
            assert tr["previous_decision_ref"] == (str(rounds[-2]) if i else None)
            assert holdings(db, t)[4] == i
            exe.claim(*discover(exe, t.ctx))
            assert holdings(db, t)[4] == (i + 1) % 4
        new_policy = register_policy(db, t.research, 2)
        svc.decide(next_command(t.ctx, 4))
        latest = svc.trace(t.ctx, t.proposal)
        assert latest["policy_ref"] == str(new_policy) and all(
            i["outcome"] == "ineligible" for i in latest["intents"]
        )
        assert svc.trace(t.ctx, t.proposal, rounds[0])["policy_ref"] == str(t.policy)
        assert svc.replay(t.ctx, rounds[0])["winner"] == str(order[0])
        with pytest.raises(Rejected, match="forbidden"):
            svc.trace(replace(t.ctx, actor=uuid4()), t.proposal)
        assert holdings(db, t) == (4, 16, 4, 4, 0, 0)


def test_expiry_empty_lanes_and_atomic_issue(database: str) -> None:
    t = trial(database, (1, 1), lanes=True, ttl=1)
    svc, exe = PostgresDecisions(database), PostgresExecution(database)
    svc.record_observation(
        next_command(t.ctx, 0),
        t.ids["p1"],
        t.research.source,
        (),
        "unknown",
        "unknown",
        duplicate=True,
    )
    with psycopg.connect(database, autocommit=True) as db:
        db.execute("UPDATE executor_profile SET online=false")
        first = svc.decide(next_command(t.ctx, 0))
        assert svc.decide(next_command(t.ctx, 0)) == first
        assert holdings(db, t) == (0, 0, 0, 0, 0, 0)
        db.execute("UPDATE executor_profile SET online=true")
        cmd = next_command(t.ctx, 1)
        db.execute("""CREATE FUNCTION fail_issue() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'issue_fault'; END $$;
            CREATE TRIGGER fail_issue BEFORE INSERT ON decision_round FOR EACH ROW EXECUTE FUNCTION fail_issue()""")
        with pytest.raises(psycopg.errors.RaiseException, match="issue_fault"):
            svc.decide(cmd)
        assert db.execute("SELECT count(*) FROM task").fetchone() == (0,)
        assert holdings(db, t) == (0, 0, 0, 0, 0, 0)
        db.execute("DROP TRIGGER fail_issue ON decision_round")
        svc.decide(cmd)
        ctx, claim = discover(exe, t.ctx)
        db.execute("SELECT pg_sleep(1.05)")
        with pytest.raises(Rejected, match="invalid_permit|stale_decision"):
            exe.claim(ctx, claim)
        svc.decide(next_command(t.ctx, 2))
        trace = svc.trace(t.ctx, t.proposal)
        assert (
            svc.replay(t.ctx, UUID(trace["decision_ref"]))["intents"][str(t.ids["p2"])][
                "reason_code"
            ]
            == "expired"
        )
        assert holdings(db, t) == (0, 0, 0, 0, 0, 0)
        assert db.execute("SELECT state FROM research_permit").fetchone() == ("EXPIRED",)
        db.execute("UPDATE executor_profile SET attestation=%s", (uuid4(),))
        svc.decide(next_command(t.ctx, 3))
        exe.claim(*discover(exe, t.ctx))
        assert holdings(db, t) == (1, 4, 1, 1, 2, 0)


def run_event(database: str, ctx: CommandContext, source: UUID) -> UUID:
    return PostgresDecisions(database).decide(ctx, source)


def test_event_replay_after_process_restart_and_family_limit(database: str) -> None:
    t = trial(database, (2, 2), budget=6)
    with psycopg.connect(database, autocommit=True) as db:
        family_account = uuid4()
        db.execute(
            """INSERT INTO budget_account(project_id,id,kind,scope_ref,unit_ref,precision_digits,
            window_ref,starts_at,ends_at,limit_units) VALUES (%s,%s,'resource',%s,'actions',0,%s,'-infinity','infinity',2)""",
            (t.ctx.project, family_account, t.proposal, uuid4()),
        )
        source = db.execute(
            "SELECT decided FROM research_proposal WHERE id=%s", (t.proposal,)
        ).fetchall()[0][0]
        worker = EventWorker(database)
        drain(worker)
        with ProcessPoolExecutor(1, mp_context=get_context("spawn")) as host:
            first = host.submit(run_event, database, next_command(t.ctx, 0), source).result(
                timeout=20
            )
        execution = PostgresExecution(database)
        old, claim = discover(execution, t.ctx)
        with ThreadPoolExecutor(2) as pool:
            a = pool.submit(execution.claim, old, claim)
            b = pool.submit(PostgresExecution(database).claim, old, claim)
            assert a.result() == b.result()
        assert worker.repair(t.ctx.project, source)
        drain(worker)
        with ProcessPoolExecutor(1, mp_context=get_context("spawn")) as restarted:
            assert (
                restarted.submit(run_event, database, next_command(t.ctx, 1), source).result(
                    timeout=20
                )
                == first
            )
        assert db.execute("SELECT count(*) FROM decision_wakeup").fetchone() == (1,)
        follow = db.execute(
            "SELECT id FROM domain_event WHERE event_type='ResearchPermit.Closed'"
        ).fetchall()[0][0]
        service = PostgresDecisions(database)
        assert service.decide(next_command(t.ctx, 1), follow) != first
        assert holdings(db, t) == (2, 5, 1, 1, 1, 0)
        assert db.execute(
            "SELECT held FROM budget_account WHERE id=%s", (family_account,)
        ).fetchone() == (2,)
        assert {i["reason_code"] for i in service.trace(t.ctx, t.proposal)["intents"]} == {
            "duplicate",
            "budget",
        }
        assert db.execute("SELECT count(*) FROM event_quarantine").fetchone() == (0,)


def test_current_reader_only_sees_own_rounds(database: str) -> None:
    t = trial(database, (1, 1))
    execution = PostgresExecution(database)
    service = PostgresDecisions(database)
    research = PostgresResearch(database)
    ctx = replace(t.ctx, actor=actor(database), grant=uuid4())
    grant = Consent(
        ctx.grant,
        ctx.actor,
        1,
        (Scope.READ, Scope.RESEARCH_READ),
        datetime.now(UTC) + timedelta(hours=1),
    )
    execution.issue_grant(
        next_command(t.ctx, 0),
        grant,
        materials=MaterialConsent(
            "material@1", "store@1", "public_inputs", ("structured_observation",), 8192
        ),
    )
    with psycopg.connect(database, autocommit=True) as db:
        db.execute(
            "UPDATE grant_record SET scopes=scopes || ARRAY['tasks:work','proposals:write'],claim_limit=3 WHERE id=%s",
            (ctx.grant,),
        )
        db.execute(
            """INSERT INTO budget_account(project_id,id,kind,scope_ref,unit_ref,precision_digits,
            window_ref,starts_at,ends_at,limit_units) VALUES (%s,%s,'actor_slot',%s,'slot',0,%s,'-infinity','infinity',2)""",
            (ctx.project, uuid4(), ctx.actor, uuid4()),
        )
        profile(db, ctx, "simulated")
        db.execute(
            "UPDATE executor_profile SET conditions=%s WHERE grant_id=%s",
            (Jsonb({"input": "fixed", "grader": "fresh"}), ctx.grant),
        )
    service.decide(next_command(t.ctx, 0))
    prior = UUID(service.trace(t.ctx, t.proposal)["decision_ref"])
    claim_ctx, claim = discover(execution, ctx)
    receipt = execution.claim(claim_ctx, claim)
    origin = TaskOrigin(claim.task, claim_ctx.expected_version + 1, receipt.attempt)
    proposal = probe(t.research)
    own_step = replace(
        proposal.requested_tasks[0], task_type="p1", resource_caps={"seconds": 1, "actions": 2}
    )
    event = research.record_proposal(
        next_command(ctx, 2),
        t.research.goal.id,
        replace(proposal, requested_tasks=(own_step,)),
        origin,
    )
    receipt_view = research.proposal_receipt(ctx, event)
    own = receipt_view.proposal
    pending = service.trace(ctx, own)
    assert pending == dict(
        proposal_id=str(own),
        state="pending",
        decision_ref=None,
        previous_decision_ref=None,
        policy_ref=None,
        intents=[],
    )
    for proposal_id, key in ((t.proposal, None), (own, prior)):
        with pytest.raises(Rejected, match="forbidden"):
            service.trace(ctx, proposal_id, key)
    with pytest.raises(Rejected, match="forbidden"):
        service.replay(ctx, prior)
    with pytest.raises(Rejected, match="material_scope"):
        service.record_observation(
            next_command(t.ctx, 0), t.ids["p1"], t.research.hidden, (), "unknown", "unknown"
        )
    analyst = replace(t.ctx, actor=actor(database, governance=True), grant=uuid4())
    execution.issue_grant(
        next_command(t.ctx, 0),
        Consent(
            analyst.grant,
            analyst.actor,
            1,
            (Scope.ADMIN, Scope.READ),
            datetime.now(UTC) + timedelta(hours=1),
        ),
        materials=MaterialConsent(
            "material@1",
            "store@1",
            "selected_inputs",
            ("structured_observation",),
            8192,
            (t.research.restricted,),
        ),
    )
    service.record_observation(
        next_command(analyst, 0),
        receipt_view.steps[0][1],
        t.research.restricted,
        ("retained",),
        "control",
        "conflict",
        duplicate=True,
    )
    service.decide(next_command(t.ctx, 1))
    own_trace = service.trace(ctx, own)
    assert len(own_trace["intents"]) == 1 and own_trace["previous_decision_ref"] is None
    detail = own_trace["intents"][0]
    assert (
        detail["reason_code"],
        detail["basis_refs"],
        detail["score_parts"],
        detail["score"],
    ) == ("policy", [], None, None)
    with psycopg.connect(database) as db:
        db.execute(
            "UPDATE grant_record SET scopes=array_remove(scopes,'research:read') WHERE id=%s",
            (ctx.grant,),
        )
    with pytest.raises(Rejected, match="forbidden"):
        service.trace(ctx, own)


def test_cold_baseline_and_budget_window_rebind(database: str) -> None:
    t = trial(database, (1,), budget=6)
    svc, execution = PostgresDecisions(database), PostgresExecution(database)
    svc.record_observation(
        next_command(t.ctx, 0),
        t.ids["p1"],
        t.research.source,
        (),
        "unknown",
        "unknown",
        duplicate=True,
    )
    with psycopg.connect(database, autocommit=True) as db:
        db.execute(
            """INSERT INTO decision_template SELECT project_id,%s,challenge,outcome_actions,conditions,
            capabilities,controlled_only,material_policy,destination,schema_id,domain_ref FROM decision_template""",
            (t.research.template,),
        )
        db.execute("UPDATE executor_profile SET online=false")
        cell = t.research.goal.coverage[0]
        PostgresResearch(database).mark_window_due(
            next_command(t.ctx, 1), t.research.goal.id, cell.subject_config, cell.window, t.created
        )
        svc.decide(next_command(t.ctx, 0))
        assert holdings(db, t) == (0, 0, 0, 0, 0, 0)
        task = db.execute("SELECT id FROM task").fetchall()[0][0]
        assert db.execute("SELECT count(*) FROM decision_task").fetchone() == (1,)
        db.execute("UPDATE executor_profile SET online=true")
        svc.decide(next_command(t.ctx, 1))
        old, claim = discover(execution, t.ctx)
        assert claim.task == task
        db.execute("UPDATE budget_account SET ends_at=clock_timestamp() WHERE id=%s", (t.units,))
        new_account = uuid4()
        db.execute(
            """INSERT INTO budget_account(project_id,id,kind,scope_ref,unit_ref,precision_digits,window_ref,
            starts_at,ends_at,limit_units) SELECT project_id,%s,kind,scope_ref,unit_ref,precision_digits,%s,
            ends_at,'infinity',6 FROM budget_account WHERE id=%s""",
            (new_account, uuid4(), t.units),
        )
        with pytest.raises(Rejected, match="stale_decision"):
            execution.claim(old, claim)
        svc.decide(next_command(t.ctx, 2))
        current, reissued = discover(execution, t.ctx)
        assert (
            reissued.task == task
            and reissued.permit != claim.permit
            and current.expected_version > old.expected_version
        )
        receipt = execution.claim(current, reissued)
        assert receipt.attempt.generation == 1
        assert db.execute(
            "SELECT held FROM budget_account WHERE id=%s", (new_account,)
        ).fetchone() == (5,)
        assert holdings(db, t) == (0, 4, 1, 1, 0, 0)
        assert db.execute(
            "SELECT count(DISTINCT cost_cap_ref) FROM research_permit"
        ).fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM task").fetchone() == (1,)


def test_sealed_inputs_and_migration_boundary(database: str) -> None:
    config = Config("alembic.ini")
    revision = ScriptDirectory.from_config(config).get_revision("m007_decisions")
    assert revision is not None and isinstance(revision.down_revision, str)
    command.downgrade(config, revision.down_revision)
    command.upgrade(config, "head")
    t = trial(database, (1,))
    service = PostgresDecisions(database)
    first = service.decide(next_command(t.ctx, 0))
    _, claim = discover(PostgresExecution(database), t.ctx)
    with (
        inspect_as_kernel(database, t.ctx.project) as db,
        pytest.raises(psycopg.errors.RaiseException, match="sealed decision task package"),
    ):
        db.execute(
            "INSERT INTO task_input VALUES (%s,%s,1,%s)",
            (t.ctx.project, claim.task, t.research.hidden),
        )
    with inspect_as_kernel(database, uuid4()) as db:
        assert db.execute("SELECT id FROM decision_round").fetchall() == []
    with pytest.raises(DBAPIError, match="retain it and forward-fix"):
        command.downgrade(config, revision.down_revision)
    assert service.decide(next_command(t.ctx, 1)) == first


def test_existing_compiled_intent_from_merged_parent(empty_database: str) -> None:
    config = Config("alembic.ini")
    command.upgrade(config, "m006_merge_model_goal")
    c = setup_case(empty_database)
    research = PostgresResearch(empty_database)
    research.create_goal(next_command(c.ctx, 0), c.goal)
    event = research.record_proposal(next_command(c.ctx, 1), c.goal.id, probe(c))
    original = research.proposal_receipt(c.ctx, event)
    with psycopg.connect(empty_database) as db:
        bind_scanner(db, c.ctx)
        before = db.execute(
            "SELECT id,signature,package,recorded_at FROM research_intent"
        ).fetchall()
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "m006_merge_model_goal",
        )
    command.upgrade(config, "head")
    command.current(config, check_heads=True)
    with psycopg.connect(empty_database) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [
            (ScriptDirectory.from_config(config).get_current_head(),)
        ]
        assert (
            db.execute("SELECT id,signature,package,recorded_at FROM research_intent").fetchall()
            == before
        )
        assert db.execute(
            "SELECT project_id,failures,last_error,retry_at FROM decision_scan_progress"
        ).fetchall() == [(c.ctx.project, 0, None, None)]
        register_policy(db, c, 1)
    assert research.proposal_receipt(c.ctx, event) == original
    decisions = PostgresDecisions(empty_database)
    decisions.decide(next_command(c.ctx, 0))
    detail = decisions.trace(c.ctx, original.proposal)["intents"]
    assert [(i["intent_ref"], i["reason_code"]) for i in detail] == [
        (str(original.steps[0][1]), "missing_input")
    ]


def test_window_rollover_during_issue(database: str) -> None:
    t = trial(database, (1,))
    svc, exe = PostgresDecisions(database), PostgresExecution(database)
    with psycopg.connect(database, autocommit=True) as db:
        account, window = uuid4(), uuid4()
        db.execute("""CREATE SEQUENCE crossed;
            CREATE FUNCTION cross_window() RETURNS trigger LANGUAGE plpgsql AS $$
            DECLARE deadline timestamptz;
            BEGIN
                SELECT a.ends_at INTO deadline FROM cost_bound b JOIN budget_account a
                  ON (a.project_id,a.id)=(b.project_id,b.account_id)
                  WHERE b.cap_id=NEW.cost_cap_ref AND a.unit_ref='actions' AND isfinite(a.ends_at);
                IF FOUND THEN PERFORM nextval('crossed'); PERFORM pg_sleep_until(deadline); END IF;
                RETURN NEW;
            END $$;
            CREATE TRIGGER cross_window BEFORE INSERT ON research_permit
            FOR EACH ROW EXECUTE FUNCTION cross_window()""")
        # Sequence use survives rollback and proves the old sealed cap reached INSERT.
        db.execute("GRANT USAGE ON SEQUENCE crossed TO PUBLIC")
        db.execute(
            "UPDATE budget_account SET ends_at=clock_timestamp()+interval '2 seconds' WHERE id=%s",
            (t.units,),
        )
        db.execute(
            """INSERT INTO budget_account(project_id,id,kind,scope_ref,unit_ref,precision_digits,
                   window_ref,starts_at,ends_at,limit_units)
                   SELECT project_id,%s,kind,scope_ref,unit_ref,precision_digits,%s,ends_at,'infinity',6
                   FROM budget_account WHERE id=%s""",
            (account, window, t.units),
        )
        event = svc.decide(next_command(t.ctx, 0))
        assert db.execute("SELECT is_called FROM crossed").fetchone() == (True,)
        assert svc.decide(next_command(t.ctx, 0)) == event
        assert db.execute("SELECT count(*) FROM decision_round").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM decision_cap").fetchone() == (1,)
        assert db.execute("""SELECT a.id,a.window_ref,b.maximum FROM research_permit p JOIN cost_bound b
                    ON p.cost_cap_ref=b.cap_id JOIN budget_account a ON a.id=b.account_id
                    WHERE a.unit_ref='actions'""").fetchone() == (account, window, 1)
        assert holdings(db, t) == (0, 0, 0, 0, 0, 1)
        cmd, claim = discover(exe, t.ctx)
        receipt = exe.claim(cmd, claim)
        assert exe.claim(cmd, claim) == receipt
        assert db.execute("SELECT held FROM budget_account WHERE id=%s", (account,)).fetchone() == (
            1,
        )
        assert db.execute(
            "SELECT count(*) FROM reservation WHERE account_id=%s", (t.units,)
        ).fetchone() == (0,)
        assert holdings(db, t) == (0, 4, 1, 1, 1, 0)


def test_config_windows_and_unknown_remeasurement(database: str) -> None:
    t = trial(database, (1,), budget=16, multiple_windows=True)
    svc, exe, research = (
        PostgresDecisions(database),
        PostgresExecution(database),
        PostgresResearch(database),
    )
    svc.record_observation(
        next_command(t.ctx, 0),
        t.ids["p1"],
        t.research.source,
        (),
        "unknown",
        "unknown",
        duplicate=True,
    )
    with psycopg.connect(database, autocommit=True) as db:
        db.execute(
            """INSERT INTO decision_template SELECT project_id,%s,challenge,outcome_actions,
                   conditions,capabilities,controlled_only,material_policy,destination,schema_id,domain_ref
                   FROM decision_template""",
            (t.research.template,),
        )
        observed = None
        for cell, lane, gap in zip(
            t.research.goal.coverage,
            ("new_direction", "followup", "followup"),
            (2, 2, 0),
            strict=True,
        ):
            version = db.execute("SELECT head_revision FROM workflow").fetchall()[0][0]
            due = research.mark_window_due(
                next_command(t.ctx, version),
                t.research.goal.id,
                cell.subject_config,
                cell.window,
                t.created,
            )
            event = svc.decide(next_command(t.ctx, 0))
            decision, snapshot = db.execute(
                "SELECT id,snapshot FROM decision_round WHERE event_id=%s", (event,)
            ).fetchall()[0]
            row = next(
                c
                for c in snapshot["candidates"]
                if c["facts"]["package"]["window_event"] == str(due)
            )
            intent = row["intent"]
            frozen = row["facts"]["cell"]
            assert (row["lane"], frozen["configuration"], frozen["version"], frozen["window"]) == (
                lane,
                cell.subject_config,
                cell.subject_version,
                cell.window,
            )
            result = svc.replay(t.ctx, decision)
            assert result["intents"][intent]["score_parts"]["G"] == gap
            if cell.window == "first":
                assert result["winner"] == intent
                exe.claim(*discover(exe, t.ctx))
                observed = svc.record_observation(
                    next_command(t.ctx, 0),
                    UUID(intent),
                    t.research.source,
                    (),
                    "unknown",
                    "unknown",
                )
            elif cell.window == "second":
                assert frozen["covered_by"] == str(observed)
            else:
                assert row["facts"]["package"]["reason"] == "version_unknown_remeasure"


def test_empty_pool_keeps_source_watermarks(database: str) -> None:
    t = trial(database, ())
    research, svc = PostgresResearch(database), PostgresDecisions(database)
    first = svc.decide(next_command(t.ctx, 0))
    cmd = next_command(t.ctx, 1)
    decided = research.record_proposal(
        cmd,
        t.research.goal.id,
        replace(
            probe(t.research),
            question="New observation without a requested task",
            requested_tasks=(),
        ),
    )
    proposal = research.proposal_receipt(cmd, decided).proposal
    drain(EventWorker(database))
    second = svc.decide(next_command(t.ctx, 0), decided)
    assert first != second
    assert svc.decide(next_command(t.ctx, 0), decided) == second
    with psycopg.connect(database) as db:
        rows = db.execute("SELECT id,snapshot FROM decision_round ORDER BY version").fetchall()
        assert len(rows) == 2
        assert rows[0][1]["watermarks"] and rows[0][1]["watermarks"] != rows[1][1]["watermarks"]
        assert any(key == str(proposal) for _, key, _ in rows[1][1]["watermarks"])
        for ref, snapshot in rows:
            assert snapshot["candidates"] == [] and snapshot["cursor"] == 0
            assert svc.replay(t.ctx, ref)["winner"] is None
        assert holdings(db, t) == (0, 0, 0, 0, 0, 0)
        assert db.execute(
            "SELECT event_id FROM decision_wakeup WHERE source_id=%s", (decided,)
        ).fetchone() == (second,)


@contextmanager
def running(module: str, env: dict[str, str]) -> Iterator[subprocess.Popen[bytes]]:
    with subprocess.Popen([sys.executable, "-m", module], env=env) as proc:
        try:
            yield proc
        finally:
            proc.terminate()
            proc.wait(timeout=10)


def await_row(db: Connection, query: str, proc: subprocess.Popen[bytes]) -> tuple[object, ...]:
    deadline = monotonic() + 30
    while monotonic() < deadline:
        assert proc.poll() is None
        if row := db.execute(query).fetchone():
            return row
        sleep(0.1)
    pytest.fail(query)


def service_environment() -> dict[str, str]:
    env = {**environ, "EVENT_WORKER_PASSWORD": uuid4().hex, "RECOVERY_PASSWORD": uuid4().hex}
    subprocess.run([sys.executable, "tools/enable_dev_worker.py"], env=env, check=True, timeout=15)
    return env


def bind_scanner(db: Connection, ctx: CommandContext) -> None:
    db.execute(
        """INSERT INTO recovery_binding(project_id,actor_id,grant_id,consent_version,
               global_generation,project_generation) VALUES (%s,%s,%s,%s,%s,%s)""",
        (
            ctx.project,
            ctx.actor,
            ctx.grant,
            ctx.consent_version,
            ctx.global_generation,
            ctx.project_generation,
        ),
    )


def test_bound_services_consume_and_resume_expired_permit(database: str) -> None:
    env = service_environment()
    t = trial(database, (1,), ttl=12)
    drained = """SELECT 1 WHERE NOT EXISTS (SELECT FROM outbox WHERE delivered_at IS NULL)
                 AND NOT EXISTS (SELECT FROM event_followup f WHERE f.consumer='Decision'
                 AND NOT EXISTS(SELECT FROM decision_wakeup w WHERE
                 w.project_id=f.project_id AND w.source_id=f.event_id))"""
    with psycopg.connect(database, autocommit=True) as db, running("eureka.worker", env) as worker:
        await_row(db, "SELECT event_id FROM event_followup WHERE consumer='Decision'", worker)
        assert db.execute(
            "SELECT has_table_privilege(%s,'research_permit','INSERT')",
            (worker_role(db.info.dbname),),
        ).fetchone() == (False,)
        assert holdings(db, t) == (0, 0, 0, 0, 0, 0)
        bind_scanner(db, t.ctx)
        with running("eureka.recovery", env) as first:
            (permit,) = await_row(db, "SELECT id FROM research_permit WHERE state='ISSUED'", first)
            assert discover(PostgresExecution(database), t.ctx)[1].permit == permit
            await_row(db, drained, first)
            assert db.execute("SELECT count(*) FROM decision_wakeup").fetchall()[0][0] >= 1
        db.execute("SELECT pg_sleep_until(expires_at) FROM research_permit WHERE id=%s", (permit,))
        assert db.execute(
            "SELECT state FROM research_permit WHERE id=%s", (permit,)
        ).fetchone() == ("ISSUED",)
        with running("eureka.recovery", env) as restarted:
            assert await_row(
                db, "SELECT id FROM research_permit WHERE state='EXPIRED'", restarted
            ) == (permit,)
            await_row(db, drained, restarted)
            assert holdings(db, t) == (0, 0, 0, 0, 0, 0)
            assert db.execute("SELECT count(*) FROM research_permit").fetchone() == (1,)
            assert db.execute("SELECT count(*) FROM decision_round").fetchone() == (2,)
