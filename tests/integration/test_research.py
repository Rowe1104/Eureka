from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import Connection
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from eureka.dare.domain.authority import CommandContext, Consent, Rejected, Scope
from eureka.dare.domain.execution import Claim
from eureka.dare.domain.research import Coverage, Explanation, Goal, Proposal, Step, TaskOrigin
from eureka.dare.domain.workflow import NewNode, Revision, WorkflowState
from eureka.dare.postgres import _digest
from eureka.dare.postgres_events import EventWorker
from eureka.dare.postgres_execution import PostgresExecution
from eureka.dare.postgres_research import PostgresResearch
from eureka.dare.postgres_workflow import PostgresWorkflow

from .authority_support import actor, create, inspect_as_kernel, next_command, wait_for_block
from .execution_support import issue, offer, plan, profile

RULES = {
    "required_capabilities": ["observe"],
    "allowed_tools": ["counter"],
    "keep_conditions": ["input"],
    "independent_conditions": ["grader"],
    "required_data_scope": "public_inputs",
    "delivery": "observation@1",
    "verification": "validate@1",
    "outcome_rules": "branch@1",
    "stop_rule": "one_sample@1",
    "cost_basis": "measurement@1",
}


@dataclass
class Case:
    ctx: CommandContext
    goal: Goal
    policy: UUID
    source: UUID
    hidden: UUID
    restricted: UUID
    template: UUID
    method: UUID


def template(
    db: Connection,
    ctx: CommandContext,
    policy: UUID,
    kind: str = "observe",
    phase: str = "pilot",
    *,
    method: bool = True,
) -> tuple[UUID, UUID]:
    tpl, m = uuid4(), uuid4()
    if method:
        db.execute(
            "INSERT INTO approved_method VALUES (%s,%s,%s,'protocol@1',%s,'obs@1',%s)",
            (ctx.project, m, policy, phase, "c" * 64),
        )
    db.execute(
        """INSERT INTO research_template VALUES (%s,%s,%s,'protocol@1',%s,%s,'obs@1',%s,%s,60,%s)""",
        (
            ctx.project,
            tpl,
            policy,
            kind,
            phase,
            m if method else None,
            Jsonb(RULES),
            Jsonb({"seconds": 50, "actions": 5}),
        ),
    )
    return tpl, m


def setup_case(
    database: str,
    *,
    limit: int = 3,
    public_fields: dict[str, object] | None = None,
    material_object: Callable[[UUID, UUID, str], tuple[str, str, int]] | None = None,
    public_object: Callable[[UUID, UUID], tuple[str, str, int]] | None = None,
) -> Case:
    project = create(database)
    ctx = project.ctx
    policy = project.authority.current_policy(ctx)
    source, hidden, restricted, pack = uuid4(), uuid4(), uuid4(), uuid4()
    data = {
        "kind": "observation_pack",
        "version_ref": "pack@1",
        "source_refs": [str(source)],
        "subject_identity_rule_ref": "identity@1",
        "probe_ref": "count@1",
        "comparison_policy_ref": "same_inputs@1",
        "window_policy_ref": "daily@1",
        "budget_policy_ref": "caps@1",
    }
    with psycopg.connect(database) as db:
        db.execute(
            """INSERT INTO material_schema VALUES (%s,%s,'structured_observation','{"count":"integer"}')""",
            (ctx.project, policy),
        )
        source_schema = policy
        if public_fields is not None:
            source_schema = uuid4()
            db.execute(
                "INSERT INTO material_schema VALUES (%s,%s,'structured_observation',%s)",
                (ctx.project, source_schema, Jsonb(public_fields)),
            )
        for ref, vis in ((source, "public"), (hidden, "hidden"), (restricted, "restricted")):
            version, sha, size = (
                public_object(ctx.project, ref)
                if vis == "public" and public_object
                else ("object-v1", "a" * 64, 8)
            )
            if material_object is not None:
                version, sha, size = material_object(ctx.project, ref, vis)
            db.execute(
                """INSERT INTO artifact_version(project_id,id,object_version,sha256,byte_length,media_type,
                visibility,schema_id) VALUES (%s,%s,%s,%s,%s,'application/json',%s,%s)""",
                (
                    ctx.project,
                    ref,
                    version,
                    sha,
                    size,
                    vis,
                    source_schema if vis == "public" else policy,
                ),
            )
        db.execute(
            "INSERT INTO research_pack VALUES (%s,%s,%s,'protocol@1',%s,'observe','obs@1',90,%s,%s)",
            (ctx.project, pack, policy, Jsonb(data), Jsonb({"seconds": 75, "actions": 3}), limit),
        )
        tpl, m = template(db, ctx, policy)
    cell = Coverage(
        "object-A@build-1", "first", datetime.now(UTC) - timedelta(hours=1), source, "build-1"
    )
    goal = Goal(
        uuid4(),
        "Count observable responses",
        pack,
        (cell, replace(cell, window="future", due_at=cell.due_at + timedelta(days=2))),
    )
    return Case(ctx, goal, policy, source, hidden, restricted, tpl, m)


