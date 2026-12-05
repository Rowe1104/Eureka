"""Upgrade deployed DEV-019 and DEV-020 siblings with history, then remove only the empty sibling."""

from dataclasses import replace
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg import Connection, sql

from eureka.dare.domain.research import Step
from eureka.dare.postgres_decisions import PostgresDecisions
from eureka.dare.postgres_execution import PostgresExecution
from eureka.dare.postgres_methods import PostgresMethods
from eureka.dare.postgres_research import PostgresResearch
from eureka.dare.postgres_strategies import PostgresStrategies

from .authority_support import next_command
from .test_decisions import discover, trial
from .test_migration_heads import snapshot
from .test_research import probe, template

METHOD = "m013_private_methods"
STRATEGY = "m013_strategy"
BASE = "m012_read_snapshots"


def check_events(db: Connection, *, method: bool, strategy: bool) -> None:
    expression, previous = (
        db.execute("""SELECT pg_get_expr(conbin,conrelid),obj_description(oid,'pg_constraint')
        FROM pg_constraint WHERE conrelid='domain_event'::regclass AND conname='domain_event_event_type_check'""").fetchall()[
            0
        ]
    )
    events = [
        "Policy.Updated",
        "Unknown.Unregistered",
        "Strategy.ActivationChanged",
        "Method.Proposed",
        "Method.TrialAdmitted",
        "Method.TrialCompleted",
        "Method.ValidationRecorded",
        "Method.ActivationChanged",
    ]
    expected = [True, False, strategy, *[method] * 5]

    def accepts(predicate: str) -> list[bool]:
        # Both expressions originate in PostgreSQL's migration-owned CHECK.
        return [
            value
            for (value,) in db.execute(
                sql.SQL("SELECT ({}) FROM unnest(%s::text[]) AS e(event_type)").format(
                    sql.SQL(predicate)
                ),
                (events,),
            )
        ]

    assert accepts(expression) == expected
    if method:
        assert previous and accepts(previous) == [True, False, strategy, *[False] * 5]


@pytest.mark.parametrize(("start", "sibling"), [(METHOD, STRATEGY), (STRATEGY, METHOD)])
def test_upgrade_deployed_method_or_strategy(empty_database: str, start: str, sibling: str) -> None:
    cfg = Config("alembic.ini")
    command.upgrade(cfg, start)
    t = trial(empty_database, (1,))
    c, ctx = t.research, t.ctx
    tables: tuple[str, ...]
    if start == STRATEGY:
        PostgresStrategies(empty_database).propose(next_command(ctx, 0), "cost-aware@1")
        tables = ("strategy_plan", "decision_policy")
    else:
        service = PostgresResearch(empty_database)
        body = replace(
            probe(c), requested_tasks=(Step("gap", "unbound", "obs@1", 60, {"method_attempt": 1}),)
        )
        submitted = service.record_proposal(next_command(ctx, 1), c.goal.id, body)
        gap = service.proposal_receipt(ctx, submitted).steps[0][1]
        with psycopg.connect(empty_database) as db:
            tpl, _ = template(db, ctx, c.policy, "synthetic-runtime")
            db.execute(
                """INSERT INTO decision_template VALUES (%s,%s,false,'{}','{}',
                ARRAY['observe','isolated_validation'],true,'material@1','store@1',%s,NULL)""",
                (ctx.project, tpl, c.policy),
            )
            db.execute(
                "INSERT INTO method_lab VALUES (%s,%s,'pilot',%s,%s)",
                (ctx.project, c.goal.id, tpl, c.source),
            )
        PostgresMethods(empty_database).propose(
            next_command(ctx, 0), gap, uuid4(), uuid4(), 1, "behavior"
        )
        tables = ("method_candidate", "method_history", "method_lab")
    decisions = PostgresDecisions(empty_database)
    execution = PostgresExecution(empty_database)
    decisions.decide(next_command(ctx, 0))
    offered = discover(execution, ctx)
    tables += ("research_permit", "decision_round", "research_intent", "domain_event")
    with psycopg.connect(empty_database) as db:
        before = snapshot(db, tables)
        assert all(before.values())
        check_events(db, method=start == METHOD, strategy=start == STRATEGY)
    for pass_number in range(2):
        command.upgrade(cfg, "head")
        with psycopg.connect(empty_database) as db:
            assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [
                (ScriptDirectory.from_config(cfg).get_current_head(),)
            ]
            assert snapshot(db, tables) == before
            check_events(db, method=True, strategy=True)
        if pass_number == 0:
            command.downgrade(cfg, f"{sibling}@{BASE}")
            with psycopg.connect(empty_database) as db:
                assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [
                    (start,)
                ]
                check_events(db, method=start == METHOD, strategy=start == STRATEGY)
                assert snapshot(db, tables) == before
    receipt = execution.claim(*offered)
    assert execution.claim(*offered) == receipt


@pytest.mark.parametrize(("start", "sibling"), [(METHOD, STRATEGY), (STRATEGY, METHOD)])
def test_empty_governance_round_trip(empty_database: str, start: str, sibling: str) -> None:
    cfg = Config("alembic.ini")
    command.upgrade(cfg, start)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, f"{sibling}@{BASE}")
    command.downgrade(cfg, BASE)
    with psycopg.connect(empty_database) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [(BASE,)]
        check_events(db, method=False, strategy=False)
    command.upgrade(cfg, "head")
    with psycopg.connect(empty_database) as db:
        check_events(db, method=True, strategy=True)
