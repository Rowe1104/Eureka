"""DEV-005. Later attempt states are isolated database fixtures, with no claim path."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg.conninfo import make_conninfo
from sqlalchemy.exc import DBAPIError

from eureka.dare.domain.authority import CommandContext, Consent, Denial, Rejected, Scope
from eureka.dare.domain.workflow import Condition, Dependency, NewNode, Revision, WorkflowState
from eureka.dare.postgres_workflow import PostgresWorkflow

from .authority_support import actor, create, inspect_as_kernel, next_command, wait_for_block


def root(database: str) -> tuple[PostgresWorkflow, CommandContext, UUID]:
    ctx = create(database).ctx
    service = PostgresWorkflow(database)
    workflow = uuid4()
    service.revise(next_command(ctx, 0), workflow, Revision("root"))
    return service, ctx, workflow


def node(*, formal: bool = False) -> NewNode:
    return NewNode(uuid4(), uuid4(), "a" * 64, formal)


def test_revision_binding_and_dependency_outcomes(database: str) -> None:
    service, ctx, workflow = root(database)
    a, b, c, d, e = (node() for _ in range(5))
    graph = Revision("initial", (a, b), edges=(Dependency(a.task, b.task, Condition.SUCCESS),))
    revise = next_command(ctx, 1)
    first = service.revise(revise, workflow, graph)
    assert service.revise(replace(revise, correlation_id=uuid4()), workflow, graph) == first
    with pytest.raises(Rejected, match="command_conflict"):
        service.revise(revise, workflow, replace(graph, reason="different"))
    with pytest.raises(Rejected, match="dependencies_pending"):
        service.evaluate_task(next_command(ctx, 1), workflow, b.task)
    service.evaluate_task(next_command(ctx, 1), workflow, a.task)
    with psycopg.connect(database) as db:
        # DEV-006 owns lease/run persistence. Stage an actual in-flight task row for revision isolation.
        db.execute("UPDATE task SET state='RUNNING',row_version=4 WHERE id=%s", (a.task,))
    graph = Revision(
        "branch from old result",
        (c, d, e),
        (a.task,),
        (
            Dependency(a.task, c.task, Condition.COMPLETION),
            Dependency(a.task, d.task, Condition.FAILURE),
            Dependency(a.task, e.task, Condition.SUCCESS),
        ),
    )
    service.revise(next_command(ctx, 2), workflow, graph)
    with psycopg.connect(database) as db:
        assert db.execute(
            "SELECT state,row_version,revision FROM task WHERE id=%s", (a.task,)
        ).fetchall() == [("RUNNING", 4, 2)]
        assert db.execute("SELECT count(*) FROM task").fetchone() == (5,)
        assert db.execute(
            "SELECT revision FROM node_spec WHERE task_id=%s ORDER BY revision", (a.task,)
        ).fetchall() == [(2,), (3,)]
        assert db.execute(
            "SELECT predecessor,successor FROM dependency WHERE revision=2"
        ).fetchall() == [(a.task, b.task)]
        db.execute("UPDATE task SET state='FAILED',row_version=5 WHERE id=%s", (a.task,))
    for target in (b, c, d, e):
        service.evaluate_task(next_command(ctx, 1), workflow, target.task)
    with psycopg.connect(database) as db:
        states: dict[UUID, str] = dict(db.execute("SELECT id,state FROM task").fetchall())
        assert states == {
            a.task: "FAILED",
            b.task: "CANCELLED",
            c.task: "READY",
            d.task: "READY",
            e.task: "CANCELLED",
        }
        assert db.execute(
            "SELECT count(*) FROM audit WHERE reason='dependency_unsatisfiable'"
        ).fetchone() == (2,)
    with pytest.raises(Rejected, match="illegal_task_transition"):
        service.evaluate_task(next_command(ctx, 2), workflow, b.task)


def test_graph_validation_storage_isolation_and_freeze(database: str) -> None:
    service, ctx, workflow = root(database)
    a, b = node(), node(formal=True)
    with pytest.raises(Rejected, match="cyclic_workflow"):
        service.revise(
            next_command(ctx, 1),
            workflow,
            Revision(
                "cycle",
                (a, b),
                edges=(
                    Dependency(a.task, b.task, Condition.SUCCESS),
                    Dependency(b.task, a.task, Condition.SUCCESS),
                ),
            ),
        )
    service.revise(next_command(ctx, 1), workflow, Revision("valid", (a, b)))
    for other_ctx, other_workflow in ((ctx, uuid4()), (create(database).ctx, workflow)):
        service.revise(next_command(other_ctx, 0), other_workflow, Revision("another root"))
        with pytest.raises(Rejected, match="unknown_task_reference"):
            service.revise(
                next_command(other_ctx, 1),
                other_workflow,
                Revision("foreign", references=(a.task,)),
            )
    with pytest.raises(Rejected, match="existing_task_binding"):
        service.revise(next_command(ctx, 2), workflow, Revision("duplicate", (a,)))
    with pytest.raises(Rejected, match="freeze_required"):
        service.evaluate_task(next_command(ctx, 1), workflow, b.task)
    with (
        pytest.raises(psycopg.errors.InsufficientPrivilege),
        inspect_as_kernel(database, ctx.project) as db,
    ):
        db.execute("UPDATE task SET revision=1 WHERE id=%s", (a.task,))
    with (
        pytest.raises(psycopg.errors.RaiseException, match="sealed"),
        inspect_as_kernel(database, ctx.project) as db,
    ):
        db.execute(
            "INSERT INTO dependency VALUES (%s,%s,2,%s,%s,'success')",
            (ctx.project, workflow, a.task, b.task),
        )
    with inspect_as_kernel(database, ctx.project) as db:
        assert db.execute(
            "SELECT count(*) FROM workflow WHERE project_id<>%s", (ctx.project,)
        ).fetchone() == (0,)
    with pytest.raises(DBAPIError, match="retain it and forward-fix"):
        command.downgrade(Config("alembic.ini"), "m001_project_authority")
    command.current(Config("alembic.ini"), check_heads=True)


def test_controls_authorization_replay_and_atomic_rollback(database: str) -> None:
    service, ctx, workflow = root(database)
    a = node()
    reader = Consent(
        uuid4(), actor(database), 1, (Scope.READ,), datetime.now(UTC) + timedelta(hours=1)
    )
    service.issue_grant(next_command(ctx, 0), reader)
    with pytest.raises(Rejected, match="forbidden"):
        service.revise(
            replace(next_command(ctx, 1), actor=reader.actor, grant=reader.id),
            workflow,
            Revision("forbidden", (a,)),
        )
    with pytest.raises(Rejected, match="stale_generation"):
        service.revise(
            replace(next_command(ctx, 1), project_generation=1), workflow, Revision("stale", (a,))
        )
    service.control(next_command(ctx, 1), workflow, WorkflowState.PAUSED)
    with pytest.raises(Rejected, match="workflow_inactive"):
        service.revise(next_command(ctx, 1), workflow, Revision("paused", (a,)))
    service.control(next_command(ctx, 2), workflow, WorkflowState.ACTIVE)
    with psycopg.connect(database) as db:
        db.execute("""CREATE FUNCTION fail_final_event() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN IF EXISTS(SELECT FROM domain_event WHERE id=NEW.event_id AND event_type='Workflow.Revised')
                THEN RAISE EXCEPTION 'injected enqueue failure'; END IF; RETURN NEW; END $$;
            CREATE TRIGGER fail_workflow BEFORE INSERT ON outbox FOR EACH ROW EXECUTE FUNCTION fail_final_event()""")
    graph = Revision("append", (a,))
    cmd = next_command(ctx, 1)
    with pytest.raises(psycopg.errors.RaiseException, match="injected enqueue failure"):
        service.revise(cmd, workflow, graph)
    with psycopg.connect(database) as db:
        assert db.execute("SELECT head_revision,row_version FROM workflow").fetchone() == (1, 3)
        assert db.execute("SELECT count(*) FROM workflow_revision").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM task").fetchone() == (0,)
        assert db.execute(
            "SELECT count(*) FROM domain_event WHERE event_type='Task.Created'"
        ).fetchone() == (0,)
        assert db.execute(
            "SELECT count(*) FROM audit WHERE command_id=%s", (cmd.command_id,)
        ).fetchone() == (0,)
        db.execute("DROP TRIGGER fail_workflow ON outbox")
    service.revise(cmd, workflow, graph)
    service.control(next_command(ctx, 4), workflow, WorkflowState.ARCHIVED)
    with pytest.raises(Rejected, match="illegal_workflow_transition"):
        service.control(next_command(ctx, 5), workflow, WorkflowState.ACTIVE)
    service.begin_denial(next_command(ctx, 0), Denial.PAUSE, ctx.project)
    with pytest.raises(Rejected, match="gate_closed"):
        service.revise(cmd, workflow, graph)


@pytest.mark.parametrize("task_race", [False, True], ids=["workflow_head", "task_version"])
def test_concurrent_cas_has_one_winner(database: str, task_race: bool) -> None:
    service, ctx, workflow = root(database)
    a = node()
    if task_race:
        service.revise(next_command(ctx, 1), workflow, Revision("seed", (a,)))

    def compete(label: str) -> UUID:
        contender = PostgresWorkflow(make_conninfo(database, application_name=label))
        if task_race:
            return contender.evaluate_task(next_command(ctx, 1), workflow, a.task)
        return contender.revise(next_command(ctx, 1), workflow, Revision(label, (node(),)))

    with psycopg.connect(database, autocommit=True) as db, ThreadPoolExecutor(2) as pool:
        db.execute("""CREATE FUNCTION hold_command() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN PERFORM pg_advisory_xact_lock(5005); RETURN NEW; END $$;
            CREATE TRIGGER hold_command BEFORE INSERT ON audit FOR EACH ROW EXECUTE FUNCTION hold_command()""")
        db.execute("SELECT pg_advisory_lock(5005)")
        try:
            first = pool.submit(compete, "first")
            pid = wait_for_block(db, "first", db.info.backend_pid)
            second = pool.submit(compete, "second")
            wait_for_block(db, "second", pid)
        finally:
            db.execute("SELECT pg_advisory_unlock(5005)")
        event = first.result(timeout=5)
        with pytest.raises(Rejected, match="version_conflict"):
            second.result(timeout=5)
        assert db.execute("SELECT count(*) FROM task").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM outbox WHERE event_id=%s", (event,)).fetchone() == (
            1,
        )
        assert db.execute("SELECT state,row_version FROM task").fetchone() == (
            ("READY", 2) if task_race else ("CREATED", 1)
        )