def probe(case: Case) -> Proposal:
    return Proposal(
        "Unexpected latency after changing labels",
        (case.source,),
        (
            Explanation("Shared grader bias", "Latency disappears with an independent grader"),
            Explanation("Subject response changed", "Latency remains with an independent grader"),
        ),
        "Hold input fixed and change grader",
        (Step("observe", "observe", "obs@1", 42, {"seconds": 40, "actions": 4}),),
    )


def counts(db: Connection) -> tuple[int, ...]:
    return db.execute("""SELECT (SELECT count(*) FROM due_window),(SELECT count(*) FROM research_proposal),
            (SELECT count(*) FROM research_intent),(SELECT count(*) FROM task),(SELECT count(*) FROM research_permit),
            (SELECT count(*) FROM reservation),(SELECT count(*) FROM run)""").fetchall()[0]


def test_cold_start_racing_event_and_scan(database: str) -> None:
    c = setup_case(database)
    service = PostgresResearch(database)
    ctx = next_command(c.ctx, 0)
    created = service.create_goal(ctx, c.goal)
    assert service.create_goal(ctx, c.goal) == created
    ctx = next_command(ctx, 1)
    key = (c.goal.id, "object-A@build-1", "first")
    assert service.due_windows(ctx, c.goal.id, created) == (key[1:],)
    with pytest.raises(Rejected, match="window_not_due"):
        service.mark_window_due(ctx, c.goal.id, key[1], "future", created)
    with pytest.raises(Rejected, match="source_conflict"):
        service.mark_window_due(ctx, *key, uuid4())
    with ThreadPoolExecutor(max_workers=2) as pool, psycopg.connect(database) as db:
        assert counts(db) == (0, 0, 0, 0, 0, 0, 0)
        assert db.execute("SELECT revision,parent FROM workflow_revision").fetchall() == [(1, None)]
        assert db.execute("SELECT version FROM research_decision_head").fetchone() == (0,)
        db.execute("SELECT FROM project WHERE id=%s FOR UPDATE", (ctx.project,))
        calls = []
        blocker = db.info.backend_pid
        for name in ("notice", "scan"):
            processor = PostgresResearch(make_conninfo(database, application_name=name))
            calls.append(
                pool.submit(processor.mark_window_due, next_command(ctx, 1), *key, created)
            )
            with psycopg.connect(database, autocommit=True) as monitor:
                blocker = wait_for_block(monitor, name, blocker)
        db.commit()
        due = calls[0].result()
        assert due == calls[1].result()
        assert service.mark_window_due(ctx, *key, due) == due
        assert service.due_windows(ctx, c.goal.id, created) == ()
        assert counts(db) == (1, 1, 1, 0, 0, 0, 0)
        status, package = db.execute("SELECT status,package FROM research_intent").fetchall()[0]
        assert status == "compiled" and package["reason"] == "uncovered_window"
        assert package["window_event"] == str(due) and package["explanations"] == []
        assert package["template"] == str(c.template) and package["method"] == str(c.method)
        assert (
            package["resource_caps"] == {"seconds": 50, "actions": 3}
            and package["max_runtime_seconds"] == 60
        )
        assert package["keep_conditions"] == ["input"] and package["independent_conditions"] == [
            "grader"
        ]
        assert package["output_schema"] == "obs@1" and package["source_versions"] == [
            {
                "id": str(c.source),
                "version": "object-v1",
                "sha256": "a" * 64,
                "visibility": "public",
            }
        ]
        assert db.execute(
            "SELECT causation_id FROM domain_event WHERE id=%s", (due,)
        ).fetchone() == (created,)
        assert db.execute("SELECT count(*) FROM proposed_lead").fetchone() == (0,)
        assert db.execute("""SELECT count(*) FROM domain_event e LEFT JOIN outbox o ON o.event_id=e.id
            WHERE o.id IS NULL""").fetchone() == (0,)
    worker = EventWorker(database)
    while worker.step():
        pass
    with psycopg.connect(database) as db:
        assert db.execute("SELECT count(*) FROM event_quarantine").fetchone() == (0,)
        assert counts(db) == (1, 1, 1, 0, 0, 0, 0)


def test_unexpected_observation_and_compilation(database: str) -> None:
    c = setup_case(database, limit=2)
    service = PostgresResearch(database)
    service.create_goal(next_command(c.ctx, 0), c.goal)
    ctx = next_command(c.ctx, 1)
    clue = probe(c)
    empty = replace(clue, requested_tasks=())
    event = service.record_proposal(ctx, c.goal.id, empty)
    assert service.record_proposal(next_command(ctx, 1), c.goal.id, empty) == event
    with pytest.raises(Rejected, match="command_conflict"):
        service.record_proposal(ctx, c.goal.id, clue)
    with psycopg.connect(database) as db:
        family = db.execute(
            "SELECT id FROM research_proposal WHERE decided=%s", (event,)
        ).fetchall()[0][0]
        rows = db.execute("SELECT id,family_ref,revision,prediction FROM proposed_lead").fetchall()
        assert len({r[0] for r in rows}) == 2 and all(r[1:3] == (family, 1) for r in rows)
        assert {r[3] for r in rows} == {e.prediction for e in clue.explanations}
        left, right = sorted(r[0] for r in rows)
        assert db.execute(
            "SELECT family_ref,left_id,left_revision,right_id,right_revision FROM lead_competition"
        ).fetchall() == [(family, left, 1, right, 1)]
        assert counts(db) == (0, 1, 0, 0, 0, 0, 0)
        template(db, ctx, c.policy, "verify")
        template(db, ctx, c.policy, "method-gap", method=False)
    first = clue.requested_tasks[0]
    child = replace(first, local_id="verify", task_type="verify", depends_on=("observe",))
    both = replace(clue, requested_tasks=(child, first))
    event = service.record_proposal(next_command(ctx, 1), c.goal.id, both)
    alias = replace(first, local_id="alias")
    via_alias = replace(
        clue,
        requested_tasks=(first, alias, replace(child, depends_on=(first.local_id, alias.local_id))),
    )
    alias_receipt = service.proposal_receipt(
        ctx, service.record_proposal(next_command(ctx, 1), c.goal.id, via_alias)
    )
    assert len({key for _, key, _ in alias_receipt.steps}) == 2
    with psycopg.connect(database) as db:
        records = db.execute(
            "SELECT id,status,package FROM research_intent ORDER BY package->>'task_type'"
        ).fetchall()
        assert [r[1] for r in records] == ["compiled", "compiled"]
        assert records[1][2]["depends_on"] == [str(records[0][0])]
        assert records[1][2]["discriminator"] == clue.discriminator
        assert records[0][2]["resource_caps"] == {"seconds": 40, "actions": 3}
        assert records[0][2]["method_sha256"] == "c" * 64
    # A changed local node label and prose reuse the sealed semantic operation.
    service.record_proposal(
        next_command(ctx, 1),
        c.goal.id,
        replace(
            clue,
            question="Repeat with the same inputs",
            requested_tasks=(replace(first, local_id="renamed"),),
        ),
    )
    for kind, reason in (
        ("unknown", "missing_template"),
        ("method-gap", "missing_method"),
        ("verify", "derivation_limit"),
    ):
        service.record_proposal(
            next_command(ctx, 1),
            c.goal.id,
            replace(clue, requested_tasks=(replace(first, task_type=kind),)),
        )
        with psycopg.connect(database) as db:
            assert db.execute(
                "SELECT count(*) FROM research_intent WHERE status=%s", (reason,)
            ).fetchone() == (1,)
    for bad in (
        replace(first, output_schema="replacement@2"),
        replace(first, depends_on=("observe",)),
    ):
        with pytest.raises(Rejected, match="schema_conflict|cyclic_workflow"):
            service.record_proposal(
                next_command(ctx, 1), c.goal.id, replace(clue, requested_tasks=(bad,))
            )
    with pytest.raises(Rejected, match="version_conflict"):
        service.record_proposal(next_command(ctx, 0), c.goal.id, clue)
    for ref in (c.restricted, c.hidden, uuid4()):
        with pytest.raises(Rejected, match="^material_scope$"):
            service.record_proposal(next_command(ctx, 1), c.goal.id, replace(clue, sources=(ref,)))
    with psycopg.connect(database) as db:
        assert db.execute(
            "SELECT count(*) FROM research_intent WHERE status='compiled'"
        ).fetchone() == (2,)
        assert counts(db)[3:] == (0, 0, 0, 0)
        assert db.execute(
            "SELECT count(*) FROM research_proposal WHERE source_versions::text LIKE %s",
            ("%" + str(c.hidden) + "%",),
        ).fetchone() == (0,)
    with inspect_as_kernel(database, uuid4()) as db:
        assert db.execute("SELECT id FROM research_proposal").fetchall() == []
    with (
        inspect_as_kernel(database, c.ctx.project) as db,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        db.execute("UPDATE research_intent SET package='{}'")
    with (
        inspect_as_kernel(database, c.ctx.project) as db,
        pytest.raises(psycopg.errors.RaiseException, match="sealed research parent"),
    ):
        db.execute("""INSERT INTO proposal_step SELECT project_id,proposal_id,'late',intent_id,goal_id
            FROM proposal_step LIMIT 1""")


def test_participant_can_only_propose_from_issued_context(database: str) -> None:
    c = setup_case(database)
    research = PostgresResearch(database)
    research.create_goal(next_command(c.ctx, 0), c.goal)
    with psycopg.connect(database) as db:
        workflow = db.execute("SELECT workflow_id FROM research_goal").fetchall()[0][0]
    core = PostgresWorkflow(database)
    node = NewNode(uuid4(), uuid4(), "d" * 64)
    core.revise(next_command(c.ctx, 1), workflow, Revision("issued observation input", (node,)))
    core.evaluate_task(next_command(c.ctx, 1), workflow, node.task)
    grant = Consent(
        uuid4(), actor(database), 1, (Scope.READ,), datetime.now(UTC) + timedelta(hours=1)
    )
    core.issue_grant(next_command(c.ctx, 0), grant)
    participant = replace(c.ctx, actor=grant.actor, grant=grant.id)
    claim = Claim(workflow, node.task, c.policy, uuid4(), 1)
    with psycopg.connect(database) as db:
        issue(db, participant, claim, 2)
        plan(db, participant, claim)
        profile(db, participant, "simulated")
        offer(db, participant, claim)
        db.execute(
            "UPDATE grant_record SET scopes=array_append(scopes,'tasks:work'),claim_limit=1 WHERE id=%s",
            (grant.id,),
        )
        db.execute(
            "INSERT INTO task_input VALUES (%s,%s,0,%s)", (c.ctx.project, node.task, c.source)
        )
    exec_service = PostgresExecution(database)
    attempt = exec_service.claim(next_command(participant, 2), claim).attempt
    origin = TaskOrigin(node.task, 3, attempt)
    ctx = next_command(participant, 2)
    proposal = replace(probe(c), requested_tasks=())
    with pytest.raises(Rejected, match="forbidden"):
        research.record_proposal(ctx, c.goal.id, proposal, origin)
    with psycopg.connect(database) as db:
        db.execute(
            "UPDATE grant_record SET scopes=array_append(scopes,'proposals:write') WHERE id=%s",
            (grant.id,),
        )
    with pytest.raises(Rejected, match="forbidden"):
        research.record_proposal(ctx, c.goal.id, proposal)
    event = research.record_proposal(ctx, c.goal.id, proposal, origin)
    assert research.record_proposal(ctx, c.goal.id, proposal, origin) == event
    receipt = research.proposal_receipt(ctx, event)
    assert len(receipt.leads) == 2 and receipt.steps == ()
    with pytest.raises(Rejected, match="forbidden"):
        research.proposal_receipt(c.ctx, event)
    unissued = uuid4()
    with psycopg.connect(database) as db:
        db.execute(
            """INSERT INTO artifact_version(project_id,id,object_version,sha256,byte_length,
            media_type,visibility,schema_id) SELECT project_id,%s,object_version,sha256,byte_length,
            media_type,visibility,schema_id FROM artifact_version WHERE id=%s""",
            (unissued, c.source),
        )
    for ref in (c.hidden, c.restricted, unissued):
        with pytest.raises(Rejected, match="^material_scope$"):
            research.record_proposal(
                next_command(ctx, 2), c.goal.id, replace(proposal, sources=(ref,)), origin
            )
    with psycopg.connect(database) as db:
        assert db.execute(
            "SELECT run_id,actor_id,grant_id,decided FROM research_proposal"
        ).fetchone() == (attempt.run, ctx.actor, ctx.grant, event)
    # The command reaches its last audit insert while the lease is still open.
    # Wait at that write until the actual database deadline, then require a full rollback.
    with psycopg.connect(database) as db:
        db.execute("""CREATE SEQUENCE reached_proposal_audit;
            CREATE FUNCTION wait_past_deadline() RETURNS trigger LANGUAGE plpgsql
            SECURITY DEFINER SET search_path=pg_catalog,public AS $$ BEGIN
                IF NEW.operation='record_proposal' THEN
                    PERFORM nextval('reached_proposal_audit');
                    PERFORM pg_sleep_until((SELECT expires_at FROM lease WHERE closed_at IS NULL));
                END IF; RETURN NEW; END $$;
            CREATE TRIGGER wait_past_deadline BEFORE INSERT ON audit FOR EACH ROW
            EXECUTE FUNCTION wait_past_deadline()""")
        original = db.execute(
            "SELECT expires_at FROM lease WHERE id=%s", (attempt.lease,)
        ).fetchall()[0][0]
        db.execute(
            "UPDATE lease SET expires_at=clock_timestamp()+interval '2 seconds' WHERE id=%s",
            (attempt.lease,),
        )
        before = counts(db)
    with pytest.raises(Rejected, match="stale_attempt"):
        research.record_proposal(next_command(ctx, 2), c.goal.id, probe(c), origin)
    with psycopg.connect(database) as db:
        assert db.execute("SELECT is_called FROM reached_proposal_audit").fetchone() == (True,)
        assert counts(db) == before
        db.execute("DROP TRIGGER wait_past_deadline ON audit")
        db.execute("UPDATE lease SET expires_at=%s WHERE id=%s", (original, attempt.lease))
    exec_service.release(next_command(participant, 3), workflow, node.task, attempt)
    assert research.proposal_receipt(ctx, event) == receipt
    assert research.record_proposal(ctx, c.goal.id, proposal, origin) == event
    with psycopg.connect(database) as db:
        db.execute("UPDATE grant_record SET pending=true WHERE id=%s", (grant.id,))
    with pytest.raises(Rejected, match="forbidden"):
        research.record_proposal(ctx, c.goal.id, proposal, origin)

    with pytest.raises(Rejected, match="forbidden"):
        research.proposal_receipt(ctx, event)


def test_equivalent_requirements_and_formal_method_gaps(database: str) -> None:
    c = setup_case(database, limit=2)
    service = PostgresResearch(database)
    service.create_goal(next_command(c.ctx, 0), c.goal)
    ctx = next_command(c.ctx, 1)
    proposal = probe(c)
    first = proposal.requested_tasks[0]

    def submit(step: Step, *, reverse: bool = False) -> tuple[UUID, str]:
        explanations = proposal.explanations[::-1] if reverse else proposal.explanations
        body = replace(proposal, requested_tasks=(step,), explanations=explanations)
        event = service.record_proposal(next_command(ctx, 1), c.goal.id, body)
        _, intent, status = service.proposal_receipt(ctx, event).steps[0]
        return intent, status

    original = submit(first)
    assert original[1] == "compiled" and submit(first, reverse=True) == original
    distinct = submit(replace(first, independent_conditions=("new-environment",)))
    assert distinct[0] != original[0] and distinct[1] == "compiled"
    missing = replace(
        first,
        task_type="unknown",
        keep_conditions=("input", "tool"),
        independent_conditions=("grader", "environment"),
    )
    pending = submit(missing)
    assert pending[1] == "missing_template"
    assert (
        submit(
            replace(
                missing,
                keep_conditions=missing.keep_conditions[::-1],
                independent_conditions=missing.independent_conditions[::-1],
            )
        )
        == pending
    )
    slower = submit(replace(missing, max_runtime_seconds=99))
    assert slower[0] != pending[0] and slower[1] == "missing_template"
    with psycopg.connect(database) as db:
        template(db, ctx, c.policy, "no-method", "formal", method=False)
        template(db, ctx, c.policy, "observe", "formal")
        assert db.execute(
            "SELECT count(*) FROM research_intent WHERE status='compiled'"
        ).fetchone() == (2,)
    for task_type, reason in (
        ("unknown", "missing_template"),
        ("no-method", "missing_method"),
        ("observe", "freeze_required"),
    ):
        assert (
            submit(replace(first, task_type=task_type, phase="formal", snapshot=uuid4()))[1]
            == reason
        )


def test_frozen_batches_and_unresolved_requirements(database: str) -> None:
    c = setup_case(database)
    service = PostgresResearch(database)
    service.create_goal(next_command(c.ctx, 0), c.goal)
    ctx = next_command(c.ctx, 1)
    proposal = probe(c)
    first = proposal.requested_tasks[0]
    with psycopg.connect(database) as db:
        template(db, ctx, c.policy, phase="formal")
    formal = replace(first, phase="formal")
    service.record_proposal(ctx, c.goal.id, replace(proposal, requested_tasks=(formal,)))
    with psycopg.connect(database) as db:
        status, package = db.execute("SELECT status,package FROM research_intent").fetchall()[0]
        assert status == "freeze_required"
    for _ in range(2):
        snapshot, batch, sampling = uuid4(), uuid4(), uuid4()
        package["snapshot"] = str(snapshot)
        with psycopg.connect(database) as db:
            db.execute(
                "INSERT INTO intent_freeze VALUES (%s,%s,%s,%s,%s,%s)",
                (ctx.project, snapshot, c.goal.id, _digest(package), batch, sampling),
            )
        step = replace(formal, snapshot=snapshot)
        service.record_proposal(
            next_command(ctx, 1), c.goal.id, replace(proposal, requested_tasks=(step,))
        )
        with psycopg.connect(database) as db:
            assert db.execute(
                "SELECT status,package->>'sampling_plan' FROM research_intent WHERE package->>'batch'=%s",
                (str(batch),),
            ).fetchone() == ("compiled", str(sampling))
        changed = replace(step, keep_conditions=("extra",))
        service.record_proposal(
            next_command(ctx, 1), c.goal.id, replace(proposal, requested_tasks=(changed,))
        )
    thin = replace(first, resource_caps={"actions": 1})
    child = replace(first, local_id="confirm", depends_on=(thin.local_id,))
    service.record_proposal(
        next_command(ctx, 1), c.goal.id, replace(proposal, requested_tasks=(child, thin))
    )
    service.record_proposal(next_command(ctx, 1), c.goal.id, replace(proposal, discriminator=""))
    with psycopg.connect(database) as db:
        assert dict(
            db.execute("SELECT status,count(*) FROM research_intent GROUP BY status").fetchall()
        ) == {
            "compiled": 2,
            "freeze_required": 3,
            "missing_budget": 1,
            "needs_discriminator": 1,
            "dependency_blocked": 1,
        }
        assert counts(db)[3:] == (0, 0, 0, 0)


def test_unknown_configuration_and_changed_workflow(database: str) -> None:
    c = setup_case(database)
    cell = replace(c.goal.coverage[0], subject_version=None)
    goal = replace(c.goal, coverage=(cell,))
    service = PostgresResearch(database)
    created = service.create_goal(next_command(c.ctx, 0), goal)
    ctx = next_command(c.ctx, 1)
    args = (goal.id, cell.subject_config, cell.window, created)
    due = service.mark_window_due(ctx, *args)
    with psycopg.connect(database) as db:
        assert db.execute("SELECT package->>'reason' FROM research_intent").fetchone() == (
            "version_unknown_remeasure",
        )
        workflow = db.execute("SELECT workflow_id FROM research_goal").fetchall()[0][0]
    PostgresWorkflow(database).revise(next_command(ctx, 1), workflow, Revision("new base"))
    assert service.mark_window_due(ctx, *args) == due
    with pytest.raises(Rejected, match="version_conflict"):
        service.mark_window_due(next_command(ctx, 1), *args)
    with pytest.raises(Rejected, match="version_conflict"):
        service.record_proposal(next_command(ctx, 1), goal.id, probe(c))
    assert service.mark_window_due(next_command(ctx, 2), *args) == due
    proposal_ctx = next_command(ctx, 2)
    event = service.record_proposal(proposal_ctx, goal.id, probe(c))
    PostgresWorkflow(database).control(next_command(ctx, 2), workflow, WorkflowState.PAUSED)
    assert service.mark_window_due(ctx, *args) == due
    assert service.record_proposal(proposal_ctx, goal.id, probe(c)) == event
    with pytest.raises(Rejected, match="workflow_inactive"):
        service.record_proposal(next_command(ctx, 2), goal.id, probe(c))

    # A second goal shares the project decision head. An unresolved budget can
    # retain a baseline candidate, but grants no derivation slot or Run credit.
    pack = uuid4()
    with psycopg.connect(database) as db:
        db.execute(
            """INSERT INTO research_pack SELECT project_id,%s,policy_id,protocol,profile,
            baseline_type,output_schema,max_seconds,'{}',derivation_limit FROM research_pack WHERE id=%s""",
            (pack, goal.pack),
        )
    other = replace(goal, id=uuid4(), pack=pack)
    second = service.create_goal(next_command(ctx, 0), other)
    service.mark_window_due(
        next_command(ctx, 1), other.id, cell.subject_config, cell.window, second
    )
    with psycopg.connect(database) as db:
        assert db.execute("SELECT version FROM research_decision_head").fetchall() == [(0,)]
        assert db.execute(
            "SELECT status FROM research_intent WHERE goal_id=%s", (other.id,)
        ).fetchone() == ("missing_budget",)


def test_rollback_and_migration_boundary(database: str) -> None:
    from sqlalchemy.exc import DBAPIError

    config = Config("alembic.ini")
    command.downgrade(config, "m004_scan_token")
    command.upgrade(config, "head")
    c = setup_case(database)
    service = PostgresResearch(database)
    ctx = next_command(c.ctx, 0)
    created = service.create_goal(ctx, c.goal)
    ctx = next_command(ctx, 1)
    with psycopg.connect(database) as db:
        db.execute("""CREATE FUNCTION fail_proposal() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'injected'; END $$;
            CREATE TRIGGER fail_proposal BEFORE INSERT ON proposal_step
            FOR EACH ROW EXECUTE FUNCTION fail_proposal()""")
        before = db.execute(
            "SELECT (SELECT count(*) FROM audit),(SELECT count(*) FROM domain_event),(SELECT count(*) FROM outbox)"
        ).fetchone()
    args = (ctx, c.goal.id, "object-A@build-1", "first", created)
    with pytest.raises(psycopg.errors.RaiseException, match="injected"):
        service.mark_window_due(*args)
    with psycopg.connect(database) as db:
        assert counts(db) == (0, 0, 0, 0, 0, 0, 0)
        assert (
            db.execute(
                "SELECT (SELECT count(*) FROM audit),(SELECT count(*) FROM domain_event),(SELECT count(*) FROM outbox)"
            ).fetchone()
            == before
        )
        db.execute("DROP TRIGGER fail_proposal ON proposal_step")
    assert service.mark_window_due(*args)
    with pytest.raises(DBAPIError, match="retain it and forward-fix"):
        command.downgrade(config, "m004_scan_token")
    with psycopg.connect(database) as db:
        assert counts(db) == (1, 1, 1, 0, 0, 0, 0)
